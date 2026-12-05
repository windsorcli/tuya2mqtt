"""Home Assistant discovery messages for the bridge and its devices."""

import json
import re
from collections.abc import Iterable
from dataclasses import dataclass
from decimal import Decimal
from typing import Final

from tuya2mqtt.profiles import Component, Entity, Light, Profile

_NAME_RE: Final = re.compile(r"[A-Za-z0-9_-]{1,64}")
_ORIGIN_NAME: Final = "tuya2mqtt"

# Field names of the items in `<base>/bridge/devices` and of `<base>/bridge/info`.
DEVICES_FIELDS: Final = {
    "id": "id",
    "ip": "ip",
    "version": "version",
    "profile": "profile",
    "connected": "connected",
    "last_seen": "last_seen",
}
INFO_VERSION_FIELD: Final = "version"


def bridge_state_topic(base: str) -> str:
    """The retained topic of the bridge state, `online` or `offline`."""
    return f"{base}/bridge/state"


def bridge_info_topic(base: str) -> str:
    """The retained topic of the bridge info JSON."""
    return f"{base}/bridge/info"


def bridge_devices_topic(base: str) -> str:
    """The retained topic of the device list JSON."""
    return f"{base}/bridge/devices"


def availability_topic(base: str, device_id: str) -> str:
    """The retained availability topic of one device."""
    return f"{base}/{device_id}/availability"


def state_topic(base: str, device_id: str, key: str) -> str:
    """The retained state topic of one entity."""
    return f"{base}/{device_id}/{key}/state"


def command_topic(base: str, device_id: str, key: str) -> str:
    """The `set` topic of one entity. Messages on it are not retained."""
    return f"{base}/{device_id}/{key}/set"


def config_topic(prefix: str, component: str, base: str, device_id: str, key: str) -> str:
    """The retained discovery topic of one entity."""
    return f"{prefix}/{component}/{base}/{device_id}_{key}/config"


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


@dataclass(frozen=True)
class Device:
    """The identity of a device in Home Assistant."""

    device_id: str
    name: str
    product_id: str | None = None

    def __post_init__(self) -> None:
        """Raise ValueError if the device ID is not safe to use in MQTT topics."""
        if not _NAME_RE.fullmatch(self.device_id):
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
    base = settings.base_topic
    return {
        "availability": [
            {"topic": bridge_state_topic(base)},
            {"topic": availability_topic(base, device.device_id)},
        ],
        "availability_mode": "all",
    }


def _entity_payload(settings: Settings, device: Device, entity: Entity) -> dict[str, object]:
    base, dev = settings.base_topic, device.device_id
    payload: dict[str, object] = {
        "unique_id": f"{base}_{dev}_{entity.key}",
        "name": entity.name,
        "has_entity_name": True,
        "state_topic": state_topic(base, dev, entity.key),
        "device": _device_info(settings, device),
        "origin": _origin(settings),
        **_availability(settings, device),
    }
    if entity.entity_category:
        payload["entity_category"] = entity.entity_category
    if not entity.enabled_by_default:
        payload["enabled_by_default"] = False
    if entity.writable:
        payload["command_topic"] = command_topic(base, dev, entity.key)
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
    base, dev = settings.base_topic, device.device_id
    payload: dict[str, object] = {
        "unique_id": f"{base}_{dev}_{light.key}",
        "name": light.name,
        "has_entity_name": True,
        "state_topic": state_topic(base, dev, light.switch.key),
        "command_topic": command_topic(base, dev, light.switch.key),
        "payload_on": "ON",
        "payload_off": "OFF",
        "device": _device_info(settings, device),
        "origin": _origin(settings),
        **_availability(settings, device),
    }
    top = light.brightness.display_maximum if light.brightness else None
    if light.brightness is not None and top is not None:
        payload["brightness_state_topic"] = state_topic(base, dev, light.brightness.key)
        payload["brightness_command_topic"] = command_topic(base, dev, light.brightness.key)
        payload["brightness_scale"] = max(1, int(top))
    return payload


def _device_value(settings: Settings, device: Device, field: str) -> str:
    del settings
    fields = DEVICES_FIELDS
    return (
        f"{{% set d = value_json | selectattr('{fields['id']}', 'eq', '{device.device_id}')"
        f" | list %}}{{{{ d[0].{fields[field]} if d else 'unknown' }}}}"
    )


def _diagnostics(settings: Settings, device: Device) -> list[Message]:
    base, dev = settings.base_topic, device.device_id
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
            "state_topic": bridge_devices_topic(base),
            "value_template": _device_value(settings, device, field),
            "entity_category": "diagnostic",
            "availability": [{"topic": bridge_state_topic(base)}],
            "device": _device_info(settings, device),
            "origin": _origin(settings),
        }
        if device_class:
            payload["device_class"] = device_class
        topic = config_topic(settings.discovery_topic, "sensor", base, dev, key)
        out.append(Message(topic, _dump(payload)))
    return out


def device_messages(settings: Settings, device: Device, profile: Profile) -> list[Message]:
    """Return the retained discovery messages of one device.

    The result has one message for each entity or light of the profile, and four diagnostic
    sensors (IP address, protocol version, profile, and last message). Entities that belong
    to a light have no message of their own.
    """
    prefix, base, dev = settings.discovery_topic, settings.base_topic, device.device_id
    members = profile.light_members
    out = [
        Message(
            config_topic(prefix, e.component.value, base, dev, e.key),
            _dump(_entity_payload(settings, device, e)),
        )
        for e in profile.entities
        if e.key not in members
    ]
    out.extend(
        Message(
            config_topic(prefix, "light", base, dev, light.key),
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
    base, prefix = settings.base_topic, settings.discovery_topic
    common: dict[str, object] = {
        "has_entity_name": True,
        "entity_category": "diagnostic",
        "device": _bridge_device(settings),
        "origin": _origin(settings),
    }
    online: list[dict[str, str]] = [{"topic": bridge_state_topic(base)}]
    specs: tuple[tuple[str, str, dict[str, object]], ...] = (
        (
            "binary_sensor",
            "state",
            {
                "name": "Bridge state",
                "state_topic": bridge_state_topic(base),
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
                "state_topic": bridge_devices_topic(base),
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
                "state_topic": bridge_info_topic(base),
                "value_template": f"{{{{ value_json.{INFO_VERSION_FIELD} }}}}",
                "availability": online,
            },
        ),
    )
    return [
        Message(
            config_topic(prefix, component, base, "bridge", key),
            _dump({**common, **extra, "unique_id": f"{base}_bridge_{key}"}),
        )
        for component, key, extra in specs
    ]


def _removal(settings: Settings, component: str, device_id: str, key: str) -> Message:
    topic = config_topic(settings.discovery_topic, component, settings.base_topic, device_id, key)
    return Message(topic, "")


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
