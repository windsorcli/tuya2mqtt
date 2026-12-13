"""Find a device again after its IP changes.

`Rediscovery.locate(spec)` blocks the calling worker thread while the bridge probes
the configured subnets on TCP 6668. A probe opens at most `MAX_CONNECTIONS` connections
at a time, each with a `CONNECT_TIMEOUT` limit, and skips each address that already has a
device session. For each address that accepts, the probe starts a session with the local
key of each waiting device, one at a time. The session proves the key: protocol 3.4 and 3.5
check the HMAC of the key negotiation, and protocol 3.3 needs a status reply that decrypts
to JSON. The probe closes each session at once.

One probe runs at a time. A device that asks during a probe waits for the next probe, and
all devices that wait share it. After a probe that finds nothing, the device gets no new
probe for `RETRY_DELAY` seconds. The new address stays in memory. No log line holds a key.
"""

import ipaddress
import logging
import socket
import threading
import time
from collections.abc import Callable, Iterable, Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from typing import Final

from tuya2mqtt.devices import TUYA_PORT, DeviceClient, DeviceSpec

log = logging.getLogger(__name__)

MAX_ADDRESSES: Final = 1024
MAX_CONNECTIONS: Final = 16
CONNECT_TIMEOUT: Final = 2.0
RETRY_DELAY: Final = 600.0
MIN_VERSION: Final = "3.3"


def address_count(subnets: Iterable[ipaddress.IPv4Network]) -> int:
    """Return the number of addresses in `subnets`."""
    return sum(net.num_addresses for net in subnets)


@dataclass
class _Waiter:
    spec: DeviceSpec
    ip: str | None = None
    done: bool = False


class Rediscovery:
    """Probe subnets for the new address of a device."""

    def __init__(
        self,
        subnets: Iterable[ipaddress.IPv4Network],
        client_factory: Callable[[DeviceSpec], DeviceClient],
        in_use: Callable[[], Iterable[str]] = tuple,
        *,
        port: int = TUYA_PORT,
        connect_timeout: float = CONNECT_TIMEOUT,
        retry_delay: float = RETRY_DELAY,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        """Set the subnets and the factory that makes the verifying clients.

        `in_use()` returns the addresses where the bridge already has a session.
        """
        self._subnets = tuple(subnets)
        if address_count(self._subnets) > MAX_ADDRESSES:
            raise ValueError(f"the subnets have more than {MAX_ADDRESSES} addresses")
        self._factory = client_factory
        self._in_use = in_use
        self._port = port
        self._connect_timeout = connect_timeout
        self._retry_delay = retry_delay
        self._clock = clock
        self._cond = threading.Condition()
        self._waiting: list[_Waiter] = []
        self._running = False
        self._next_probe: dict[str, float] = {}
        self._stop = threading.Event()

    def stop(self) -> None:
        """End the running probe and make each `locate` return None."""
        self._stop.set()
        with self._cond:
            self._cond.notify_all()

    def locate(self, spec: DeviceSpec) -> str | None:
        """Return the new address of the device, or None when no probe found it."""
        if _order(spec.version) < _order(MIN_VERSION):
            return None
        waiter = _Waiter(spec)
        with self._cond:
            if self._stop.is_set() or self._clock() < self._next_probe.get(spec.id, 0.0):
                return None
            self._waiting.append(waiter)
            while not waiter.done:
                if self._stop.is_set():
                    if waiter in self._waiting:
                        self._waiting.remove(waiter)
                    return None
                if self._running:
                    self._cond.wait()
                    continue
                self._running = True
                batch, self._waiting = self._waiting, []
                break
            else:
                return waiter.ip
        try:
            found = self._probe([w.spec for w in batch])
        finally:
            with self._cond:
                now = self._clock()
                for w in batch:
                    w.ip = found.get(w.spec.id)
                    w.done = True
                    if w.ip is None:
                        self._next_probe[w.spec.id] = now + self._retry_delay
                self._running = False
                self._cond.notify_all()
        return waiter.ip

    def _probe(self, specs: list[DeviceSpec]) -> dict[str, str]:
        skip = set(self._in_use())
        log.info(
            "Probe the subnets for %d device(s)",
            len(specs),
            extra={"event": "rediscovery_probe", "count": len(specs)},
        )
        found: dict[str, str] = {}
        for address in self._open_addresses(skip):
            for spec in specs:
                if self._stop.is_set():
                    return found
                if spec.id not in found and self._verify(spec, address):
                    found[spec.id] = address
                    break
        return found

    def _addresses(self) -> Iterator[str]:
        for net in self._subnets:
            hosts = net.hosts() if net.num_addresses > 2 else iter(net)
            yield from (str(a) for a in hosts)

    def _open_addresses(self, skip: set[str]) -> list[str]:
        candidates = [a for a in self._addresses() if a not in skip]
        with ThreadPoolExecutor(max_workers=MAX_CONNECTIONS) as pool:
            flags = pool.map(self._accepts, candidates)
        return [a for a, ok in zip(candidates, flags, strict=True) if ok]

    def _accepts(self, address: str) -> bool:
        if self._stop.is_set():
            return False
        try:
            with socket.create_connection((address, self._port), self._connect_timeout):
                return True
        except OSError:
            return False

    def _verify(self, spec: DeviceSpec, address: str) -> bool:
        client = self._factory(replace(spec, ip=address))
        try:
            client.connect()
        except Exception:
            return False
        finally:
            client.close()
        return True


def _order(version: str) -> float:
    return float(version)
