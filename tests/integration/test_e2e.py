"""Run the whole bridge against a live broker and a fake Tuya device."""

import asyncio
import functools
import subprocess
import uuid
from pathlib import Path

from test_broker import BROKER, TOPICS, endpoint, fast, observer, pytestmark, retained, run

from fakes.tuya_protocol import FakeTuyaDevice
from tuya2mqtt.config import Config, HomeAssistantSettings
from tuya2mqtt.device_worker import Backoff
from tuya2mqtt.devices import DeviceSpec, TinyTuyaClient
from tuya2mqtt.profiles import load_catalog
from tuya2mqtt.runtime import Runtime

__all__ = ["pytestmark"]

KEY = "0123456789abcdef"  # noqa: S105
COMPOSE = Path(__file__).with_name("compose.yaml")


def restart_broker() -> None:
    subprocess.run(  # noqa: S603
        ["docker", "compose", "-f", str(COMPOSE), "--profile", BROKER, "restart", BROKER],  # noqa: S607
        check=True,
        capture_output=True,
        timeout=120,
    )


async def until(predicate: object, timeout: float = 20) -> None:
    async with asyncio.timeout(timeout):
        while not predicate():  # type: ignore[operator]
            await asyncio.sleep(0.05)


def test_bridge_end_to_end(tmp_path: Path) -> None:
    device_id = f"e2e{uuid.uuid4().hex[:8]}"
    spec = DeviceSpec(device_id, "Hall switch", KEY, "127.0.0.1", "3.4", category="kg")
    state = TOPICS.state(device_id, "switch")
    command = TOPICS.command(device_id, "switch")
    availability = TOPICS.availability(device_id)

    def commands(rt: Runtime, result: str) -> float:
        return rt.registry.value(
            "tuya2mqtt_commands_total", device_id=device_id, device_name=spec.name, result=result
        )

    async def scenario(fake: FakeTuyaDevice) -> None:
        cfg = Config(
            mqtt=endpoint("password", tmp_path),
            devices_file=tmp_path / "devices.json",
            homeassistant=HomeAssistantSettings(enabled=True),
        )
        rt = Runtime(
            cfg,
            (spec,),
            load_catalog(),
            version="0.0.0",
            client_factory=functools.partial(TinyTuyaClient, port=fake.port),
            heartbeat_path=tmp_path / "heartbeat.json",
            tick=0.2,
            mqtt_backoff=fast(),
            worker_backoff=lambda: Backoff(0.1, 0.5),
        )
        stop = asyncio.Event()
        task: asyncio.Task[None] | None = None
        try:
            async with observer() as obs:
                task = asyncio.create_task(rt.run(stop))
                await obs.wait_for(state, b"OFF")
                await obs.wait_for(availability, b"online")
                await obs.client.publish(command, b"ON", qos=1)
                await obs.wait_for(state, b"ON")
            assert fake.controls == [{"1": True}]
            assert commands(rt, "accepted") == 1

            if BROKER == "mosquitto":
                # Watch during the restart: the bridge can reconnect before the command returns.
                restart = asyncio.create_task(asyncio.to_thread(restart_broker))
                await until(lambda: not rt.bridge.connected)
                await restart
                await until(lambda: rt.bridge.connected)
            assert await retained(state) == b"ON"
            assert await retained(availability) == b"online"

            fake.online = False
            fake.drop()
            async with observer() as obs:
                await obs.wait_for(availability, b"offline")
                await obs.client.publish(command, b"OFF", qos=1)
                await until(lambda: commands(rt, "offline") == 1)
                await obs.client.publish(command, b"DIM", qos=1)
                await until(lambda: commands(rt, "rejected") == 1)
            assert await retained(state) == b"ON"
        finally:
            stop.set()
            if task is not None:
                await task
        async with observer() as obs:
            await obs.clear(state, availability, TOPICS.discovery("switch", device_id, "switch"))

    with FakeTuyaDevice(device_id, KEY, "3.4", {"1": False}) as fake:
        run(scenario(fake))
