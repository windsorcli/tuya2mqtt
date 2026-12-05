"""One thread for each device.

A `DeviceWorker` owns the `DeviceClient` of one device. It connects,
reads DP updates, sends commands, and connects again after an error with
exponential backoff and jitter (1 s to 60 s by default).

Interface:

- `DeviceWorker(spec, client_factory, on_event)` makes the worker.
  `client_factory(spec)` returns a new `DeviceClient` for each attempt.
- `on_event(event)` gets each `DpUpdate` and `Availability`. The worker
  calls it from its own thread, so the caller passes a thread-safe
  function, for example
  `functools.partial(loop.call_soon_threadsafe, queue.put_nowait)`.
- `start()` starts the thread. `stop(timeout)` stops it and waits.
- `submit(dps)` puts a `SetDps` command on `commands`, a bounded
  `queue.Queue`. It raises `queue.Full` when the queue is full. The
  worker drops the commands that wait while the device is offline.

`Availability(online=True)` follows each connect, and
`Availability(online=False)` follows each disconnect, also at stop. A
connect after the first is a reconnect. The first `DpUpdate` after a
connect has all the DPs that the device reported.
"""

import logging
import queue
import random
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any

from tuya2mqtt.devices import DeviceClient, DeviceError, DeviceSpec

log = logging.getLogger(__name__)

COMMAND_QUEUE_SIZE = 64


@dataclass(frozen=True)
class DpUpdate:
    """New DP values that a device reported."""

    device_id: str
    dps: Mapping[str, Any]


@dataclass(frozen=True)
class Availability:
    """A change in the online state of a device."""

    device_id: str
    online: bool


@dataclass(frozen=True)
class SetDps:
    """A command to send new DP values to a device."""

    dps: Mapping[str, Any]


DeviceEvent = DpUpdate | Availability


class Backoff:
    """Exponential backoff with full jitter between `minimum` and the current cap."""

    def __init__(
        self, minimum: float = 1.0, maximum: float = 60.0, rng: random.Random | None = None
    ) -> None:
        """Set the delay limits and the random source for the jitter."""
        if not 0 < minimum <= maximum:
            raise ValueError("backoff needs 0 < minimum <= maximum")
        self._minimum = minimum
        self._maximum = maximum
        self._rng = rng or random.Random()  # noqa: S311 (jitter, not a secret)
        self._attempt = 0

    def next(self) -> float:
        """Return the next delay in seconds and increase the cap."""
        cap = min(self._maximum, self._minimum * 2.0 ** min(self._attempt, 32))
        self._attempt += 1
        return self._rng.uniform(self._minimum, cap)

    def reset(self) -> None:
        """Set the cap back to `minimum`."""
        self._attempt = 0


class DeviceWorker:
    """Thread that keeps one device connected."""

    def __init__(
        self,
        spec: DeviceSpec,
        client_factory: Callable[[DeviceSpec], DeviceClient],
        on_event: Callable[[DeviceEvent], object],
        *,
        heartbeat_interval: float = 10.0,
        backoff: Backoff | None = None,
    ) -> None:
        """Prepare the worker thread. Call `start` to run it."""
        self.spec = spec
        self.commands: queue.Queue[SetDps] = queue.Queue(maxsize=COMMAND_QUEUE_SIZE)
        self._client_factory = client_factory
        self._on_event = on_event
        self._heartbeat_interval = heartbeat_interval
        self._backoff = backoff or Backoff()
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name=f"device-{spec.id}", daemon=True)

    def start(self) -> None:
        """Start the worker thread."""
        self._thread.start()

    def stop(self, timeout: float | None = None) -> bool:
        """Ask the thread to stop. Return True when it stopped within `timeout`."""
        self._stop.set()
        if self._thread.is_alive():
            self._thread.join(timeout)
        return not self._thread.is_alive()

    def submit(self, dps: Mapping[str, Any]) -> None:
        """Queue new DP values. Raise `queue.Full` when the queue is full."""
        self.commands.put_nowait(SetDps(MappingProxyType(dict(dps))))

    def _run(self) -> None:
        while not self._stop.is_set():
            client: DeviceClient | None = None
            try:
                client = self._client_factory(self.spec)
                dps = client.connect()
            except Exception as exc:
                if client is not None:
                    client.close()
                self._log_error("device_connect_failed", "Cannot connect to device", exc)
                self._wait_backoff()
                continue
            self._backoff.reset()
            self._log("device_connected", "Device connected", logging.INFO)
            self._emit(Availability(self.spec.id, online=True))
            if dps:
                self._emit(DpUpdate(self.spec.id, MappingProxyType(dps)))
            try:
                self._serve(client)
            except Exception as exc:
                self._log_error("device_disconnected", "Device connection lost", exc)
            finally:
                client.close()
                self._emit(Availability(self.spec.id, online=False))
            self._wait_backoff()
        self._log("device_stopped", "Device worker stopped", logging.DEBUG)

    def _serve(self, client: DeviceClient) -> None:
        next_heartbeat = time.monotonic() + self._heartbeat_interval
        while not self._stop.is_set():
            self._send_commands(client)
            dps = client.receive()
            if dps:
                self._emit(DpUpdate(self.spec.id, MappingProxyType(dps)))
            if time.monotonic() >= next_heartbeat:
                client.heartbeat()
                next_heartbeat = time.monotonic() + self._heartbeat_interval

    def _send_commands(self, client: DeviceClient) -> None:
        while True:
            try:
                command = self.commands.get_nowait()
            except queue.Empty:
                return
            client.set_dps(command.dps)

    def _wait_backoff(self) -> None:
        if not self._stop.is_set():
            self._stop.wait(self._backoff.next())
        self._drop_commands()

    def _drop_commands(self) -> None:
        dropped = 0
        while True:
            try:
                self.commands.get_nowait()
            except queue.Empty:
                break
            dropped += 1
        if dropped:
            # A drop at stop is expected, so only a drop while offline is a warning.
            level = logging.DEBUG if self._stop.is_set() else logging.WARNING
            log.log(
                level,
                "Dropped %d commands while the device was offline",
                dropped,
                extra={"event": "device_commands_dropped", "device_id": self.spec.id},
            )

    def _emit(self, event: DeviceEvent) -> None:
        try:
            self._on_event(event)
        except Exception as exc:
            self._log_error("device_event_dropped", "Cannot deliver device event", exc)

    def _log(self, event: str, message: str, level: int) -> None:
        log.log(level, message, extra={"event": event, "device_id": self.spec.id})

    def _log_error(self, event: str, message: str, exc: Exception) -> None:
        # Log the code or the type only; exception text from tinytuya can hold payload bytes.
        reason = str(exc) if isinstance(exc, DeviceError) else type(exc).__name__
        log.warning(
            "%s: %s",
            message,
            reason,
            extra={"event": event, "device_id": self.spec.id, "error": reason},
        )
