"""Run the bridge against a live broker that `compose.yaml` starts."""

import asyncio
import base64
import contextlib
import hashlib
import hmac
import json
import os
import socket
import time
import uuid
from collections.abc import AsyncIterator, Coroutine
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import aiomqtt
import pytest
from paho.mqtt.reasoncodes import ReasonCode

from tuya2mqtt.mqtt import Backoff, Bridge, Command, MqttSettings, TlsSettings, read_password
from tuya2mqtt.topics import Topics

BROKER = os.environ.get("TUYA2MQTT_INTEGRATION_BROKER", "")
WORK = Path(os.environ.get("TUYA2MQTT_INTEGRATION_DIR", "."))
HOST = "localhost"
ENDPOINTS = ["password", "tls", "mtls", "websockets"] + (["jwt"] if BROKER == "emqx" else [])
TOPICS = Topics()
REAL_CLIENT = aiomqtt.Client

pytestmark = pytest.mark.skipif(
    BROKER not in ("mosquitto", "emqx"),
    reason="set TUYA2MQTT_INTEGRATION_BROKER to mosquitto or emqx",
)


def run[T](coro: Coroutine[Any, Any, T]) -> T:
    return asyncio.run(asyncio.wait_for(coro, timeout=60))


def jwt(secret: str, username: str) -> str:
    def b64(data: bytes) -> str:
        return base64.urlsafe_b64encode(data).rstrip(b"=").decode()

    header = b64(json.dumps({"alg": "HS256", "typ": "JWT"}).encode())
    claims = b64(json.dumps({"username": username, "exp": int(time.time()) + 600}).encode())
    signed = f"{header}.{claims}"
    return f"{signed}.{b64(hmac.new(secret.encode(), signed.encode(), hashlib.sha256).digest())}"


def endpoint(name: str, tmp_path: Path, password_file: Path | None = None) -> MqttSettings:
    client_id = f"tuya2mqtt-{uuid.uuid4().hex[:8]}"
    login: dict[str, Any] = {
        "user": "tuya2mqtt",
        "password_file": password_file or WORK / "bridge.password",
    }
    plain = TlsSettings(enabled=False)
    if name == "password":
        return MqttSettings(HOST, 1883, client_id=client_id, tls=plain, **login)
    if name == "tls":
        tls = TlsSettings(ca_file=WORK / "ca.pem")
        return MqttSettings(HOST, 8883, client_id=client_id, tls=tls, **login)
    if name == "mtls":
        tls = TlsSettings(
            ca_file=WORK / "ca.pem", cert_file=WORK / "client.pem", key_file=WORK / "client.key"
        )
        return MqttSettings(HOST, 8884, client_id=client_id, tls=tls)
    if name == "websockets":
        port = 8083 if BROKER == "emqx" else 9001
        return MqttSettings(
            HOST, port, transport="websockets", client_id=client_id, tls=plain, **login
        )
    if name == "jwt":
        token = tmp_path / "token"
        token.write_text(jwt(read_password(WORK / "jwt.secret"), "tuya2mqtt"), encoding="utf-8")
        login["password_file"] = token
        return MqttSettings(HOST, 1884, client_id=client_id, tls=plain, **login)
    raise AssertionError(name)


def observer_client() -> aiomqtt.Client:
    return REAL_CLIENT(
        HOST,
        1883,
        username="observer",
        password=read_password(WORK / "observer.password"),
        identifier=f"observer-{uuid.uuid4().hex[:8]}",
        protocol=aiomqtt.ProtocolVersion.V5,
    )


@dataclass
class Observer:
    """Records the messages that the broker sends to a subscriber of `#`."""

    client: aiomqtt.Client
    messages: list[tuple[str, bytes, bool]] = field(default_factory=list)
    changed: asyncio.Event = field(default_factory=asyncio.Event)

    async def collect(self) -> None:
        async for m in self.client.messages:
            assert isinstance(m.payload, bytes)
            self.messages.append((m.topic.value, m.payload, m.retain))
            self.changed.set()

    async def wait_for(self, topic: str, payload: bytes, start: int = 0) -> int:
        """Return the index of the first live message after `start` with this topic and payload."""
        async with asyncio.timeout(20):
            while True:
                for i, (t, p, retained) in enumerate(self.messages[start:], start):
                    if (t, p, retained) == (topic, payload, False):
                        return i
                self.changed.clear()
                await self.changed.wait()

    async def clear(self, *topics: str) -> None:
        for topic in topics:
            await self.client.publish(topic, b"", qos=1, retain=True)


@contextlib.asynccontextmanager
async def observer() -> AsyncIterator[Observer]:
    async with observer_client() as client:
        await client.subscribe("#", qos=1)
        obs = Observer(client)
        task = asyncio.create_task(obs.collect())
        try:
            yield obs
        finally:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task


async def retained(topic: str) -> bytes:
    """Return the payload that the broker has retained on `topic`."""
    async with asyncio.timeout(10):
        while True:
            async with observer_client() as client:
                await client.subscribe(topic, qos=1)
                m = await anext(aiter(client.messages))
            # A live publish has the flag off, so subscribe again for the stored copy.
            if m.retain:
                assert isinstance(m.payload, bytes)
                return m.payload


def fast() -> Backoff:
    return Backoff(0.2, 1.0)


@pytest.mark.parametrize("name", ENDPOINTS)
def test_session(name: str, tmp_path: Path) -> None:
    async def scenario() -> None:
        device = f"dev{uuid.uuid4().hex[:8]}"
        state = TOPICS.state(device, "switch_1")
        availability = TOPICS.availability(device)
        discovery = TOPICS.discovery("switch", device, "switch_1")
        async with observer() as obs:
            bridge = Bridge(endpoint(name, tmp_path), TOPICS, backoff=fast())
            bridge.publish_state(device, "switch_1", "ON")
            bridge.publish_availability(device, True)
            bridge.publish_discovery("switch", device, "switch_1", "{}")
            task = asyncio.create_task(bridge.run())
            await obs.wait_for(TOPICS.bridge_state, b"online")
            await obs.wait_for(state, b"ON")
            await obs.wait_for(availability, b"online")
            await obs.wait_for(discovery, b"{}")
            assert await retained(state) == b"ON"
            assert await retained(TOPICS.bridge_state) == b"online"
            bridge.stop()
            await task
            await obs.wait_for(TOPICS.bridge_state, b"offline")
            assert await retained(TOPICS.bridge_state) == b"offline"
            await obs.clear(state, availability, discovery, TOPICS.bridge_state)

    run(scenario())


def test_password_file_is_read_at_each_connect(tmp_path: Path) -> None:
    async def scenario() -> None:
        password = tmp_path / "password"
        password.write_text("wrong\n", encoding="utf-8")
        bridge = Bridge(endpoint("password", tmp_path, password), TOPICS, backoff=fast())
        task = asyncio.create_task(bridge.run())
        await asyncio.sleep(2)
        assert not bridge.connected
        password.write_text((WORK / "bridge.password").read_text("utf-8"), encoding="utf-8")
        async with asyncio.timeout(15):
            await bridge.wait_connected()
        bridge.stop()
        await task

    run(scenario())


class RecordingClient(REAL_CLIENT):
    instances: list[aiomqtt.Client] = []

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        RecordingClient.instances.append(self)


def test_last_will_and_reconnect(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(aiomqtt, "Client", RecordingClient)

    async def scenario() -> None:
        async with observer() as obs:
            bridge = Bridge(endpoint("password", tmp_path), TOPICS, backoff=fast())
            task = asyncio.create_task(bridge.run())
            await bridge.wait_connected()
            start = await obs.wait_for(TOPICS.bridge_state, b"online")
            sock = RecordingClient.instances[-1]._client.socket()
            assert isinstance(sock, socket.socket)
            sock.shutdown(socket.SHUT_RDWR)
            will = await obs.wait_for(TOPICS.bridge_state, b"offline", start)
            await obs.wait_for(TOPICS.bridge_state, b"online", will)
            bridge.stop()
            await task

    run(scenario())


def test_commands_and_homeassistant_birth(tmp_path: Path) -> None:
    async def scenario() -> None:
        device = f"dev{uuid.uuid4().hex[:8]}"
        command = TOPICS.command(device, "switch_1")
        birth = asyncio.Event()
        async with observer() as obs:
            await obs.client.publish(command, b"OFF", qos=1, retain=True)
            bridge = Bridge(
                endpoint("password", tmp_path),
                TOPICS,
                homeassistant=True,
                on_homeassistant_online=birth.set,
                backoff=fast(),
            )
            task = asyncio.create_task(bridge.run())
            await bridge.wait_connected()
            await obs.client.publish(command, b"\xff", qos=1)
            await obs.client.publish(command, b"ON", qos=1)
            await obs.client.publish(TOPICS.status_topic, b"online", qos=1)
            async with asyncio.timeout(10):
                received = await anext(bridge.commands())
                await birth.wait()
            assert received == Command(device, "switch_1", "ON")
            bridge.stop()
            await task
            await obs.clear(command)

    run(scenario())


def bridge_user_client(tag: str) -> aiomqtt.Client:
    return REAL_CLIENT(
        HOST,
        1883,
        username="tuya2mqtt",
        password=read_password(WORK / "bridge.password"),
        identifier=f"deny-{tag}",
        protocol=aiomqtt.ProtocolVersion.V5,
    )


def test_broker_denies_publish_outside_the_bridge_permissions() -> None:
    async def scenario() -> None:
        tag = uuid.uuid4().hex
        marker = f"tuya2mqtt/marker{tag[:8]}"
        async with observer() as obs:
            async with bridge_user_client(tag[:8]) as client:
                for topic in (
                    "zigbee2mqtt/x",
                    TOPICS.status_topic,
                    "homeassistant/switch/other/x/config",
                ):
                    with contextlib.suppress(aiomqtt.MqttError):
                        await client.publish(topic, tag.encode(), qos=1)
                await client.publish(marker, tag.encode(), qos=1)
            await obs.wait_for(marker, tag.encode())
            leaked = [t for t, p, _ in obs.messages if p == tag.encode() and t != marker]
            assert not leaked

    run(scenario())


def test_broker_denies_read_outside_the_bridge_permissions() -> None:
    async def scenario() -> list[int]:
        tag = uuid.uuid4().hex
        marker = TOPICS.command(f"marker{tag[:8]}", "k")
        received: list[str] = []
        async with bridge_user_client(tag[:8]) as client:
            codes = await client.subscribe("#", qos=1)
            await client.subscribe(TOPICS.set_filter, qos=1)
            async with observer_client() as obs:
                for topic in ("zigbee2mqtt/x", "homeassistant/light/x/state", marker):
                    await obs.publish(topic, tag.encode(), qos=1)
            async with asyncio.timeout(10):
                async for m in client.messages:
                    received.append(m.topic.value)
                    if m.topic.value == marker:
                        break
        assert set(received) == {marker}
        return [c.value if isinstance(c, ReasonCode) else c for c in codes]

    codes = run(scenario())
    # Mosquitto grants the filter and applies the read ACL to each message.
    if BROKER == "emqx":
        assert codes
        assert all(code >= 0x80 for code in codes)
