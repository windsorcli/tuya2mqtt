"""The running bridge: device workers, the MQTT session, health, and metrics.

Each device has one worker thread. A worker posts its events to a queue in the event
loop. The event loop owns all state, publishes to MQTT, and sends each valid `set`
message to the worker of its device. Each `set` message gets one result in
`tuya2mqtt_commands_total`: `accepted`, `rejected`, `rate_limited`, `offline`, or `failed`.
"""

import asyncio
import contextlib
import json
import logging
import queue
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final, cast

from tuya2mqtt import discovery, health
from tuya2mqtt.config import Config
from tuya2mqtt.device_worker import (
    Availability,
    Backoff,
    ConnectFailed,
    DeviceWorker,
    DpUpdate,
    Moved,
)
from tuya2mqtt.devices import (
    DeviceClient,
    DeviceSpec,
    Interruptible,
    TinyTuyaClient,
    UpdatesDps,
)
from tuya2mqtt.metrics import MetricsServer, Registry
from tuya2mqtt.mqtt import Backoff as MqttBackoff
from tuya2mqtt.mqtt import Bridge, Command
from tuya2mqtt.profiles import Catalog, FormatError, Profile, ValidationError, select_profile
from tuya2mqtt.rediscovery import Rediscovery

log = logging.getLogger(__name__)

COMMAND_RATE: Final = 5.0
COMMAND_BURST: Final = 10
STOP_TIMEOUT: Final = 5.0
MAX_REPORTED_DPS: Final = 256

type ClientFactory = Callable[[DeviceSpec], DeviceClient]


@dataclass(frozen=True)
class CommandResult:
    """The result of one `set_dps` call in a worker thread."""

    device_id: str
    ok: bool


class TokenBucket:
    """A rate limit of `rate` tokens each second, with at most `burst` tokens."""

    def __init__(
        self, rate: float, burst: int, clock: Callable[[], float] = time.monotonic
    ) -> None:
        """Start with a full bucket."""
        self._rate = rate
        self._burst = float(burst)
        self._clock = clock
        self._tokens = float(burst)
        self._last = clock()

    def take(self) -> bool:
        """Take one token. Return False when the bucket is empty."""
        now = self._clock()
        self._tokens = min(self._burst, self._tokens + (now - self._last) * self._rate)
        self._last = now
        if self._tokens < 1:
            return False
        self._tokens -= 1
        return True


class _ReportingClient:
    """A `DeviceClient` that reports the result of each `set_dps` call."""

    def __init__(self, inner: DeviceClient, report: Callable[[bool], None]) -> None:
        self._inner = inner
        self._report = report

    def connect(self) -> dict[str, Any]:
        return self._inner.connect()

    def receive(self) -> dict[str, Any] | None:
        return self._inner.receive()

    def set_dps(self, dps: Mapping[str, Any]) -> None:
        try:
            self._inner.set_dps(dps)
        except BaseException:
            self._report(False)
            raise
        self._report(True)

    def heartbeat(self) -> None:
        self._inner.heartbeat()

    def close(self) -> None:
        self._inner.close()


class _UpdatingClient(_ReportingClient):
    def update_dps(self, dps: Sequence[str]) -> None:
        cast(UpdatesDps, self._inner).update_dps(dps)


class _InterruptibleClient(_ReportingClient):
    def interrupt(self) -> None:
        cast(Interruptible, self._inner).interrupt()


class _FullClient(_UpdatingClient, _InterruptibleClient):
    pass


def _reporting(inner: DeviceClient, report: Callable[[bool], None]) -> DeviceClient:
    """Wrap `inner` and keep the optional protocols that it implements."""
    updates, interrupts = isinstance(inner, UpdatesDps), isinstance(inner, Interruptible)
    if updates and interrupts:
        return _FullClient(inner, report)
    if updates:
        return _UpdatingClient(inner, report)
    if interrupts:
        return _InterruptibleClient(inner, report)
    return _ReportingClient(inner, report)


@dataclass
class _Device:
    spec: DeviceSpec
    profile: Profile
    ha: discovery.Device | None
    bucket: TokenBucket
    worker: DeviceWorker | None = None
    reported: dict[int, object] = field(default_factory=dict)
    online: bool = False
    connects: int = 0
    pending: int = 0
    last_seen: str | None = None
    bad_dps: set[tuple[int, str]] = field(default_factory=set)


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


class Runtime:
    """The bridge. `run(stop)` serves until `stop` is set, then shuts down cleanly."""

    def __init__(
        self,
        cfg: Config,
        devices: Iterable[DeviceSpec],
        catalog: Catalog,
        *,
        version: str,
        client_factory: ClientFactory = TinyTuyaClient,
        heartbeat_path: Path | None = None,
        tick: float = health.INTERVAL,
        mqtt_backoff: MqttBackoff | None = None,
        worker_backoff: Callable[[], Backoff] | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        """Select the profile of each device. `run()` starts the threads and the session."""
        self._cfg = cfg
        self._catalog = catalog
        self._version = version
        self._client_factory = client_factory
        self._heartbeat_path = heartbeat_path or health.default_path()
        self._tick = tick
        self._worker_backoff = worker_backoff
        self.registry = Registry(version)
        self._discovery = discovery.Settings(
            base_topic=cfg.base_topic,
            discovery_topic=cfg.homeassistant.discovery_topic,
            bridge_version=version,
        )
        self.bridge = Bridge(
            cfg.mqtt,
            cfg.topics,
            homeassistant=cfg.homeassistant.enabled,
            on_homeassistant_online=self._publish_discovery,
            on_connection=self._on_mqtt,
            backoff=mqtt_backoff,
        )
        self._devices: dict[str, _Device] = {}
        for spec in devices:
            self.registry.add_device(spec.id, spec.name)
            self._devices[spec.id] = _Device(
                spec=spec,
                profile=self._select(spec, {}),
                ha=self._ha_device(spec),
                bucket=TokenBucket(COMMAND_RATE, COMMAND_BURST, clock),
            )
        self._rediscovery = (
            Rediscovery(cfg.discovery.subnets, client_factory, self._addresses_in_use)
            if cfg.discovery.subnets
            else None
        )
        self._events: asyncio.Queue[object] = asyncio.Queue()
        self._devices_dirty = False
        self.metrics_server: MetricsServer | None = None

    def _addresses_in_use(self) -> list[str]:
        # Read from a probe thread; a stale value only costs one extra connect.
        return [d.spec.ip for d in list(self._devices.values()) if d.online]

    async def run(self, stop: asyncio.Event) -> None:
        """Serve until `stop` is set or the MQTT session ends with an error."""
        loop = asyncio.get_running_loop()

        def post(event: object) -> None:
            loop.call_soon_threadsafe(self._events.put_nowait, event)

        self._publish_start()
        if self._cfg.metrics.enabled:
            self.metrics_server = MetricsServer(self.registry, self._cfg.metrics.port)
            self.metrics_server.start()
        for dev in self._devices.values():
            dev.worker = self._worker(dev.spec, post)
            dev.worker.start()
        bridge_task = asyncio.create_task(self.bridge.run(), name="mqtt")
        helpers = [
            asyncio.create_task(self._read_events(), name="events"),
            asyncio.create_task(self._read_commands(), name="commands"),
            asyncio.create_task(self._heartbeat(), name="heartbeat"),
        ]
        stopped = asyncio.create_task(stop.wait(), name="stop")
        try:
            await asyncio.wait({bridge_task, stopped}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            stopped.cancel()
            await self._shutdown(bridge_task, helpers)

    def _worker(self, spec: DeviceSpec, post: Callable[[object], object]) -> DeviceWorker:
        def report(ok: bool) -> None:
            with contextlib.suppress(RuntimeError):
                post(CommandResult(spec.id, ok))

        def factory(s: DeviceSpec) -> DeviceClient:
            return _reporting(self._client_factory(s), report)

        backoff = self._worker_backoff() if self._worker_backoff else None
        forced = sorted(self._devices[spec.id].profile.forced_dps)
        return DeviceWorker(
            spec,
            factory,
            post,
            backoff=backoff,
            force_dps=[str(dp) for dp in forced],
            on_connect_failed=post,
            locate=self._rediscovery.locate if self._rediscovery else None,
        )

    async def _shutdown(
        self, bridge_task: asyncio.Task[None], helpers: list[asyncio.Task[None]]
    ) -> None:
        if self._rediscovery is not None:
            self._rediscovery.stop()
        workers = [d.worker for d in self._devices.values() if d.worker is not None]
        for worker in workers:
            worker.stop(0)
        await asyncio.gather(*(asyncio.to_thread(w.stop, STOP_TIMEOUT) for w in workers))
        await asyncio.sleep(0)
        self._drain_events()
        for task in helpers:
            task.cancel()
        await asyncio.gather(*helpers, return_exceptions=True)
        self._publish_devices()
        self.bridge.stop()
        try:
            async with asyncio.timeout(STOP_TIMEOUT * 3):
                await bridge_task
        except TimeoutError:
            log.warning("MQTT session did not stop in time", extra={"event": "mqtt_disconnect"})
        if self.metrics_server is not None:
            self.metrics_server.stop()
        health.remove(self._heartbeat_path)
        log.info("Bridge stopped", extra={"event": "bridge_stopped"})

    def _select(self, spec: DeviceSpec, reported: Mapping[int, object]) -> Profile:
        return select_profile(
            self._catalog,
            device_id=spec.id,
            product_id=spec.product_id,
            category=spec.category,
            mapping=spec.mapping,
            reported=reported or None,
        )

    def _ha_device(self, spec: DeviceSpec) -> discovery.Device | None:
        if not self._cfg.homeassistant.enabled:
            return None
        try:
            return discovery.Device(spec.id, spec.name, spec.product_id)
        except ValueError:
            log.warning(
                "Device ID cannot be used in Home Assistant discovery; the device has no entities",
                extra={"event": "discovery_skipped", "device_id": spec.id},
            )
            return None

    def _publish_start(self) -> None:
        for dev in self._devices.values():
            self.bridge.publish_availability(dev.spec.id, False)
        self._publish_info()
        self._publish_devices()
        self._publish_discovery()
        self._write_heartbeat()

    def _publish_info(self) -> None:
        mqtt = self._cfg.mqtt
        payload = {
            discovery.INFO_VERSION_FIELD: self._version,
            "mqtt": {
                "connected": self.bridge.connected,
                "tls": mqtt.tls.enabled,
                "transport": mqtt.transport,
            },
        }
        self.bridge.publish_bridge_info(json.dumps(payload))

    def _publish_devices(self) -> None:
        f = discovery.DEVICES_FIELDS
        items = [
            {
                f["id"]: d.spec.id,
                f["name"]: d.spec.name,
                f["ip"]: d.spec.ip,
                f["version"]: d.spec.version,
                f["profile"]: d.profile.name,
                f["connected"]: d.online,
                f["last_seen"]: d.last_seen,
                f["exposes"]: discovery.exposes(d.profile),
            }
            for d in self._devices.values()
        ]
        self.bridge.publish_bridge_devices(json.dumps(items))
        self._devices_dirty = False

    def _publish_discovery(self) -> None:
        if not self._cfg.homeassistant.enabled:
            return
        self._publish_messages(discovery.bridge_messages(self._discovery))
        for dev in self._devices.values():
            if dev.ha is not None:
                messages = discovery.device_messages(self._discovery, dev.ha, dev.profile)
                self._publish_messages(messages)

    def _publish_messages(self, messages: Iterable[discovery.Message]) -> None:
        for message in messages:
            self.bridge.publish(message.topic, message.payload)

    def _on_mqtt(self, connected: bool) -> None:
        self.registry.set_mqtt_connected(connected)
        self._publish_info()
        self._write_heartbeat()

    def _write_heartbeat(self) -> None:
        try:
            health.write(self._heartbeat_path, mqtt_connected=self.bridge.connected)
        except OSError as err:
            log.warning(
                "Cannot write the heartbeat file",
                extra={"event": "heartbeat_failed", "error": type(err).__name__},
            )

    async def _heartbeat(self) -> None:
        while True:
            await asyncio.sleep(self._tick)
            if self._devices_dirty:
                self._publish_devices()
            self._write_heartbeat()

    async def _read_events(self) -> None:
        while True:
            self._handle(await self._events.get())

    def _drain_events(self) -> None:
        while not self._events.empty():
            self._handle(self._events.get_nowait())

    def _handle(self, event: object) -> None:
        try:
            match event:
                case DpUpdate():
                    self._on_dps(event)
                case Availability():
                    self._on_availability(event)
                case CommandResult():
                    self._on_result(event)
                case Moved():
                    self._on_moved(event)
                case ConnectFailed():
                    if event.device_id in self._devices:
                        self.registry.count_connect_failure(event.device_id, event.code)
        except Exception:
            log.exception("Cannot handle a device event", extra={"event": "device_event_failed"})

    def _on_dps(self, event: DpUpdate) -> None:
        dev = self._devices.get(event.device_id)
        if dev is None:
            return
        self.registry.count_dp_update(dev.spec.id)
        dev.last_seen = _now()
        self._devices_dirty = True
        changed: dict[int, object] = {}
        for key, value in event.dps.items():
            # An absent or null DP keeps its last known state.
            if not key.isdigit() or value is None:
                continue
            dp = int(key)
            if dp in dev.reported or len(dev.reported) < MAX_REPORTED_DPS:
                changed[dp] = value
        new_dps = not changed.keys() <= dev.reported.keys()
        dev.reported.update(changed)
        if new_dps and self._reselect(dev):
            changed = dev.reported
        for dp, value in changed.items():
            self._publish_dp(dev, dp, value)

    def _reselect(self, dev: _Device) -> bool:
        """Select the profile again with the reported DPs. Return True when it changed."""
        profile = self._select(dev.spec, dev.reported)
        if profile == dev.profile:
            return False
        old, dev.profile = dev.profile, profile
        log.info(
            "Device uses the profile %s from %s",
            profile.name,
            profile.source,
            extra={"event": "device_profile", "device_id": dev.spec.id},
        )
        if dev.ha is not None:
            self._publish_messages(discovery.stale_removals(self._discovery, dev.ha, old, profile))
            self._publish_messages(discovery.device_messages(self._discovery, dev.ha, profile))
        self._publish_devices()
        return True

    def _publish_dp(self, dev: _Device, dp: int, value: object) -> None:
        for entity in dev.profile.entities_for_dp(dp):
            try:
                text = entity.format(value)
            except FormatError as err:
                if (dp, entity.key) not in dev.bad_dps:
                    dev.bad_dps.add((dp, entity.key))
                    log.warning(
                        "Dropped the value of DP %d (%s): %s",
                        dp,
                        entity.key,
                        err,
                        extra={"event": "state_dropped", "device_id": dev.spec.id},
                    )
                continue
            dev.bad_dps.discard((dp, entity.key))
            self.bridge.publish_state(dev.spec.id, entity.key, text)

    def _on_availability(self, event: Availability) -> None:
        dev = self._devices.get(event.device_id)
        if dev is None:
            return
        dev.online = event.online
        self.registry.set_device_connected(dev.spec.id, event.online)
        if event.online:
            dev.connects += 1
            if dev.connects > 1:
                self.registry.count_reconnect(dev.spec.id)
        elif dev.pending:
            for _ in range(dev.pending):
                self.registry.count_command(dev.spec.id, "offline")
            log.warning(
                "Dropped %d commands: the device went offline",
                dev.pending,
                extra={"event": "command_dropped", "device_id": dev.spec.id},
            )
            dev.pending = 0
        self.bridge.publish_availability(dev.spec.id, event.online)
        self._publish_devices()

    def _on_moved(self, event: Moved) -> None:
        dev = self._devices.get(event.device_id)
        if dev is not None:
            dev.spec = replace(dev.spec, ip=event.new_ip)
            self._publish_devices()

    def _on_result(self, event: CommandResult) -> None:
        dev = self._devices.get(event.device_id)
        if dev is None:
            return
        dev.pending = max(0, dev.pending - 1)
        self.registry.count_command(dev.spec.id, "accepted" if event.ok else "failed")
        if not event.ok:
            log.warning(
                "The device did not take a command",
                extra={"event": "command_failed", "device_id": dev.spec.id},
            )

    async def _read_commands(self) -> None:
        async for command in self.bridge.commands():
            self.handle_command(command)

    def handle_command(self, command: Command) -> str | None:
        """Send a valid `set` message to its device. Return the result, or None for no device."""
        dev = self._devices.get(command.device_id)
        if dev is None:
            log.warning(
                "Dropped a set message for an unknown device",
                extra={"event": "command_dropped", "device_id": command.device_id},
            )
            return None
        result = self._submit(dev, command)
        if result != "pending":
            self.registry.count_command(dev.spec.id, result)
            log.warning(
                "Dropped a set message for %s: %s",
                command.key,
                result,
                extra={"event": "command_dropped", "device_id": dev.spec.id},
            )
        return result

    def _submit(self, dev: _Device, command: Command) -> str:
        entity = dev.profile.entity(command.key)
        if entity is None:
            return "rejected"
        try:
            value = entity.validate(command.value)
        except ValidationError:
            return "rejected"
        if not dev.online or dev.worker is None:
            return "offline"
        if not dev.bucket.take():
            return "rate_limited"
        dps = {str(entity.dp): value}
        light = next((x for x in dev.profile.lights if x.brightness is entity), None)
        if light is not None and isinstance(value, int) and value >= 1:
            dps[str(light.switch.dp)] = True
        try:
            dev.worker.submit(dps)
        except queue.Full:
            return "rate_limited"
        dev.pending += 1
        return "pending"
