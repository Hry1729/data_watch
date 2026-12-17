"""PR1：调度唤醒、控制通道、合包读取、故障事件。不连接真实 PLC。"""

from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace

import pytest

from collector.control_consumer import ControlConsumer
from collector.fault_events import FaultBit, FaultEventDetector, MemoryFaultEventStore, RedisFaultEventStore
from collector.ondemand import build_plan, parse_tag_specs, read_live
from collector.scheduler import TaskScheduler
from data_queue.types import DataPoint
from data_watch_shared.diagnosis_control import (
    COMMAND_BATCH_READ,
    COMMAND_TEMP_MONITOR_CREATE,
    STATUS_COMPLETED,
    STATUS_EXPIRED,
    STATUS_FAILED,
    build_command,
    dumps_command,
)
from device.device import Variable


class MemoryBus:
    def __init__(self) -> None:
        self.queue: asyncio.Queue = asyncio.Queue()
        self.states: dict[str, dict[str, str]] = {}
        self.once: set[str] = set()
        self.acked: list[str] = []
        self.notify = asyncio.Event()
        self._seq = 0

    async def ensure_group(self) -> None:
        return None

    async def read_pending(self) -> list:
        return []

    async def read_new(self) -> list:
        items = []
        while True:
            try:
                items.append(self.queue.get_nowait())
            except asyncio.QueueEmpty:
                break
        return items

    async def ack(self, message_id: str) -> None:
        self.acked.append(message_id)

    async def claim_once(self, request_id: str, ttl_ms: int) -> bool:
        if request_id in self.once:
            return False
        self.once.add(request_id)
        return True

    async def write_state(self, request_id: str, fields: dict) -> None:
        bucket = self.states.setdefault(request_id, {})
        bucket.update({key: "" if value is None else str(value) for key, value in fields.items()})

    async def read_state(self, request_id: str) -> dict[str, str]:
        return dict(self.states.get(request_id, {}))

    async def wait_notify(self, timeout: float) -> bool:
        if self.notify.is_set():
            self.notify.clear()
            return True
        try:
            await asyncio.wait_for(self.notify.wait(), timeout)
        except TimeoutError:
            return False
        self.notify.clear()
        return True

    def stop(self) -> None:
        return None

    async def enqueue(self, body: dict) -> str:
        self._seq += 1
        message_id = f"{self._seq}-0"
        await self.queue.put((message_id, {"body": dumps_command(body)}))
        self.notify.set()
        return message_id


def _addresses(count: int, *, gap: int) -> list[str]:
    return [f"DB1.DBB{index * gap}" for index in range(count)]


def _device(addresses_result: dict | None = None):
    calls = {"n": 0, "overlap": 0, "max": 0}

    class Driver:
        def __init__(self) -> None:
            self.is_connected = True
            self._read_lock = asyncio.Lock()

        async def read(self, blocks):
            async with self._read_lock:
                calls["n"] += 1
                calls["overlap"] += 1
                calls["max"] = max(calls["max"], calls["overlap"])
                await asyncio.sleep(0.01)
                calls["overlap"] -= 1
            payload = {}
            for block in blocks:
                payload[block.address] = bytes(max(1, int(block.count)))
            if addresses_result is not None:
                payload.update(addresses_result)
            return payload

    device = SimpleNamespace(
        device_id="QC100",
        protocol="s7",
        connection_config={},
        driver=Driver(),
        external_driver_hooks=None,
    )
    return device, calls


@pytest.mark.parametrize(
    ("count", "gap", "expected_blocks"),
    [
        (6, 1, 1),
        (6, 200, 6),
        (14, 1, 1),
        (14, 200, 14),
        (89, 1, 1),
        (89, 200, 89),
    ],
)
def test_s7_batch_plan_merges_by_real_gaps(count, gap, expected_blocks) -> None:
    specs = parse_tag_specs(_addresses(count, gap=gap) + _addresses(2, gap=gap))
    device = SimpleNamespace(device_id="QC100", protocol="s7", connection_config={}, external_driver_hooks=None)
    plan = build_plan(device, specs, requested=count + 2)
    stats = plan["merge_stats"]
    assert stats["requested_tag_count"] == count + 2
    assert stats["deduplicated_tag_count"] == count
    assert stats["merged_block_count"] == expected_blocks
    assert stats["total_bytes"] == sum(stats["pdu_distribution"])
    assert len(stats["pdu_distribution"]) == expected_blocks
    assert sum(stats["pdu_histogram"].values()) == expected_blocks


@pytest.mark.asyncio
async def test_live_read_uses_driver_lock_and_one_merged_block() -> None:
    device, calls = _device()
    result = await read_live(device, _addresses(14, gap=1))
    assert calls["n"] == 1
    assert calls["max"] == 1
    assert result["merge_stats"]["merged_block_count"] == 1
    assert result["merge_stats"]["deduplicated_tag_count"] == 14
    assert len(result["points"]) == 14
    assert all(point["source"] == "live_once" for point in result["points"])
    assert result["plc_read_ms"] >= 0


@pytest.mark.asyncio
async def test_concurrent_live_reads_do_not_overlap_on_one_driver() -> None:
    device, calls = _device()
    await asyncio.gather(
        read_live(device, _addresses(6, gap=1)),
        read_live(device, _addresses(6, gap=200)),
    )
    assert calls["n"] == 2
    assert calls["max"] == 1


async def _wait_until(predicate, timeout: float = 1.0) -> None:
    deadline = time.perf_counter() + timeout
    while time.perf_counter() < deadline:
        if predicate():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("condition not met")


@pytest.mark.asyncio
@pytest.mark.parametrize("shape", ["single", "multi", "idle"])
async def test_ondemand_wakeup_does_not_wait_for_scan_rate(shape: str) -> None:
    scheduler = TaskScheduler()
    device = SimpleNamespace(device_id="QC-WAKE")
    fixed_calls = 0

    async def execute(_task):
        nonlocal fixed_calls
        fixed_calls += 1

    if shape == "single":
        scheduler.add_task(SimpleNamespace(
            task_name="QC-WAKE-fixed", scan_rate=5.0, error_count=0, device=device,
        ))
    elif shape == "multi":
        scheduler.add_tasks([
            SimpleNamespace(task_name="QC-WAKE-fast", scan_rate=5.0, error_count=0, device=device),
            SimpleNamespace(task_name="QC-WAKE-slow", scan_rate=8.0, error_count=0, device=device),
        ])
    started = time.perf_counter()
    await scheduler.start(execute)
    if shape == "idle":
        scheduler.mark_device_available("QC-WAKE")
    done = asyncio.Event()

    async def job():
        done.set()

    scheduler.submit_ondemand("QC-WAKE", job)
    await asyncio.wait_for(done.wait(), timeout=0.4)
    elapsed = time.perf_counter() - started
    assert elapsed < 0.4, f"{shape} wakeup waited {elapsed:.3f}s for a 5s scan"
    await scheduler.stop(drain_timeout=1.0)


@pytest.mark.asyncio
async def test_ondemand_keeps_up_under_fast_multi_rate_load() -> None:
    scheduler = TaskScheduler()
    scheduler._initial_phase_seconds = staticmethod(lambda _task: 0.0)
    device = SimpleNamespace(device_id="QC-LOAD")
    calls = 0

    async def execute(_task):
        nonlocal calls
        calls += 1
        await asyncio.sleep(0.005)

    scheduler.add_tasks([
        SimpleNamespace(task_name="load-fast", scan_rate=0.02, error_count=0, device=device),
        SimpleNamespace(task_name="load-slow", scan_rate=0.05, error_count=0, device=device),
    ])
    await scheduler.start(execute)
    await _wait_until(lambda: calls >= 2)
    done = asyncio.Event()

    async def job():
        done.set()

    started = time.perf_counter()
    scheduler.submit_ondemand("QC-LOAD", job)
    await asyncio.wait_for(done.wait(), timeout=0.3)
    assert time.perf_counter() - started < 0.3
    calls_after_job = calls
    await asyncio.sleep(0.08)
    assert calls > calls_after_job
    await scheduler.stop(drain_timeout=1.0)


@pytest.mark.asyncio
async def test_wakeup_does_not_cancel_inflight_plc_read() -> None:
    scheduler = TaskScheduler()
    device = SimpleNamespace(device_id="QC-BUSY")
    release = asyncio.Event()
    entered = asyncio.Event()

    async def execute(_task):
        entered.set()
        await release.wait()

    scheduler.add_task(SimpleNamespace(
        task_name="QC-BUSY-fixed", scan_rate=5.0, error_count=0, device=device,
    ))
    scheduler._initial_phase_seconds = staticmethod(lambda _task: 0.0)
    await scheduler.start(execute)
    await asyncio.wait_for(entered.wait(), timeout=1.0)
    ran = asyncio.Event()

    async def job():
        ran.set()

    scheduler.submit_ondemand("QC-BUSY", job)
    await asyncio.sleep(0.05)
    assert not ran.is_set()
    assert not release.is_set()
    release.set()
    await asyncio.wait_for(ran.wait(), timeout=0.5)
    await scheduler.stop(drain_timeout=1.0)


@pytest.mark.asyncio
async def test_same_device_ondemand_jobs_are_serial_and_devices_are_concurrent() -> None:
    scheduler = TaskScheduler()
    await scheduler.start(lambda _task: None)
    scheduler.mark_device_available("A")
    scheduler.mark_device_available("B")
    current = 0
    peak = 0
    order: list[str] = []
    gate = asyncio.Lock()

    def make_job(name: str, delay: float):
        async def job():
            nonlocal current, peak
            async with gate:
                current += 1
                peak = max(peak, current)
                order.append(name)
            await asyncio.sleep(delay)
            async with gate:
                current -= 1
        return job

    scheduler.submit_ondemand("A", make_job("a1", 0.05))
    scheduler.submit_ondemand("A", make_job("a2", 0.01))
    scheduler.submit_ondemand("B", make_job("b1", 0.05))
    await _wait_until(lambda: order.count("a1") and order.count("a2") and order.count("b1"))
    await asyncio.sleep(0.08)
    assert order.index("a1") < order.index("a2")
    assert peak >= 2
    await scheduler.stop(drain_timeout=1.0)


def _command(request_id: str, *, expires_at_ms: int, command: str = COMMAND_BATCH_READ, timeout_ms: int = 5000):
    return build_command(
        command=command,
        request_id=request_id,
        device_id="QC100",
        expires_at_ms=expires_at_ms,
        enqueued_at_ms=expires_at_ms - 1000,
        payload={"addresses": ["DB1.DBB0"], "timeout_ms": timeout_ms},
    )


@pytest.mark.asyncio
async def test_control_channel_idempotency_expiry_and_timeout_recovery() -> None:
    now = 1_700_000_000_000
    bus = MemoryBus()
    reads: list[str] = []

    async def read_live(device_id, items, timeout_s):
        reads.append(device_id)
        if items and getattr(items[0], "address", items[0]) == "HANG":
            await asyncio.sleep(10)
        return {
            "points": [{"tag": "DB1.DBB0", "value": 1, "quality": 0, "timestamp": now, "source": "live_once"}],
            "merge_stats": {"requested_tag_count": 1, "deduplicated_tag_count": 1, "merged_block_count": 1, "total_bytes": 1, "pdu_distribution": [1]},
            "plc_read_ms": 3.0,
            "read_at_ms": now,
        }

    class InlineScheduler:
        def mark_device_available(self, device_id: str) -> None:
            return None

        def submit_ondemand(self, device_id: str, job) -> None:
            asyncio.get_running_loop().create_task(job())

    consumer = ControlConsumer(
        bus=bus,
        scheduler=InlineScheduler(),
        read_live=read_live,
        now_ms=lambda: now,
    )
    body = _command("req-1", expires_at_ms=now + 10_000)
    await consumer.handle_delivery("1-0", {"body": dumps_command(body)})
    await consumer.handle_delivery("1-1", {"body": dumps_command(body)})
    assert reads == ["QC100"]
    assert bus.states["req-1"]["status"] == STATUS_COMPLETED
    assert bus.acked == ["1-0", "1-1"]

    expired = _command("req-old", expires_at_ms=now - 1)
    await consumer.handle_delivery("2-0", {"body": dumps_command(expired)})
    assert bus.states["req-old"]["status"] == STATUS_EXPIRED
    assert reads == ["QC100"]

    hanging = _command("req-hang", expires_at_ms=now + 10_000, timeout_ms=40)
    hanging["payload"]["addresses"] = ["HANG"]
    await consumer.handle_delivery("3-0", {"body": dumps_command(hanging)})
    assert bus.states["req-hang"]["status"] == STATUS_FAILED
    assert bus.states["req-hang"]["error"] in {"collector_timeout", "scheduler_timeout"}

    again = _command("req-2", expires_at_ms=now + 10_000)
    await consumer.handle_delivery("4-0", {"body": dumps_command(again)})
    assert bus.states["req-2"]["status"] == STATUS_COMPLETED
    assert reads[-1] == "QC100"


@pytest.mark.asyncio
async def test_temp_monitor_command_is_rejected_without_plc_read() -> None:
    now = 1_700_000_000_000
    bus = MemoryBus()
    called = []

    async def read_live(*_args):
        called.append(1)
        return {}

    consumer = ControlConsumer(
        bus=bus,
        scheduler=SimpleNamespace(mark_device_available=lambda *_a, **_k: None, submit_ondemand=lambda *_a, **_k: None),
        read_live=read_live,
        now_ms=lambda: now,
    )
    body = _command("temp-1", expires_at_ms=now + 1000, command=COMMAND_TEMP_MONITOR_CREATE)
    await consumer.handle_delivery("9-0", {"body": dumps_command(body)})
    assert called == []
    assert bus.states["temp-1"]["status"] == STATUS_FAILED
    assert bus.states["temp-1"]["error"] == "temp_monitor_execution_is_pr2"


def test_fault_bits_ignore_latched_baseline_and_link_recovery() -> None:
    store = MemoryFaultEventStore()
    detector = FaultEventDetector(store)
    detector.configure([FaultBit("QC100", "DB1.DBX0.0", "E-STOP", "v1")])
    assert detector.observe(
        device_id="QC100", variable_id="v1", address="DB1.DBX0.0",
        value=1, collected_at=1000, quality_code=0,
    ) is None
    assert store.events == []
    assert detector.observe(
        device_id="QC100", variable_id="v1", address="DB1.DBX0.0",
        value=1, collected_at=1100, quality_code=0,
    ) is None
    detector2 = FaultEventDetector(store)
    detector2.configure([FaultBit("QC100", "DB1.DBX1.0", "HOIST", "v2")])
    assert detector2.observe(
        device_id="QC100", variable_id="v2", address="DB1.DBX1.0",
        value=0, collected_at=2000, quality_code=0,
    ) is None
    alarm = detector2.observe(
        device_id="QC100", variable_id="v2", address="DB1.DBX1.0",
        value=1, collected_at=2100, quality_code=0,
    )
    assert alarm is not None
    assert alarm["event_type"] == "alarm"
    assert alarm["prev_value"] == 0 and alarm["curr_value"] == 1
    assert alarm["fault_code"] == "HOIST"
    assert alarm["related_alarm_event_id"] is None
    recovery = detector2.observe(
        device_id="QC100", variable_id="v2", address="DB1.DBX1.0",
        value=0, collected_at=2200, quality_code=192,
    )
    assert recovery["event_type"] == "recovery"
    assert recovery["related_alarm_event_id"] == alarm["event_id"]
    assert recovery["quality_code"] == 192
    duplicate = dict(alarm)
    assert store.append(duplicate) is False
    backfill = store.query(since_event_id=alarm["event_id"])
    assert backfill["cursor_found"] is True
    assert [item["event_id"] for item in backfill["events"]] == [recovery["event_id"]]
    ranged = store.query(start_ms=2100, end_ms=2100)
    assert [item["event_type"] for item in ranged["events"]] == ["alarm"]


def test_fault_observer_runs_from_executor_hook() -> None:
    from collector.executor import TaskExecutor

    seen = []
    executor = TaskExecutor.__new__(TaskExecutor)
    executor.fault_observer = lambda device, scan_task, points: seen.append((device.device_id, points[0].value))
    device = SimpleNamespace(device_id="QC100")
    point = DataPoint(device_id="QC100", variable_id="v", value=1, quality=0)
    executor._observe_faults(device, SimpleNamespace(variables=[]), [point])
    assert seen == [("QC100", 1)]
    executor.fault_observer = None
    executor._observe_faults(device, SimpleNamespace(variables=[]), [point])
    assert seen == [("QC100", 1)]


def test_executor_observe_emits_alarm_only_after_baseline() -> None:
    detector = FaultEventDetector(MemoryFaultEventStore())
    variable = Variable(variable_id="v1", address="DB1.DBX0.0", data_type="BOOL", fault_code="E-STOP")
    scan_task = SimpleNamespace(variables=[variable])
    device = SimpleNamespace(device_id="QC100")
    first = DataPoint("QC100", "v1", 1, quality=0)
    second = DataPoint("QC100", "v1", 1, quality=0)
    assert detector.observe_task(device, scan_task, [first]) == []
    assert detector.observe_task(device, scan_task, [second]) == []
    rising = DataPoint("QC100", "v1", 0, quality=0)
    # 基线已经是 1，回到 0 是恢复而不是新的报警。
    events = detector.observe_task(device, scan_task, [rising])
    assert events and events[0]["event_type"] == "recovery"
    assert events[0]["related_alarm_event_id"] is None


def test_redis_fault_store_dedups_and_publishes() -> None:
    class FakeRedis:
        def __init__(self) -> None:
            self.kv = {}
            self.stream = []
            self.published = []
            self.hashes: dict[str, dict] = {}
            self._seq = 0

        def set(self, key, value, nx=False, px=None):
            if nx and key in self.kv:
                return None
            self.kv[key] = value
            return True

        def xadd(self, key, fields):
            self._seq += 1
            self.stream.append((f"{self._seq}-0", dict(fields)))
            return f"{self._seq}-0"

        def publish(self, channel, message):
            self.published.append((channel, message))
            return 1

        def hset(self, key, field, value):
            self.hashes.setdefault(key, {})[field] = value

        def hget(self, key, field):
            return self.hashes.get(key, {}).get(field)

        def hdel(self, key, field):
            self.hashes.get(key, {}).pop(field, None)

        def xrange(self, key, min="-", max="+"):
            return list(self.stream)

    client = FakeRedis()
    store = RedisFaultEventStore(client)
    detector = FaultEventDetector(store)
    detector.configure([FaultBit("QC100", "DB1.DBX2.0", "BRAKE")])
    assert detector.observe(
        device_id="QC100", variable_id="b", address="DB1.DBX2.0",
        value=0, collected_at=1, quality_code=0,
    ) is None
    alarm = detector.observe(
        device_id="QC100", variable_id="b", address="DB1.DBX2.0",
        value=True, collected_at=2, quality_code=0,
    )
    assert alarm["event_type"] == "alarm"
    assert len(client.stream) == 1
    assert client.published and client.published[0][0] == "dw:fault:notify"
    assert store.append(alarm) is False
    assert len(client.stream) == 1
    found = store.query(device_id="QC100")
    assert found["events"][0]["event_id"] == alarm["event_id"]


def test_configured_fault_code_round_trip_from_variable_config() -> None:
    from core.config import VariableConfig
    from device.manager import DeviceManager
    from core.config import CollectorConfig, DeviceConfig

    config = CollectorConfig(
        devices=[DeviceConfig("QC100", "QC", "s7", "127.0.0.1")],
        variables=[VariableConfig(
            "v1", "QC100", "DB1.DBX0.0", "BOOL", 1.0, True, 1, fault_code="E-STOP",
        )],
    )
    manager = DeviceManager(config)
    manager.register_devices()
    device = manager.get_device("QC100")
    assert device.variables[0].fault_code == "E-STOP"
