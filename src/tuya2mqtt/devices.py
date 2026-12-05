"""Device list loader and Tuya LAN client.

The device list is the `devices.json` file from `tinytuya wizard`. The
loader reads `id`, `name`, `key`, `ip`, `version`, `product_id`,
`category`, and `mapping` from each item and ignores other fields.

Interface:

- `load_devices(text, min_version="3.3")` parses the list and returns a
  tuple of `DeviceSpec`. `read_devices(path, min_version)` reads the file
  first. Both raise `DeviceListError` when the file is not a valid list.
  They skip a device that is not usable and log its `id` and `name`.
- `DeviceClient` is the protocol that `device_worker` uses.
  `TinyTuyaClient(spec)` is the implementation on TCP 6668. Each method
  raises `DeviceError` when the device does not answer correctly.

No log line, error message, or `repr` contains a local key.
"""

import ipaddress
import json
import logging
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from types import MappingProxyType
from typing import Any, Protocol

import tinytuya

log = logging.getLogger(__name__)

# tinytuya logs local keys and uses a fixed GCM IV when its logger is at DEBUG.
logging.getLogger("tinytuya").setLevel(logging.WARNING)

TUYA_PORT = 6668
VERSIONS = ("3.1", "3.2", "3.3", "3.4", "3.5")
DEFAULT_MIN_VERSION = "3.3"
MAX_FILE_BYTES = 4 * 1024 * 1024
MAX_DEVICES = 1024
MAX_MAPPING_DPS = 255

_ID_RE = re.compile(r"[A-Za-z0-9_.-]{1,64}")
_KEY_RE = re.compile(r"[\x21-\x7e]{16}")
_TOKEN_RE = re.compile(r"[A-Za-z0-9_.-]{1,64}")
_DP_RE = re.compile(r"[0-9]{1,3}")
_MAX_NAME = 128


class DeviceListError(ValueError):
    """The device list is not valid JSON or does not have the expected structure."""


class DeviceError(Exception):
    """A device did not connect or did not answer correctly.

    `code` is the tinytuya error code, or `"exception"` for an error that
    tinytuya raised. The message never contains the local key.
    """

    def __init__(self, code: str, message: str) -> None:
        """Store the error code and the message."""
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class DeviceSpec:
    """One usable device from the device list."""

    id: str
    name: str
    key: str = field(repr=False)
    ip: str
    version: str
    product_id: str | None = None
    category: str | None = None
    mapping: Mapping[str, Mapping[str, Any]] = field(
        default_factory=lambda: MappingProxyType({}), repr=False
    )


def read_devices(path: Path, min_version: str = DEFAULT_MIN_VERSION) -> tuple[DeviceSpec, ...]:
    """Read and parse the device list at `path`."""
    with path.open("rb") as f:
        data = f.read(MAX_FILE_BYTES + 1)
    if len(data) > MAX_FILE_BYTES:
        raise DeviceListError(f"device list is larger than {MAX_FILE_BYTES} bytes")
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise DeviceListError("device list is not UTF-8") from exc
    return load_devices(text, min_version)


def load_devices(text: str, min_version: str = DEFAULT_MIN_VERSION) -> tuple[DeviceSpec, ...]:
    """Parse a device list. Return the usable devices in file order."""
    if min_version not in VERSIONS:
        raise ValueError(f"min_version must be one of {', '.join(VERSIONS)}")
    if len(text) > MAX_FILE_BYTES:
        raise DeviceListError(f"device list is larger than {MAX_FILE_BYTES} bytes")
    try:
        items = json.loads(text, object_pairs_hook=_no_duplicate_keys, parse_constant=_no_constant)
    except (ValueError, RecursionError) as exc:
        raise DeviceListError(f"device list is not valid JSON: {_json_reason(exc)}") from None
    if not isinstance(items, list):
        raise DeviceListError("device list must be a JSON array")
    if len(items) > MAX_DEVICES:
        raise DeviceListError(f"device list has more than {MAX_DEVICES} devices")

    specs: list[DeviceSpec] = []
    seen: set[str] = set()
    for index, item in enumerate(items):
        spec = _parse_item(index, item, min_version)
        if spec is None:
            continue
        if spec.id in seen:
            raise DeviceListError(f"device list has the device ID {spec.id} more than once")
        seen.add(spec.id)
        specs.append(spec)
    return tuple(specs)


def _parse_item(index: int, item: object, min_version: str) -> DeviceSpec | None:
    if not isinstance(item, dict):
        raise DeviceListError(f"device list item {index} is not an object")
    device_id = item.get("id")
    if not isinstance(device_id, str) or not _ID_RE.fullmatch(device_id):
        raise DeviceListError(f"device list item {index} has no valid id")
    name = _name(item.get("name"), device_id)

    def skip(reason: str) -> None:
        log.error(
            "Skip device %s (%s): %s",
            device_id,
            name,
            reason,
            extra={"event": "device_skipped", "device_id": device_id, "device_name": name},
        )

    ip = _ip(item.get("ip"))
    if ip is None:
        skip("no usable ip")
        return None
    key = item.get("key")
    if not isinstance(key, str) or not _KEY_RE.fullmatch(key):
        skip("key is not 16 printable ASCII characters")
        return None
    version = _version(item.get("version"))
    if version is None:
        skip(f"version is not one of {', '.join(VERSIONS)}")
        return None
    if _order(version) < _order(min_version):
        skip(f"version {version} is below min_version {min_version}")
        return None
    if _order(version) <= _order("3.3"):
        log.warning(
            "Device %s (%s) uses protocol %s, which has weaker protection than 3.4 and 3.5",
            device_id,
            name,
            version,
            extra={"event": "device_weak_protocol", "device_id": device_id, "version": version},
        )
    mapping = _mapping(item.get("mapping"))
    if mapping is None:
        skip("mapping is not an object of DP objects")
        return None
    return DeviceSpec(
        id=device_id,
        name=name,
        key=key,
        ip=ip,
        version=version,
        product_id=_token(item.get("product_id")),
        category=_token(item.get("category")),
        mapping=mapping,
    )


def _no_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate key {key!r}")
        result[key] = value
    return result


def _no_constant(name: str) -> None:
    raise ValueError(f"{name} is not allowed")


def _json_reason(exc: BaseException) -> str:
    # JSONDecodeError includes a fragment of the document, which can hold a key.
    if isinstance(exc, json.JSONDecodeError):
        return f"{exc.msg} at line {exc.lineno} column {exc.colno}"
    if isinstance(exc, RecursionError):
        return "nesting is too deep"
    message = str(exc)
    return "duplicate object key" if message.startswith("duplicate key") else message


def _name(value: object, default: str) -> str:
    if isinstance(value, str):
        cleaned = value.strip()
        if cleaned and len(cleaned) <= _MAX_NAME and cleaned.isprintable():
            return cleaned
    return default


def _ip(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    try:
        address = ipaddress.ip_address(value.strip())
    except ValueError:
        return None
    if address.is_unspecified or address.is_multicast:
        return None
    return str(address)


def _version(value: object) -> str | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, float):
        value = f"{value:.1f}"
    if isinstance(value, str) and value.strip() in VERSIONS:
        return value.strip()
    return None


def _order(version: str) -> int:
    return VERSIONS.index(version)


def _token(value: object) -> str | None:
    if isinstance(value, str) and _TOKEN_RE.fullmatch(value):
        return value
    return None


def _mapping(value: object) -> Mapping[str, Mapping[str, Any]] | None:
    if value is None:
        return MappingProxyType({})
    if not isinstance(value, dict) or len(value) > MAX_MAPPING_DPS:
        return None
    result: dict[str, Mapping[str, Any]] = {}
    for dp, description in value.items():
        if not _DP_RE.fullmatch(dp) or not isinstance(description, dict):
            return None
        result[dp] = MappingProxyType(description)
    return MappingProxyType(result)


class DeviceClient(Protocol):
    """A connection to one device. One thread uses an instance at a time."""

    def connect(self) -> dict[str, Any]:
        """Open the connection and return the current DPs."""
        ...

    def receive(self) -> dict[str, Any] | None:
        """Wait up to the poll timeout. Return the changed DPs, or None."""
        ...

    def set_dps(self, dps: Mapping[str, Any]) -> None:
        """Send new DP values. The device reports the result as an update."""
        ...

    def heartbeat(self) -> None:
        """Send a heartbeat to keep the connection open."""
        ...

    def close(self) -> None:
        """Close the connection. Do not raise."""
        ...


class TinyTuyaClient:
    """`DeviceClient` that holds one persistent tinytuya socket."""

    def __init__(
        self,
        spec: DeviceSpec,
        *,
        port: int = TUYA_PORT,
        connect_timeout: float = 5.0,
        poll_timeout: float = 0.5,
    ) -> None:
        """Store the connection settings. Call `connect` to open the socket."""
        self._spec = spec
        self._port = port
        self._connect_timeout = connect_timeout
        self._poll_timeout = poll_timeout
        self._device: Any = None

    def __repr__(self) -> str:
        """Return the device ID and IP address, without the local key."""
        return f"TinyTuyaClient(id={self._spec.id!r}, ip={self._spec.ip!r})"

    def connect(self) -> dict[str, Any]:
        """Open the socket and return the current DPs."""
        self.close()
        try:
            device = tinytuya.Device(
                self._spec.id,
                address=self._spec.ip,
                local_key=self._spec.key,
                version=float(self._spec.version),
                persist=True,
                connection_timeout=self._connect_timeout,
                connection_retry_limit=1,
                connection_retry_delay=0,
                port=self._port,
                send_retry_limit=0,
            )
        except Exception as exc:
            raise _wrap(exc) from None
        self._device = device
        result = self._call(device.status)
        device.set_socketTimeout(self._poll_timeout)
        return _dps(result) or {}

    def receive(self) -> dict[str, Any] | None:
        """Wait up to the poll timeout. Return the changed DPs, or None."""
        return _dps(self._call(self._require().receive))

    def set_dps(self, dps: Mapping[str, Any]) -> None:
        """Send new DP values without waiting for an answer."""
        self._call(self._require().set_multiple_values, dict(dps), nowait=True)

    def heartbeat(self) -> None:
        """Send a heartbeat without waiting for an answer."""
        self._call(self._require().heartbeat, nowait=True)

    def close(self) -> None:
        """Close the socket if it is open."""
        device, self._device = self._device, None
        if device is not None:
            device.close()

    def _require(self) -> Any:
        if self._device is None:
            raise DeviceError("closed", "connection is closed")
        return self._device

    def _call(self, method: Any, *args: Any, **kwargs: Any) -> Any:
        try:
            result = method(*args, **kwargs)
        except Exception as exc:
            raise _wrap(exc) from None
        if isinstance(result, dict) and "Err" in result:
            code = str(result.get("Err"))
            raise DeviceError(code, f"tinytuya error {code}: {_error_text(code)}")
        # tinytuya keeps a persistent socket open on success and drops it on error.
        if self._device is not None and self._device.socket is None:
            raise DeviceError("closed", "connection closed")
        return result


def _dps(result: object) -> dict[str, Any] | None:
    if not isinstance(result, dict):
        return None
    dps = result.get("dps")
    if not isinstance(dps, dict) or not dps:
        return None
    return {str(k): v for k, v in dps.items()}


def _wrap(exc: Exception) -> DeviceError:
    # Keep the exception type only, because tinytuya messages can include payload bytes.
    return DeviceError("exception", f"tinytuya raised {type(exc).__name__}")


_ERROR_TEXT = {
    "900": "invalid JSON response",
    "901": "network error",
    "902": "timeout",
    "904": "unexpected payload",
    "905": "device offline",
    "914": "check the local key and the version",
}


def _error_text(code: str) -> str:
    return _ERROR_TEXT.get(code, "device error")
