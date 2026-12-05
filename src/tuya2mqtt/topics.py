"""Bridge topic names, and the parsers for untrusted `set` payloads."""

import re
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation

MAX_PAYLOAD_BYTES = 256

_SEGMENT = re.compile(r"[A-Za-z0-9_.-]{1,64}")
_COMPONENT = re.compile(r"[a-z_]{1,32}")
_NUMBER = re.compile(r"-?[0-9]{1,18}(\.[0-9]{1,9})?")
_MAX_SCALE = 9


class PayloadError(ValueError):
    """A topic or a payload that the bridge does not accept."""


def _segment(value: str, what: str) -> str:
    if not _SEGMENT.fullmatch(value):
        raise PayloadError(f"{what} must match {_SEGMENT.pattern}")
    return value


def _filter(value: str, what: str) -> str:
    levels = value.split("/")
    if any(not level or "+" in level or "#" in level or "\0" in level for level in levels):
        raise PayloadError(f"{what} must have no empty level and no wildcard")
    return value


@dataclass(frozen=True)
class Topics:
    """Build and match the topics of one bridge.

    `base` is the `base_topic` setting. `discovery_prefix` and `status_topic` are the
    Home Assistant settings. Each device ID and DP key in a topic MUST match
    `[A-Za-z0-9_.-]{1,64}`, so a topic that the bridge publishes is also one it accepts.
    """

    base: str = "tuya2mqtt"
    discovery_prefix: str = "homeassistant"
    status_topic: str = "homeassistant/status"

    def __post_init__(self) -> None:
        """Reject a base topic or a prefix that is not a valid topic."""
        _filter(self.base, "base_topic")
        _filter(self.discovery_prefix, "discovery_topic")
        _filter(self.status_topic, "status_topic")

    @property
    def bridge_state(self) -> str:
        """The retained topic of the bridge state, `online` or `offline`."""
        return f"{self.base}/bridge/state"

    @property
    def bridge_info(self) -> str:
        """The retained topic of the bridge info JSON."""
        return f"{self.base}/bridge/info"

    @property
    def bridge_devices(self) -> str:
        """The retained topic of the device list JSON."""
        return f"{self.base}/bridge/devices"

    @property
    def set_filter(self) -> str:
        """The subscription filter for the `set` topics of all entities."""
        return f"{self.base}/+/+/set"

    def availability(self, device_id: str) -> str:
        """The retained availability topic of one device."""
        return f"{self.base}/{_segment(device_id, 'device ID')}/availability"

    def state(self, device_id: str, key: str) -> str:
        """The retained state topic of one entity."""
        return f"{self.base}/{_segment(device_id, 'device ID')}/{_segment(key, 'DP key')}/state"

    def command(self, device_id: str, key: str) -> str:
        """The `set` topic of one entity."""
        return f"{self.base}/{_segment(device_id, 'device ID')}/{_segment(key, 'DP key')}/set"

    def discovery(self, component: str, device_id: str, key: str) -> str:
        """Return `<discovery_prefix>/<component>/<base>/<id>_<key>/config`."""
        if not _COMPONENT.fullmatch(component):
            raise PayloadError(f"component must match {_COMPONENT.pattern}")
        node = f"{_segment(device_id, 'device ID')}_{_segment(key, 'DP key')}"
        return f"{self.discovery_prefix}/{component}/{self.base}/{node}/config"

    def parse_command_topic(self, topic: str) -> tuple[str, str]:
        """Return `(device_id, key)` of a `set` topic. Raise PayloadError for other topics."""
        prefix = f"{self.base}/"
        if not topic.startswith(prefix) or not topic.endswith("/set"):
            raise PayloadError("not a command topic")
        parts = topic[len(prefix) : -len("/set")].split("/")
        if len(parts) != 2 or parts[0] == "bridge":
            raise PayloadError("not a command topic")
        return _segment(parts[0], "device ID"), _segment(parts[1], "DP key")


def decode_payload(payload: bytes) -> str:
    """Return a `set` payload as text, without outer white space.

    Raise PayloadError for a payload over MAX_PAYLOAD_BYTES, invalid UTF-8, an empty
    value, or a character that is not printable.
    """
    if len(payload) > MAX_PAYLOAD_BYTES:
        raise PayloadError(f"payload is over {MAX_PAYLOAD_BYTES} bytes")
    try:
        text = payload.decode("utf-8", errors="strict").strip(" \t\r\n")
    except UnicodeDecodeError:
        raise PayloadError("payload is not valid UTF-8") from None
    if not text:
        raise PayloadError("payload is empty")
    if not text.isprintable():
        raise PayloadError("payload has a character that is not printable")
    return text


def parse_bool(text: str) -> bool:
    """Return True for `ON` and False for `OFF`."""
    if text == "ON":
        return True
    if text == "OFF":
        return False
    raise PayloadError("boolean must be ON or OFF")


def format_bool(value: bool) -> str:
    """Return the MQTT payload of a boolean value, `ON` or `OFF`."""
    return "ON" if value else "OFF"


def parse_integer(text: str, *, scale: int, minimum: int, maximum: int, step: int = 1) -> int:
    """Return the raw DP value of a scaled decimal number.

    `minimum`, `maximum`, and `step` are raw values. With scale 1, `21.5` is raw 215.
    Raise PayloadError for a value that is not a plain decimal, has more decimal places
    than `scale`, is out of range, or is not on a step.
    """
    if not 0 <= scale <= _MAX_SCALE:
        raise ValueError(f"scale must be 0 to {_MAX_SCALE}")
    if step < 1 or minimum > maximum:
        raise ValueError("step must be 1 or more, and minimum must not exceed maximum")
    if not _NUMBER.fullmatch(text):
        raise PayloadError("number must be a plain decimal")
    try:
        scaled = Decimal(text).scaleb(scale)
    except InvalidOperation:
        raise PayloadError("number must be a plain decimal") from None
    if scaled != scaled.to_integral_value():
        raise PayloadError(f"number has more than {scale} decimal places")
    raw = int(scaled)
    if not minimum <= raw <= maximum:
        raise PayloadError("number is out of range")
    if (raw - minimum) % step:
        raise PayloadError("number is not on a step")
    return raw


def format_integer(raw: int, scale: int) -> str:
    """Return a raw DP value as a scaled decimal. With scale 1, raw 215 is `21.5`."""
    if not 0 <= scale <= _MAX_SCALE:
        raise ValueError(f"scale must be 0 to {_MAX_SCALE}")
    return f"{Decimal(raw).scaleb(-scale):f}"


def parse_enum(text: str, options: tuple[str, ...]) -> str:
    """Return `text` when it is one of `options`."""
    if text not in options:
        raise PayloadError("value is not one of the enum options")
    return text
