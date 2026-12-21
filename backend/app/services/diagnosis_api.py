"""诊断批量读取的内部 Python API。

HTTP 路由和测试都走 ``batch_read``。CLI ``plc batch-get`` 只调用
Backend 的 HTTP 接口，不直接进入本函数，也不碰 PLC / Redis / TDengine。
"""

from __future__ import annotations

import json
import logging
import re
import time
import uuid
from typing import Any, Iterable, Mapping

from data_watch_shared.diagnosis_control import (
    COVERAGE_INSUFFICIENT,
    CTRL_NOTIFY,
    CTRL_STREAM,
    ERR_ADDRESS_WRITE_FORBIDDEN,
    ERR_ALARM_TIME_INVALID,
    ERR_COMMAND_EXPIRED,
    ERR_CONTROL_TIMEOUT,
    ERR_DEVICE_REQUIRED,
    ERR_DEVICE_SCOPE_DENIED,
    ERR_HISTORY_MISSING,
    ERR_LIVE_NOT_RETURNED,
    ERR_LIVE_READ_FAILED,
    ERR_POINTS_REQUIRED,
    ERR_STALE_OR_BAD_QUALITY,
    ERR_TIMER_DONE_UNAVAILABLE,
    ERR_VALIDATION,
    SOURCE_REDIS,
    SOURCE_TDENGINE,
    STATUS_COMPLETED,
    STATUS_EXPIRED,
    STATUS_FAILED,
    STATUS_PENDING,
    TERMINAL_STATUSES,
    access_mode,
    boolish,
    build_command,
    coerce_epoch_ms,
    coverage_of,
    device_in_scope,
    dumps_command,
    format_iso8601,
    merge_samples,
    overall_coverage,
    parse_alarm_time,
    physical_read_key,
    redis_samples_for_tag,
    state_key,
    tag_source,
    validate_read_address,
    window_bounds,
)

logger = logging.getLogger("backend.diagnosis")

_IDENTIFIER = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


class DiagnosisRequestError(Exception):
    def __init__(self, message: str, code: str = ERR_VALIDATION) -> None:
        super().__init__(message)
        self.message = message
        self.code = code


def _first(payload: Mapping[str, Any], *names: str) -> Any:
    for name in names:
        if name in payload and payload[name] not in (None, ""):
            return payload[name]
    return None


def _as_list(value: Any) -> list[Any]:
    if value is None:
        return []
    if isinstance(value, list):
        return list(value)
    return [value]


def _point_from_item(item: Any, *, fallback_id: str | None = None) -> dict[str, Any]:
    if isinstance(item, str):
        address = item.strip()
        point_id = fallback_id or address
        return {
            "pointId": point_id,
            "address": address,
            "symbol": address,
            "dataType": "BYTE",
            "valueKind": "read",
        }
    if not isinstance(item, Mapping):
        raise DiagnosisRequestError("point must be an object", ERR_VALIDATION)
    address = str(item.get("address") or item.get("ioAddress") or "").strip()
    point_id = str(item.get("pointId") or item.get("point_id") or fallback_id or address).strip()
    return {
        "pointId": point_id,
        "address": address,
        "symbol": str(item.get("symbol") or point_id),
        "dataType": str(item.get("dataType") or item.get("data_type") or "BYTE"),
        "valueKind": str(item.get("valueKind") or item.get("value_kind") or ""),
    }


def parse_batch_request(payload: Mapping[str, Any]) -> dict[str, Any]:
    """正式字段是 camelCase。``deviceId`` / ``addresses`` / ``liveRead`` 仍作为兼容别名。"""
    if not isinstance(payload, Mapping):
        raise DiagnosisRequestError("batch-read body must be an object")
    device_id = str(
        _first(payload, "deviceCode", "device_code", "deviceId", "device_id") or ""
    ).strip()
    if not device_id:
        raise DiagnosisRequestError("deviceCode is required", ERR_DEVICE_REQUIRED)
    raw_points = _as_list(payload.get("points"))
    if not raw_points:
        raw_points = _as_list(_first(payload, "addresses")) + _as_list(_first(payload, "variables"))
    points = [_point_from_item(item) for item in raw_points if item not in (None, "")]
    if not points:
        raise DiagnosisRequestError("points are required", ERR_POINTS_REQUIRED)
    for point in points:
        problem = validate_read_address(point["address"])
        if problem:
            raise DiagnosisRequestError(
                f"{point['address'] or point['pointId']} is not a read address",
                problem,
            )
        point["accessMode"] = access_mode(point["address"], point["valueKind"])
    alarm_raw = _first(payload, "alarmTime", "alarm_time")
    alarm_ms = None
    if alarm_raw is not None:
        alarm_ms, alarm_error = parse_alarm_time(alarm_raw)
        if alarm_error:
            raise DiagnosisRequestError("alarmTime must be timezone-aware ISO 8601", alarm_error)
    before = _first(payload, "historyBeforeMs", "history_before_ms")
    after = _first(payload, "historyAfterMs", "history_after_ms")
    before_ms = 5000 if before is None else int(before)
    after_ms = 5000 if after is None else int(after)
    if before_ms < 0 or after_ms < 0:
        raise DiagnosisRequestError("history window must be >= 0")
    if "liveReadMissing" in payload:
        live_read = bool(payload.get("liveReadMissing"))
    else:
        live_raw = _first(payload, "liveRead", "live_read")
        live_read = True if live_raw is None else bool(live_raw)
    timeout_raw = _first(payload, "timeoutMs", "timeout_ms")
    timeout_ms = 5000 if timeout_raw is None else int(timeout_raw)
    request_id = str(_first(payload, "requestId", "request_id") or uuid.uuid4().hex)
    fault_codes = [str(item) for item in _as_list(_first(payload, "faultCodes", "fault_codes"))]
    physical: list[dict[str, Any]] = []
    seen_physical: set[tuple[str, str, str, str]] = set()
    for point in points:
        key = physical_read_key(device_id, point["address"], point["dataType"], point["valueKind"])
        point["physicalKey"] = key
        if key in seen_physical:
            continue
        seen_physical.add(key)
        physical.append(point)
    return {
        "device_id": device_id,
        "points": points,
        "physical_points": physical,
        "addresses": [point["address"] for point in physical],
        "variables": [],
        "event_id": _first(payload, "eventId", "event_id"),
        "fault_codes": fault_codes,
        "alarm_time_ms": alarm_ms,
        "history_before_ms": before_ms,
        "history_after_ms": after_ms,
        "live_read": live_read,
        "timeout_ms": max(50, timeout_ms),
        "request_id": request_id,
    }


def _dedup_tags(addresses: Iterable[Any], variables: Iterable[Any]) -> list[dict[str, Any]]:
    tags: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in list(addresses) + list(variables):
        if isinstance(item, str):
            address = item.strip()
            tag = address
            variable_id = address
            data_type = None
        elif isinstance(item, Mapping):
            address = str(item.get("address") or item.get("ioAddress") or item.get("tag") or "").strip()
            variable_id = str(item.get("variableId") or item.get("variable_id") or item.get("id") or address).strip()
            tag = str(item.get("tag") or variable_id or address).strip()
            data_type = item.get("dataType") or item.get("data_type")
        else:
            continue
        key = address or tag
        if not key or key in seen:
            continue
        seen.add(key)
        tags.append(
            {
                "tag": tag or key,
                "address": address or key,
                "variable_id": variable_id or key,
                "data_type": data_type,
            }
        )
    return tags


def _span(frames: list[Mapping[str, Any]]) -> dict[str, int] | None:
    stamps = [stamp for stamp in (coerce_epoch_ms(frame.get("ts")) for frame in frames) if stamp is not None]
    if not stamps:
        return None
    return {"earliest": min(stamps), "latest": max(stamps)}


async def _historical_evidence(
    *,
    device_id: str,
    tags: list[dict[str, Any]],
    alarm_ms: int | None,
    before_ms: int,
    after_ms: int,
    history: Any | None,
    tdengine: Any | None,
) -> dict[str, Any]:
    if alarm_ms is None:
        return {
            "coverage": COVERAGE_INSUFFICIENT,
            "reason": "alarm_time_required",
            "window": None,
            "redis_frame_count": 0,
            "redis_span": None,
            "tdengine_queried": False,
            "tdengine_errors": [],
            "tags": [
                {
                    "tag": tag["tag"],
                    "address": tag["address"],
                    "coverage": COVERAGE_INSUFFICIENT,
                    "source": SOURCE_REDIS,
                    "samples": [],
                }
                for tag in tags
            ],
        }
    start_ms, end_ms = window_bounds(alarm_ms, before_ms, after_ms)
    frames: list[dict[str, Any]] = []
    if history is not None:
        frames = list(await history.frames(device_id))
    per_tag = []
    incomplete: list[str] = []
    for tag in tags:
        samples = redis_samples_for_tag(frames, tag["tag"], start_ms, end_ms)
        if not samples and tag["address"] != tag["tag"]:
            samples = redis_samples_for_tag(frames, tag["address"], start_ms, end_ms)
        state = coverage_of(samples, start_ms, end_ms)
        per_tag.append({"tag": tag, "samples": samples, "coverage": state})
        if state != "complete":
            incomplete.append(tag["tag"])
    tdengine_queried = False
    td_errors: list[dict[str, Any]] = []
    td_by_tag: dict[str, list[dict[str, Any]]] = {}
    # Redis 窗口只有固定帧数。只要真实时间戳没盖住请求窗口，就查 TDengine。
    if incomplete:
        tdengine_queried = True
        if tdengine is None:
            td_errors.append({"error": "tdengine_unavailable"})
        else:
            queried = await tdengine.query_range(device_id, incomplete, start_ms, end_ms)
            td_errors.extend(list(queried.get("errors") or []))
            for row in queried.get("rows") or []:
                td_by_tag.setdefault(str(row.get("tag")), []).append(row)
    tag_payload = []
    for item in per_tag:
        tag = item["tag"]
        merged = merge_samples(item["samples"], td_by_tag.get(tag["tag"], []))
        if not merged and tag["address"] != tag["tag"]:
            merged = merge_samples(item["samples"], td_by_tag.get(tag["address"], []))
        state = coverage_of(merged, start_ms, end_ms)
        tag_payload.append(
            {
                "tag": tag["tag"],
                "address": tag["address"],
                "variable_id": tag["variable_id"],
                "coverage": state,
                "source": tag_source(merged) if merged else SOURCE_REDIS,
                "samples": merged,
            }
        )
    return {
        "coverage": overall_coverage(item["coverage"] for item in tag_payload),
        "window": {"start": start_ms, "end": end_ms, "alarm_time": alarm_ms},
        "redis_frame_count": len(frames),
        "redis_span": _span(frames),
        "tdengine_queried": tdengine_queried,
        "tdengine_errors": td_errors,
        "tags": tag_payload,
    }


def _missing(evidence: Mapping[str, Any], points: list[dict[str, Any]]) -> list[dict[str, Any]]:
    weak = {
        str(tag.get("address") or tag.get("tag"))
        for tag in evidence.get("tags") or []
        if tag.get("coverage") == COVERAGE_INSUFFICIENT
    }
    missing = []
    seen: set[str] = set()
    for point in points:
        address = point["address"]
        if address not in weak and point["pointId"] not in weak:
            continue
        if point["pointId"] in seen:
            continue
        seen.add(point["pointId"])
        missing.append(
            {
                "pointId": point["pointId"],
                "tag": point["pointId"] if point["pointId"] == address else address,
                "address": address,
                "scope": "history",
                "reason": ERR_HISTORY_MISSING,
            }
        )
    return missing


def _sample_record(point_id: str, sample: Mapping[str, Any]) -> dict[str, Any]:
    quality = int(sample.get("quality") or 0)
    sampled_ms = coerce_epoch_ms(sample.get("ts") or sample.get("timestamp") or sample.get("sampled_at_ms"))
    source = str(sample.get("source") or SOURCE_REDIS)
    batch = sample.get("batch_id") or sample.get("batchId") or f"{source}:{sampled_ms}"
    value = sample.get("value")
    if quality != 0:
        value = None
    return {
        "pointId": point_id,
        "value": value,
        "sampledAt": format_iso8601(sampled_ms) if sampled_ms is not None else None,
        "source": source,
        "quality": quality,
        "batchId": str(batch),
    }


def _history_by_address(evidence: Mapping[str, Any]) -> dict[str, list[dict[str, Any]]]:
    grouped: dict[str, list[dict[str, Any]]] = {}
    for tag in evidence.get("tags") or []:
        address = str(tag.get("address") or tag.get("tag"))
        good = []
        for sample in tag.get("samples") or []:
            if int(sample.get("quality") or 0) != 0:
                continue
            good.append(sample)
        grouped[address] = good
    return grouped


def _live_by_address(live: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    found: dict[str, dict[str, Any]] = {}
    for item in live.get("points") or []:
        if not isinstance(item, Mapping):
            continue
        address = str(item.get("address") or item.get("tag") or "")
        if address and address not in found:
            found[address] = dict(item)
    return found


def _attach_contract(
    response: dict[str, Any],
    request: Mapping[str, Any],
    evidence: Mapping[str, Any],
    live: Mapping[str, Any],
) -> None:
    """补上交接契约的 camelCase 数组。旧的 snake_case 字段保留为兼容别名。"""
    history = _history_by_address(evidence)
    live_map = _live_by_address(live)
    historical: list[dict[str, Any]] = []
    post_fault: list[dict[str, Any]] = []
    missing = list(response["missing"])
    live_status = str(live.get("status") or "")
    live_error = str(live.get("error") or "")
    for point in request["points"]:
        address = point["address"]
        samples = history.get(address) or []
        if samples:
            historical.extend(_sample_record(point["pointId"], sample) for sample in samples)
        else:
            historical.append(
                {
                    "pointId": point["pointId"],
                    "value": None,
                    "sampledAt": None,
                    "source": SOURCE_REDIS,
                    "quality": None,
                    "batchId": None,
                }
            )
        if not request["live_read"] or live_status == "skipped":
            continue
        item = live_map.get(address)
        timer = point.get("accessMode") == "timer_done" or access_mode(address, point.get("valueKind")) == "timer_done"
        if item is not None and timer and not boolish(item.get("value")):
            missing.append(
                {
                    "pointId": point["pointId"],
                    "tag": address,
                    "address": address,
                    "scope": "live",
                    "reason": ERR_TIMER_DONE_UNAVAILABLE,
                }
            )
            continue
        if item is None or item.get("value") is None or int(item.get("quality") or 0) != 0:
            reason = ERR_LIVE_READ_FAILED
            if live_error in {"collector_timeout", "scheduler_timeout", "backend_wait_timeout"}:
                reason = ERR_CONTROL_TIMEOUT
            elif live_status == STATUS_EXPIRED or live_error == "command_expired":
                reason = ERR_COMMAND_EXPIRED
            elif item is not None and int(item.get("quality") or 0) != 0:
                reason = ERR_STALE_OR_BAD_QUALITY
            elif item is None:
                reason = ERR_LIVE_NOT_RETURNED
            missing.append(
                {
                    "pointId": point["pointId"],
                    "tag": address,
                    "address": address,
                    "scope": "live",
                    "reason": reason,
                }
            )
            continue
        sampled_ms = coerce_epoch_ms(item.get("timestamp") or item.get("sampled_at_ms") or live.get("read_at"))
        post_fault.append(
            {
                "pointId": point["pointId"],
                "value": item.get("value"),
                "sampledAt": format_iso8601(sampled_ms) if sampled_ms is not None else None,
                "source": item.get("source") or "live_once",
                "quality": int(item.get("quality") or 0),
                "batchId": str(item.get("batch_id") or item.get("batchId") or f"live:{sampled_ms}"),
            }
        )
    response["historicalEvidence"] = historical
    response["postFaultLive"] = post_fault
    response["missing"] = missing
    response["historyCoverage"] = evidence.get("coverage")


async def batch_read(
    payload: Mapping[str, Any],
    *,
    history: Any | None = None,
    tdengine: Any | None = None,
    control: Any | None = None,
    now_ms: Any | None = None,
    allowed_devices: Iterable[str] | None = None,
) -> dict[str, Any]:
    """一次诊断读取：历史证据和触发后的实时值分开返回。"""
    request = parse_batch_request(payload)
    if not device_in_scope(request["device_id"], allowed_devices):
        raise DiagnosisRequestError(
            f"device {request['device_id']} is outside the caller scope",
            ERR_DEVICE_SCOPE_DENIED,
        )
    clock = now_ms or (lambda: int(time.time() * 1000))
    accepted_at = int(clock())
    started = time.perf_counter()
    tags = _dedup_tags(request["addresses"], request["variables"])
    evidence = await _historical_evidence(
        device_id=request["device_id"],
        tags=tags,
        alarm_ms=request["alarm_time_ms"],
        before_ms=request["history_before_ms"],
        after_ms=request["history_after_ms"],
        history=history,
        tdengine=tdengine,
    )
    live: dict[str, Any] = {"status": "skipped", "read_at": None, "source": "live_once", "points": []}
    timings = {
        "backend_accepted_at": accepted_at,
        "control_dispatched_ms": 0.0,
        "scheduler_wait_ms": None,
        "plc_read_ms": None,
        "result_return_ms": 0.0,
        "total_ms": 0.0,
    }
    merge_stats: dict[str, Any] | None = None
    if request["live_read"]:
        if control is None:
            live = {
                "status": STATUS_FAILED,
                "read_at": None,
                "source": "live_once",
                "points": [],
                "error": "control_channel_unavailable",
            }
        else:
            command = build_command(
                command="batch_read",
                request_id=request["request_id"],
                device_id=request["device_id"],
                expires_at_ms=accepted_at + request["timeout_ms"],
                enqueued_at_ms=accepted_at,
                payload={
                    "addresses": request["addresses"],
                    "variables": request["variables"],
                    "event_id": request["event_id"],
                    "alarm_time_ms": request["alarm_time_ms"],
                    "timeout_ms": request["timeout_ms"],
                    "live_read": True,
                },
            )
            state, control_timings = await control.submit_and_wait(
                command, request["timeout_ms"] / 1000.0
            )
            timings["control_dispatched_ms"] = round(float(control_timings.get("control_dispatched_ms") or 0), 3)
            timings["result_return_ms"] = round(float(control_timings.get("result_return_ms") or 0), 3)
            live = _live_from_state(state)
            timings["scheduler_wait_ms"] = live.pop("scheduler_wait_ms", None)
            timings["plc_read_ms"] = live.pop("plc_read_ms", None)
            merge_stats = live.pop("merge_stats", None)
            if isinstance(merge_stats, dict):
                merge_stats = dict(merge_stats)
                merge_stats["requested_tag_count"] = len(request["points"])
                merge_stats["deduplicated_tag_count"] = len(request["physical_points"])
    timings["total_ms"] = round((time.perf_counter() - started) * 1000, 3)
    response = {
        "request_id": request["request_id"],
        "taskTraceId": request["request_id"],
        "device_id": request["device_id"],
        "deviceCode": request["device_id"],
        "event_id": request["event_id"],
        "eventId": request["event_id"],
        "alarm_time": request["alarm_time_ms"],
        "historical_evidence": evidence,
        "post_fault_live": live,
        "missing": _missing(evidence, request["points"]),
        "timings": timings,
        "merge_stats": merge_stats,
        "mergeStats": merge_stats,
    }
    _attach_contract(response, request, evidence, live)
    logger.info(
        "diagnosis.batch_read request_id=%s total_ms=%s control_dispatched_ms=%s "
        "scheduler_wait_ms=%s plc_read_ms=%s result_return_ms=%s coverage=%s live=%s",
        response["request_id"],
        timings["total_ms"],
        timings["control_dispatched_ms"],
        timings["scheduler_wait_ms"],
        timings["plc_read_ms"],
        timings["result_return_ms"],
        evidence.get("coverage"),
        live.get("status"),
    )
    return response


def _live_from_state(state: Mapping[str, Any]) -> dict[str, Any]:
    status = str(state.get("status") or STATUS_FAILED)
    if status not in TERMINAL_STATUSES:
        status = STATUS_FAILED
    result: dict[str, Any] = {}
    raw = state.get("result_json")
    if isinstance(raw, str) and raw:
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError:
            parsed = None
        if isinstance(parsed, dict):
            result = parsed
    elif isinstance(state.get("result"), Mapping):
        result = dict(state["result"])
    points = list(result.get("points") or [])
    read_at = result.get("read_at_ms")
    error = state.get("error") or result.get("error")
    body = {
        "status": status if status != "duplicate" else STATUS_FAILED,
        "read_at": read_at,
        "source": "live_once",
        "points": points,
        "scheduler_wait_ms": _maybe_float(result.get("scheduler_wait_ms", state.get("scheduler_wait_ms"))),
        "plc_read_ms": _maybe_float(result.get("plc_read_ms", state.get("plc_read_ms"))),
        "merge_stats": result.get("merge_stats"),
    }
    if error:
        body["error"] = error
    if status == STATUS_EXPIRED:
        body["error"] = error or "command_expired"
    return body


def _maybe_float(value: Any) -> float | None:
    if value is None or value == "":
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


class RedisHistoryFrames:
    """读取 ``rt:window`` 里实际存着的帧。不把帧数换算成秒。"""

    def __init__(self, client: Any) -> None:
        self.client = client

    async def frames(self, device_id: str) -> list[dict[str, Any]]:
        pattern = f"rt:window:{device_id}:*"
        keys = []
        async for key in self.client.scan_iter(match=pattern, count=200):
            keys.append(key)
        frames: list[dict[str, Any]] = []
        for key in keys:
            raw_items = await self.client.lrange(key, 0, 9)
            for raw in raw_items or []:
                if isinstance(raw, bytes):
                    raw = raw.decode("utf-8")
                try:
                    frame = json.loads(raw)
                except (TypeError, json.JSONDecodeError):
                    continue
                if isinstance(frame, dict):
                    frames.append(frame)
        return frames


class TDengineWindowSource:
    """Redis 覆盖不足时，按报警时刻窗口查询 TDengine 子表列。"""

    def __init__(self, client: Any, *, database: str = "device_data") -> None:
        self.client = client
        self.database = database

    async def query_range(
        self,
        device_id: str,
        tags: list[str],
        start_ms: int,
        end_ms: int,
    ) -> dict[str, Any]:
        rows: list[dict[str, Any]] = []
        errors: list[dict[str, Any]] = []
        table = str(device_id).lower()
        if not _IDENTIFIER.fullmatch(table) or not _IDENTIFIER.fullmatch(self.database):
            return {"rows": [], "errors": [{"error": "invalid_identifier", "device_id": device_id}]}
        for tag in tags:
            column = str(tag)
            if not _IDENTIFIER.fullmatch(column):
                errors.append({"tag": tag, "error": "invalid_identifier"})
                continue
            sql = (
                f"SELECT ts, `{column}` FROM `{self.database}`.`{table}` "
                f"WHERE ts >= {int(start_ms)} AND ts <= {int(end_ms)} ORDER BY ts ASC"
            )
            try:
                fetched = await self.client.fetch_all(sql, database=self.database)
            except Exception as exc:
                errors.append({"tag": tag, "error": str(exc)})
                continue
            for record in fetched or []:
                ts = coerce_epoch_ms(record[0])
                if ts is None or ts < start_ms or ts > end_ms:
                    continue
                rows.append(
                    {
                        "tag": tag,
                        "ts": ts,
                        "value": record[1],
                        "quality": 0,
                        "source": SOURCE_TDENGINE,
                    }
                )
        return {"rows": rows, "errors": errors}


class RedisControlChannel:
    def __init__(self, client: Any) -> None:
        self.client = client

    async def submit_and_wait(self, command: Mapping[str, Any], timeout_s: float) -> tuple[dict[str, Any], dict[str, float]]:
        request_id = str(command["request_id"])
        key = state_key(request_id)
        existing = await self.client.hgetall(key)
        if existing and str(existing.get("status") or "") in TERMINAL_STATUSES:
            return dict(existing), {"control_dispatched_ms": 0.0, "result_return_ms": 0.0}
        started = time.perf_counter()
        if not existing:
            await self.client.hset(
                key,
                mapping={
                    "status": STATUS_PENDING,
                    "command": str(command.get("command") or ""),
                    "request_id": request_id,
                    "device_id": str(command.get("device_id") or ""),
                    "expires_at_ms": str(command.get("expires_at_ms") or ""),
                },
            )
            await self.client.expire(key, 3600)
        # 同一 request_id 再投递一次也安全：Collector 用一次性认领去重。
        await self.client.xadd(CTRL_STREAM, {"body": dumps_command(command)})
        await self.client.publish(CTRL_NOTIFY, request_id)
        dispatched_ms = (time.perf_counter() - started) * 1000
        wait_started = time.perf_counter()
        deadline = time.perf_counter() + max(0.05, float(timeout_s))
        state: dict[str, Any] = dict(existing or {})
        while time.perf_counter() < deadline:
            state = dict(await self.client.hgetall(key) or {})
            if str(state.get("status") or "") in TERMINAL_STATUSES:
                break
            await __import__("asyncio").sleep(0.02)
        else:
            if str(state.get("status") or "") not in TERMINAL_STATUSES:
                state = dict(state)
                state["status"] = STATUS_FAILED
                state["error"] = state.get("error") or "backend_wait_timeout"
        return state, {
            "control_dispatched_ms": dispatched_ms,
            "result_return_ms": (time.perf_counter() - wait_started) * 1000,
        }


def _event_id(item: Mapping[str, Any]) -> str:
    return str(item.get("eventId") or item.get("event_id") or "")


def _event_device(item: Mapping[str, Any]) -> str:
    return str(item.get("deviceCode") or item.get("device_id") or "")


def _event_time_ms(item: Mapping[str, Any]) -> int:
    if item.get("collected_at") is not None:
        return int(item["collected_at"])
    parsed, _error = parse_alarm_time(item.get("alarmTime"))
    return int(parsed or 0)


def filter_fault_events(
    events: Iterable[Mapping[str, Any]],
    *,
    device_id: str | None = None,
    since_event_id: str | None = None,
    since_sequence: int | None = None,
    start_ms: int | None = None,
    end_ms: int | None = None,
) -> dict[str, Any]:
    rows = [dict(item) for item in events]
    cursor_found = True
    if since_event_id:
        index = next((i for i, item in enumerate(rows) if _event_id(item) == since_event_id), None)
        if index is None:
            cursor_found = False
            rows = []
        else:
            rows = rows[index + 1 :]
    if device_id:
        rows = [item for item in rows if _event_device(item) == device_id]
    if since_sequence is not None:
        rows = [item for item in rows if int(item.get("sequence") or 0) > int(since_sequence)]
    if start_ms is not None:
        rows = [item for item in rows if _event_time_ms(item) >= start_ms]
    if end_ms is not None:
        rows = [item for item in rows if _event_time_ms(item) <= end_ms]
    return {"events": rows, "cursor_found": cursor_found}
