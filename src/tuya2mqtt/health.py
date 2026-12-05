"""The heartbeat file and the `tuya2mqtt health` check.

The event loop writes the heartbeat file every `INTERVAL` seconds. The file holds the
time of the write and the state of the MQTT session. The check reads the file and does
not connect to the bridge.
"""

import json
import os
import tempfile
import time
from pathlib import Path
from typing import Final

INTERVAL: Final = 5.0
MAX_AGE: Final = 30.0
MAX_FILE_BYTES: Final = 1024


def default_path() -> Path:
    """Return the path of the heartbeat file in the temporary directory."""
    return Path(tempfile.gettempdir()) / "tuya2mqtt-heartbeat.json"


def write(path: Path, *, mqtt_connected: bool, now: float | None = None) -> None:
    """Replace the heartbeat file in one step, so a reader never sees a partial file."""
    stamp = time.time() if now is None else now
    data = json.dumps({"ts": stamp, "mqtt": mqtt_connected}).encode()
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".tuya2mqtt-heartbeat-")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def remove(path: Path) -> None:
    """Remove the heartbeat file, so a stopped bridge is not live."""
    path.unlink(missing_ok=True)


def check(path: Path, *, ready: bool, now: float | None = None, max_age: float = MAX_AGE) -> bool:
    """Return True when the file is recent, and for `ready` also when MQTT is up."""
    try:
        with path.open("rb") as f:
            doc = json.loads(f.read(MAX_FILE_BYTES + 1)[:MAX_FILE_BYTES])
    except (OSError, ValueError):
        return False
    if not isinstance(doc, dict):
        return False
    stamp, mqtt = doc.get("ts"), doc.get("mqtt")
    if isinstance(stamp, bool) or not isinstance(stamp, (int, float)):
        return False
    age = (time.time() if now is None else now) - stamp
    if not -max_age <= age <= max_age:
        return False
    return mqtt is True or not ready
