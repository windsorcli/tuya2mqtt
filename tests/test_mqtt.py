import asyncio
import logging
import ssl
from collections.abc import AsyncIterator, Coroutine
from pathlib import Path
from types import TracebackType
from typing import Any, Self

import aiomqtt
import pytest

from tuya2mqtt.mqtt import (
    Backoff,
    Bridge,
    Command,
    CredentialError,
    MqttSettings,
    TlsSettings,
    read_password,
    tls_context,
)
from tuya2mqtt.topics import Topics


def run[T](coro: Coroutine[Any, Any, T]) -> T:
    return asyncio.run(asyncio.wait_for(coro, timeout=10))


def password_file(tmp_path: Path, value: str = "secret\n") -> Path:
    path = tmp_path / "password"
    path.write_text(value, encoding="utf-8")
    return path


def settings(tmp_path: Path, **kwargs: Any) -> MqttSettings:
    kwargs.setdefault("tls", TlsSettings(enabled=False))
    return MqttSettings(
        host="broker", user="tuya2mqtt", password_file=password_file(tmp_path), **kwargs
    )


class NoBackoff(Backoff):
    def next(self) -> float:
        return 0.0


class FakeClient:
    """A stand-in for aiomqtt.Client that records each call."""

    instances: list["FakeClient"] = []
    fail_connects = 0
    fail_publish = False

    def __init__(self, **kwargs: Any) -> None:
        self.kwargs = kwargs
        self.published: list[tuple[str, bytes, int, bool]] = []
        self.subscribed: list[str] = []
        self.inbox: asyncio.Queue[aiomqtt.Message | None] = asyncio.Queue()
        self.exited = False
        FakeClient.instances.append(self)

    async def __aenter__(self) -> Self:
        if FakeClient.fail_connects:
            FakeClient.fail_connects -= 1
            raise aiomqtt.MqttError("connection refused")
        return self

    async def __aexit__(
        self, t: type[BaseException] | None, e: BaseException | None, tb: TracebackType | None
    ) -> None:
        self.exited = True

    async def publish(self, topic: str, payload: bytes, qos: int, retain: bool) -> None:
        if FakeClient.fail_publish:
            raise aiomqtt.MqttError("connection lost")
        self.published.append((topic, payload, qos, retain))

    async def subscribe(self, topic: str, **kwargs: Any) -> None:
        self.subscribed.append(topic)

    @property
    def messages(self) -> AsyncIterator[aiomqtt.Message]:
        return self._messages()

    async def _messages(self) -> AsyncIterator[aiomqtt.Message]:
        while True:
            message = await self.inbox.get()
            if message is None:
                raise aiomqtt.MqttError("Disconnected during message iteration")
            yield message


@pytest.fixture(autouse=True)
def fake_client(monkeypatch: pytest.MonkeyPatch) -> None:
    FakeClient.instances = []
    FakeClient.fail_connects = 0
    FakeClient.fail_publish = False
    monkeypatch.setattr(aiomqtt, "Client", FakeClient)


def message(topic: str, payload: bytes, retain: bool = False) -> aiomqtt.Message:
    return aiomqtt.Message(topic, payload, qos=1, retain=retain, mid=1, properties=None)


async def until(predicate: Any) -> None:
    while not predicate():
        await asyncio.sleep(0.01)


def test_settings_defaults_and_validation(tmp_path: Path) -> None:
    pw = password_file(tmp_path)
    s = MqttSettings(host="h", user="u", password_file=pw)
    assert s.effective_port == 8883
    assert s.client_id == "tuya2mqtt"
    assert (
        MqttSettings(
            host="h", user="u", password_file=pw, tls=TlsSettings(enabled=False)
        ).effective_port
        == 1883
    )
    certs = TlsSettings(cert_file=pw, key_file=pw)
    assert MqttSettings(host="h", tls=certs).user is None
    bad: list[dict[str, Any]] = [
        {"host": ""},
        {"host": "h"},
        {"host": "h", "user": "u"},
        {"host": "h", "user": "u", "password_file": pw, "port": 0},
        {"host": "h", "user": "u", "password_file": pw, "ws_path": "mqtt"},
        {"host": "h", "user": "u", "password_file": pw, "client_id": ""},
        {"host": "h", "user": "u", "password_file": pw, "transport": "unix"},
    ]
    for kwargs in bad:
        with pytest.raises(ValueError):
            MqttSettings(**kwargs)
    with pytest.raises(ValueError):
        TlsSettings(cert_file=pw)
    with pytest.raises(ValueError):
        TlsSettings(enabled=False, ca_file=pw)


def test_read_password(tmp_path: Path) -> None:
    assert read_password(password_file(tmp_path, "a b \r\n")) == "a b "
    with pytest.raises(CredentialError):
        read_password(password_file(tmp_path, "\n"))
    with pytest.raises(CredentialError, match="FileNotFoundError"):
        read_password(tmp_path / "missing")


def test_tls_context_verifies_the_broker(tmp_path: Path) -> None:
    context = tls_context(TlsSettings())
    assert context.verify_mode == ssl.CERT_REQUIRED
    assert context.check_hostname
    assert context.minimum_version == ssl.TLSVersion.TLSv1_2
    with pytest.raises(CredentialError):
        tls_context(TlsSettings(ca_file=tmp_path / "missing.pem"))


def test_backoff_bounds() -> None:
    backoff = Backoff(1.0, 60.0)
    delays = [backoff.next() for _ in range(40)]
    assert all(1.0 <= d <= 60.0 for d in delays)
    assert delays[0] == 1.0
    backoff.reset()
    assert backoff.next() == 1.0


def test_session_publishes_will_online_and_offline(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    async def scenario() -> FakeClient:
        bridge = Bridge(settings(tmp_path), Topics(), homeassistant=True, backoff=NoBackoff())
        bridge.publish_state("dev1", "switch_1", "ON")
        task = asyncio.create_task(bridge.run())
        await bridge.wait_connected()
        client = FakeClient.instances[0]
        await until(lambda: len(client.published) >= 2)
        bridge.publish_availability("dev1", True)
        bridge.stop()
        await task
        assert not bridge.connected
        return client

    with caplog.at_level(logging.WARNING):
        client = run(scenario())
    will = client.kwargs["will"]
    assert (will.topic, will.payload, will.qos, will.retain) == (
        "tuya2mqtt/bridge/state",
        b"offline",
        1,
        True,
    )
    assert client.kwargs["protocol"] == aiomqtt.ProtocolVersion.V5
    assert [client.kwargs["password"]] == ["secret"]
    assert "tls_context" not in client.kwargs
    assert client.published == [
        ("tuya2mqtt/bridge/state", b"online", 1, True),
        ("tuya2mqtt/dev1/switch_1/state", b"ON", 1, True),
        ("tuya2mqtt/dev1/availability", b"online", 1, True),
        ("tuya2mqtt/bridge/state", b"offline", 1, True),
    ]
    assert client.subscribed == ["tuya2mqtt/+/+/set", "homeassistant/status"]
    assert client.exited
    assert "TLS is off" in caplog.text
    assert "secret" not in caplog.text


def test_lost_connection_at_stop_is_not_a_session_failure(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    async def scenario() -> None:
        bridge = Bridge(settings(tmp_path), Topics(), backoff=NoBackoff())
        task = asyncio.create_task(bridge.run())
        await bridge.wait_connected()
        FakeClient.fail_publish = True
        bridge.stop()
        await task

    with caplog.at_level(logging.INFO):
        run(scenario())
    assert "MQTT session failed" not in caplog.text
    assert "MQTT shutdown incomplete" in caplog.text
    assert len(FakeClient.instances) == 1


def test_outbox_keeps_the_last_payload_per_topic(tmp_path: Path) -> None:
    async def scenario() -> FakeClient:
        bridge = Bridge(settings(tmp_path), Topics(), backoff=NoBackoff())
        for value in ("1", "2", "3"):
            bridge.publish_state("d", "k", value)
        bridge.publish_discovery("sensor", "d", "k", "")
        task = asyncio.create_task(bridge.run())
        await bridge.wait_connected()
        bridge.stop()
        await task
        return FakeClient.instances[0]

    client = run(scenario())
    assert client.published[1:3] == [
        ("tuya2mqtt/d/k/state", b"3", 1, True),
        ("homeassistant/sensor/tuya2mqtt/d_k/config", b"", 1, True),
    ]


def test_reconnect_reads_the_password_file_again(tmp_path: Path) -> None:
    async def scenario() -> list[FakeClient]:
        s = settings(tmp_path)
        bridge = Bridge(s, Topics(), backoff=NoBackoff())
        FakeClient.fail_connects = 1
        task = asyncio.create_task(bridge.run())
        await bridge.wait_connected()
        assert s.password_file is not None
        s.password_file.write_text("rotated", encoding="utf-8")
        first = FakeClient.instances[-1]
        await first.inbox.put(None)
        await until(lambda: len(FakeClient.instances) == 3 and bridge.connected)
        bridge.publish_state("d", "k", "after")
        bridge.stop()
        await task
        return FakeClient.instances

    clients = run(scenario())
    assert [c.kwargs["password"] for c in clients] == ["secret", "secret", "rotated"]
    assert ("tuya2mqtt/d/k/state", b"after", 1, True) in clients[2].published


def test_missing_password_file_retries(tmp_path: Path) -> None:
    async def scenario() -> None:
        s = settings(tmp_path)
        assert s.password_file is not None
        s.password_file.unlink()
        bridge = Bridge(s, Topics(), backoff=NoBackoff())
        task = asyncio.create_task(bridge.run())
        await asyncio.sleep(0.05)
        assert not FakeClient.instances
        s.password_file.write_text("late", encoding="utf-8")
        await bridge.wait_connected()
        bridge.stop()
        await task

    run(scenario())


def test_commands_are_validated(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    online: list[bool] = []

    async def scenario() -> list[Command]:
        bridge = Bridge(
            settings(tmp_path),
            Topics(),
            homeassistant=True,
            on_homeassistant_online=lambda: online.append(True),
            backoff=NoBackoff(),
        )
        task = asyncio.create_task(bridge.run())
        await bridge.wait_connected()
        inbox = FakeClient.instances[0].inbox
        for m in (
            message("tuya2mqtt/d/k/set", b"retained", retain=True),
            message("tuya2mqtt/d/k/set", b"\xff"),
            message("tuya2mqtt/d/k/x/set", b"ON"),
            message("homeassistant/status", b"offline"),
            message("homeassistant/status", b"online"),
            message("tuya2mqtt/d/k/set", b" ON \n"),
            message("tuya2mqtt/d/k2/set", b"21.5"),
        ):
            await inbox.put(m)
        received: list[Command] = []
        async for command in bridge.commands():
            received.append(command)
            if len(received) == 2:
                break
        bridge.stop()
        await task
        return received

    with caplog.at_level(logging.WARNING):
        received = run(scenario())
    assert received == [Command("d", "k", "ON"), Command("d", "k2", "21.5")]
    assert online == [True]
    assert caplog.text.count("dropped a set message") == 3


def test_each_connect_publishes_every_retained_topic_again(tmp_path: Path) -> None:
    events: list[bool] = []

    async def scenario() -> list[FakeClient]:
        bridge = Bridge(
            settings(tmp_path), Topics(), on_connection=events.append, backoff=NoBackoff()
        )
        bridge.publish_state("d", "k", "1")
        bridge.publish("tuya2mqtt/custom", "x")
        bridge.publish_discovery("sensor", "d", "gone", "old")
        bridge.publish_discovery("sensor", "d", "gone", "")
        task = asyncio.create_task(bridge.run())
        await bridge.wait_connected()
        first = FakeClient.instances[0]
        await until(lambda: len(first.published) >= 4)
        await first.inbox.put(None)
        await until(lambda: len(FakeClient.instances) == 2 and bridge.connected)
        second = FakeClient.instances[1]
        await until(lambda: len(second.published) >= 3)
        bridge.stop()
        await task
        return FakeClient.instances

    first, second = run(scenario())
    replayed = {t: p for t, p, _, _ in second.published}
    assert replayed["tuya2mqtt/d/k/state"] == b"1"
    assert replayed["tuya2mqtt/custom"] == b"x"
    assert "homeassistant/sensor/tuya2mqtt/d_gone/config" not in replayed
    assert events == [True, False, True, False]
