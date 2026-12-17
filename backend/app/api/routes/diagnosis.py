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


@router.post("/api/device-monitor/diagnosis/batch-read")
async def diagnosis_batch_read(
    payload: dict[str, Any],
    credentials: HTTPAuthorizationCredentials | None = Depends(auth_scheme),
):
    await require_permissions(credentials, "device_monitor:diagnosis:batch_read")
    try:
        data = await batch_read(
            payload,
            history=RedisHistoryFrames(await _history_client()),
            tdengine=_tdengine_source(),
            control=await _control_channel(),
        )
    except DiagnosisRequestError as exc:
        raise ApiError(400, exc.message) from exc
    return success_response(data=data)


@router.get("/api/device-monitor/diagnosis/fault-events")
async def diagnosis_fault_events(
    deviceId: str | None = None,
    sinceEventId: str | None = None,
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
        device_id=deviceId,
        since_event_id=sinceEventId,
        start_ms=coerce_epoch_ms(startTime) if startTime else None,
        end_ms=coerce_epoch_ms(endTime) if endTime else None,
    )
    return success_response(data=data)
