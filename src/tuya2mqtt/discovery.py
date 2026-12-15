"""Home Assistant discovery messages for the bridge and its devices."""

import json
import re
from collections.abc import Iterable
from dataclasses import dataclass
from decimal import Decimal
from functools import cached_property
from typing import Any, Final

from tuya2mqtt.profiles import DEVICE_ID_RE, Component, Entity, Light, Profile
from tuya2mqtt.topics import Topics

_NAME_RE: Final = re.compile(r"[A-Za-z0-9_-]{1,64}")
_ORIGIN_NAME: Final = "tuya2mqtt"
# Kelvin range that discovery gives to a light. The DP range maps onto it in a straight line.
LIGHT_MIN_KELVIN: Final = 2700
LIGHT_MAX_KELVIN: Final = 6500
_EXPOSE_ACCESS: Final = 7

# Field names of the items in `<base>/bridge/devices` and of `<base>/bridge/info`.
DEVICES_FIELDS: Final = {
    "id": "id",
    "name": "name",
    "ip": "ip",
    "version": "version",
    "profile": "profile",
    "connected": "connected",
    "last_seen": "last_seen",
    "exposes": "exposes",
}
INFO_VERSION_FIELD: Final = "version"


@dataclass(frozen=True)
class Settings:
    """The bridge settings that discovery uses."""

    base_topic: str = "tuya2mqtt"
    discovery_topic: str = "homeassistant"
    bridge_version: str = "0"

    def __post_init__(self) -> None:
        """Raise ValueError if a topic is not safe to use in MQTT topics."""
        if not _NAME_RE.fullmatch(self.base_topic):
            raise ValueError("base_topic must be one level of letters, digits, _ or -")
        levels = self.discovery_topic.split("/")
        if not all(levels) or any(c in self.discovery_topic for c in "+#"):
            raise ValueError("discovery_topic must be a topic with no wildcard")

    @cached_property
    def topics(self) -> Topics:
        """The topic layout of the bridge."""
        return Topics(base=self.base_topic, discovery_prefix=self.discovery_topic)


@dataclass(frozen=True)
class Device:
    """The identity of a device in Home Assistant."""

    device_id: str
    name: str
    product_id: str | None = None

    def __post_init__(self) -> None:
        """Raise ValueError if the device ID is not safe to use in MQTT topics."""
        if not DEVICE_ID_RE.fullmatch(self.device_id):
            raise ValueError("device_id must use letters, digits, _ or -")


@dataclass(frozen=True)
class Message:
    """An MQTT message that the runtime publishes."""

    topic: str
    payload: str
    retain: bool = True


def _dump(payload: dict[str, object]) -> str:
    return json.dumps(payload, separators=(",", ":"), sort_keys=True)


def _number(value: Decimal) -> int | float:
    return int(value) if value == value.to_integral_value() else float(value)


def _level(entity: Entity, name: str, kelvin: bool = False) -> dict[str, object]:
    low, high = entity.display_minimum, entity.display_maximum
    feature: dict[str, object] = {
        "type": "numeric",
        "name": name,
        "property": entity.key,
        "value_min": _number(low) if low is not None else None,
        "value_max": _number(high) if high is not None else None,
    }
    if kelvin:
        feature["kelvin_min"] = LIGHT_MIN_KELVIN
        feature["kelvin_max"] = LIGHT_MAX_KELVIN
    feature["access"] = _EXPOSE_ACCESS
    return feature


def _state_feature(entity: Entity) -> dict[str, object]:
    return {
        "type": "binary",
        "name": "state",
        "property": entity.key,
        "value_on": "ON",
        "value_off": "OFF",
        "access": _EXPOSE_ACCESS,
    }


def exposes(profile: Profile) -> list[dict[str, Any]]:
    """Return the `exposes` of a device: one `light` or `switch` item for each controllable entity.

    The format is a subset of the Zigbee2MQTT exposes format. The items follow the order of the
    profile entities. A light has `state` and, when the profile has them, `brightness` and
    `color_temp`. A `property` is the key level of the state and `set` topics.
    """
    lights = {light.switch.key: light for light in profile.lights}
    members = profile.light_members
    out: list[dict[str, Any]] = []
    for entity in profile.entities:
        light = lights.get(entity.key)
        if light is not None:
            features = [_state_feature(light.switch)]
            if light.brightness is not None:
                features.append(_level(light.brightness, "brightness"))
            if light.color_temp is not None:
                features.append(_level(light.color_temp, "color_temp", kelvin=True))
            out.append({"type": "light", "features": features})
        elif entity.key not in members and entity.component is Component.SWITCH and entity.writable:
            out.append({"type": "switch", "features": [_state_feature(entity)]})
    return out


def _origin(settings: Settings) -> dict[str, str]:
    return {"name": _ORIGIN_NAME, "sw_version": settings.bridge_version}


def _bridge_device(settings: Settings) -> dict[str, object]:
    return {
        "identifiers": [f"{settings.base_topic}_bridge"],
        "name": "tuya2mqtt bridge",
        "manufacturer": "windsorcli",
        "model": "tuya2mqtt",
        "sw_version": settings.bridge_version,
    }


def _device_info(settings: Settings, device: Device) -> dict[str, object]:
    info: dict[str, object] = {
        "identifiers": [f"{settings.base_topic}_{device.device_id}"],
        "name": device.name,
        "manufacturer": "Tuya",
        "via_device": f"{settings.base_topic}_bridge",
    }
    if device.product_id:
        info["model"] = device.product_id
    return info


def _availability(settings: Settings, device: Device) -> dict[str, object]:
    topics = settings.topics
    return {
        "availability": [
            {"topic": topics.bridge_state},
            {"topic": topics.availability(device.device_id)},
        ],
        "availability_mode": "all",
    }


def _entity_payload(settings: Settings, device: Device, entity: Entity) -> dict[str, object]:
    base, dev, topics = settings.base_topic, device.device_id, settings.topics
    payload: dict[str, object] = {
        "unique_id": f"{base}_{dev}_{entity.key}",
        "name": entity.name,
        "has_entity_name": True,
        "state_topic": topics.state(dev, entity.key),
        "device": _device_info(settings, device),
        "origin": _origin(settings),
        **_availability(settings, device),
    }
    if entity.entity_category:
        payload["entity_category"] = entity.entity_category
    if not entity.enabled_by_default:
        payload["enabled_by_default"] = False
    if entity.writable:
        payload["command_topic"] = topics.command(dev, entity.key)
    if entity.unit:
        payload["unit_of_measurement"] = entity.unit
    match entity.component:
        case Component.SWITCH | Component.BINARY_SENSOR:
            payload["payload_on"] = "ON"
            payload["payload_off"] = "OFF"
            if entity.device_class:
                payload["device_class"] = entity.device_class
        case Component.SENSOR:
            if entity.state_class:
                payload["state_class"] = entity.state_class
            if entity.device_class and (entity.device_class != "enum" or entity.options):
                payload["device_class"] = entity.device_class
            if entity.device_class == "enum" and entity.options:
                payload["options"] = list(entity.options)
        case Component.NUMBER:
            payload["min"] = _number(entity.display_minimum or Decimal(0))
            payload["max"] = _number(entity.display_maximum or Decimal(0))
            payload["step"] = _number(entity.display_step or Decimal(1).scaleb(-entity.scale))
            payload["mode"] = "box"
            if entity.device_class:
                payload["device_class"] = entity.device_class
        case Component.SELECT:
            payload["options"] = list(entity.options)
        case Component.LIGHT:
            raise ValueError("light entities have their own builder")
    return payload


def _light_payload(settings: Settings, device: Device, light: Light) -> dict[str, object]:
    base, dev, topics = settings.base_topic, device.device_id, settings.topics
    payload: dict[str, object] = {
        "unique_id": f"{base}_{dev}_{light.key}",
        "name": light.name,
        "has_entity_name": True,
        "state_topic": topics.state(dev, light.switch.key),
        "command_topic": topics.command(dev, light.switch.key),
        "payload_on": "ON",
        "payload_off": "OFF",
        "device": _device_info(settings, device),
        "origin": _origin(settings),
        **_availability(settings, device),
    }
    bright = light.brightness
    top = bright.display_maximum if bright else None
    if bright is not None and top is not None:
        payload["brightness_state_topic"] = topics.state(dev, bright.key)
        payload["brightness_command_topic"] = topics.command(dev, bright.key)
        payload["brightness_scale"] = max(1, int(top))
        low = bright.display_minimum
        if low is not None and low > 1:
            payload["brightness_command_template"] = (
                f"{{{{ [value | int, {_number(low)}] | max }}}}"
            )
    temp = light.color_temp
    if temp is not None and temp.display_minimum is not None and temp.display_maximum is not None:
        lo, hi = _number(temp.display_minimum), _number(temp.display_maximum)
        span = LIGHT_MAX_KELVIN - LIGHT_MIN_KELVIN
        payload["color_temp_kelvin"] = True
        payload["min_kelvin"] = LIGHT_MIN_KELVIN
        payload["max_kelvin"] = LIGHT_MAX_KELVIN
        payload["color_temp_state_topic"] = topics.state(dev, temp.key)
        payload["color_temp_command_topic"] = topics.command(dev, temp.key)
        to_raw = f"{lo} + (value | int - {LIGHT_MIN_KELVIN}) * {hi - lo} / {span}"
        to_kelvin = f"{LIGHT_MIN_KELVIN} + (value | float - {lo}) * {span} / {hi - lo}"
        payload["color_temp_command_template"] = f"{{{{ ({to_raw}) | round | int }}}}"
        payload["color_temp_value_template"] = f"{{{{ ({to_kelvin}) | round | int }}}}"
    return payload


def _device_value(settings: Settings, device: Device, field: str) -> str:
    del settings
    fields = DEVICES_FIELDS
    return (
        f"{{% set d = value_json | selectattr('{fields['id']}', 'eq', '{device.device_id}')"
        f" | list %}}{{{{ d[0].{fields[field]} if d else 'unknown' }}}}"
    )


def _diagnostics(settings: Settings, device: Device) -> list[Message]:
    base, dev, topics = settings.base_topic, device.device_id, settings.topics
    specs: tuple[tuple[str, str, str, str | None], ...] = (
        ("diag_ip", "IP address", "ip", None),
        ("diag_protocol_version", "Protocol version", "version", None),
        ("diag_profile", "Profile", "profile", None),
        ("diag_last_seen", "Last message", "last_seen", "timestamp"),
    )
    out: list[Message] = []
    for key, name, field, device_class in specs:
        payload: dict[str, object] = {
            "unique_id": f"{base}_{dev}_{key}",
            "name": name,
            "has_entity_name": True,
            "state_topic": topics.bridge_devices,
            "value_template": _device_value(settings, device, field),
            "entity_category": "diagnostic",
            "availability": [{"topic": topics.bridge_state}],
            "device": _device_info(settings, device),
            "origin": _origin(settings),
        }
        if device_class:
            payload["device_class"] = device_class
        topic = topics.discovery("sensor", dev, key)
        out.append(Message(topic, _dump(payload)))
    return out


def device_messages(settings: Settings, device: Device, profile: Profile) -> list[Message]:
    """Return the retained discovery messages of one device.

    The result has one message for each entity or light of the profile, and four diagnostic
    sensors (IP address, protocol version, profile, and last message). Entities that belong
    to a light have no message of their own.
    """
    dev, topics = device.device_id, settings.topics
    members = profile.light_members
    out = [
        Message(
            topics.discovery(e.component.value, dev, e.key),
            _dump(_entity_payload(settings, device, e)),
        )
        for e in profile.entities
        if e.key not in members
    ]
    out.extend(
        Message(
            topics.discovery("light", dev, light.key),
            _dump(_light_payload(settings, device, light)),
        )
        for light in profile.lights
    )
    out.extend(_diagnostics(settings, device))
    return out


def bridge_messages(settings: Settings) -> list[Message]:
    """Return the retained discovery messages of the bridge device.

    The diagnostic entities show the bridge state, the number of connected devices, and the
    bridge version.
    """
    base, topics = settings.base_topic, settings.topics
    common: dict[str, object] = {
        "has_entity_name": True,
        "entity_category": "diagnostic",
        "device": _bridge_device(settings),
        "origin": _origin(settings),
    }
    online: list[dict[str, str]] = [{"topic": topics.bridge_state}]
    specs: tuple[tuple[str, str, dict[str, object]], ...] = (
        (
            "binary_sensor",
            "state",
            {
                "name": "Bridge state",
                "state_topic": topics.bridge_state,
                "payload_on": "online",
                "payload_off": "offline",
                "device_class": "connectivity",
            },
        ),
        (
            "sensor",
            "devices_connected",
            {
                "name": "Connected devices",
                "state_topic": topics.bridge_devices,
                "value_template": (
                    f"{{{{ value_json | selectattr('{DEVICES_FIELDS['connected']}')"
                    " | list | length }}"
                ),
                "availability": online,
            },
        ),
        (
            "sensor",
            "version",
            {
                "name": "Bridge version",
                "state_topic": topics.bridge_info,
                "value_template": f"{{{{ value_json.{INFO_VERSION_FIELD} }}}}",
                "availability": online,
            },
        ),
    )
    return [
        Message(
            topics.discovery(component, "bridge", key),
            _dump({**common, **extra, "unique_id": f"{base}_bridge_{key}"}),
        )
        for component, key, extra in specs
    ]


def _removal(settings: Settings, component: str, device_id: str, key: str) -> Message:
    return Message(settings.topics.discovery(component, device_id, key), "")


def _keys(profile: Profile) -> set[tuple[str, str]]:
    members = profile.light_members
    keys = {(e.component.value, e.key) for e in profile.entities if e.key not in members}
    keys.update(("light", light.key) for light in profile.lights)
    return keys


_DIAG_KEYS: Final = ("diag_ip", "diag_protocol_version", "diag_profile", "diag_last_seen")


def removal_messages(settings: Settings, device: Device, profile: Profile) -> list[Message]:
    """Return empty retained messages that remove every entity of a device."""
    out = [_removal(settings, c, device.device_id, k) for c, k in sorted(_keys(profile))]
    out.extend(_removal(settings, "sensor", device.device_id, k) for k in _DIAG_KEYS)
    return out


def stale_removals(settings: Settings, device: Device, old: Profile, new: Profile) -> list[Message]:
    """Return removal messages for the entities that `old` has and `new` lacks."""
    gone: Iterable[tuple[str, str]] = sorted(_keys(old) - _keys(new))
    return [_removal(settings, c, device.device_id, k) for c, k in gone]
