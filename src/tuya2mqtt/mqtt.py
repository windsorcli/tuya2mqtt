"""The broker connection: connect, reconnect, publish retained topics, read commands."""

import asyncio
import contextlib
import logging
import secrets
import ssl
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

import aiomqtt
from paho.mqtt.subscribeoptions import SubscribeOptions

from tuya2mqtt.topics import PayloadError, Topics, decode_payload

log = logging.getLogger(__name__)

QOS = 1
COMMAND_QUEUE_SIZE = 256
DRAIN_TIMEOUT = 5.0


@dataclass(frozen=True)
class TlsSettings:
    """The `mqtt.tls.*` settings of the config file."""

    enabled: bool = True
    ca_file: Path | None = None
    cert_file: Path | None = None
    key_file: Path | None = None

    def __post_init__(self) -> None:
        """Reject a certificate without its key, and TLS files with TLS off."""
        if (self.cert_file is None) != (self.key_file is None):
            raise ValueError("mqtt.tls.cert_file and mqtt.tls.key_file must be set together")
        if not self.enabled and (self.ca_file or self.cert_file):
            raise ValueError("mqtt.tls files need mqtt.tls.enabled: true")


@dataclass(frozen=True)
class MqttSettings:
    """The `mqtt.*` settings of the config file."""

    host: str
    port: int | None = None
    transport: Literal["tcp", "websockets"] = "tcp"
    ws_path: str = "/mqtt"
    user: str | None = None
    password_file: Path | None = None
    client_id: str = "tuya2mqtt"
    tls: TlsSettings = field(default_factory=TlsSettings)
    keepalive: int = 60

    def __post_init__(self) -> None:
        """Reject settings that cannot make a connection."""
        if not self.host:
            raise ValueError("mqtt.host is required")
        if self.port is not None and not 0 < self.port < 65536:
            raise ValueError("mqtt.port must be 1 to 65535")
        if self.transport not in ("tcp", "websockets"):
            raise ValueError("mqtt.transport must be tcp or websockets")
        if not self.ws_path.startswith("/"):
            raise ValueError("mqtt.ws_path must start with /")
        if not self.client_id:
            raise ValueError("mqtt.client_id must not be empty")
        if (self.user is None) != (self.password_file is None):
            raise ValueError("mqtt.user and mqtt.password_file must be set together")
        if self.user is None and self.tls.cert_file is None:
            raise ValueError(
                "mqtt.user and mqtt.password_file are required without a client certificate"
            )

    @property
    def effective_port(self) -> int:
        """The `port` setting, or 8883 with TLS and 1883 without TLS."""
        if self.port is not None:
            return self.port
        return 8883 if self.tls.enabled else 1883


@dataclass(frozen=True)
class Command:
    """A `set` message that passed the topic and payload checks."""

    device_id: str
    key: str
    value: str


class CredentialError(Exception):
    """The password file or a TLS file cannot be used."""


class Backoff:
    """Exponential backoff with jitter, between `minimum` and `maximum` seconds."""

    def __init__(self, minimum: float = 1.0, maximum: float = 60.0) -> None:
        """Start at the first attempt."""
        self._minimum = minimum
        self._maximum = maximum
        self._attempt = 0
        self._random = secrets.SystemRandom()

    def reset(self) -> None:
        """Go back to the first attempt after a successful connect."""
        self._attempt = 0

    def next(self) -> float:
        """Return the delay before the next attempt, and count the attempt."""
        ceiling = min(self._maximum, self._minimum * 2 ** min(self._attempt, 16))
        self._attempt += 1
        return self._random.uniform(self._minimum, ceiling)


def read_password(path: Path) -> str:
    """Return the password or JWT in `path`, without a trailing line break."""
    try:
        password = path.read_text(encoding="utf-8").rstrip("\r\n")
    except (OSError, UnicodeDecodeError) as err:
        raise CredentialError(
            f"cannot read the password file {path}: {type(err).__name__}"
        ) from None
    if not password:
        raise CredentialError(f"the password file {path} is empty")
    return password


def tls_context(settings: TlsSettings) -> ssl.SSLContext:
    """Return a client context that verifies the broker certificate and host name."""
    try:
        context = ssl.create_default_context(
            cafile=str(settings.ca_file) if settings.ca_file else None
        )
        if settings.cert_file and settings.key_file:
            context.load_cert_chain(settings.cert_file, settings.key_file)
    except OSError as err:
        raise CredentialError(f"cannot load the TLS files: {err}") from None
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    return context


class Bridge:
    """The MQTT session of the bridge.

    `run()` connects, and connects again with backoff until `stop()`. The publish
    methods queue a retained message and return at once. The queue keeps the last
    payload of each topic, and sends it when the session is up. After each connect the
    bridge publishes the last payload of every topic again, because a broker restart
    can lose retained messages. Call the methods from the event loop thread only.
    """

    def __init__(
        self,
        settings: MqttSettings,
        topics: Topics,
        *,
        homeassistant: bool = False,
        on_homeassistant_online: Callable[[], None] | None = None,
        on_connection: Callable[[bool], None] | None = None,
        backoff: Backoff | None = None,
    ) -> None:
        """Make a bridge. `run()` connects it."""
        self._settings = settings
        self._topics = topics
        self._homeassistant = homeassistant
        self._on_homeassistant_online = on_homeassistant_online
        self._on_connection = on_connection
        self._backoff = backoff or Backoff()
        self._outbox: dict[str, bytes] = {}
        self._retained: dict[str, bytes] = {}
        self._outbox_ready = asyncio.Event()
        self._commands: asyncio.Queue[Command] = asyncio.Queue(COMMAND_QUEUE_SIZE)
        self._connected = asyncio.Event()
        self._stopping = asyncio.Event()

    @property
    def topics(self) -> Topics:
        """The topic layout of the bridge."""
        return self._topics

    @property
    def connected(self) -> bool:
        """True while a session with the broker is up."""
        return self._connected.is_set()

    async def wait_connected(self) -> None:
        """Wait until a session with the broker is up."""
        await self._connected.wait()

    def publish_state(self, device_id: str, key: str, value: str) -> None:
        """Queue the retained state of one entity."""
        self._queue(self._topics.state(device_id, key), value)

    def publish_availability(self, device_id: str, online: bool) -> None:
        """Queue the retained availability of one device."""
        self._queue(self._topics.availability(device_id), "online" if online else "offline")

    def publish_bridge_info(self, payload: str) -> None:
        """Queue the retained bridge info JSON."""
        self._queue(self._topics.bridge_info, payload)

    def publish_bridge_devices(self, payload: str) -> None:
        """Queue the retained device list JSON."""
        self._queue(self._topics.bridge_devices, payload)

    def publish_discovery(self, component: str, device_id: str, key: str, payload: str) -> None:
        """Queue a retained discovery message. An empty payload removes the entity."""
        self._queue(self._topics.discovery(component, device_id, key), payload)

    def publish(self, topic: str, payload: str) -> None:
        """Queue a retained message on a topic that the caller built from `topics`."""
        self._queue(topic, payload)

    async def commands(self) -> AsyncIterator[Command]:
        """Yield each valid `set` message. The iterator does not end."""
        while True:
            yield await self._commands.get()

    def stop(self) -> None:
        """Make `run()` publish `offline`, disconnect cleanly, and return."""
        self._stopping.set()

    async def run(self) -> None:
        """Connect, serve, and reconnect with backoff until `stop()`."""
        while not self._stopping.is_set():
            try:
                await self._session()
            except (aiomqtt.MqttError, CredentialError, OSError) as err:
                log.warning("MQTT session failed: %s", err, extra={"event": "mqtt_disconnect"})
            if self._stopping.is_set():
                return
            delay = self._backoff.next()
            log.info("MQTT connect in %.1f s", delay, extra={"event": "mqtt_backoff"})
            with contextlib.suppress(TimeoutError):
                async with asyncio.timeout(delay):
                    await self._stopping.wait()

    def _queue(self, topic: str, payload: str) -> None:
        data = payload.encode("utf-8")
        self._outbox.pop(topic, None)
        self._outbox[topic] = data
        if data:
            self._retained[topic] = data
        else:
            self._retained.pop(topic, None)
        self._outbox_ready.set()

    def _replay(self) -> None:
        """Queue the last payload of each topic, so a broker that lost them gets them back."""
        for topic, data in self._retained.items():
            self._outbox.setdefault(topic, data)
        if self._outbox:
            self._outbox_ready.set()

    def _notify(self, connected: bool) -> None:
        if self._on_connection is not None:
            self._on_connection(connected)

    def _client_args(self) -> dict[str, Any]:
        """Read the credential files again and return the arguments of the client."""
        s = self._settings
        args: dict[str, Any] = {
            "hostname": s.host,
            "port": s.effective_port,
            "identifier": s.client_id,
            "protocol": aiomqtt.ProtocolVersion.V5,
            "transport": s.transport,
            "keepalive": s.keepalive,
            "clean_start": True,
            "max_queued_incoming_messages": COMMAND_QUEUE_SIZE,
            "will": aiomqtt.Will(self._topics.bridge_state, b"offline", qos=QOS, retain=True),
        }
        if s.transport == "websockets":
            args["websocket_path"] = s.ws_path
        if s.user is not None and s.password_file is not None:
            args["username"] = s.user
            args["password"] = read_password(s.password_file)
        if s.tls.enabled:
            args["tls_context"] = tls_context(s.tls)
        return args

    async def _session(self) -> None:
        args = await asyncio.to_thread(self._client_args)
        if not self._settings.tls.enabled:
            log.warning(
                "TLS is off: the MQTT password and all messages go in plaintext",
                extra={"event": "mqtt_plaintext"},
            )
        async with aiomqtt.Client(**args) as client:
            await client.publish(self._topics.bridge_state, b"online", qos=QOS, retain=True)
            no_retained = SubscribeOptions(
                qos=QOS, retainHandling=SubscribeOptions.RETAIN_DO_NOT_SEND
            )
            await client.subscribe(self._topics.set_filter, options=no_retained)
            if self._homeassistant:
                await client.subscribe(self._topics.status_topic, qos=QOS)
            self._replay()
            self._connected.set()
            self._notify(True)
            self._backoff.reset()
            log.info(
                "MQTT connected to %s:%d",
                self._settings.host,
                self._settings.effective_port,
                extra={"event": "mqtt_connect"},
            )
            try:
                stopped = await self._serve(client)
            finally:
                self._connected.clear()
                self._notify(False)
            if stopped:
                await self._shutdown(client)

    async def _shutdown(self, client: aiomqtt.Client) -> None:
        """Flush the outbox and publish `offline`. On failure the broker sends the will."""
        try:
            async with asyncio.timeout(DRAIN_TIMEOUT):
                await self._drain(client)
                await client.publish(self._topics.bridge_state, b"offline", qos=QOS, retain=True)
        except (TimeoutError, aiomqtt.MqttError) as err:
            log.info("MQTT shutdown incomplete: %s", err, extra={"event": "mqtt_disconnect"})

    async def _serve(self, client: aiomqtt.Client) -> bool:
        """Read and write until the session fails or `stop()`. Return True on `stop()`."""
        tasks = {
            asyncio.create_task(self._read(client)),
            asyncio.create_task(self._write(client)),
        }
        stop = asyncio.create_task(self._stopping.wait())
        try:
            done, _ = await asyncio.wait({*tasks, stop}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for task in (*tasks, stop):
                task.cancel()
            await asyncio.gather(*tasks, stop, return_exceptions=True)
        for task in done & tasks:
            task.result()
        return stop in done

    async def _write(self, client: aiomqtt.Client) -> None:
        while True:
            if not self._outbox:
                self._outbox_ready.clear()
                await self._outbox_ready.wait()
                continue
            await self._publish_next(client)

    async def _drain(self, client: aiomqtt.Client) -> None:
        while self._outbox:
            await self._publish_next(client)

    async def _publish_next(self, client: aiomqtt.Client) -> None:
        topic = next(iter(self._outbox))
        payload = self._outbox.pop(topic)
        try:
            await client.publish(topic, payload, qos=QOS, retain=True)
        except BaseException:
            # A newer payload for the topic wins over the one that failed.
            self._outbox.setdefault(topic, payload)
            raise

    async def _read(self, client: aiomqtt.Client) -> None:
        async for message in client.messages:
            self._dispatch(message)

    def _dispatch(self, message: aiomqtt.Message) -> None:
        topic = message.topic.value
        if self._homeassistant and topic == self._topics.status_topic:
            if message.payload == b"online" and self._on_homeassistant_online:
                self._on_homeassistant_online()
            return
        try:
            if message.retain:
                raise PayloadError("a command must not be retained")
            if not isinstance(message.payload, bytes):
                raise PayloadError("payload is not bytes")
            device_id, key = self._topics.parse_command_topic(topic)
            command = Command(device_id, key, decode_payload(message.payload))
        except PayloadError as err:
            log.warning("dropped a set message: %s", err, extra={"event": "command_dropped"})
            return
        try:
            self._commands.put_nowait(command)
        except asyncio.QueueFull:
            log.warning(
                "dropped a set message: the command queue is full",
                extra={"event": "command_dropped", "device_id": device_id},
            )
