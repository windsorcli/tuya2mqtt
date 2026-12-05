import logging
from collections.abc import Iterator
from pathlib import Path

import pytest

from tuya2mqtt import __main__ as cli
from tuya2mqtt import health
from tuya2mqtt.runtime import Runtime


@pytest.fixture(autouse=True)
def keep_logging() -> Iterator[None]:
    root = logging.getLogger()
    handlers, level = list(root.handlers), root.level
    yield None
    root.handlers[:] = handlers
    root.setLevel(level)


def write_config(tmp_path: Path, devices: str = "[]") -> Path:
    (tmp_path / "password").write_text("secret")
    (tmp_path / "devices.json").write_text(devices)
    path = tmp_path / "tuya2mqtt.yaml"
    path.write_text(
        "mqtt:\n"
        "  host: broker\n"
        "  user: tuya2mqtt\n"
        f"  password_file: {tmp_path / 'password'}\n"
        f"devices_file: {tmp_path / 'devices.json'}\n"
    )
    return path


def test_health_reads_the_heartbeat(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "hb.json"
    monkeypatch.setattr(health, "default_path", lambda: path)
    assert cli.main(["health", "--live"]) == 1
    health.write(path, mqtt_connected=False)
    assert cli.main(["health", "--live"]) == 0
    assert cli.main(["health", "--ready"]) == 1
    with pytest.raises(SystemExit):
        cli.main(["health"])


def test_a_bad_config_exits_2(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["--config", str(tmp_path / "missing.yaml")]) == 2
    assert "cannot read the config file" in capsys.readouterr().err


def test_a_bad_device_list_exits_2(tmp_path: Path) -> None:
    assert cli.main(["--config", str(write_config(tmp_path, "{"))]) == 2


def test_a_missing_device_list_exits_2(tmp_path: Path) -> None:
    path = write_config(tmp_path)
    (tmp_path / "devices.json").unlink()
    assert cli.main(["--config", str(path)]) == 2


def test_run_starts_the_runtime(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    started: list[Runtime] = []

    async def serve(runtime: Runtime) -> None:
        started.append(runtime)

    monkeypatch.setattr(cli, "_serve", serve)
    assert cli.main(["--config", str(write_config(tmp_path))]) == 0
    assert len(started) == 1


def test_version_has_a_fallback() -> None:
    assert cli.version()
