from pathlib import Path

import pytest

from tuya2mqtt import config
from tuya2mqtt.config import ConfigError

MINIMAL = """
mqtt:
  host: broker.local
  user: tuya2mqtt
  password_file: /run/secrets/mqtt-password
devices_file: /run/config/devices.json
"""


def test_minimal_config_uses_the_defaults() -> None:
    cfg = config.load_text(MINIMAL)
    assert cfg.mqtt.host == "broker.local"
    assert cfg.mqtt.effective_port == 8883
    assert cfg.mqtt.tls.enabled
    assert cfg.mqtt.transport == "tcp"
    assert cfg.mqtt.client_id == "tuya2mqtt"
    assert cfg.mqtt.password_file == Path("/run/secrets/mqtt-password")
    assert cfg.devices_file == Path("/run/config/devices.json")
    assert cfg.metrics == config.MetricsSettings(enabled=False, port=9464)
    assert cfg.homeassistant == config.HomeAssistantSettings()
    assert cfg.base_topic == "tuya2mqtt"
    assert cfg.profiles_dir is None
    assert cfg.min_version == "3.3"
    assert cfg.log_level == "info"


def test_discovery_is_off_by_default() -> None:
    assert config.load_text(MINIMAL).discovery.subnets == ()


def test_discovery_subnets() -> None:
    cfg = config.load_text(MINIMAL + "discovery:\n  subnets: [192.168.1.0/24, 10.0.0.4/32]\n")
    assert [str(n) for n in cfg.discovery.subnets] == ["192.168.1.0/24", "10.0.0.4/32"]
    limit = config.load_text(MINIMAL + "discovery: {subnets: [10.0.0.0/22]}\n")
    assert len(limit.discovery.subnets) == 1


def test_full_config() -> None:
    cfg = config.load_text(
        """
mqtt:
  host: broker
  port: 9001
  transport: websockets
  ws_path: /ws
  client_id: bridge-1
  tls:
    enabled: true
    ca_file: /run/secrets/ca.pem
    cert_file: /run/secrets/client.pem
    key_file: /run/secrets/client.key
metrics: {enabled: true, port: 9100}
base_topic: home-tuya
homeassistant:
  enabled: true
  discovery_topic: ha/discovery
  status_topic: ha/status
devices_file: /data/devices.json
profiles_dir: /data/profiles
min_version: "3.4"
log_level: debug
"""
    )
    assert cfg.mqtt.port == 9001
    assert cfg.mqtt.transport == "websockets"
    assert cfg.mqtt.ws_path == "/ws"
    assert cfg.mqtt.user is None
    assert cfg.mqtt.tls.cert_file == Path("/run/secrets/client.pem")
    assert cfg.metrics == config.MetricsSettings(enabled=True, port=9100)
    assert cfg.homeassistant.enabled
    assert cfg.topics.discovery_prefix == "ha/discovery"
    assert cfg.topics.status_topic == "ha/status"
    assert cfg.topics.base == "home-tuya"
    assert cfg.profiles_dir == Path("/data/profiles")
    assert cfg.min_version == "3.4"
    assert cfg.log_level == "debug"


def test_load_reads_the_file(tmp_path: Path) -> None:
    path = tmp_path / "tuya2mqtt.yaml"
    path.write_text(MINIMAL, encoding="utf-8")
    assert config.load(path).mqtt.host == "broker.local"


def test_missing_file_is_a_config_error(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="cannot read the config file"):
        config.load(tmp_path / "missing.yaml")


def test_large_file_is_rejected(tmp_path: Path) -> None:
    path = tmp_path / "big.yaml"
    path.write_bytes(MINIMAL.encode() + b"#" * config.MAX_FILE_BYTES)
    with pytest.raises(ConfigError, match="larger than"):
        config.load(path)


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ("devices_file: /d.json\n", "mqtt.host is required"),
        ("mqtt: {user: u, password_file: /p}\ndevices_file: /d\n", "mqtt.host is required"),
        ("mqtt: {host: b, user: u, password_file: /p}\n", "devices_file is required"),
        (MINIMAL + "extra: 1\n", "extra is not a setting"),
        (MINIMAL + "metrics: {enabled: true, path: /x}\n", "metrics.path is not a setting"),
        (MINIMAL.replace("  user:", "  password: s3cret\n  user:"), "set its \\*_file path"),
        (MINIMAL + "metrics: {enabled: 'yes'}\n", "metrics.enabled must be true or false"),
        (MINIMAL + "metrics: {port: 70000}\n", "metrics.port must be an integer"),
        (MINIMAL + "metrics: {port: true}\n", "metrics.port must be an integer"),
        (MINIMAL + 'min_version: "3.6"\n', "min_version must be a quoted string"),
        (MINIMAL + "min_version: 3.4\n", "min_version must be a quoted string"),
        (MINIMAL + "log_level: trace\n", "log_level must be one of"),
        (MINIMAL + "base_topic: a/b\n", "base_topic must be"),
        (MINIMAL + "discovery: {subnets: 192.168.1.0/24}\n", "discovery.subnets must be a list"),
        (MINIMAL + "discovery: {subnets: [1]}\n", "discovery.subnets must be a list"),
        (MINIMAL + "discovery: {subnets: [nope]}\n", "discovery.subnets must be a list"),
        (MINIMAL + "discovery: {subnets: [192.168.1.5/24]}\n", "no host bits set"),
        (MINIMAL + "discovery: {subnets: ['fd00::/64']}\n", "discovery.subnets must be a list"),
        (MINIMAL + "discovery: {subnets: [10.0.0.0/22, 10.1.0.0/24]}\n", "at most 1024"),
        (MINIMAL + "discovery: {range: x}\n", "discovery.range is not a setting"),
        (MINIMAL + "homeassistant: {status_topic: 'ha/#'}\n", "status_topic must be a topic"),
        (MINIMAL + "homeassistant: {discovery_topic: 'a//b'}\n", "discovery_topic must be a"),
        (MINIMAL.replace("broker.local", '"bad\\x01host"'), "control character"),
        (MINIMAL.replace("  user: tuya2mqtt\n", ""), "set together"),
        (MINIMAL + "mqtt: {host: b}\n", "more than once"),
        ("- a\n- b\n", "must be a mapping"),
        ("", "must be a mapping"),
        ("a: &x 1\nb: *x\n", "anchors or aliases"),
        ("mqtt: [\n", "not valid YAML"),
        ("? [a]\n: 1\n", "must be text"),
        (MINIMAL + "a:\n" + "".join("  " * i + f" k{i}:\n" for i in range(1, 8)), "too deeply"),
    ],
)
def test_invalid_config(text: str, message: str) -> None:
    with pytest.raises(ConfigError, match=message):
        config.load_text(text)


def test_transport_must_be_tcp_or_websockets() -> None:
    with pytest.raises(ConfigError, match="mqtt.transport must be tcp or websockets"):
        config.load_text(MINIMAL.replace("  host:", "  transport: udp\n  host:"))


def test_too_many_nodes() -> None:
    items = "".join(f"  - {i}\n" for i in range(config.MAX_YAML_EVENTS))
    with pytest.raises(ConfigError, match="too many YAML nodes"):
        config.load_text(MINIMAL + "list:\n" + items)


def test_python_tags_are_rejected() -> None:
    with pytest.raises(ConfigError, match="not valid YAML"):
        config.load_text(MINIMAL + "x: !!python/object/apply:os.system ['true']\n")


def test_non_utf8_is_rejected() -> None:
    with pytest.raises(ConfigError, match="not UTF-8"):
        config.load_text(MINIMAL.encode() + b"\xff\n")


def test_errors_do_not_repeat_values() -> None:
    with pytest.raises(ConfigError) as info:
        config.load_text(MINIMAL + "log_level: s3cret-value\n")
    assert "s3cret" not in str(info.value)


def test_long_unknown_key_is_truncated() -> None:
    with pytest.raises(ConfigError) as info:
        config.load_text(MINIMAL + "x" * 500 + ": 1\n")
    assert len(str(info.value)) < 200
