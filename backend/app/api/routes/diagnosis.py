"""只读诊断接口。不写 PLC，也不改正式点表。"""

from __future__ import annotations

import logging
from typing import Any

from turboapi import APIRouter, Depends
from turboapi.security import HTTPAuthorizationCredentials, HTTPBearer

from app.api.permissions import require_permissions
from app.core.exceptions import ApiError
from app.core.responses import success_response
from app.services.diagnosis_api import (
    DiagnosisRequestError,
    RedisControlChannel,
    RedisHistoryFrames,
    TDengineWindowSource,
    batch_read,
    filter_fault_events,
)

logger = logging.getLogger("backend.diagnosis")

router = APIRouter(tags=["diagnosis"])
auth_scheme = HTTPBearer(auto_error=False)


def _history_client():
    from app.db.redis import get_redis_client

    return get_redis_client()


def _tdengine_source() -> TDengineWindowSource | None:
    try:
        from app.db.tdengine import get_tdengine_client

        return TDengineWindowSource(get_tdengine_client())
    except Exception:
        logger.warning("TDengine client unavailable for diagnosis history", exc_info=True)
        return None


async def _control_channel() -> RedisControlChannel:
    from app.db.redis import get_redis_client

    return RedisControlChannel(await get_redis_client())


async def _allowed_devices(principal: dict) -> list[str]:
    """读取角色上的设备范围。``all`` / ``*`` 表示不限制。查不到范围时拒绝，而不是默认放行。"""
    from sqlalchemy import text

    from app.db.mysql import get_mysql_session_factory

    user_id = principal.get("user_id")
    if not user_id:
        raise ApiError(403, "DEVICE_SCOPE_DENIED: missing user")
    session_factory = get_mysql_session_factory()
    try:
        async with session_factory() as session:
            rows = (
                await session.execute(
                    text(
                        """
                        SELECT p.scope_type AS scope_type, p.scope_value AS scope_value
                        FROM sys_data_permission AS p
                        JOIN sys_user_role AS ur ON ur.role_id = p.role_id
                        WHERE ur.user_id = :user_id AND p.enabled = 1
                        """
                    ),
                    {"user_id": user_id},
                )
            ).mappings().all()
    except Exception as exc:
        logger.warning("device scope lookup failed: %s", exc)
        raise ApiError(503, "DEVICE_SCOPE_DENIED: scope store unavailable") from exc
    if not rows:
        raise ApiError(403, "DEVICE_SCOPE_DENIED: no device scope")
    allowed: list[str] = []
    for row in rows:
        scope_type = str(row["scope_type"] or "")
        scope_value = str(row["scope_value"] or "").strip()
        if scope_type == "all" or scope_value in {"*", "all"}:
            return ["*"]
        if scope_type in {"device", "device_code"} and scope_value:
            allowed.append(scope_value)
    if not allowed:
        raise ApiError(403, "DEVICE_SCOPE_DENIED: no device scope")
    return allowed


@router.post("/api/device-monitor/diagnosis/batch-read")
async def diagnosis_batch_read(
    payload: dict[str, Any],
    credentials: HTTPAuthorizationCredentials | None = Depends(auth_scheme),
):
    principal = await require_permissions(credentials, "device_monitor:diagnosis:batch_read")
    try:
        data = await batch_read(
            payload,
            history=RedisHistoryFrames(await _history_client()),
            tdengine=_tdengine_source(),
            control=await _control_channel(),
            allowed_devices=await _allowed_devices(principal),
        )
    except DiagnosisRequestError as exc:
        http_status = 403 if exc.code == "DEVICE_SCOPE_DENIED" else 400
        raise ApiError(http_status, f"{exc.code}: {exc.message}", status_code=http_status) from exc
    return success_response(data=data)


@router.post("/api/device-monitor/diagnosis/temp-monitor")
async def diagnosis_temp_monitor_create(
    payload: dict[str, Any],
    credentials: HTTPAuthorizationCredentials | None = Depends(auth_scheme),
):
    """PR2 契约预留。运行时调度不在本 PR 执行。"""
    await require_permissions(credentials, "device_monitor:diagnosis:temp_monitor")
    _ = payload
    raise ApiError(501, "NOT_IMPLEMENTED: temp-monitor runtime is reserved for PR2", status_code=501)


@router.get("/api/device-monitor/diagnosis/temp-monitor/{taskId}")
async def diagnosis_temp_monitor_status(
    taskId: str,
    credentials: HTTPAuthorizationCredentials | None = Depends(auth_scheme),
):
    await require_permissions(credentials, "device_monitor:diagnosis:temp_monitor")
    _ = taskId
    raise ApiError(501, "NOT_IMPLEMENTED: temp-monitor runtime is reserved for PR2", status_code=501)


@router.post("/api/device-monitor/diagnosis/temp-monitor/{taskId}/stop")
async def diagnosis_temp_monitor_stop(
    taskId: str,
    credentials: HTTPAuthorizationCredentials | None = Depends(auth_scheme),
):
    await require_permissions(credentials, "device_monitor:diagnosis:temp_monitor")
    _ = taskId
    raise ApiError(501, "NOT_IMPLEMENTED: temp-monitor runtime is reserved for PR2", status_code=501)


@router.get("/api/device-monitor/diagnosis/fault-events")
async def diagnosis_fault_events(
    deviceCode: str | None = None,
    deviceId: str | None = None,
    sinceEventId: str | None = None,
    sinceSequence: int | None = None,
    startTime: str | None = None,
    endTime: str | None = None,
    credentials: HTTPAuthorizationCredentials | None = Depends(auth_scheme),
):
    """断线补拉。事件来自故障事件流，不回读 rt:latest 来推断报警。"""
    await require_permissions(credentials, "device_monitor:diagnosis:alarm_subscribe")
    from data_watch_shared.diagnosis_control import FAULT_STREAM, coerce_epoch_ms

    client = await _history_client()
    raw_events = []
    try:
        entries = await client.xrange(FAULT_STREAM, min="-", max="+")
    except Exception as exc:
        logger.warning("fault event backfill failed: %s", exc)
        raise ApiError(503, "fault event store unavailable") from exc
    for _stream_id, fields in entries or []:
        body = fields.get("body") if isinstance(fields, dict) else None
        if not body:
            continue
        try:
            import json

            event = json.loads(body)
        except (TypeError, json.JSONDecodeError):
            continue
        if isinstance(event, dict):
            raw_events.append(event)
    data = filter_fault_events(
        raw_events,
        device_id=deviceCode or deviceId,
        since_event_id=sinceEventId,
        since_sequence=sinceSequence,
        start_ms=coerce_epoch_ms(startTime) if startTime else None,
        end_ms=coerce_epoch_ms(endTime) if endTime else None,
    )
    return success_response(data=data)
