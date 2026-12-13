"""The YAML config file that `--config` names.

The file is untrusted input. The loader reads at most `MAX_FILE_BYTES`, parses with the
safe YAML loader, and rejects anchors, aliases, duplicate keys, unknown keys, and values
of the wrong type. The file holds no secret value: each secret is a `*_file` path.
Error messages name the setting and never repeat its value.
"""

import ipaddress
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Final, cast

import yaml

from tuya2mqtt.devices import DEFAULT_MIN_VERSION, VERSIONS
from tuya2mqtt.mqtt import MqttSettings, TlsSettings
from tuya2mqtt.rediscovery import MAX_ADDRESSES, address_count
from tuya2mqtt.topics import PayloadError, Topics

DEFAULT_PATH: Final = Path("/run/config/tuya2mqtt.yaml")
MAX_FILE_BYTES: Final = 64 * 1024
MAX_YAML_EVENTS: Final = 2_000
MAX_YAML_DEPTH: Final = 6
MAX_TEXT: Final = 1024
LOG_LEVELS: Final = ("debug", "info", "warning", "error")

_BASE_RE: Final = re.compile(r"[A-Za-z0-9_-]{1,64}")
_KEY_RE: Final = re.compile(r"[A-Za-z0-9_.-]{1,64}")
_CONTROL_RE: Final = re.compile(r"[\x00-\x1f\x7f]")
_SECRET_NAMES: Final = frozenset({"password", "pass", "key", "token", "secret", "jwt"})


class ConfigError(ValueError):
    """The config file cannot be read or is not valid."""


@dataclass(frozen=True)
class MetricsSettings:
    enabled: bool = False
    port: int = 9464


@dataclass(frozen=True)
class HomeAssistantSettings:
    enabled: bool = False
    discovery_topic: str = "homeassistant"
    status_topic: str = "homeassistant/status"


@dataclass(frozen=True)
class DiscoverySettings:
    subnets: tuple[ipaddress.IPv4Network, ...] = ()


@dataclass(frozen=True)
class Config:
    mqtt: MqttSettings
    devices_file: Path
    metrics: MetricsSettings = field(default_factory=MetricsSettings)
    homeassistant: HomeAssistantSettings = field(default_factory=HomeAssistantSettings)
    discovery: DiscoverySettings = field(default_factory=DiscoverySettings)
    base_topic: str = "tuya2mqtt"
    profiles_dir: Path | None = None
    min_version: str = DEFAULT_MIN_VERSION
    log_level: str = "info"

    @property
    def topics(self) -> Topics:
        """The topic layout that the settings give."""
        return Topics(
            base=self.base_topic,
            discovery_prefix=self.homeassistant.discovery_topic,
            status_topic=self.homeassistant.status_topic,
        )


def load(path: Path) -> Config:
    """Read and validate the config file at `path`."""
    try:
        with path.open("rb") as f:
            data = f.read(MAX_FILE_BYTES + 1)
    except OSError as err:
        raise ConfigError(f"cannot read the config file {path}: {type(err).__name__}") from None
    return load_text(data)


def load_text(data: str | bytes) -> Config:
    """Parse and validate the text of a config file."""
    if isinstance(data, bytes):
        if len(data) > MAX_FILE_BYTES:
            raise ConfigError(f"the config file is larger than {MAX_FILE_BYTES} bytes")
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            raise ConfigError("the config file is not UTF-8") from None
    else:
        text = data
    if len(text.encode("utf-8", "surrogatepass")) > MAX_FILE_BYTES:
        raise ConfigError(f"the config file is larger than {MAX_FILE_BYTES} bytes")
    doc = _section(_parse_yaml(text), "the config file")
    return _build(doc)


def _parse_yaml(text: str) -> object:
    try:
        _check_events(text)
        _check_keys(yaml.compose(text, Loader=yaml.SafeLoader))
        return yaml.safe_load(text)
    except ConfigError:
        raise
    except (yaml.YAMLError, ValueError, RecursionError) as err:
        raise ConfigError(f"the config file is not valid YAML: {type(err).__name__}") from None


def _check_events(text: str) -> None:
    depth = 0
    for count, event in enumerate(yaml.parse(text, Loader=yaml.SafeLoader), 1):
        if count > MAX_YAML_EVENTS:
            raise ConfigError("the config file has too many YAML nodes")
        if isinstance(event, yaml.AliasEvent) or getattr(event, "anchor", None) is not None:
            raise ConfigError("the config file must not use YAML anchors or aliases")
        if isinstance(event, (yaml.MappingStartEvent, yaml.SequenceStartEvent)):
            depth += 1
            if depth > MAX_YAML_DEPTH:
                raise ConfigError("the config file nests too deeply")
        elif isinstance(event, (yaml.MappingEndEvent, yaml.SequenceEndEvent)):
            depth -= 1


def _check_keys(node: yaml.Node | None) -> None:
    if isinstance(node, yaml.MappingNode):
        seen: set[str] = set()
        for key, value in node.value:
            if not isinstance(key, yaml.ScalarNode):
                raise ConfigError("a key in the config file must be text")
            if key.value in seen:
                raise ConfigError(f"the config file has the key {_name(key.value)} more than once")
            seen.add(key.value)
            _check_keys(value)
    elif isinstance(node, yaml.SequenceNode):
        for item in node.value:
            _check_keys(item)


def _name(key: object) -> str:
    text = str(key)
    return repr(text if len(text) <= 64 else text[:64] + "...")


def _section(value: object, where: str) -> dict[str, object]:
    if not isinstance(value, dict) or not all(isinstance(k, str) for k in value):
        raise ConfigError(f"{where} must be a mapping with text keys")
    return cast(dict[str, object], value)


def _only(doc: dict[str, object], allowed: tuple[str, ...], prefix: str) -> None:
    for key in doc:
        if key in allowed:
            continue
        where = prefix + key if _KEY_RE.fullmatch(key) else _name(prefix + key)
        if key.lower() in _SECRET_NAMES:
            raise ConfigError(
                f"{where} is not a setting: put each secret in a file and set its *_file path"
            )
        raise ConfigError(f"{where} is not a setting")


def _bool(value: object, where: str) -> bool:
    if not isinstance(value, bool):
        raise ConfigError(f"{where} must be true or false")
    return value


def _port(value: object, where: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not 0 < value < 65536:
        raise ConfigError(f"{where} must be an integer from 1 to 65535")
    return value


def _text(value: object, where: str) -> str:
    if not isinstance(value, str) or not value or len(value) > MAX_TEXT:
        raise ConfigError(f"{where} must be text of 1 to {MAX_TEXT} characters")
    if _CONTROL_RE.search(value):
        raise ConfigError(f"{where} must not have a control character")
    return value


def _path(value: object, where: str) -> Path:
    return Path(_text(value, where))


def _optional[T](
    doc: dict[str, object], key: str, where: str, parse: Callable[[object, str], T]
) -> T | None:
    value = doc.get(key)
    return None if value is None else parse(value, where)


def _version(value: object, where: str) -> str:
    choices = ", ".join(f'"{v}"' for v in VERSIONS)
    if not isinstance(value, str) or value not in VERSIONS:
        raise ConfigError(f"{where} must be a quoted string, one of {choices}")
    return value


def _topic(value: object, where: str) -> str:
    text = _text(value, where)
    try:
        Topics(status_topic=text)
    except PayloadError:
        raise ConfigError(f"{where} must be a topic with no empty level and no wildcard") from None
    return text


def _tls(doc: dict[str, object]) -> TlsSettings:
    _only(doc, ("enabled", "ca_file", "cert_file", "key_file"), "mqtt.tls.")
    return TlsSettings(
        enabled=_bool(doc.get("enabled", True), "mqtt.tls.enabled"),
        ca_file=_optional(doc, "ca_file", "mqtt.tls.ca_file", _path),
        cert_file=_optional(doc, "cert_file", "mqtt.tls.cert_file", _path),
        key_file=_optional(doc, "key_file", "mqtt.tls.key_file", _path),
    )


def _transport(value: object, where: str) -> str:
    if value not in ("tcp", "websockets"):
        raise ConfigError(f"{where} must be tcp or websockets")
    return value


def _mqtt(doc: dict[str, object]) -> MqttSettings:
    allowed = ("host", "port", "transport", "ws_path", "user", "password_file", "client_id")
    _only(doc, (*allowed, "tls"), "mqtt.")
    if "host" not in doc:
        raise ConfigError("mqtt.host is required")
    tls = _tls(_section(doc.get("tls", {}), "mqtt.tls"))
    transport = _transport(doc.get("transport", "tcp"), "mqtt.transport")
    return MqttSettings(
        host=_text(doc["host"], "mqtt.host"),
        port=_optional(doc, "port", "mqtt.port", _port),
        transport="websockets" if transport == "websockets" else "tcp",
        ws_path=_text(doc.get("ws_path", "/mqtt"), "mqtt.ws_path"),
        user=_optional(doc, "user", "mqtt.user", _text),
        password_file=_optional(doc, "password_file", "mqtt.password_file", _path),
        client_id=_text(doc.get("client_id", "tuya2mqtt"), "mqtt.client_id"),
        tls=tls,
    )


def _metrics(doc: dict[str, object]) -> MetricsSettings:
    _only(doc, ("enabled", "port"), "metrics.")
    return MetricsSettings(
        enabled=_bool(doc.get("enabled", False), "metrics.enabled"),
        port=_port(doc.get("port", 9464), "metrics.port"),
    )


def _homeassistant(doc: dict[str, object]) -> HomeAssistantSettings:
    _only(doc, ("enabled", "discovery_topic", "status_topic"), "homeassistant.")
    return HomeAssistantSettings(
        enabled=_bool(doc.get("enabled", False), "homeassistant.enabled"),
        discovery_topic=_topic(
            doc.get("discovery_topic", "homeassistant"), "homeassistant.discovery_topic"
        ),
        status_topic=_topic(
            doc.get("status_topic", "homeassistant/status"), "homeassistant.status_topic"
        ),
    )


def _discovery(doc: dict[str, object]) -> DiscoverySettings:
    _only(doc, ("subnets",), "discovery.")
    value = doc.get("subnets", [])
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise ConfigError("discovery.subnets must be a list of IPv4 CIDRs")
    subnets: list[ipaddress.IPv4Network] = []
    for item in value:
        try:
            subnets.append(ipaddress.IPv4Network(item.strip()))
        except ValueError:
            raise ConfigError(
                "discovery.subnets must be a list of IPv4 CIDRs with no host bits set"
            ) from None
    if address_count(subnets) > MAX_ADDRESSES:
        raise ConfigError(f"discovery.subnets must have at most {MAX_ADDRESSES} addresses")
    return DiscoverySettings(tuple(subnets))


def _base_topic(value: object, where: str) -> str:
    if not isinstance(value, str) or not _BASE_RE.fullmatch(value):
        raise ConfigError(f"{where} must be 1 to 64 letters, digits, _ or -")
    return value


def _log_level(value: object, where: str) -> str:
    if value not in LOG_LEVELS:
        raise ConfigError(f"{where} must be one of {', '.join(LOG_LEVELS)}")
    return value


def _build(doc: dict[str, object]) -> Config:
    allowed = (
        "mqtt",
        "metrics",
        "base_topic",
        "homeassistant",
        "discovery",
        "devices_file",
        "profiles_dir",
        "min_version",
        "log_level",
    )
    _only(doc, allowed, "")
    if "mqtt" not in doc:
        raise ConfigError("mqtt.host is required")
    if "devices_file" not in doc:
        raise ConfigError("devices_file is required")
    try:
        mqtt = _mqtt(_section(doc["mqtt"], "mqtt"))
    except ConfigError:
        raise
    except ValueError as err:
        raise ConfigError(str(err)) from None
    return Config(
        mqtt=mqtt,
        devices_file=_path(doc["devices_file"], "devices_file"),
        metrics=_metrics(_section(doc.get("metrics", {}), "metrics")),
        homeassistant=_homeassistant(_section(doc.get("homeassistant", {}), "homeassistant")),
        discovery=_discovery(_section(doc.get("discovery", {}), "discovery")),
        base_topic=_base_topic(doc.get("base_topic", "tuya2mqtt"), "base_topic"),
        profiles_dir=_optional(doc, "profiles_dir", "profiles_dir", _path),
        min_version=_version(doc.get("min_version", DEFAULT_MIN_VERSION), "min_version"),
        log_level=_log_level(doc.get("log_level", "info"), "log_level"),
    )
