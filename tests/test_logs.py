import io
import json
import logging
from collections.abc import Iterator

import pytest

from tuya2mqtt import logs


@pytest.fixture
def stream() -> Iterator[io.StringIO]:
    root = logging.getLogger()
    handlers, level = list(root.handlers), root.level
    out = io.StringIO()
    yield out
    root.handlers[:] = handlers
    root.setLevel(level)


def test_one_json_object_per_line(stream: io.StringIO) -> None:
    logs.setup("info", stream)
    log = logging.getLogger("tuya2mqtt.test")
    log.debug("hidden")
    log.info(
        "Device %s online",
        "lamp",
        extra={"event": "device_online", "device_id": "d1", "ip": "192.0.2.1", "key": "k"},
    )
    lines = stream.getvalue().splitlines()
    assert len(lines) == 1
    doc = json.loads(lines[0])
    assert doc["level"] == "info"
    assert doc["msg"] == "Device lamp online"
    assert doc["event"] == "device_online"
    assert doc["device_id"] == "d1"
    assert doc["ts"].endswith("+00:00")
    assert "ip" not in doc
    assert "key" not in doc


def test_an_exception_gives_only_its_type(stream: io.StringIO) -> None:
    logs.setup("debug", stream)
    try:
        raise ValueError("payload bytes 0x1234")
    except ValueError:
        logging.getLogger("tuya2mqtt.test").exception("Failed")
    doc = json.loads(stream.getvalue())
    assert doc["error"] == "ValueError"
    assert "0x1234" not in stream.getvalue()
