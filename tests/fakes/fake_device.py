"""A scripted `DeviceClient` for worker tests that use no network.

`FakeClientFactory` is the `client_factory` of a `DeviceWorker`. It makes
a new `FakeDeviceClient` for each connect attempt. All clients share the
script on the factory: connect failures, initial DPs, and a queue of
incoming DPs or errors. `connect_error` sets the code of a scripted
connect failure.
"""

import queue
import threading
from collections.abc import Mapping, Sequence
from typing import Any

from tuya2mqtt.devices import DeviceError, DeviceSpec

_WAKE: Any = object()


class FakeClientFactory:
    def __init__(
        self,
        initial: dict[str, Any] | None = None,
        connect_failures: int = 0,
        connect_error: str = "901",
        receive_timeout: float = 0.01,
    ) -> None:
        self.receive_timeout = receive_timeout
        self.initial = dict(initial or {})
        self.connect_failures = connect_failures
        self.connect_error = connect_error
        self.incoming: queue.Queue[Any] = queue.Queue()
        self.sent: list[dict[str, Any]] = []
        self.update_requests: list[list[str]] = []
        self.clients: list[FakeDeviceClient] = []
        self.connects = 0
        self.heartbeats = 0
        self.lock = threading.Lock()

    def __call__(self, spec: DeviceSpec) -> "FakeDeviceClient":
        client = FakeDeviceClient(self)
        with self.lock:
            self.clients.append(client)
        return client

    def drop(self) -> None:
        """Make the next `receive()` fail, as when the device closes the socket."""
        self.incoming.put(DeviceError("closed", "connection closed"))


class FakeDeviceClient:
    def __init__(self, factory: FakeClientFactory) -> None:
        self._factory = factory
        self.connected = False
        self.closed = False

    def connect(self) -> dict[str, Any]:
        with self._factory.lock:
            if self._factory.connect_failures > 0:
                self._factory.connect_failures -= 1
                code = self._factory.connect_error
                raise DeviceError(code, f"tinytuya error {code}")
            self._factory.connects += 1
        self.connected = True
        return dict(self._factory.initial)

    def receive(self) -> dict[str, Any] | None:
        self._require()
        try:
            item = self._factory.incoming.get(timeout=self._factory.receive_timeout)
        except queue.Empty:
            return None
        if item is _WAKE:
            return None
        if isinstance(item, Exception):
            raise item
        return dict(item)

    def wake(self) -> None:
        self._factory.incoming.put(_WAKE)

    def set_dps(self, dps: Mapping[str, Any]) -> None:
        self._require()
        with self._factory.lock:
            self._factory.sent.append(dict(dps))

    def update_dps(self, dps: Sequence[str]) -> None:
        self._require()
        with self._factory.lock:
            self._factory.update_requests.append(list(dps))

    def heartbeat(self) -> None:
        self._require()
        with self._factory.lock:
            self._factory.heartbeats += 1

    def close(self) -> None:
        self.connected = False
        self.closed = True

    def _require(self) -> None:
        if not self.connected:
            raise DeviceError("closed", "connection is closed")
