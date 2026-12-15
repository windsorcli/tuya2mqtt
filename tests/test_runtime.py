import asyncio
import functools
import ipaddress
import json
import socket
import urllib.request
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

import pytest

from fakes.fake_device import FakeClientFactory, FakeDeviceClient
from test_mqtt import FakeClient, NoBackoff, fake_client, message, settings, until
from tuya2mqtt import health
from tuya2mqtt import runtime as runtime_module
from tuya2mqtt.config import Config, DiscoverySettings, HomeAssistantSettings, MetricsSettings
from tuya2mqtt.device_worker import Availability, Backoff, DpUpdate
from tuya2mqtt.devices import DeviceError, DeviceSpec, Interruptible, TinyTuyaClient, UpdatesDps
from tuya2mqtt.mqtt import Command
from tuya2mqtt.profiles import Catalog, load_catalog
from tuya2mqtt.rediscovery import Rediscovery
from tuya2mqtt.runtime import COMMAND_BURST, Runtime, TokenBucket, _reporting

__all__ = ["fake_client"]

KEY = "0123456789abcdef"  # noqa: S105
SWITCH = DeviceSpec("switch01", "Hall switch", KEY, "192.0.2.10", "3.4", category="kg")
UNKNOWN = DeviceSpec("thing01", "Thing", KEY, "192.0.2.11", "3.4")
CATALOG = load_catalog()


def config(tmp_path: Path, **kwargs: Any) -> Config:
    return Config(mqtt=settings(tmp_path), devices_file=tmp_path / "devices.json", **kwargs)


def runtime(
    tmp_path: Path,
    factory: FakeClientFactory,
    specs: tuple[DeviceSpec, ...] = (SWITCH,),
    catalog: Catalog = CATALOG,
    **kwargs: Any,
) -> Runtime:
    return Runtime(
        config(tmp_path, **kwargs),
        specs,
        catalog,
        version="1.2.3",
        client_factory=factory,
        heartbeat_path=tmp_path / "heartbeat.json",
        tick=0.05,
        mqtt_backoff=NoBackoff(),
        worker_backoff=lambda: Backoff(0.01, 0.05),
    )


def published(client: FakeClient, topic: str) -> list[bytes]:
    return [p for t, p, _, _ in client.published if t == topic]


def serve[T](rt: Runtime, body: Callable[[asyncio.Event], Awaitable[T]]) -> T:
    async def scenario() -> T:
        stop = asyncio.Event()
        task = asyncio.create_task(rt.run(stop))
        try:
            return await body(stop)
        finally:
            stop.set()
            await task

    return asyncio.run(asyncio.wait_for(scenario(), timeout=20))


def test_state_availability_devices_and_discovery(tmp_path: Path) -> None:
    rt = runtime(
        tmp_path,
        FakeClientFactory(initial={"1": True}),
        homeassistant=HomeAssistantSettings(enabled=True),
    )
    topics = rt.bridge.topics

    async def body(stop: asyncio.Event) -> FakeClient:
        await rt.bridge.wait_connected()
        client = FakeClient.instances[0]
        await until(lambda: b"ON" in published(client, topics.state(SWITCH.id, "switch")))
        await until(lambda: b"online" in published(client, topics.availability(SWITCH.id)))
        assert health.check(tmp_path / "heartbeat.json", ready=True)
        return client

    client = serve(rt, body)
    assert published(client, topics.availability(SWITCH.id))[-1] == b"offline"
    info = json.loads(published(client, topics.bridge_info)[-1])
    assert info["version"] == "1.2.3"
    devices = json.loads(published(client, topics.bridge_devices)[-1])
    assert devices[0]["id"] == SWITCH.id
    assert devices[0]["name"] == SWITCH.name
    assert devices[0]["profile"] == "Wall switch"
    assert devices[0]["last_seen"] is not None
    assert published(client, topics.discovery("switch", SWITCH.id, "switch"))
    assert not (tmp_path / "heartbeat.json").exists()
    assert (
        rt.registry.value(
            "tuya2mqtt_dp_updates_total", device_id=SWITCH.id, device_name=SWITCH.name
        )
        >= 1
    )


def test_state_is_published_again_after_an_mqtt_reconnect(tmp_path: Path) -> None:
    rt = runtime(tmp_path, FakeClientFactory(initial={"1": False}))
    topic = rt.bridge.topics.state(SWITCH.id, "switch")

    async def body(stop: asyncio.Event) -> None:
        await rt.bridge.wait_connected()
        first = FakeClient.instances[0]
        await until(lambda: published(first, topic))
        first.inbox.put_nowait(None)
        await until(lambda: len(FakeClient.instances) > 1)
        await rt.bridge.wait_connected()
        second = FakeClient.instances[1]
        await until(lambda: published(second, topic) == [b"OFF"])

    serve(rt, body)
    assert rt.registry.value("tuya2mqtt_mqtt_connected") == 0


def count(rt: Runtime, result: str, spec: DeviceSpec = SWITCH) -> float:
    return rt.registry.value(
        "tuya2mqtt_commands_total", device_id=spec.id, device_name=spec.name, result=result
    )


def test_each_command_gets_one_result(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    factory = FakeClientFactory(initial={"1": False})
    rt = runtime(tmp_path, factory)
    topics = rt.bridge.topics

    async def body(stop: asyncio.Event) -> None:
        await rt.bridge.wait_connected()
        await until(
            lambda: (
                rt.registry.value(
                    "tuya2mqtt_device_connected", device_id=SWITCH.id, device_name=SWITCH.name
                )
                == 1
            )
        )
        client = FakeClient.instances[0]
        client.inbox.put_nowait(message(topics.command(SWITCH.id, "switch"), b"ON"))
        await until(lambda: count(rt, "accepted") == 1)
        assert rt.handle_command(Command(SWITCH.id, "switch", "maybe")) == "rejected"
        assert rt.handle_command(Command(SWITCH.id, "nothing", "ON")) == "rejected"
        assert rt.handle_command(Command("other", "switch", "ON")) is None

    serve(rt, body)
    assert factory.sent == [{"1": True}]
    assert count(rt, "rejected") == 2
    assert "unknown device" in caplog.text


def test_a_command_for_an_offline_device_is_offline(tmp_path: Path) -> None:
    rt = runtime(tmp_path, FakeClientFactory(connect_failures=1000))

    async def body(stop: asyncio.Event) -> str | None:
        await rt.bridge.wait_connected()
        return rt.handle_command(Command(SWITCH.id, "switch", "ON"))

    assert serve(rt, body) == "offline"
    assert count(rt, "offline") == 1


def test_a_send_that_fails_is_failed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(self: FakeDeviceClient, dps: Any) -> None:
        raise DeviceError("914", "tinytuya error 914: check device key")

    monkeypatch.setattr(FakeDeviceClient, "set_dps", broken)
    rt = runtime(tmp_path, FakeClientFactory(initial={"1": False}))

    async def body(stop: asyncio.Event) -> None:
        await until(
            lambda: (
                rt.registry.value(
                    "tuya2mqtt_device_connected", device_id=SWITCH.id, device_name=SWITCH.name
                )
                == 1
            )
        )
        assert rt.handle_command(Command(SWITCH.id, "switch", "ON")) == "pending"
        await until(lambda: count(rt, "failed") == 1)

    serve(rt, body)
    assert count(rt, "accepted") == 0


def test_pending_commands_are_offline_when_the_device_drops(tmp_path: Path) -> None:
    rt = runtime(tmp_path, FakeClientFactory())
    dev = rt._devices[SWITCH.id]
    dev.online = True
    dev.pending = 3
    rt._on_availability(Availability(SWITCH.id, online=False))
    assert count(rt, "offline") == 3
    assert dev.pending == 0


def test_the_rate_limit_drops_a_burst(tmp_path: Path) -> None:
    rt = runtime(tmp_path, FakeClientFactory())

    class Worker:
        def __init__(self) -> None:
            self.sent: list[dict[str, Any]] = []

        def submit(self, dps: dict[str, Any]) -> None:
            self.sent.append(dps)

    dev = rt._devices[SWITCH.id]
    dev.online = True
    dev.bucket = TokenBucket(5.0, COMMAND_BURST, clock=lambda: 0.0)
    worker = Worker()
    dev.worker = worker  # type: ignore[assignment]
    results = [rt.handle_command(Command(SWITCH.id, "switch", "ON")) for _ in range(12)]
    assert results.count("pending") == COMMAND_BURST
    assert results.count("rate_limited") == 2
    assert count(rt, "rate_limited") == 2


def test_token_bucket_refills() -> None:
    now = [0.0]
    bucket = TokenBucket(2.0, 2, clock=lambda: now[0])
    assert bucket.take() and bucket.take()
    assert not bucket.take()
    now[0] = 0.5
    assert bucket.take()
    assert not bucket.take()


def test_a_device_without_a_profile_gets_one_from_its_dps(tmp_path: Path) -> None:
    rt = runtime(
        tmp_path,
        FakeClientFactory(initial={"7": 21}),
        specs=(UNKNOWN,),
        homeassistant=HomeAssistantSettings(enabled=True),
    )
    topics = rt.bridge.topics

    async def body(stop: asyncio.Event) -> FakeClient:
        await rt.bridge.wait_connected()
        client = FakeClient.instances[0]
        await until(lambda: published(client, topics.state(UNKNOWN.id, "dp7")) == [b"21"])
        return client

    client = serve(rt, body)
    assert rt._devices[UNKNOWN.id].profile.source == "fallback"
    assert published(client, topics.discovery("sensor", UNKNOWN.id, "dp7"))


def test_metrics_listener_serves_only_metrics(tmp_path: Path) -> None:
    rt = runtime(tmp_path, FakeClientFactory(), metrics=MetricsSettings(enabled=True, port=0))

    async def body(stop: asyncio.Event) -> str:
        await rt.bridge.wait_connected()
        assert rt.metrics_server is not None
        base = f"http://127.0.0.1:{rt.metrics_server.port}"
        text = await asyncio.to_thread(lambda: urllib.request.urlopen(f"{base}/metrics").read())  # noqa: S310
        with pytest.raises(urllib.error.HTTPError):
            await asyncio.to_thread(urllib.request.urlopen, f"{base}/")  # noqa: S310
        return bytes(text).decode()

    text = serve(rt, body)
    assert 'tuya2mqtt_build_info{version="1.2.3"} 1' in text
    assert "192.0.2.10" not in text
    assert KEY not in text


POWER_PROFILE = """\
name: Power plug
device_ids: [plug01]
entities:
  - entity: sensor
    name: Power
    dps:
      - id: 19
        name: sensor
        type: integer
        force: true
"""


def test_forced_dps_are_requested_after_connect(tmp_path: Path) -> None:
    profiles = tmp_path / "profiles"
    profiles.mkdir()
    (profiles / "plug.yaml").write_text(POWER_PROFILE)
    plug = DeviceSpec("plug01", "Plug", KEY, "192.0.2.12", "3.4")
    factory = FakeClientFactory(initial={"19": 5})
    rt = runtime(tmp_path, factory, specs=(plug,), catalog=load_catalog(profiles))

    async def body(stop: asyncio.Event) -> None:
        await until(lambda: factory.update_requests == [["19"]])

    serve(rt, body)


def test_connect_failures_are_counted_by_code(tmp_path: Path) -> None:
    rt = runtime(tmp_path, FakeClientFactory(connect_failures=2, connect_error="914"))

    def failures(code: str) -> float:
        return rt.registry.value(
            "tuya2mqtt_device_connect_failures_total",
            device_id=SWITCH.id,
            device_name=SWITCH.name,
            code=code,
        )

    async def body(stop: asyncio.Event) -> None:
        await until(lambda: failures("914") == 2)

    serve(rt, body)
    rt.registry.count_connect_failure(SWITCH.id, "192.0.2.10")
    assert failures("other") == 1
    assert "192.0.2.10" not in rt.registry.render().decode()


def test_a_value_of_the_wrong_type_is_logged_once(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    rt = runtime(tmp_path, FakeClientFactory())
    for _ in range(3):
        rt._on_dps(DpUpdate(SWITCH.id, {"1": "yes"}))
    assert caplog.text.count("Dropped the value of DP 1") == 1
    assert rt._devices[SWITCH.id].bad_dps == {(1, "switch")}


def test_an_absent_dp_keeps_its_last_state(tmp_path: Path) -> None:
    factory = FakeClientFactory(initial={"1": True})
    rt = runtime(tmp_path, factory, specs=(UNKNOWN,))
    topics = rt.bridge.topics

    async def body(stop: asyncio.Event) -> FakeClient:
        await rt.bridge.wait_connected()
        client = FakeClient.instances[0]
        await until(lambda: published(client, topics.state(UNKNOWN.id, "dp1")) == [b"ON"])
        factory.incoming.put({"2": 7, "1": None})
        await until(lambda: published(client, topics.state(UNKNOWN.id, "dp2")) == [b"7"])
        return client

    client = serve(rt, body)
    assert set(published(client, topics.state(UNKNOWN.id, "dp1"))) == {b"ON"}


def test_the_wrapped_client_keeps_its_optional_methods() -> None:
    wrapped = _reporting(TinyTuyaClient(SWITCH), lambda ok: None)
    assert isinstance(wrapped, UpdatesDps)
    assert isinstance(wrapped, Interruptible)
    plain = _reporting(FakeClientFactory()(SWITCH), lambda ok: None)
    assert isinstance(plain, UpdatesDps)
    assert not isinstance(plain, Interruptible)


class AddressFactory(FakeClientFactory):
    """Connects only at `address`; every other address refuses."""

    def __init__(self, address: str) -> None:
        super().__init__({"1": True})
        self.address = address
        self.seen: list[str] = []

    def __call__(self, spec: DeviceSpec) -> FakeDeviceClient:
        self.seen.append(spec.ip)
        if spec.ip != self.address:
            self.connect_failures = 1
        return super().__call__(spec)


def test_device_moves_to_the_address_that_discovery_finds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    listener = socket.create_server(("127.0.0.1", 0))
    port = listener.getsockname()[1]
    monkeypatch.setattr(runtime_module, "Rediscovery", functools.partial(Rediscovery, port=port))
    factory = AddressFactory("127.0.0.1")
    rt = runtime(
        tmp_path,
        factory,
        discovery=DiscoverySettings((ipaddress.IPv4Network("127.0.0.1/32"),)),
    )
    topics = rt.bridge.topics

    async def body(stop: asyncio.Event) -> FakeClient:
        await rt.bridge.wait_connected()
        client = FakeClient.instances[0]
        await until(lambda: b"online" in published(client, topics.availability(SWITCH.id)))
        return client

    try:
        client = serve(rt, body)
    finally:
        listener.close()
    devices = json.loads(published(client, topics.bridge_devices)[-1])
    assert devices[0]["ip"] == "127.0.0.1"
    assert SWITCH.ip == "192.0.2.10"
    assert not (tmp_path / "devices.json").exists()


def test_discovery_is_off_without_subnets(tmp_path: Path) -> None:
    assert runtime(tmp_path, FakeClientFactory())._rediscovery is None


LIGHT = DeviceSpec("light01", "Lamp", KEY, "192.0.2.12", "3.4", category="dj")


def test_devices_list_has_exposes(tmp_path: Path) -> None:
    rt = runtime(tmp_path, FakeClientFactory(), (SWITCH, LIGHT))
    topics = rt.bridge.topics

    async def body(stop: asyncio.Event) -> FakeClient:
        await rt.bridge.wait_connected()
        client = FakeClient.instances[0]
        await until(lambda: published(client, topics.bridge_devices))
        return client

    client = serve(rt, body)
    devices = {d["id"]: d for d in json.loads(published(client, topics.bridge_devices)[-1])}
    assert [e["type"] for e in devices[SWITCH.id]["exposes"]] == ["switch"]
    assert [e["type"] for e in devices[LIGHT.id]["exposes"]] == ["light"]
    names = [f["name"] for f in devices[LIGHT.id]["exposes"][0]["features"]]
    assert names == ["state", "brightness", "color_temp"]


def test_brightness_turns_a_light_on_in_one_command(tmp_path: Path) -> None:
    factory = FakeClientFactory(initial={"20": False, "22": 10})
    rt = runtime(tmp_path, factory, (LIGHT,))

    async def body(stop: asyncio.Event) -> None:
        await until(
            lambda: (
                rt.registry.value(
                    "tuya2mqtt_device_connected", device_id=LIGHT.id, device_name=LIGHT.name
                )
                == 1
            )
        )
        assert rt.handle_command(Command(LIGHT.id, "light_brightness", "500")) == "pending"
        await until(lambda: factory.sent)

    serve(rt, body)
    assert factory.sent == [{"22": 500, "20": True}]
