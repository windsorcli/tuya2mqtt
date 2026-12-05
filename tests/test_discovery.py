import json

import pytest

from tuya2mqtt import discovery, profiles
from tuya2mqtt.discovery import Device, Settings

SETTINGS = Settings(bridge_version="1.2.3")
DEVICE = Device("bf1234", "Plug")


def _profile() -> profiles.Profile:
    doc = profiles.parse_profile(
        "name: t\nproduct_ids: [p1]\nentities:\n"
        "  - entity: switch\n    name: Power\n    dps:\n"
        "      - {id: 1, name: switch, type: boolean}\n"
        "  - entity: number\n    name: Level\n    dps:\n"
        "      - {id: 2, name: value, type: integer, range: {min: 0, max: 100}}\n"
        "  - entity: sensor\n    name: Watts\n    dps:\n"
        "      - {id: 3, name: sensor, type: integer, readonly: true}\n",
        "test",
    )
    return profiles.build_profile(doc, {}, "user:product")


def test_entity_messages() -> None:
    msgs = {m.topic: m for m in discovery.device_messages(SETTINGS, DEVICE, _profile())}
    topic = "homeassistant/switch/tuya2mqtt/bf1234_power/config"
    assert topic in msgs
    payload = json.loads(msgs[topic].payload)
    assert msgs[topic].retain
    assert payload["unique_id"] == "tuya2mqtt_bf1234_power"
    assert payload["availability_mode"] == "all"
    assert payload["command_topic"] == "tuya2mqtt/bf1234/power/set"
    assert payload["state_topic"] == "tuya2mqtt/bf1234/power/state"
    assert [a["topic"] for a in payload["availability"]] == [
        "tuya2mqtt/bridge/state",
        "tuya2mqtt/bf1234/availability",
    ]
    assert payload["payload_on"] == "ON"


def test_read_only_has_no_command_topic() -> None:
    msgs = discovery.device_messages(SETTINGS, DEVICE, _profile())
    sensors = [m for m in msgs if "/sensor/" in m.topic and "diag_" not in m.topic]
    assert sensors
    assert all("command_topic" not in json.loads(m.payload) for m in sensors)


def test_diagnostics_present() -> None:
    topics = [m.topic for m in discovery.device_messages(SETTINGS, DEVICE, _profile())]
    assert any(t.endswith("bf1234_diag_ip/config") for t in topics)
    assert len(discovery.bridge_messages(SETTINGS)) == 3


def test_removal_is_empty_retained() -> None:
    msgs = discovery.removal_messages(SETTINGS, DEVICE, _profile())
    assert msgs
    assert all(m.payload == "" and m.retain for m in msgs)


def test_stale_removals_only_for_dropped_entities() -> None:
    full = _profile()
    fewer = profiles.Profile(full.name, full.source, full.entities[:1], ())
    gone = discovery.stale_removals(SETTINGS, DEVICE, full, fewer)
    assert len(gone) == len(full.entities) - 1


@pytest.mark.parametrize("base", ["a/b", "a b", "", "#"])
def test_bad_base_topic(base: str) -> None:
    with pytest.raises(ValueError, match="base_topic"):
        Settings(base_topic=base)


def test_bad_device_id() -> None:
    with pytest.raises(ValueError, match="device_id"):
        Device("a/b", "x")


def test_light_brightness_scale_uses_display_maximum() -> None:
    doc = profiles.parse_profile(
        "name: t\nproduct_ids: [p1]\nentities:\n"
        "  - entity: light\n    name: Lamp\n    dps:\n"
        "      - {id: 1, name: switch, type: boolean}\n"
        "      - id: 2\n        name: brightness\n        type: integer\n"
        "        range: {min: 0, max: 1000}\n        mapping: [{scale: 10}]\n",
        "test",
    )
    profile = profiles.build_profile(doc, {}, "user:product")
    msgs = discovery.device_messages(SETTINGS, DEVICE, profile)
    light = next(m for m in msgs if "/light/" in m.topic)
    assert json.loads(light.payload)["brightness_scale"] == 100
