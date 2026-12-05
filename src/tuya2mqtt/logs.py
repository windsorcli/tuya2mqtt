"""The JSON log format: one object on stdout for each line.

Each object has `ts`, `level`, and `msg`. It also has the extra fields in `EXTRA_FIELDS`
that the log call gives. Other extra fields are not written. For an exception, the
object has the type name of the exception only, because exception text can hold
device payload bytes.
"""

import json
import logging
import sys
from datetime import UTC, datetime
from typing import Final, TextIO

EXTRA_FIELDS: Final = ("event", "device_id", "device_name", "version", "error")
LEVELS: Final = {
    "debug": logging.DEBUG,
    "info": logging.INFO,
    "warning": logging.WARNING,
    "error": logging.ERROR,
}


class JsonFormatter(logging.Formatter):
    """Format a record as one JSON object."""

    def format(self, record: logging.LogRecord) -> str:
        """Return the record as one line of JSON."""
        doc: dict[str, object] = {
            "ts": datetime.fromtimestamp(record.created, UTC).isoformat(timespec="milliseconds"),
            "level": record.levelname.lower(),
            "msg": record.getMessage(),
        }
        for name in EXTRA_FIELDS:
            value = getattr(record, name, None)
            if value is not None:
                doc[name] = value if isinstance(value, (bool, int, float)) else str(value)
        if record.exc_info and record.exc_info[0] is not None:
            doc.setdefault("error", record.exc_info[0].__name__)
        return json.dumps(doc, ensure_ascii=False)


def setup(level: str, stream: TextIO | None = None) -> None:
    """Send all log records at `level` and above to `stream` as JSON."""
    handler = logging.StreamHandler(stream or sys.stdout)
    handler.setFormatter(JsonFormatter())
    root = logging.getLogger()
    for old in list(root.handlers):
        root.removeHandler(old)
    root.addHandler(handler)
    root.setLevel(LEVELS[level])
