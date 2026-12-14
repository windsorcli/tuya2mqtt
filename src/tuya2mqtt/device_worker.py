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

Optional keywords:

- `force_dps` lists DPs that a DP query does not return, for example
  power DPs. After each connect and each `force_interval` seconds, the
  worker asks a client that implements `UpdatesDps` to report them.
- `on_connect_failed(ConnectFailed)` gets each failed connect attempt
  with the error code, for example for a metric label. Code 914 is a
  rejected session: a wrong key or version, or another client that
  holds the one LAN session of the device. The worker logs it as
  `device_session_rejected` with a hint.
- `locate(spec)` returns a new IP address for the device, or None. After
  `LOCATE_AFTER_FAILURES` failed connects in a row, the worker calls it
  from its own thread. When it returns a new address, the worker emits
  `Moved`, connects to that address at once, and keeps it in memory only.

`stop()` interrupts a client that implements `Interruptible`, so a slow
connect does not delay it. `submit()` wakes a client that implements
`Wakeable`, so a command does not wait for the end of a `receive`.

`Availability(online=True)` follows each connect, and
`Availability(online=False)` follows each disconnect, also at stop. A
connect after the first is a reconnect. The first `DpUpdate` after a
connect has only the DPs that the device reported.
"""

import logging
import queue
import random
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from types import MappingProxyType
from typing import Any

from tuya2mqtt.devices import (
    DeviceClient,
    DeviceError,
    DeviceSpec,
    Interruptible,
    UpdatesDps,
    Wakeable,
)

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


@dataclass(frozen=True)
class ConnectFailed:
    """A failed connect attempt. `code` is the `DeviceError` code, or "exception"."""

    device_id: str
    code: str


@dataclass(frozen=True)
class Moved:
    """A device that answers at a new IP address."""

    device_id: str
    old_ip: str
    new_ip: str


DeviceEvent = DpUpdate | Availability | Moved

_SESSION_REJECTED = "914"
LOCATE_AFTER_FAILURES = 3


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
        force_dps: Sequence[str] = (),
        force_interval: float = 30.0,
        on_connect_failed: Callable[[ConnectFailed], object] | None = None,
        locate: Callable[[DeviceSpec], str | None] | None = None,
    ) -> None:
        """Prepare the worker thread. Call `start` to run it."""
        self.spec = spec
        self.commands: queue.Queue[SetDps] = queue.Queue(maxsize=COMMAND_QUEUE_SIZE)
        self._client_factory = client_factory
        self._on_event = on_event
        self._heartbeat_interval = heartbeat_interval
        self._backoff = backoff or Backoff()
        self._force_dps = tuple(force_dps)
        self._force_interval = force_interval
        self._on_connect_failed = on_connect_failed
        self._locate = locate
        self._failures = 0
        self._client: DeviceClient | None = None
        self._client_lock = threading.Lock()
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name=f"device-{spec.id}", daemon=True)

    def start(self) -> None:
        """Start the worker thread."""
        self._thread.start()

    def stop(self, timeout: float | None = None) -> bool:
        """Ask the thread to stop. Return True when it stopped within `timeout`."""
        with self._client_lock:
            self._stop.set()
            client: object = self._client
        if isinstance(client, Interruptible):
            client.interrupt()
        if self._thread.is_alive():
            self._thread.join(timeout)
        return not self._thread.is_alive()

    def submit(self, dps: Mapping[str, Any]) -> None:
        """Queue new DP values. Raise `queue.Full` when the queue is full."""
        self.commands.put_nowait(SetDps(MappingProxyType(dict(dps))))
        with self._client_lock:
            client: object = self._client
        if isinstance(client, Wakeable):
            client.wake()

    def _run(self) -> None:
        while not self._stop.is_set():
            client: DeviceClient | None = None
            try:
                client = self._client_factory(self.spec)
                with self._client_lock:
                    self._client = client
                    stopped = self._stop.is_set()
                if stopped:
                    client.close()
                    break
                dps = client.connect()
            except Exception as exc:
                if client is not None:
                    client.close()
                if not self._stop.is_set():
                    self._connect_failed(exc)
                    if self._relocate():
                        continue
                self._wait_backoff()
                continue
            self._failures = 0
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
        with self._client_lock:
            self._client = None
        self._log("device_stopped", "Device worker stopped", logging.DEBUG)

    def _serve(self, client: DeviceClient) -> None:
        next_heartbeat = time.monotonic() + self._heartbeat_interval
        updater: object = client
        force = self._force_dps if isinstance(updater, UpdatesDps) else ()
        next_force = time.monotonic()
        while not self._stop.is_set():
            self._send_commands(client)
            if force and isinstance(updater, UpdatesDps) and time.monotonic() >= next_force:
                updater.update_dps(force)
                next_force = time.monotonic() + self._force_interval
            dps = client.receive()
            if dps:
                self._emit(DpUpdate(self.spec.id, MappingProxyType(dps)))
            if time.monotonic() >= next_heartbeat:
                client.heartbeat()
                next_heartbeat = time.monotonic() + self._heartbeat_interval

    def _connect_failed(self, exc: Exception) -> None:
        code = exc.code if isinstance(exc, DeviceError) else "exception"
        if code == _SESSION_REJECTED:
            self._log_error(
                "device_session_rejected",
                "Device rejected the session. Check the local key and the version, "
                "or close the other client and power-cycle the device",
                exc,
            )
        else:
            self._log_error("device_connect_failed", "Cannot connect to device", exc)
        if self._on_connect_failed is not None:
            try:
                self._on_connect_failed(ConnectFailed(self.spec.id, code))
            except Exception as callback_exc:
                self._log_error(
                    "device_event_dropped", "Cannot deliver connect failure", callback_exc
                )

    def _relocate(self) -> bool:
        """Ask `locate` for a new address after repeated failures. Return True on a move."""
        self._failures += 1
        if self._locate is None or self._failures < LOCATE_AFTER_FAILURES:
            return False
        try:
            new_ip = self._locate(self.spec)
        except Exception as exc:
            self._log_error("device_locate_failed", "Cannot look for the device", exc)
            return False
        old_ip = self.spec.ip
        if new_ip is None or new_ip == old_ip or self._stop.is_set():
            return False
        self.spec = replace(self.spec, ip=new_ip)
        self._failures = 0
        self._backoff.reset()
        log.info(
            "Device moved from %s to %s",
            old_ip,
            new_ip,
            extra={"event": "device_moved", "device_id": self.spec.id},
        )
        self._emit(Moved(self.spec.id, old_ip, new_ip))
        return True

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
