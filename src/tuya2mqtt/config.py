"""Runtime configuration read from the environment or mounted files."""

import os
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path


def _read(env: Mapping[str, str], name: str, default: str | None = None) -> str | None:
    """Return `NAME`, or the contents of the file named by `NAME_FILE`."""
    path = env.get(f"{name}_FILE")
    if path:
        return Path(path).read_text(encoding="utf-8").strip()
    return env.get(name, default)


@dataclass(frozen=True)
class Config:
    mqtt_host: str
    mqtt_port: int
    mqtt_username: str | None
    mqtt_password: str | None = field(repr=False)
    devices_file: Path


def load(env: Mapping[str, str] | None = None) -> Config:
    """Build a Config. Raise ValueError when a required value is missing."""
    env = os.environ if env is None else env
    host = _read(env, "MQTT_HOST")
    if not host:
        raise ValueError("MQTT_HOST or MQTT_HOST_FILE is required")
    return Config(
        mqtt_host=host,
        mqtt_port=int(_read(env, "MQTT_PORT", "1883") or "1883"),
        mqtt_username=_read(env, "MQTT_USERNAME"),
        mqtt_password=_read(env, "MQTT_PASSWORD"),
        devices_file=Path(_read(env, "DEVICES_FILE", "/config/devices.json") or ""),
    )
