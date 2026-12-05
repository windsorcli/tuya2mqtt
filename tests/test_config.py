from pathlib import Path

import pytest

from tuya2mqtt import config


def test_defaults() -> None:
    cfg = config.load({"MQTT_HOST": "broker"})
    assert cfg.mqtt_port == 1883
    assert cfg.devices_file == Path("/config/devices.json")


def test_file_overrides_env(tmp_path: Path) -> None:
    secret = tmp_path / "pw"
    secret.write_text("s3cret\n", encoding="utf-8")
    cfg = config.load({"MQTT_HOST": "broker", "MQTT_PASSWORD_FILE": str(secret)})
    assert cfg.mqtt_password == "s3cret"  # noqa: S105


def test_password_hidden_in_repr() -> None:
    cfg = config.load({"MQTT_HOST": "broker", "MQTT_PASSWORD": "s3cret"})
    assert "s3cret" not in repr(cfg)


def test_missing_host() -> None:
    with pytest.raises(ValueError, match="MQTT_HOST"):
        config.load({})
