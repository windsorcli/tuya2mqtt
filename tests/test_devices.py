import json
import logging
import socket
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from fakes.tuya_protocol import FakeTuyaDevice
from tuya2mqtt.devices import (
    MAX_FILE_BYTES,
    DeviceError,
    DeviceListError,
    DeviceSpec,
    TinyTuyaClient,
    load_devices,
    read_devices,
)

KEY = "0123456789abcdef"  # noqa: S105
OTHER_KEY = "fedcba9876543210"  # noqa: S105
DEVICE_ID = "fakedevice0001"


def item(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "id": DEVICE_ID,
        "name": "Desk lamp",
        "key": KEY,
        "ip": "192.0.2.10",
        "version": "3.4",
        "product_id": "fakeproduct",
        "category": "dj",
        "mapping": {"1": {"code": "switch_led", "type": "Boolean"}},
        "uuid": "ignored",
        "sn": "ignored",
    }
    base.update(overrides)
    return base


def load(*items: dict[str, Any], min_version: str = "3.3") -> tuple[DeviceSpec, ...]:
    return load_devices(json.dumps(list(items)), min_version)


def test_load_reads_the_wizard_fields() -> None:
    (spec,) = load(item())
    assert spec.id == DEVICE_ID
    assert spec.name == "Desk lamp"
    assert spec.key == KEY
    assert spec.ip == "192.0.2.10"
    assert spec.version == "3.4"
    assert spec.product_id == "fakeproduct"
    assert spec.category == "dj"
    assert spec.mapping["1"]["code"] == "switch_led"


def test_load_accepts_a_float_version_and_a_missing_mapping() -> None:
    raw = item(version=3.5)
    del raw["mapping"]
    (spec,) = load(raw)
    assert spec.version == "3.5"
    assert dict(spec.mapping) == {}


def test_name_falls_back_to_the_id() -> None:
    (spec,) = load(item(name="  "))
    assert spec.name == DEVICE_ID


@pytest.mark.parametrize(
    ("overrides", "reason"),
    [
        ({"ip": ""}, "no usable ip"),
        ({"ip": None}, "no usable ip"),
        ({"ip": "0.0.0.0"}, "no usable ip"),  # noqa: S104
        ({"ip": "not-an-ip"}, "no usable ip"),
        ({"key": "short"}, "key is not"),
        ({"key": None}, "key is not"),
        ({"version": "3.6"}, "version is not"),
        ({"version": True}, "version is not"),
    ],
)
def test_load_skips_a_device_that_is_not_usable(
    caplog: pytest.LogCaptureFixture, overrides: dict[str, Any], reason: str
) -> None:
    caplog.set_level(logging.ERROR, "tuya2mqtt.devices")
    assert load(item(**overrides), item(id="fakedevice0002")) == load(item(id="fakedevice0002"))
    (record,) = [r for r in caplog.records if getattr(r, "event", None) == "device_skipped"]
    assert record.device_id == DEVICE_ID  # type: ignore[attr-defined]
    assert record.device_name == "Desk lamp"  # type: ignore[attr-defined]
    assert reason in record.getMessage()


@pytest.mark.parametrize("mapping", [[], {"x": {}}, {"1": "a"}])
def test_a_bad_mapping_keeps_the_device_with_an_empty_mapping(
    caplog: pytest.LogCaptureFixture, mapping: object
) -> None:
    caplog.set_level(logging.ERROR, "tuya2mqtt.devices")
    (spec,) = load(item(mapping=mapping))
    assert spec.id == DEVICE_ID
    assert dict(spec.mapping) == {}
    (record,) = [r for r in caplog.records if getattr(r, "event", None) == "device_mapping_invalid"]
    assert record.device_id == DEVICE_ID  # type: ignore[attr-defined]


def test_load_rejects_an_id_with_a_dot() -> None:
    with pytest.raises(DeviceListError, match="no valid id"):
        load(item(id="fake.device"))


def test_min_version_skips_older_devices(caplog: pytest.LogCaptureFixture) -> None:
    specs = load(item(version="3.3"), item(id="fakedevice0002"), min_version="3.4")
    assert [s.id for s in specs] == ["fakedevice0002"]
    assert "below min_version 3.4" in caplog.text


def test_default_min_version_refuses_3_1() -> None:
    assert load(item(version="3.1")) == ()
    assert len(load(item(version="3.1"), min_version="3.1")) == 1


def test_unknown_min_version_raises() -> None:
    with pytest.raises(ValueError, match="min_version"):
        load(item(), min_version="4.0")


@pytest.mark.parametrize(("version", "warns"), [("3.3", True), ("3.4", False), ("3.5", False)])
def test_weak_protocol_warning(caplog: pytest.LogCaptureFixture, version: str, warns: bool) -> None:
    caplog.set_level(logging.WARNING, "tuya2mqtt.devices")
    load(item(version=version))
    events = [getattr(r, "event", None) for r in caplog.records]
    assert ("device_weak_protocol" in events) is warns


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ("{}", "must be a JSON array"),
        ("[1]", "is not an object"),
        ('[{"name": "x"}]', "no valid id"),
        ('[{"id": "a b"}]', "no valid id"),
        ('[{"id": "x", "id": "y"}]', "duplicate object key"),
        ("[NaN]", "NaN is not allowed"),
        ("[" * 100_000, "not valid JSON"),
    ],
)
def test_invalid_list_raises(text: str, message: str) -> None:
    with pytest.raises(DeviceListError, match=message):
        load_devices(text)


def test_duplicate_device_id_raises() -> None:
    with pytest.raises(DeviceListError, match="more than once"):
        load(item(), item(name="Other"))


def test_json_error_does_not_quote_the_document() -> None:
    text = json.dumps([item()])[:-2]
    with pytest.raises(DeviceListError) as info:
        load_devices(text)
    assert KEY not in str(info.value)


def test_read_devices_checks_size_and_encoding(tmp_path: Path) -> None:
    path = tmp_path / "devices.json"
    path.write_text(json.dumps([item()]))
    assert len(read_devices(path)) == 1
    path.write_bytes(b"\xff")
    with pytest.raises(DeviceListError, match="not UTF-8"):
        read_devices(path)
    path.write_bytes(b" " * (MAX_FILE_BYTES + 1))
    with pytest.raises(DeviceListError, match="larger than"):
        read_devices(path)


def test_key_is_never_in_logs_or_repr(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    specs = load(item(version="3.3"), item(id="fakedevice0002", ip=""))
    assert KEY not in caplog.text
    assert KEY not in repr(specs)
    assert KEY not in repr(TinyTuyaClient(specs[0]))


def spec_for(device: FakeTuyaDevice, key: str = KEY) -> DeviceSpec:
    return DeviceSpec(DEVICE_ID, "Desk lamp", key, "127.0.0.1", device.version)


def client_for(device: FakeTuyaDevice, key: str = KEY) -> TinyTuyaClient:
    return TinyTuyaClient(
        spec_for(device, key), port=device.port, connect_timeout=2, poll_timeout=0.1
    )


def receive_until(client: TinyTuyaClient, want: dict[str, Any], tries: int = 20) -> bool:
    for _ in range(tries):
        if client.receive() == want:
            return True
    return False


VERSIONS = ["3.3", "3.4", "3.5"]


@pytest.mark.parametrize("version", VERSIONS)
def test_client_reads_sets_and_receives(version: str) -> None:
    with FakeTuyaDevice(DEVICE_ID, KEY, version, {"1": False, "2": 10}) as device:
        client = client_for(device)
        try:
            assert client.connect() == {"1": False, "2": 10}
            client.set_dps({"1": True})
            assert receive_until(client, {"1": True})
            assert device.controls == [{"1": True}]
            device.push({"2": 42})
            assert receive_until(client, {"2": 42})
            client.heartbeat()
            assert client.receive() is None
            assert device.connections == 1
        finally:
            client.close()


@pytest.mark.parametrize("version", VERSIONS)
def test_client_raises_when_the_device_drops(version: str) -> None:
    with FakeTuyaDevice(DEVICE_ID, KEY, version) as device:
        client = client_for(device)
        try:
            client.connect()
            device.drop()
            with pytest.raises(DeviceError):
                for _ in range(5):
                    client.receive()
        finally:
            client.close()


@pytest.mark.parametrize("version", VERSIONS)
def test_client_with_a_bad_key_cannot_connect(
    caplog: pytest.LogCaptureFixture, version: str
) -> None:
    caplog.set_level(logging.DEBUG)
    with FakeTuyaDevice(DEVICE_ID, KEY, version) as device:
        client = client_for(device, OTHER_KEY)
        try:
            with pytest.raises(DeviceError) as info:
                client.connect()
        finally:
            client.close()
        assert info.value.code in ("904", "914")
        assert device.controls == []
    assert OTHER_KEY not in caplog.text
    assert KEY not in caplog.text


def test_client_cannot_connect_to_an_offline_device() -> None:
    with FakeTuyaDevice(DEVICE_ID, KEY, "3.4") as device:
        device.online = False
        client = client_for(device)
        with pytest.raises(DeviceError):
            client.connect()
        client.close()


def test_client_raises_after_close() -> None:
    client = TinyTuyaClient(DeviceSpec(DEVICE_ID, "x", KEY, "127.0.0.1", "3.4"))
    with pytest.raises(DeviceError, match="closed"):
        client.receive()


@pytest.mark.parametrize("version", VERSIONS)
def test_client_raises_when_a_half_open_socket_goes_silent(version: str) -> None:
    with FakeTuyaDevice(DEVICE_ID, KEY, version) as device:
        client = TinyTuyaClient(
            spec_for(device),
            port=device.port,
            connect_timeout=2,
            poll_timeout=0.05,
            idle_timeout=0.3,
        )
        try:
            client.connect()
            device.freeze()
            started = time.monotonic()
            with pytest.raises(DeviceError) as info:
                for _ in range(100):
                    client.heartbeat()
                    client.receive()
            assert info.value.code == "stale"
            assert time.monotonic() - started < 2
        finally:
            client.close()


def test_client_sets_tcp_keepalive() -> None:
    with FakeTuyaDevice(DEVICE_ID, KEY, "3.4") as device:
        client = client_for(device)
        try:
            client.connect()
            sock = client._device.socket
            assert sock.getsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE)
        finally:
            client.close()


@pytest.mark.parametrize("version", VERSIONS)
def test_update_dps_reports_dps_that_a_query_omits(version: str) -> None:
    with FakeTuyaDevice(DEVICE_ID, KEY, version, {"1": False}, hidden={"18": 120}) as device:
        client = client_for(device)
        try:
            assert client.connect() == {"1": False}
            client.update_dps(["18"])
            assert receive_until(client, {"18": 120})
            assert device.update_requests == [[18]]
        finally:
            client.close()


@pytest.mark.parametrize("version", VERSIONS)
def test_first_status_drops_null_dps(version: str) -> None:
    with FakeTuyaDevice(DEVICE_ID, KEY, version, {"1": False, "18": None}) as device:
        client = client_for(device)
        try:
            assert client.connect() == {"1": False}
            device.push({"18": 5})
            assert receive_until(client, {"18": 5})
        finally:
            client.close()


@pytest.mark.parametrize("version", ["3.2", "3.3", "3.4"])
def test_client_detects_the_dps_of_a_device22(version: str) -> None:
    # tinytuya switches to device22 on "data unvalid" and asks for DPs by range.
    dps = {"1": True, "4": 5, "101": 3}
    with FakeTuyaDevice(DEVICE_ID, KEY, version, dps, device22=True) as device:
        client = client_for(device)
        try:
            assert client.connect() == dps
            assert device.controls == []
            client.set_dps({"4": 6})
            assert receive_until(client, {"4": 6})
        finally:
            client.close()


@pytest.mark.parametrize("version", ["3.2", "3.4"])
def test_interrupt_stops_a_connect_to_a_silent_device(version: str) -> None:
    with FakeTuyaDevice(DEVICE_ID, KEY, version, silent=True) as device:
        client = TinyTuyaClient(spec_for(device), port=device.port, connect_timeout=5)
        timer = threading.Timer(0.2, client.interrupt)
        timer.start()
        started = time.monotonic()
        try:
            with pytest.raises(DeviceError):
                client.connect()
        finally:
            timer.cancel()
            client.close()
        assert time.monotonic() - started < 2


def test_client_queries_a_v35_hub_that_rejects_the_empty_query() -> None:
    # Some IR and RF hubs reject "{}": https://github.com/jasonacox/tinytuya/issues/730
    with FakeTuyaDevice(DEVICE_ID, KEY, "3.5", {"1": True}, strict_query=True) as device:
        client = client_for(device)
        try:
            assert client.connect() == {"1": True}
            assert device.queries == [{}, {"data": {"dps": {}}}]
        finally:
            client.close()
