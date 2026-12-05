import json
from pathlib import Path

from tuya2mqtt import health


def test_a_recent_heartbeat_is_live_and_ready(tmp_path: Path) -> None:
    path = tmp_path / "hb.json"
    health.write(path, mqtt_connected=True, now=1000.0)
    assert health.check(path, ready=False, now=1010.0)
    assert health.check(path, ready=True, now=1010.0)
    assert list(tmp_path.iterdir()) == [path]


def test_ready_needs_mqtt(tmp_path: Path) -> None:
    path = tmp_path / "hb.json"
    health.write(path, mqtt_connected=False, now=1000.0)
    assert health.check(path, ready=False, now=1000.0)
    assert not health.check(path, ready=True, now=1000.0)


def test_an_old_or_future_heartbeat_fails(tmp_path: Path) -> None:
    path = tmp_path / "hb.json"
    health.write(path, mqtt_connected=True, now=1000.0)
    assert not health.check(path, ready=False, now=1000.0 + health.MAX_AGE + 1)
    assert not health.check(path, ready=False, now=1000.0 - health.MAX_AGE - 1)


def test_a_missing_or_bad_file_fails(tmp_path: Path) -> None:
    path = tmp_path / "hb.json"
    assert not health.check(path, ready=False)
    for text in ["", "[]", "not json", json.dumps({"ts": True}), json.dumps({"ts": "1"})]:
        path.write_text(text)
        assert not health.check(path, ready=False, now=1.0)
    path.write_text("x" * (health.MAX_FILE_BYTES * 2))
    assert not health.check(path, ready=False)


def test_remove(tmp_path: Path) -> None:
    path = tmp_path / "hb.json"
    health.write(path, mqtt_connected=True)
    health.remove(path)
    health.remove(path)
    assert not path.exists()
