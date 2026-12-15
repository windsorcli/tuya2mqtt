import json

import pytest

from tuya2mqtt import discovery, profiles
from tuya2mqtt.discovery import Device, Settings
from tuya2mqtt.topics import Topics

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


def test_topic_strings() -> None:
    settings = Settings(base_topic="t2m", discovery_topic="ha/x")
    msgs = {m.topic: m for m in discovery.device_messages(settings, DEVICE, _profile())}
    diag = json.loads(msgs["ha/x/sensor/t2m/bf1234_diag_ip/config"].payload)
    assert diag["state_topic"] == "t2m/bridge/devices"
    assert diag["availability"] == [{"topic": "t2m/bridge/state"}]
    bridge = {m.topic: json.loads(m.payload) for m in discovery.bridge_messages(settings)}
    assert bridge["ha/x/binary_sensor/t2m/bridge_state/config"]["state_topic"] == (
        "t2m/bridge/state"
    )
    assert bridge["ha/x/sensor/t2m/bridge_devices_connected/config"]["state_topic"] == (
        "t2m/bridge/devices"
    )
    assert bridge["ha/x/sensor/t2m/bridge_version/config"]["state_topic"] == "t2m/bridge/info"
    removed = {m.topic for m in discovery.removal_messages(settings, DEVICE, _profile())}
    assert "ha/x/switch/t2m/bf1234_power/config" in removed
    assert "ha/x/sensor/t2m/bf1234_diag_last_seen/config" in removed


def test_settings_topics_match_settings() -> None:
    topics = Settings(base_topic="t2m", discovery_topic="ha").topics
    assert topics == Topics(base="t2m", discovery_prefix="ha")


def test_light_topics() -> None:
    doc = profiles.parse_profile(
        "name: t\nproduct_ids: [p1]\nentities:\n"
        "  - entity: light\n    name: Lamp\n    dps:\n"
        "      - {id: 1, name: switch, type: boolean}\n"
        "      - id: 2\n        name: brightness\n        type: integer\n"
        "        range: {min: 0, max: 1000}\n",
        "test",
    )
    profile = profiles.build_profile(doc, {}, "user:product")
    msgs = discovery.device_messages(SETTINGS, DEVICE, profile)
    light = next(m for m in msgs if "/light/" in m.topic)
    assert light.topic == "homeassistant/light/tuya2mqtt/bf1234_lamp/config"
    payload = json.loads(light.payload)
    assert payload["state_topic"] == "tuya2mqtt/bf1234/lamp_switch/state"
    assert payload["command_topic"] == "tuya2mqtt/bf1234/lamp_switch/set"
    assert payload["brightness_state_topic"] == "tuya2mqtt/bf1234/lamp_brightness/state"
    assert payload["brightness_command_topic"] == "tuya2mqtt/bf1234/lamp_brightness/set"


def test_light_brightness_minimum_and_color_temp() -> None:
    doc = profiles.parse_profile(
        "name: t\nentities:\n"
        "  - entity: light\n    name: Lamp\n    dps:\n"
        "      - {id: 1, name: switch, type: boolean}\n"
        "      - {id: 2, name: brightness, type: integer, range: {min: 10, max: 1000}}\n"
        "      - {id: 3, name: color_temp, type: integer, range: {min: 0, max: 1000}}\n",
        "test",
    )
    profile = profiles.build_profile(doc, {}, "user:product")
    msgs = discovery.device_messages(SETTINGS, DEVICE, profile)
    payload = json.loads(next(m for m in msgs if "/light/" in m.topic).payload)
    assert payload["brightness_command_template"] == "{{ [value | int, 10] | max }}"
    assert payload["color_temp_kelvin"] is True
    assert payload["min_kelvin"] == 2700
    assert payload["color_temp_command_topic"].endswith("/lamp_color_temp/set")
    assert not any("lamp_color_temp/config" in m.topic for m in msgs)


def _builtin(name: str) -> profiles.Profile:
    spec = next(d for d in profiles.load_builtin().docs if d.name == name)
    return profiles.build_profile(spec, {}, "builtin")


def test_exposes_of_a_light_has_state_brightness_and_color_temp() -> None:
    items = discovery.exposes(_builtin("Dimmable light"))
    assert len(items) == 1
    assert items[0]["type"] == "light"
    state, brightness, color_temp = items[0]["features"]
    assert state == {
        "type": "binary",
        "name": "state",
        "property": "light_switch",
        "value_on": "ON",
        "value_off": "OFF",
        "access": 7,
    }
    assert brightness == {
        "type": "numeric",
        "name": "brightness",
        "property": "light_brightness",
        "value_min": 10,
        "value_max": 1000,
        "access": 7,
    }
    assert color_temp["kelvin_min"] == 2700
    assert color_temp["kelvin_max"] == 6500


def test_exposes_of_a_light_with_color_temp() -> None:
    doc = profiles.parse_profile(
        "name: t\nentities:\n  - entity: light\n    name: Lamp\n    dps:\n"
        "      - {id: 1, name: switch, type: boolean}\n"
        "      - {id: 2, name: brightness, type: integer, range: {min: 10, max: 1000}}\n"
        "      - {id: 3, name: color_temp, type: integer, range: {min: 0, max: 1000}}\n",
        "test",
    )
    profile = profiles.build_profile(doc, {}, "user:product")
    features = discovery.exposes(profile)[0]["features"]
    assert features[2] == {
        "type": "numeric",
        "name": "color_temp",
        "property": "lamp_color_temp",
        "value_min": 0,
        "value_max": 1000,
        "kelvin_min": 2700,
        "kelvin_max": 6500,
        "access": 7,
    }


def test_exposes_of_a_socket_lists_only_writable_switches() -> None:
    items = discovery.exposes(_builtin("Socket with power monitoring"))
    assert [i["type"] for i in items] == ["switch", "switch"]
    assert [i["features"][0]["property"] for i in items] == ["switch", "switch_2"]


def test_exposes_of_a_switch_profile() -> None:
    assert discovery.exposes(_profile()) == [
        {
            "type": "switch",
            "features": [
                {
                    "type": "binary",
                    "name": "state",
                    "property": "power",
                    "value_on": "ON",
                    "value_off": "OFF",
                    "access": 7,
                }
            ],
        }
    ]
