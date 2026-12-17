"""诊断控制通道契约（PR1）。

Backend 与 Collector 共用这里的命令名、状态名和历史窗口覆盖判断。
临时监控的执行器留在 PR2；本模块只把 ``temp_monitor_create`` /
``temp_monitor_stop`` 以及 ``accepted`` / ``active`` / ``completed`` /
``expired`` 的状态模型定下来，避免 PR2 再改通道形状。

Fox Agent 不读取本模块去直连 Redis。跨机入口只有 Backend 的 HTTP API。
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any, Iterable, Mapping

SCHEMA_VERSION = 1

CTRL_STREAM = "dw:ctrl:stream"
CTRL_GROUP = "dw:ctrl:collectors"
CTRL_NOTIFY = "dw:ctrl:notify"
FAULT_STREAM = "dw:fault:events"
FAULT_NOTIFY = "dw:fault:notify"
FAULT_OPEN_KEY = "dw:fault:open"

COMMAND_BATCH_READ = "batch_read"
COMMAND_TEMP_MONITOR_CREATE = "temp_monitor_create"
COMMAND_TEMP_MONITOR_STOP = "temp_monitor_stop"
COMMANDS = (
    COMMAND_BATCH_READ,
    COMMAND_TEMP_MONITOR_CREATE,
    COMMAND_TEMP_MONITOR_STOP,
)

# PR2 会把 accepted（请求已收下）和 active（已经采到有效值）分开。
# PR1 的一次性读取使用 pending → accepted → running → completed/failed/expired。
STATUS_PENDING = "pending"
STATUS_ACCEPTED = "accepted"
STATUS_COLLECTING = "collecting"
STATUS_RUNNING = "running"
STATUS_ACTIVE = "active"
STATUS_COMPLETED = "completed"
STATUS_FAILED = "failed"
STATUS_EXPIRED = "expired"
STATUS_STOPPING = "stopping"
STATUS_STOPPED = "stopped"
STATUS_DEGRADED = "degraded"
STATUS_DUPLICATE = "duplicate"

TERMINAL_STATUSES = frozenset(
    {
        STATUS_COMPLETED,
        STATUS_FAILED,
        STATUS_EXPIRED,
        STATUS_STOPPED,
        STATUS_DUPLICATE,
    }
)

# PR2 创建临时监控时会带上这些字段；PR1 只透传，不解释。
TEMP_MONITOR_PAYLOAD_KEYS = (
    "interval_ms",
    "ttl_ms",
    "pre_window_ms",
    "post_window_ms",
    "trigger",
    "authorization_token",
)

COVERAGE_COMPLETE = "complete"
COVERAGE_PARTIAL = "partial"
COVERAGE_INSUFFICIENT = "insufficient"
SOURCE_REDIS = "redis"
SOURCE_TDENGINE = "tdengine"


def state_key(request_id: str) -> str:
    return f"dw:ctrl:state:{request_id}"


def once_key(request_id: str) -> str:
    return f"dw:ctrl:once:{request_id}"


def fault_dedup_key(device_id: str, address: str, event_type: str, collected_at: int, curr_value: int) -> str:
    return f"dw:fault:dedup:{device_id}|{address}|{event_type}|{collected_at}|{curr_value}"


def fault_open_field(device_id: str, address: str) -> str:
    return f"{device_id}|{address}"


def dumps_command(command: Mapping[str, Any]) -> str:
    return json.dumps(command, ensure_ascii=False, separators=(",", ":"))


def loads_command(raw: Any) -> dict[str, Any]:
    if isinstance(raw, bytes):
        raw = raw.decode("utf-8")
    if isinstance(raw, str):
        body = json.loads(raw)
    elif isinstance(raw, Mapping):
        body = dict(raw)
    else:
        raise TypeError("control command must be json text or a mapping")
    if not isinstance(body, dict):
        raise TypeError("control command must be an object")
    return body


def build_command(
    *,
    command: str,
    request_id: str,
    device_id: str,
    payload: Mapping[str, Any],
    expires_at_ms: int,
    enqueued_at_ms: int,
) -> dict[str, Any]:
    if command not in COMMANDS:
        raise ValueError(f"unknown diagnosis command: {command}")
    return {
        "schema_version": SCHEMA_VERSION,
        "command": command,
        "request_id": request_id,
        "device_id": device_id,
        "expires_at_ms": int(expires_at_ms),
        "enqueued_at_ms": int(enqueued_at_ms),
        "payload": dict(payload),
    }


def coerce_epoch_ms(value: Any) -> int | None:
    """把秒/毫秒时间戳或 ISO 时间收成毫秒。无法识别时返回 None。"""
    if value is None or value is False:
        return None
    if isinstance(value, datetime):
        dt = value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)
        return int(dt.timestamp() * 1000)
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        number = float(value)
        if number > 1_000_000_000_000:
            return int(number)
        if number > 1_000_000_000:
            return int(number * 1000)
        return None
    text = str(value).strip()
    if not text:
        return None
    if text.isdigit():
        return coerce_epoch_ms(int(text))
    normalized = text.replace("Z", "+00:00")
    try:
        parsed = datetime.fromisoformat(normalized)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return int(parsed.timestamp() * 1000)


def window_bounds(alarm_ms: int, before_ms: int, after_ms: int) -> tuple[int, int]:
    return int(alarm_ms) - max(0, int(before_ms)), int(alarm_ms) + max(0, int(after_ms))


def _frame_values(frame: Mapping[str, Any]) -> Mapping[str, Any]:
    values = frame.get("values")
    return values if isinstance(values, Mapping) else {}


def _frame_quality(frame: Mapping[str, Any], tag: str) -> int:
    qualities = frame.get("qualities")
    if isinstance(qualities, Mapping) and tag in qualities:
        try:
            return int(qualities[tag])
        except (TypeError, ValueError):
            return 0
    return 0


def redis_samples_for_tag(
    frames: Iterable[Mapping[str, Any]],
    tag: str,
    start_ms: int,
    end_ms: int,
) -> list[dict[str, Any]]:
    """只看帧上的真实时间戳。帧数（哪怕正好 10 帧）不能当成覆盖了 10 秒。"""
    samples: list[dict[str, Any]] = []
    for frame in frames:
        ts = coerce_epoch_ms(frame.get("ts"))
        if ts is None or ts < start_ms or ts > end_ms:
            continue
        values = _frame_values(frame)
        if tag not in values:
            continue
        samples.append(
            {
                "ts": ts,
                "value": values[tag],
                "quality": _frame_quality(frame, tag),
                "source": SOURCE_REDIS,
            }
        )
    samples.sort(key=lambda item: int(item["ts"]))
    return samples


def coverage_of(samples: Iterable[Mapping[str, Any]], start_ms: int, end_ms: int) -> str:
    ordered = sorted((int(item["ts"]) for item in samples if coerce_epoch_ms(item.get("ts")) is not None))
    if not ordered:
        return COVERAGE_INSUFFICIENT
    # 窗口两端都要被真实采样时间包住，才算这段历史是齐的。
    if ordered[0] <= start_ms and ordered[-1] >= end_ms:
        return COVERAGE_COMPLETE
    return COVERAGE_PARTIAL


def redis_coverage_complete(
    frames: Iterable[Mapping[str, Any]],
    tags: Iterable[str],
    start_ms: int,
    end_ms: int,
) -> bool:
    frame_list = list(frames)
    tag_list = list(tags)
    if not tag_list:
        return False
    for tag in tag_list:
        samples = redis_samples_for_tag(frame_list, tag, start_ms, end_ms)
        if coverage_of(samples, start_ms, end_ms) != COVERAGE_COMPLETE:
            return False
    return True


def merge_samples(
    redis_samples: Iterable[Mapping[str, Any]],
    tdengine_samples: Iterable[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    """同一时间戳已有 Redis 样本时保留 Redis，TDengine 只补缺的时刻。"""
    merged: dict[int, dict[str, Any]] = {}
    for sample in redis_samples:
        ts = coerce_epoch_ms(sample.get("ts"))
        if ts is None:
            continue
        merged[ts] = {
            "ts": ts,
            "value": sample.get("value"),
            "quality": sample.get("quality", 0),
            "source": SOURCE_REDIS,
        }
    for sample in tdengine_samples:
        ts = coerce_epoch_ms(sample.get("ts"))
        if ts is None or ts in merged:
            continue
        merged[ts] = {
            "ts": ts,
            "value": sample.get("value"),
            "quality": sample.get("quality", 0),
            "source": SOURCE_TDENGINE,
        }
    return [merged[ts] for ts in sorted(merged)]


def overall_coverage(per_tag: Iterable[str]) -> str:
    states = list(per_tag)
    if not states or any(item == COVERAGE_INSUFFICIENT for item in states):
        return COVERAGE_INSUFFICIENT
    if any(item == COVERAGE_PARTIAL for item in states):
        return COVERAGE_PARTIAL
    return COVERAGE_COMPLETE


def tag_source(samples: Iterable[Mapping[str, Any]]) -> str:
    sources = {str(item.get("source") or "") for item in samples}
    if SOURCE_TDENGINE in sources:
        return SOURCE_TDENGINE
    return SOURCE_REDIS
