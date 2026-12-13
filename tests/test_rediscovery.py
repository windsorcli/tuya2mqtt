import ipaddress
import socket
import threading
from collections.abc import Callable
from dataclasses import replace
from typing import Any

import pytest

from fakes.tuya_protocol import FakeTuyaDevice
from tuya2mqtt.devices import DeviceClient, DeviceSpec, TinyTuyaClient
from tuya2mqtt.rediscovery import MAX_ADDRESSES, Rediscovery

KEY = "0123456789abcdef"  # noqa: S105
DEVICE_ID = "fakedevice0001"
LOOPBACK = (ipaddress.IPv4Network("127.0.0.1/32"),)


def spec(version: str = "3.4", ip: str = "192.0.2.50", key: str = KEY, id: str = DEVICE_ID) -> Any:
    return DeviceSpec(id, "Desk lamp", key, ip, version)


def factory(port: int) -> Callable[[DeviceSpec], DeviceClient]:
    return lambda s: TinyTuyaClient(s, port=port, connect_timeout=2.0)


@pytest.mark.parametrize("version", ["3.3", "3.4", "3.5"])
def test_finds_the_device_by_its_key(version: str) -> None:
    with FakeTuyaDevice(DEVICE_ID, KEY, version, {"1": False}) as device:
        found = Rediscovery(LOOPBACK, factory(device.port), port=device.port)
        assert found.locate(spec(version)) == "127.0.0.1"


@pytest.mark.parametrize("version", ["3.3", "3.4", "3.5"])
def test_a_wrong_key_does_not_match(version: str) -> None:
    with FakeTuyaDevice(DEVICE_ID, "fedcba9876543210", version, {"1": False}) as device:
        found = Rediscovery(LOOPBACK, factory(device.port), port=device.port)
        assert found.locate(spec(version)) is None


def test_skips_an_address_with_a_session() -> None:
    with FakeTuyaDevice(DEVICE_ID, KEY, "3.4") as device:
        found = Rediscovery(LOOPBACK, factory(device.port), lambda: ["127.0.0.1"], port=device.port)
        assert found.locate(spec()) is None
        assert device.connections == 0


def test_a_closed_port_finds_nothing() -> None:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    found = Rediscovery(LOOPBACK, factory(port), port=port, connect_timeout=0.2)
    assert found.locate(spec()) is None


def test_waits_before_the_next_probe_after_a_miss() -> None:
    now = [0.0]
    probes: list[str] = []

    def count(s: DeviceSpec) -> DeviceClient:
        probes.append(s.ip)
        return factory(1)(s)

    with FakeTuyaDevice(DEVICE_ID, "fedcba9876543210", "3.4") as device:
        found = Rediscovery(
            LOOPBACK, count, port=device.port, retry_delay=600, clock=lambda: now[0]
        )
        assert found.locate(spec()) is None
        assert len(probes) == 1
        now[0] = 599
        assert found.locate(spec()) is None
        assert len(probes) == 1
        now[0] = 601
        assert found.locate(spec()) is None
        assert len(probes) == 2


def test_devices_that_wait_share_one_probe() -> None:
    with (
        FakeTuyaDevice("fakedevice0001", KEY, "3.4") as first,
        FakeTuyaDevice("fakedevice0002", "fedcba9876543210", "3.4") as second,
    ):
        assert first.port != second.port
        found = Rediscovery(LOOPBACK, factory(first.port), port=first.port)
        other = spec(key="fedcba9876543210", id="fakedevice0002")
        results: dict[str, str | None] = {}

        def ask(s: DeviceSpec) -> None:
            results[s.id] = found.locate(s)

        threads = [threading.Thread(target=ask, args=(s,)) for s in (spec(), other)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(15)
        assert results["fakedevice0001"] == "127.0.0.1"
        assert results["fakedevice0002"] is None


def test_an_old_protocol_is_not_probed() -> None:
    found = Rediscovery(LOOPBACK, factory(1), port=1)
    assert found.locate(spec("3.1")) is None


def test_stop_ends_locate() -> None:
    found = Rediscovery(LOOPBACK, factory(1), port=1)
    found.stop()
    assert found.locate(spec()) is None


def test_a_spec_keeps_the_key_out_of_logs(caplog: pytest.LogCaptureFixture) -> None:
    with FakeTuyaDevice(DEVICE_ID, KEY, "3.4") as device:
        caplog.set_level("DEBUG")
        Rediscovery(LOOPBACK, factory(device.port), port=device.port).locate(spec())
    assert KEY not in caplog.text
    assert KEY not in repr(replace(spec(), ip="127.0.0.1"))


def test_refuses_more_than_the_address_limit() -> None:
    nets = (ipaddress.IPv4Network("10.0.0.0/21"),)
    assert nets[0].num_addresses > MAX_ADDRESSES
    with pytest.raises(ValueError, match="more than"):
        Rediscovery(nets, factory(1))
