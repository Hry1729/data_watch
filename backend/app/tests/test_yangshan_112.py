"""洋山 112 号验收：模拟驱动，不连接真实 PLC。"""

from __future__ import annotations

import json

import pytest

from app.services.diagnosis_api import DiagnosisRequestError, batch_read


ALARM = "2026-01-15T08:00:00Z"
ALARM_MS = 1768464000000


def _point(point_id: str, address: str, symbol: str, data_type: str, value_kind: str) -> dict:
    return {
        "pointId": point_id,
        "address": address,
        "symbol": symbol,
        "dataType": data_type,
        "valueKind": value_kind,
    }


SCENE_A_POINTS = [
    _point("p-hoist-cmd", "I0.0", "HoistUp", "BOOL", "normal_input"),
    _point("p-hoist-fb", "I0.0", "HoistUpFeedback", "BOOL", "normal_input"),
    _point("p-speed", "PIW256", "HoistSpeed", "INT", "peripheral_direct"),
    _point("p-brake", "PQW10", "BrakeCommand", "INT", "peripheral_direct"),
    _point("p-timer", "T10", "HoistTimerDone", "BOOL", "timer_done"),
    _point("p-limit", "I1.0", "UpperLimit", "BOOL", "normal_input"),
    _point("p-slack", "I1.1", "Slack", "BOOL", "normal_input"),
    _point("p-flt833", "DB833.DBX0.0", "FLT_0833", "BOOL", "normal_input"),
]

SCENE_B_EXTRA = [
    _point("p-flt832", "DB832.DBX0.0", "FLT_0832", "BOOL", "normal_input"),
    _point("p-trolley", "I2.0", "TrolleyForward", "BOOL", "normal_input"),
    _point("p-gantry", "I2.1", "GantryLeft", "BOOL", "normal_input"),
    _point("p-wind", "PIW300", "WindSpeed", "INT", "peripheral_direct"),
]


class _History:
    def __init__(self, frames=None):
        self.frames_by_device = frames or {}

    async def frames(self, device_id):
        return list(self.frames_by_device.get(device_id, []))


class _EmptyTd:
    def __init__(self):
        self.calls = []

    async def query_range(self, device_id, tags, start_ms, end_ms):
        self.calls.append((device_id, list(tags), start_ms, end_ms))
        return {"rows": [], "errors": []}


class _Control:
    def __init__(self, points):
        self.points = points
        self.commands = []

    async def submit_and_wait(self, command, timeout_s):
        self.commands.append(command)
        return {
            "status": "completed",
            "result_json": json.dumps({
                "points": self.points,
                "plc_read_ms": 8,
                "scheduler_wait_ms": 2,
                "merge_stats": {
                    "requested_tag_count": len(command["payload"]["addresses"]),
                    "deduplicated_tag_count": len(command["payload"]["addresses"]),
                    "merged_block_count": 3,
                    "total_bytes": 12,
                    "pdu_distribution": [4, 4, 4],
                },
            }),
        }, {"control_dispatched_ms": 3, "result_return_ms": 9}


def _live(address: str, value, batch_id: str, sampled_ms: int, quality: int = 0):
    return {
        "address": address,
        "tag": address,
        "value": value,
        "quality": quality,
        "timestamp": sampled_ms,
        "batch_id": batch_id,
        "source": "live_once",
    }


@pytest.mark.asyncio
async def test_yangshan_112_single_alarm_keeps_point_ids_and_timer_raw_time() -> None:
    sampled_a = 1768464000100
    sampled_b = 1768464000250
    control = _Control([
        _live("I0.0", True, "batch-a", sampled_a),
        _live("I1.0", False, "batch-a", sampled_a),
        _live("PIW256", 42, "batch-b", sampled_b),
        _live("I1.1", True, "batch-b", sampled_b),
        _live("DB833.DBX0.0", True, "batch-b", sampled_b),
        _live("T10", 5000, "batch-timer", sampled_b),
    ])
    result = await batch_read(
        {
            "deviceCode": "YS112",
            "eventId": "FLT_0833-20260115T080000Z",
            "alarmTime": ALARM,
            "faultCodes": ["FLT_0833"],
            "historyBeforeMs": 5000,
            "historyAfterMs": 2000,
            "points": SCENE_A_POINTS,
            "liveReadMissing": True,
        },
        history=_History(),
        tdengine=_EmptyTd(),
        control=control,
        now_ms=lambda: ALARM_MS,
        allowed_devices=["YS112"],
    )
    assert result["taskTraceId"]
    assert result["eventId"] == "FLT_0833-20260115T080000Z"
    live = {item["pointId"]: item for item in result["postFaultLive"]}
    assert set(live) == {"p-hoist-cmd", "p-hoist-fb", "p-speed", "p-limit", "p-slack", "p-flt833"}
    assert live["p-hoist-cmd"]["value"] is True
    assert live["p-hoist-fb"]["value"] is True
    assert live["p-hoist-cmd"]["pointId"] != live["p-hoist-fb"]["pointId"]
    assert live["p-hoist-cmd"]["batchId"] == live["p-hoist-fb"]["batchId"] == "batch-a"
    assert live["p-speed"]["batchId"] == "batch-b"
    assert live["p-speed"]["sampledAt"] != live["p-hoist-cmd"]["sampledAt"]
    assert all(item["value"] != 5000 for item in result["postFaultLive"])
    reasons = {(item["pointId"], item["scope"], item["reason"]) for item in result["missing"]}
    assert ("p-timer", "live", "TIMER_DONE_UNAVAILABLE") in reasons
    assert any(item[1] == "history" for item in reasons)
    assert any(scope == "history" for _point, scope, _reason in reasons)
    assert "p-brake" in {item[0] for item in reasons if item[1] == "live"}
    assert len(control.commands[0]["payload"]["addresses"]) == 7
    assert result["mergeStats"]["requested_tag_count"] == 8
    assert result["mergeStats"]["deduplicated_tag_count"] == 7


@pytest.mark.asyncio
async def test_yangshan_112_two_alarms_dedup_shared_address() -> None:
    control = _Control([
        _live("I0.0", True, "batch-a", ALARM_MS + 20),
        _live("DB833.DBX0.0", True, "batch-b", ALARM_MS + 30),
        _live("DB832.DBX0.0", False, "batch-b", ALARM_MS + 30),
    ])
    points = SCENE_A_POINTS + SCENE_B_EXTRA
    result = await batch_read(
        {
            "deviceCode": "YS112",
            "eventId": "YS112-concurrent",
            "alarmTime": ALARM,
            "faultCodes": ["FLT_0833", "FLT_0832"],
            "historyBeforeMs": 1000,
            "historyAfterMs": 1000,
            "points": points,
            "liveReadMissing": True,
        },
        history=_History(),
        tdengine=_EmptyTd(),
        control=control,
        now_ms=lambda: ALARM_MS,
    )
    assert len(points) == 12
    sent = control.commands[0]["payload"]["addresses"]
    assert sent.count("I0.0") == 1
    assert len(sent) == 11
    hoist = [item for item in result["postFaultLive"] if item["pointId"] in {"p-hoist-cmd", "p-hoist-fb"}]
    assert len(hoist) == 2
    assert {item["batchId"] for item in hoist} == {"batch-a"}
    assert result["mergeStats"]["requested_tag_count"] == 12
    assert result["mergeStats"]["deduplicated_tag_count"] == 11
    assert result["mergeStats"]["merged_block_count"] == 3


@pytest.mark.asyncio
async def test_device_scope_rejects_other_crane() -> None:
    with pytest.raises(DiagnosisRequestError) as denied:
        await batch_read(
            {
                "deviceCode": "YS113",
                "eventId": "x",
                "alarmTime": ALARM,
                "faultCodes": ["FLT_0833"],
                "points": SCENE_A_POINTS[:1],
                "liveReadMissing": False,
            },
            allowed_devices=["YS112"],
        )
    assert denied.value.code == "DEVICE_SCOPE_DENIED"
