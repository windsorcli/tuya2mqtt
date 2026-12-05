"""Prometheus metrics and the `GET /metrics` listener.

The event loop updates the registry, and the listener thread reads it. A label holds a
device ID, a device name, a version, a command result, or a connect error code. It never
holds a secret, a local key, or an IP address.
"""

import re
import threading
from collections.abc import Iterator
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Final

RESULTS: Final = ("accepted", "rejected", "rate_limited", "offline", "failed")
CONTENT_TYPE: Final = "text/plain; version=0.0.4; charset=utf-8"

_HELP: Final = {
    "tuya2mqtt_build_info": ("gauge", "The bridge version. The value is always 1."),
    "tuya2mqtt_mqtt_connected": ("gauge", "1 when the MQTT session is up, else 0."),
    "tuya2mqtt_device_connected": ("gauge", "1 when the bridge has a session with the device."),
    "tuya2mqtt_device_reconnects_total": ("counter", "Connects to the device after the first."),
    "tuya2mqtt_commands_total": ("counter", "Set messages for the device, by result."),
    "tuya2mqtt_dp_updates_total": ("counter", "DP updates from the device."),
    "tuya2mqtt_device_connect_failures_total": (
        "counter",
        "Failed connects to the device, by error code.",
    ),
}

_CODE: Final = re.compile(r"[0-9]{1,4}|exception")

type Labels = tuple[tuple[str, str], ...]


def _escape(value: str) -> str:
    return value.replace("\\", "\\\\").replace("\n", "\\n").replace('"', '\\"')


def _labels(labels: Labels) -> str:
    if not labels:
        return ""
    return "{" + ",".join(f'{k}="{_escape(v)}"' for k, v in labels) + "}"


class Registry:
    """The metric values of the bridge. All methods are thread-safe."""

    def __init__(self, version: str) -> None:
        """Make a registry with `tuya2mqtt_build_info` set for `version`."""
        self._lock = threading.Lock()
        self._values: dict[str, dict[Labels, float]] = {name: {} for name in _HELP}
        self._values["tuya2mqtt_build_info"][(("version", version),)] = 1
        self._values["tuya2mqtt_mqtt_connected"][()] = 0
        self._names: dict[str, str] = {}

    def add_device(self, device_id: str, name: str) -> None:
        """Add the series of a device with the value 0."""
        with self._lock:
            self._names[device_id] = name
            labels = self._device(device_id)
            for metric in (
                "tuya2mqtt_device_connected",
                "tuya2mqtt_device_reconnects_total",
                "tuya2mqtt_dp_updates_total",
            ):
                self._values[metric].setdefault(labels, 0)
            for result in RESULTS:
                key = (*labels, ("result", result))
                self._values["tuya2mqtt_commands_total"].setdefault(key, 0)

    def set_mqtt_connected(self, connected: bool) -> None:
        """Set the MQTT session gauge."""
        with self._lock:
            self._values["tuya2mqtt_mqtt_connected"][()] = int(connected)

    def set_device_connected(self, device_id: str, connected: bool) -> None:
        """Set the session gauge of a device."""
        with self._lock:
            self._values["tuya2mqtt_device_connected"][self._device(device_id)] = int(connected)

    def count_reconnect(self, device_id: str) -> None:
        """Count one reconnect of a device."""
        self._inc("tuya2mqtt_device_reconnects_total", self._device(device_id))

    def count_dp_update(self, device_id: str) -> None:
        """Count one DP update of a device."""
        self._inc("tuya2mqtt_dp_updates_total", self._device(device_id))

    def count_connect_failure(self, device_id: str, code: str) -> None:
        """Count one failed connect of a device. An unknown code is counted as `other`."""
        label = code if _CODE.fullmatch(code) else "other"
        self._inc(
            "tuya2mqtt_device_connect_failures_total", (*self._device(device_id), ("code", label))
        )

    def count_command(self, device_id: str, result: str) -> None:
        """Count one set message of a device with its result."""
        if result not in RESULTS:
            raise ValueError("unknown command result")
        self._inc("tuya2mqtt_commands_total", (*self._device(device_id), ("result", result)))

    def value(self, metric: str, **labels: str) -> float:
        """Return one value, or 0 when the series does not exist."""
        with self._lock:
            for key, value in self._values[metric].items():
                if dict(key) == labels:
                    return value
        return 0

    def render(self) -> bytes:
        """Return all metrics in the Prometheus text format."""
        with self._lock:
            return "".join(self._lines()).encode("utf-8")

    def _lines(self) -> Iterator[str]:
        for metric, (kind, text) in _HELP.items():
            yield f"# HELP {metric} {text}\n# TYPE {metric} {kind}\n"
            for labels, value in sorted(self._values[metric].items()):
                yield f"{metric}{_labels(labels)} {value:g}\n"

    def _device(self, device_id: str) -> Labels:
        return (("device_id", device_id), ("device_name", self._names.get(device_id, device_id)))

    def _inc(self, metric: str, labels: Labels) -> None:
        with self._lock:
            series = self._values[metric]
            series[labels] = series.get(labels, 0) + 1


class _Handler(BaseHTTPRequestHandler):
    server_version = "tuya2mqtt"
    sys_version = ""
    registry: Registry

    def do_GET(self) -> None:
        if self.path.split("?", 1)[0] != "/metrics":
            self.send_error(HTTPStatus.NOT_FOUND)
            return
        body = self.registry.render()
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", CONTENT_TYPE)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: object) -> None:
        """Write no access log."""


class MetricsServer:
    """The HTTP listener that serves `GET /metrics` from a daemon thread."""

    def __init__(self, registry: Registry, port: int, host: str = "") -> None:
        """Bind the listener. Port 0 picks a free port."""
        handler = type("Handler", (_Handler,), {"registry": registry})
        self._server = ThreadingHTTPServer((host, port), handler)
        self._server.daemon_threads = True
        self._thread = threading.Thread(
            target=self._server.serve_forever, name="metrics", daemon=True
        )

    @property
    def port(self) -> int:
        """The bound port."""
        return int(self._server.server_address[1])

    def start(self) -> None:
        """Serve requests in the background."""
        self._thread.start()

    def stop(self) -> None:
        """Stop serving and close the socket."""
        if self._thread.is_alive():
            self._server.shutdown()
        self._server.server_close()
