"""采集侧独立故障事件。

状态变化在 Collector 内判定，不靠 Backend 事后重读 ``rt:latest`` 来猜报警。
初始基线里已经是 1 的故障位不会当成新的触发。
"""

from __future__ import annotations

import json
import logging
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Iterable, Mapping

from data_watch_shared.diagnosis_control import (
    FAULT_NOTIFY,
    FAULT_OPEN_KEY,
    FAULT_STREAM,
    fault_dedup_key,
    fault_open_field,
)

logger = logging.getLogger("collector.fault_events")


def _as_bit(value: Any) -> int | None:
    if isinstance(value, bool):
        return 1 if value else 0
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if int(value) == 0 and float(value) == 0:
            return 0
        if int(value) == 1 and float(value) == 1:
            return 1
        return None
    if isinstance(value, str):
        text = value.strip().lower()
        if text in {"1", "true"}:
            return 1
        if text in {"0", "false"}:
            return 0
    return None


def _collected_ms(value: Any) -> int:
    if isinstance(value, datetime):
        dt = value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)
        return int(dt.timestamp() * 1000)
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        number = float(value)
        if number > 1_000_000_000_000:
            return int(number)
        if number > 1_000_000_000:
            return int(number * 1000)
        # 已经是毫秒刻度（含测试里的小时间戳）时按原值保留。
        return int(number)
    return int(time.time() * 1000)


@dataclass(frozen=True)
class FaultBit:
    device_id: str
    address: str
    fault_code: str
    variable_id: str = ""


class MemoryFaultEventStore:
    """进程内事件日志。Redis 实现与它遵守同一套去重和游标语义。"""

    def __init__(self) -> None:
        self.events: list[dict[str, Any]] = []
        self._seen: set[str] = set()
        self._open: dict[str, str] = {}

    def append(self, event: Mapping[str, Any]) -> bool:
        event_id = str(event.get("eventId") or event.get("event_id") or "")
        id_key = f"id:{event.get('deviceCode') or event.get('device_id')}|{event_id}"
        key = fault_dedup_key(
            str(event.get("device_id") or event.get("deviceCode")),
            str(event["address"]),
            str(event.get("event_type") or event.get("eventType")),
            int(event["collected_at"]),
            int(event.get("curr_value") if event.get("curr_value") is not None else event.get("currentValue")),
        )
        if id_key in self._seen or key in self._seen:
            return False
        self._seen.add(id_key)
        self._seen.add(key)
        self.events.append(dict(event))
        return True

    def remember_open(self, device_id: str, address: str, event_id: str) -> None:
        self._open[fault_open_field(device_id, address)] = event_id

    def get_open(self, device_id: str, address: str) -> str | None:
        return self._open.get(fault_open_field(device_id, address))

    def clear_open(self, device_id: str, address: str) -> None:
        self._open.pop(fault_open_field(device_id, address), None)

    def query(
        self,
        *,
        device_id: str | None = None,
        since_event_id: str | None = None,
        since_sequence: int | None = None,
        start_ms: int | None = None,
        end_ms: int | None = None,
    ) -> dict[str, Any]:
        rows = list(self.events)
        cursor_found = True
        if since_event_id:
            index = next(
                (
                    i
                    for i, item in enumerate(rows)
                    if item.get("event_id") == since_event_id or item.get("eventId") == since_event_id
                ),
                None,
            )
            if index is None:
                cursor_found = False
                rows = []
            else:
                rows = rows[index + 1 :]
        if device_id:
            rows = [
                item
                for item in rows
                if item.get("device_id") == device_id or item.get("deviceCode") == device_id
            ]
        if since_sequence is not None:
            rows = [item for item in rows if int(item.get("sequence") or 0) > int(since_sequence)]
        if start_ms is not None:
            rows = [item for item in rows if int(item.get("collected_at") or 0) >= start_ms]
        if end_ms is not None:
            rows = [item for item in rows if int(item.get("collected_at") or 0) <= end_ms]
        return {"events": rows, "cursor_found": cursor_found}


class RedisFaultEventStore:
    def __init__(self, redis_client: Any) -> None:
        self.redis = redis_client

    def append(self, event: Mapping[str, Any]) -> bool:
        key = fault_dedup_key(
            str(event["device_id"]),
            str(event["address"]),
            str(event["event_type"]),
            int(event["collected_at"]),
            int(event["curr_value"]),
        )
        event_id = str(event.get("eventId") or event.get("event_id") or "")
        id_key = f"dw:fault:id:{event.get('deviceCode') or event.get('device_id')}|{event_id}"
        if event_id and not self.redis.set(id_key, "1", nx=True, px=7 * 24 * 3600 * 1000):
            return False
        claimed = self.redis.set(key, "1", nx=True, px=7 * 24 * 3600 * 1000)
        if not claimed:
            return False
        body = json.dumps(dict(event), ensure_ascii=False, separators=(",", ":"))
        self.redis.xadd(FAULT_STREAM, {"body": body})
        self.redis.publish(FAULT_NOTIFY, body)
        return True

    def remember_open(self, device_id: str, address: str, event_id: str) -> None:
        self.redis.hset(FAULT_OPEN_KEY, fault_open_field(device_id, address), event_id)

    def get_open(self, device_id: str, address: str) -> str | None:
        value = self.redis.hget(FAULT_OPEN_KEY, fault_open_field(device_id, address))
        if value is None:
            return None
        if isinstance(value, bytes):
            return value.decode("utf-8")
        return str(value)

    def clear_open(self, device_id: str, address: str) -> None:
        self.redis.hdel(FAULT_OPEN_KEY, fault_open_field(device_id, address))

    def query(
        self,
        *,
        device_id: str | None = None,
        since_event_id: str | None = None,
        start_ms: int | None = None,
        end_ms: int | None = None,
    ) -> dict[str, Any]:
        events = []
        for _stream_id, fields in self.redis.xrange(FAULT_STREAM, min="-", max="+"):
            raw = fields.get("body") if isinstance(fields, Mapping) else None
            if raw is None:
                continue
            if isinstance(raw, bytes):
                raw = raw.decode("utf-8")
            try:
                event = json.loads(raw)
            except json.JSONDecodeError:
                continue
            if isinstance(event, dict):
                events.append(event)
        return MemoryFaultEventStore._filter_rows(
            events,
            device_id=device_id,
            since_event_id=since_event_id,
            start_ms=start_ms,
            end_ms=end_ms,
        )


def _filter_rows(
    events: list[dict[str, Any]],
    *,
    device_id: str | None,
    since_event_id: str | None,
    start_ms: int | None,
    end_ms: int | None,
    since_sequence: int | None = None,
) -> dict[str, Any]:
    store = MemoryFaultEventStore()
    store.events = list(events)
    return store.query(
        device_id=device_id,
        since_event_id=since_event_id,
        since_sequence=since_sequence,
        start_ms=start_ms,
        end_ms=end_ms,
    )


# 让 Redis 存储复用同一套过滤，避免两份游标语义。
MemoryFaultEventStore._filter_rows = staticmethod(_filter_rows)  # type: ignore[attr-defined]


class FaultEventDetector:
    def __init__(self, store: Any | None = None) -> None:
        self.store = store or MemoryFaultEventStore()
        self._bits: dict[tuple[str, str], FaultBit] = {}
        self._prev: dict[tuple[str, str], int] = {}
        self._open: dict[tuple[str, str], str] = {}
        self._initial: dict[tuple[str, str], str] = {}
        self._sequence: dict[str, int] = {}

    def configure(self, bits: Iterable[FaultBit]) -> None:
        self._bits = {(bit.device_id, bit.address): bit for bit in bits}

    def configure_from_configs(self, variables: Iterable[Any]) -> None:
        bits = []
        for variable in variables:
            fault_code = getattr(variable, "fault_code", None)
            if not fault_code and isinstance(variable, Mapping):
                fault_code = variable.get("fault_code") or variable.get("faultCode")
            if not fault_code:
                continue
            device_id = str(getattr(variable, "device_id", "") or (variable.get("device_id") if isinstance(variable, Mapping) else ""))
            address = str(getattr(variable, "address", "") or (variable.get("address") if isinstance(variable, Mapping) else ""))
            variable_id = str(getattr(variable, "variable_id", "") or "")
            if device_id and address:
                bits.append(FaultBit(device_id, address, str(fault_code), variable_id))
        self.configure(bits)

    def observe(
        self,
        *,
        device_id: str,
        variable_id: str,
        address: str,
        value: Any,
        collected_at: Any,
        quality_code: int = 0,
        fault_code: str | None = None,
    ) -> dict[str, Any] | None:
        key = (device_id, address)
        configured = self._bits.get(key)
        code = fault_code or (configured.fault_code if configured is not None else None)
        if code is None:
            return None
        bit = _as_bit(value)
        if bit is None:
            return None
        if key not in self._prev:
            # 启动后的第一帧只建立基线。已经锁存为 1 的位不能再报一次新报警。
            self._prev[key] = bit
            return None
        prev = self._prev[key]
        self._prev[key] = bit
        if prev == bit:
            return None
        collected_ms = _collected_ms(collected_at)
        related = None
        if prev == 0 and bit == 1:
            event_type = "alarm"
        elif prev == 1 and bit == 0:
            event_type = "recovery"
            related = self._open.pop(key, None)
            if related is None:
                related = self.store.get_open(device_id, address)
            self.store.clear_open(device_id, address)
        else:
            return None
        self._sequence[device_id] = self._sequence.get(device_id, 0) + 1
        event_id = f"fe-{uuid.uuid4().hex}"
        initial = self._initial.get(key)
        if event_type == "alarm" and initial is None:
            self._initial[key] = event_id
            initial = None
        from data_watch_shared.diagnosis_control import format_iso8601

        event = {
            "event_id": event_id,
            "eventId": event_id,
            "device_id": device_id,
            "deviceCode": device_id,
            "fault_code": code,
            "faultCode": code,
            "variable_id": variable_id,
            "address": address,
            "prev_value": prev,
            "previousValue": prev,
            "curr_value": bit,
            "currentValue": bit,
            "collected_at": collected_ms,
            "alarmTime": format_iso8601(collected_ms),
            "quality_code": int(quality_code),
            "quality": int(quality_code),
            "event_type": event_type,
            "eventType": event_type,
            "related_alarm_event_id": related,
            "relatedAlarmEventId": related,
            "initialEventId": None if event_type == "alarm" and initial == event_id else initial,
            "sequence": self._sequence[device_id],
        }
        stored = self.store.append(event)
        if not stored:
            return None
        if event_type == "alarm":
            self._open[key] = event["event_id"]
            self.store.remember_open(device_id, address, event["event_id"])
        logger.info(
            "fault event device=%s address=%s type=%s event_id=%s related=%s",
            device_id,
            address,
            event_type,
            event["event_id"],
            related,
        )
        return event

    def observe_task(self, device: Any, scan_task: Any, points: Iterable[Any]) -> list[dict[str, Any]]:
        meta = {variable.variable_id: variable for variable in getattr(scan_task, "variables", []) or []}
        emitted = []
        for point in points:
            variable = meta.get(getattr(point, "variable_id", None))
            if variable is None:
                continue
            event = self.observe(
                device_id=getattr(device, "device_id", "") or getattr(point, "device_id", ""),
                variable_id=point.variable_id,
                address=variable.address,
                value=point.value,
                collected_at=point.timestamp,
                quality_code=int(getattr(point, "quality", 0) or 0),
                fault_code=getattr(variable, "fault_code", None),
            )
            if event is not None:
                emitted.append(event)
        return emitted


class FaultEventMonitor(FaultEventDetector):
    """Collector 启动时用的名字。存储优先走 Redis，没有客户端时退回内存。"""

    def __init__(self, redis_client: Any | None = None) -> None:
        store: Any
        if redis_client is None:
            store = MemoryFaultEventStore()
        else:
            store = RedisFaultEventStore(redis_client)
        super().__init__(store)
