import logging
import queue
import random
import threading
import time
from collections.abc import Callable
from typing import Any

import pytest

from fakes.fake_device import FakeClientFactory
from fakes.tuya_protocol import FakeTuyaDevice
from tuya2mqtt.device_worker import (
    COMMAND_QUEUE_SIZE,
    Availability,
    Backoff,
    ConnectFailed,
    DeviceEvent,
    DeviceWorker,
    DpUpdate,
    Moved,
)
from tuya2mqtt.devices import DeviceSpec, TinyTuyaClient

KEY = "0123456789abcdef"  # noqa: S105
DEVICE_ID = "fakedevice0001"
SPEC = DeviceSpec(DEVICE_ID, "Desk lamp", KEY, "127.0.0.1", "3.4")


class Events:
    """Thread-safe record of worker events."""

    def __init__(self) -> None:
        self.items: list[DeviceEvent] = []
        self._cond = threading.Condition()

    def __call__(self, event: DeviceEvent) -> None:
        with self._cond:
            self.items.append(event)
            self._cond.notify_all()

    def wait(self, predicate: Callable[[list[DeviceEvent]], bool], timeout: float = 5.0) -> bool:
        with self._cond:
            return self._cond.wait_for(lambda: predicate(self.items), timeout)

    def availability(self) -> list[bool]:
        with self._cond:
            return [e.online for e in self.items if isinstance(e, Availability)]

    def updates(self) -> list[dict[str, Any]]:
        with self._cond:
            return [dict(e.dps) for e in self.items if isinstance(e, DpUpdate)]


def fast_backoff() -> Backoff:
    return Backoff(0.01, 0.05, random.Random(1))  # noqa: S311


def online_count(n: int) -> Callable[[list[DeviceEvent]], bool]:
    return lambda items: sum(isinstance(e, Availability) and e.online for e in items) >= n


def has_update(dps: dict[str, Any]) -> Callable[[list[DeviceEvent]], bool]:
    return lambda items: any(isinstance(e, DpUpdate) and dict(e.dps) == dps for e in items)


@pytest.fixture
def worker_factory() -> Any:
    workers: list[DeviceWorker] = []

    def make(client_factory: Any, events: Events, **kwargs: Any) -> DeviceWorker:
        kwargs.setdefault("backoff", fast_backoff())
        worker = DeviceWorker(SPEC, client_factory, events, **kwargs)
        workers.append(worker)
        worker.start()
        return worker

    yield make
    for worker in workers:
        assert worker.stop(5)


def test_backoff_grows_to_the_maximum_with_jitter() -> None:
    backoff = Backoff(1, 60, random.Random(7))  # noqa: S311
    delays = [backoff.next() for _ in range(40)]
    assert all(1 <= d <= 60 for d in delays)
    assert delays[0] == 1
    assert max(delays[10:]) > 30
    backoff.reset()
    assert backoff.next() == 1


def test_backoff_rejects_bad_bounds() -> None:
    with pytest.raises(ValueError, match="minimum"):
        Backoff(0, 1)
    with pytest.raises(ValueError, match="minimum"):
        Backoff(2, 1)


def test_worker_reports_online_and_initial_dps(worker_factory: Any) -> None:
    events = Events()
    worker_factory(FakeClientFactory({"1": True}), events)
    assert events.wait(has_update({"1": True}))
    assert events.items[0] == Availability(DEVICE_ID, online=True)


def test_worker_retries_until_connect_succeeds(worker_factory: Any) -> None:
    events, factory = Events(), FakeClientFactory({"1": True}, connect_failures=3)
    worker_factory(factory, events)
    assert events.wait(online_count(1))
    assert len(factory.clients) == 4
    assert all(c.closed for c in factory.clients[:3])
    assert events.availability() == [True]


def test_worker_reconnects_after_a_drop(worker_factory: Any) -> None:
    events, factory = Events(), FakeClientFactory({"1": True})
    worker_factory(factory, events)
    assert events.wait(online_count(1))
    factory.drop()
    assert events.wait(online_count(2))
    assert events.availability()[:3] == [True, False, True]
    assert factory.clients[0].closed


def test_worker_forwards_updates_and_commands(worker_factory: Any) -> None:
    events, factory = Events(), FakeClientFactory()
    worker = worker_factory(factory, events)
    assert events.wait(online_count(1))
    factory.incoming.put({"2": 5})
    assert events.wait(has_update({"2": 5}))
    worker.submit({"1": False})
    deadline = time.monotonic() + 5
    while not factory.sent and time.monotonic() < deadline:
        time.sleep(0.01)
    assert factory.sent == [{"1": False}]


def test_worker_sends_heartbeats(worker_factory: Any) -> None:
    events, factory = Events(), FakeClientFactory()
    worker_factory(factory, events, heartbeat_interval=0.02)
    deadline = time.monotonic() + 5
    while factory.heartbeats < 2 and time.monotonic() < deadline:
        time.sleep(0.01)
    assert factory.heartbeats >= 2


def test_worker_drops_commands_while_offline(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.WARNING, "tuya2mqtt.device_worker")
    events, factory = Events(), FakeClientFactory(connect_failures=1)
    worker = DeviceWorker(SPEC, factory, events, backoff=Backoff(0.2, 0.2))
    worker.submit({"1": True})
    worker.start()
    assert events.wait(online_count(1))
    assert worker.stop(5)
    assert factory.sent == []
    assert "device_commands_dropped" in [getattr(r, "event", None) for r in caplog.records]


def test_commands_dropped_at_stop_log_at_debug(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG, "tuya2mqtt.device_worker")
    worker = DeviceWorker(SPEC, FakeClientFactory(connect_failures=1000), Events())
    worker.submit({"1": True})
    worker.stop()
    worker._drop_commands()
    (record,) = [
        r for r in caplog.records if getattr(r, "event", None) == "device_commands_dropped"
    ]
    assert record.levelno == logging.DEBUG


def test_submit_raises_when_the_queue_is_full() -> None:
    worker = DeviceWorker(SPEC, FakeClientFactory(), Events())
    for _ in range(COMMAND_QUEUE_SIZE):
        worker.submit({"1": True})
    with pytest.raises(queue.Full):
        worker.submit({"1": True})


def test_on_event_errors_do_not_stop_the_worker(
    caplog: pytest.LogCaptureFixture, worker_factory: Any
) -> None:
    caplog.set_level(logging.WARNING, "tuya2mqtt.device_worker")
    events, factory = Events(), FakeClientFactory({"1": True})

    def on_event(event: DeviceEvent) -> None:
        events(event)
        raise RuntimeError("consumer failed")

    worker_factory(factory, on_event)
    factory.incoming.put({"2": 1})
    assert events.wait(has_update({"2": 1}))
    assert "device_event_dropped" in [getattr(r, "event", None) for r in caplog.records]


def test_worker_factory_errors_are_retried(worker_factory: Any) -> None:
    events, factory = Events(), FakeClientFactory()
    calls = 0

    def flaky(spec: DeviceSpec) -> Any:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise RuntimeError("factory failed")
        return factory(spec)

    worker_factory(flaky, events)
    assert events.wait(online_count(1))


def test_stop_cuts_the_backoff_short() -> None:
    events = Events()
    worker = DeviceWorker(
        SPEC, FakeClientFactory(connect_failures=1000), events, backoff=Backoff(30, 60)
    )
    worker.start()
    time.sleep(0.05)
    started = time.monotonic()
    assert worker.stop(5)
    assert time.monotonic() - started < 1
    assert events.items == []


def test_stop_reports_offline(worker_factory: Any) -> None:
    events, factory = Events(), FakeClientFactory()
    worker = worker_factory(factory, events)
    assert events.wait(online_count(1))
    assert worker.stop(5)
    assert events.availability() == [True, False]
    assert all(c.closed for c in factory.clients)


@pytest.mark.parametrize("version", ["3.3", "3.4", "3.5"])
def test_worker_against_the_protocol_fake(version: str) -> None:
    spec = DeviceSpec(DEVICE_ID, "Desk lamp", KEY, "127.0.0.1", version)
    events = Events()
    with FakeTuyaDevice(DEVICE_ID, KEY, version, {"1": False}) as device:

        def client(s: DeviceSpec) -> TinyTuyaClient:
            return TinyTuyaClient(s, port=device.port, connect_timeout=1, poll_timeout=0.05)

        worker = DeviceWorker(spec, client, events, backoff=fast_backoff())
        worker.start()
        try:
            assert events.wait(has_update({"1": False}))
            worker.submit({"1": True})
            assert events.wait(has_update({"1": True}))
            assert device.controls == [{"1": True}]

            device.push({"1": False, "2": 7})
            assert events.wait(has_update({"1": False, "2": 7}))

            device.online = False
            device.drop()
            assert events.wait(lambda items: events.availability()[-1:] == [False])
            device.online = True
            assert events.wait(online_count(2))
            assert device.connections >= 2
        finally:
            assert worker.stop(5)
    assert events.availability()[-1] is False


def test_worker_with_a_bad_key_stays_offline() -> None:
    events = Events()
    with FakeTuyaDevice(DEVICE_ID, "fedcba9876543210", "3.5") as device:

        def client(s: DeviceSpec) -> TinyTuyaClient:
            return TinyTuyaClient(s, port=device.port, connect_timeout=1, poll_timeout=0.05)

        worker = DeviceWorker(
            DeviceSpec(DEVICE_ID, "x", KEY, "127.0.0.1", "3.5"),
            client,
            events,
            backoff=fast_backoff(),
        )
        worker.start()
        assert device.wait_for(lambda: device.connections >= 3)
        assert worker.stop(5)
    assert events.items == []


def protocol_client(device: FakeTuyaDevice, **kwargs: Any) -> Callable[[DeviceSpec], Any]:
    kwargs.setdefault("connect_timeout", 1)

    def make(spec: DeviceSpec) -> TinyTuyaClient:
        return TinyTuyaClient(spec, port=device.port, poll_timeout=0.05, **kwargs)

    return make


def spec_for(version: str) -> DeviceSpec:
    return DeviceSpec(DEVICE_ID, "Desk lamp", KEY, "127.0.0.1", version)


def test_worker_goes_offline_when_the_socket_goes_silent() -> None:
    events = Events()
    with FakeTuyaDevice(DEVICE_ID, KEY, "3.4") as device:
        worker = DeviceWorker(
            SPEC,
            protocol_client(device, idle_timeout=0.3),
            events,
            heartbeat_interval=0.1,
            backoff=fast_backoff(),
        )
        worker.start()
        try:
            assert events.wait(online_count(1))
            device.freeze()
            assert events.wait(lambda items: events.availability()[-1:] == [False])
            device.silent = False
            assert events.wait(online_count(2))
        finally:
            assert worker.stop(5)


def test_worker_requests_force_dps_after_connect_and_on_a_timer(worker_factory: Any) -> None:
    events, factory = Events(), FakeClientFactory({"1": True})
    worker_factory(factory, events, force_dps=("18", "19"), force_interval=0.05)
    assert events.wait(online_count(1))
    deadline = time.monotonic() + 5
    while len(factory.update_requests) < 3 and time.monotonic() < deadline:
        time.sleep(0.01)
    assert factory.update_requests[:3] == [["18", "19"]] * 3


def test_worker_reports_force_dps_from_the_protocol_fake() -> None:
    events = Events()
    with FakeTuyaDevice(DEVICE_ID, KEY, "3.4", {"1": False}, hidden={"18": 120}) as device:
        worker = DeviceWorker(
            SPEC, protocol_client(device), events, force_dps=("18",), backoff=fast_backoff()
        )
        worker.start()
        try:
            assert events.wait(has_update({"18": 120}))
            assert events.updates()[0] == {"1": False}
        finally:
            assert worker.stop(5)


def test_worker_logs_a_rejected_session_with_a_hint(
    caplog: pytest.LogCaptureFixture, worker_factory: Any
) -> None:
    caplog.set_level(logging.WARNING, "tuya2mqtt.device_worker")
    events, factory = Events(), FakeClientFactory(connect_failures=2, connect_error="914")
    failures: list[ConnectFailed] = []
    worker_factory(factory, events, on_connect_failed=failures.append)
    assert events.wait(online_count(1))
    assert failures == [ConnectFailed(DEVICE_ID, "914")] * 2
    records = [r for r in caplog.records if getattr(r, "event", None) == "device_session_rejected"]
    assert len(records) == 2
    assert "power-cycle" in records[0].getMessage()


def test_worker_reports_other_connect_failures(worker_factory: Any) -> None:
    events, factory = Events(), FakeClientFactory(connect_failures=1)
    failures: list[ConnectFailed] = []
    worker_factory(factory, events, on_connect_failed=failures.append)
    assert events.wait(online_count(1))
    assert failures == [ConnectFailed(DEVICE_ID, "901")]


@pytest.mark.parametrize("version", ["3.2", "3.4"])
def test_stop_interrupts_a_connect_to_a_silent_device(version: str) -> None:
    events = Events()
    with FakeTuyaDevice(DEVICE_ID, KEY, version, silent=True) as device:
        worker = DeviceWorker(
            spec_for(version),
            protocol_client(device, connect_timeout=5),
            events,
            backoff=fast_backoff(),
        )
        worker.start()
        assert device.wait_for(lambda: device.connections >= 1)
        time.sleep(0.1)
        started = time.monotonic()
        assert worker.stop(5)
        assert time.monotonic() - started < 1
    assert events.items == []


def test_two_workers_share_the_one_session_slot(caplog: pytest.LogCaptureFixture) -> None:
    # A device accepts one LAN session and closes the next during key negotiation.
    caplog.set_level(logging.WARNING, "tuya2mqtt.device_worker")
    first, second = Events(), Events()
    failures: list[ConnectFailed] = []
    with FakeTuyaDevice(DEVICE_ID, KEY, "3.4", max_sessions=1) as device:
        client = protocol_client(device)
        worker_a = DeviceWorker(SPEC, client, first, backoff=fast_backoff())
        worker_b = DeviceWorker(
            SPEC, client, second, backoff=fast_backoff(), on_connect_failed=failures.append
        )
        worker_a.start()
        try:
            assert first.wait(online_count(1))
            worker_b.start()
            assert device.wait_for(lambda: device.rejected >= 2)
            assert second.availability() == []
            assert worker_a.stop(5)
            assert second.wait(online_count(1))
        finally:
            assert worker_a.stop(5)
            assert worker_b.stop(5)
    assert failures
    assert {f.code for f in failures} == {"914"}
    events = {getattr(r, "event", None) for r in caplog.records}
    assert "device_session_rejected" in events


def test_worker_moves_to_the_address_that_locate_returns(worker_factory: Any) -> None:
    events, factory = Events(), FakeClientFactory({"1": True}, connect_failures=3)
    asked: list[str] = []

    def locate(spec: DeviceSpec) -> str:
        asked.append(spec.ip)
        return "127.0.0.9"

    worker = worker_factory(factory, events, locate=locate)
    assert events.wait(online_count(1))
    assert asked == ["127.0.0.1"]
    assert Moved(DEVICE_ID, "127.0.0.1", "127.0.0.9") in events.items
    assert worker.spec.ip == "127.0.0.9"


def test_worker_does_not_locate_before_three_failures(worker_factory: Any) -> None:
    events, factory = Events(), FakeClientFactory({"1": True}, connect_failures=2)
    asked: list[str] = []
    worker_factory(factory, events, locate=lambda s: asked.append(s.ip))
    assert events.wait(online_count(1))
    assert asked == []


def test_worker_keeps_its_address_when_locate_finds_nothing(worker_factory: Any) -> None:
    events, factory = Events(), FakeClientFactory({"1": True}, connect_failures=4)
    worker = worker_factory(factory, events, locate=lambda s: None)
    assert events.wait(online_count(1))
    assert worker.spec.ip == "127.0.0.1"
    assert not any(isinstance(e, Moved) for e in events.items)


def test_worker_survives_a_locate_error(worker_factory: Any) -> None:
    def locate(spec: DeviceSpec) -> str:
        raise RuntimeError("boom")

    events, factory = Events(), FakeClientFactory({"1": True}, connect_failures=4)
    worker_factory(factory, events, locate=locate)
    assert events.wait(online_count(1))


def sent_within(wait_for: Callable[[], bool], limit: float) -> bool:
    deadline = time.monotonic() + limit
    while time.monotonic() < deadline:
        if wait_for():
            return True
        time.sleep(0.001)
    return wait_for()


def test_submit_wakes_a_worker_that_waits_in_receive(worker_factory: Any) -> None:
    events, factory = Events(), FakeClientFactory(receive_timeout=1.0)
    worker = worker_factory(factory, events)
    assert events.wait(online_count(1))
    time.sleep(0.1)
    started = time.monotonic()
    worker.submit({"1": True})
    assert sent_within(lambda: factory.sent == [{"1": True}], 1.0)
    assert time.monotonic() - started < 0.25


def test_submit_wakes_a_tinytuya_client_in_receive() -> None:
    events = Events()
    with FakeTuyaDevice(DEVICE_ID, KEY, "3.4", {"1": False}) as device:

        def client(s: DeviceSpec) -> TinyTuyaClient:
            return TinyTuyaClient(s, port=device.port, connect_timeout=1, poll_timeout=2.0)

        worker = DeviceWorker(SPEC, client, events, backoff=fast_backoff())
        worker.start()
        try:
            assert events.wait(has_update({"1": False}))
            time.sleep(0.1)
            for value in (True, False, True):
                started = time.monotonic()
                worker.submit({"1": value})
                assert events.wait(has_update({"1": value}), 1.0)
                assert time.monotonic() - started < 0.5
                time.sleep(0.05)
            assert device.controls == [{"1": True}, {"1": False}, {"1": True}]
        finally:
            assert worker.stop(5)


def test_stop_does_not_wait_for_the_poll_timeout() -> None:
    events = Events()
    with FakeTuyaDevice(DEVICE_ID, KEY, "3.4", {"1": False}) as device:

        def client(s: DeviceSpec) -> TinyTuyaClient:
            return TinyTuyaClient(s, port=device.port, connect_timeout=1, poll_timeout=2.0)

        worker = DeviceWorker(SPEC, client, events, backoff=fast_backoff())
        worker.start()
        assert events.wait(online_count(1))
        time.sleep(0.1)
        started = time.monotonic()
        assert worker.stop(5)
        assert time.monotonic() - started < 1.0
