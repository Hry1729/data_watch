"""诊断 batch-read：历史窗口按真实时间戳判断，实时值单独返回。"""

from __future__ import annotations

import json

import pytest

from app.services.auth_bootstrap import PERMISSION_SEEDS, ROLE_PERMISSION_GRANTS
from app.services.diagnosis_api import (
    DiagnosisRequestError,
    TDengineWindowSource,
    batch_read,
    filter_fault_events,
    parse_batch_request,
)
from app.services.ws_push import WsPushManager


ALARM = 1_700_000_000_000


class Frames:
    def __init__(self, frames):
        self.frames_by_device = frames
        self.calls = 0

    async def frames(self, device_id):
        self.calls += 1
        return list(self.frames_by_device.get(device_id, []))


class TDengine:
    def __init__(self, rows=None, errors=None):
        self.rows = rows or []
        self.errors = errors or []
        self.calls = []

    async def query_range(self, device_id, tags, start_ms, end_ms):
        self.calls.append((device_id, list(tags), start_ms, end_ms))
        return {"rows": list(self.rows), "errors": list(self.errors)}


class Control:
    def __init__(self, state):
        self.state = state
        self.commands = []

    async def submit_and_wait(self, command, timeout_s):
        self.commands.append((command, timeout_s))
        return self.state, {"control_dispatched_ms": 4.0, "result_return_ms": 12.0}


def _frame(ts, values):
    return {"ts": ts, "values": values, "qualities": {key: 0 for key in values}}


def _payload(**overrides):
    body = {
        "deviceId": "QC100",
        "addresses": ["DB1.DBB0", "DB1.DBB0", "DB1.DBB1"],
        "eventId": "evt-1",
        "alarmTime": ALARM,
        "historyBeforeMs": 10_000,
        "historyAfterMs": 2_000,
        "liveRead": True,
        "timeoutMs": 800,
    }
    body.update(overrides)
    return body


def test_permission_seeds_cover_diagnosis_reads() -> None:
    codes = {seed.permission_code for seed in PERMISSION_SEEDS}
    assert "device_monitor:diagnosis:batch_read" in codes
    assert "device_monitor:diagnosis:history_evidence" in codes
    assert "device_monitor:diagnosis:alarm_subscribe" in codes
    assert "device_monitor:diagnosis:temp_monitor" in codes
    assert "device_monitor:diagnosis:batch_read" in ROLE_PERMISSION_GRANTS["R_USER"]
    assert "device_monitor:diagnosis:temp_monitor" not in ROLE_PERMISSION_GRANTS["R_USER"]
    assert "device_monitor:diagnosis:temp_monitor" in ROLE_PERMISSION_GRANTS["R_ADMIN"]


def test_parse_request_dedups_and_accepts_repo_device_names() -> None:
    parsed = parse_batch_request(_payload(deviceCode="QC100"))
    assert parsed["device_id"] == "QC100"
    assert parsed["event_id"] == "evt-1"
    assert parsed["alarm_time_ms"] == ALARM
    assert len(parsed["physical_points"]) == 2
    with pytest.raises(DiagnosisRequestError):
        parse_batch_request({"deviceCode": "QC100"})


def test_naive_alarm_time_and_write_address_are_rejected() -> None:
    with pytest.raises(DiagnosisRequestError) as naive:
        parse_batch_request(_payload(alarmTime="2026-01-15T08:00:00"))
    assert naive.value.code == "NAIVE_TIMESTAMP"
    with pytest.raises(DiagnosisRequestError) as denied:
        parse_batch_request(_payload(addresses=["DB1.DBW0:=1"]))
    assert denied.value.code == "ADDRESS_WRITE_FORBIDDEN"


@pytest.mark.asyncio
async def test_ten_redis_frames_are_not_treated_as_ten_seconds() -> None:
    # 10 帧、相邻 100ms，实际只覆盖 0.9s，请求窗口是报警前 10s。
    frames = [
        _frame(ALARM - 900 + offset * 100, {"DB1.DBB0": offset, "DB1.DBB1": offset})
        for offset in range(10)
    ]
    history = Frames({"QC100": frames})
    td = TDengine(rows=[
        {"tag": "DB1.DBB0", "ts": ALARM - 10_000, "value": 1, "quality": 0, "source": "tdengine"},
        {"tag": "DB1.DBB0", "ts": ALARM + 2_000, "value": 2, "quality": 0, "source": "tdengine"},
        {"tag": "DB1.DBB1", "ts": ALARM - 10_000, "value": 3, "quality": 0, "source": "tdengine"},
        {"tag": "DB1.DBB1", "ts": ALARM + 2_000, "value": 4, "quality": 0, "source": "tdengine"},
    ])
    control = Control({
        "status": "completed",
        "result_json": json.dumps({
            "points": [{
                "tag": "DB1.DBB0", "address": "DB1.DBB0", "value": 9,
                "quality": 0, "timestamp": ALARM + 50, "source": "live_once",
            }],
            "read_at_ms": ALARM + 50,
            "plc_read_ms": 6.5,
            "scheduler_wait_ms": 1.5,
            "merge_stats": {
                "requested_tag_count": 3,
                "deduplicated_tag_count": 2,
                "merged_block_count": 1,
                "total_bytes": 2,
                "pdu_distribution": [2],
            },
        }),
    })
    result = await batch_read(_payload(), history=history, tdengine=td, control=control, now_ms=lambda: ALARM)
    assert history.calls == 1
    assert td.calls, "短窗口必须回退到 TDengine"
    assert td.calls[0][2] == ALARM - 10_000
    assert td.calls[0][3] == ALARM + 2_000
    evidence = result["historical_evidence"]
    assert evidence["coverage"] == "complete"
    assert evidence["redis_frame_count"] == 10
    assert evidence["tdengine_queried"] is True
    by_tag = {item["tag"]: item for item in evidence["tags"]}
    assert by_tag["DB1.DBB0"]["source"] == "tdengine"
    sources = {sample["source"] for sample in by_tag["DB1.DBB0"]["samples"]}
    assert sources == {"redis", "tdengine"}
    assert result["post_fault_live"]["status"] == "completed"
    assert result["post_fault_live"]["points"][0]["value"] == 9
    assert result["post_fault_live"]["points"][0]["source"] == "live_once"
    assert result["merge_stats"]["deduplicated_tag_count"] == 2
    timings = result["timings"]
    for key in (
        "backend_accepted_at",
        "control_dispatched_ms",
        "scheduler_wait_ms",
        "plc_read_ms",
        "result_return_ms",
        "total_ms",
    ):
        assert key in timings
    assert timings["backend_accepted_at"] == ALARM
    assert timings["plc_read_ms"] == 6.5
    assert control.commands[0][0]["command"] == "batch_read"
    assert control.commands[0][0]["payload"]["event_id"] == "evt-1"


@pytest.mark.asyncio
async def test_complete_redis_window_does_not_query_tdengine() -> None:
    frames = [
        _frame(ALARM - 10_000, {"DB1.DBB0": 1, "DB1.DBB1": 1}),
        _frame(ALARM, {"DB1.DBB0": 2, "DB1.DBB1": 2}),
        _frame(ALARM + 2_000, {"DB1.DBB0": 3, "DB1.DBB1": 3}),
    ]
    history = Frames({"QC100": frames})
    td = TDengine(rows=[{"tag": "DB1.DBB0", "ts": ALARM, "value": 99, "quality": 0}])
    control = Control({"status": "completed", "result": {"points": [], "read_at_ms": ALARM, "plc_read_ms": 1, "scheduler_wait_ms": 1, "merge_stats": {}}})
    result = await batch_read(
        _payload(liveRead=False),
        history=history,
        tdengine=td,
        control=control,
        now_ms=lambda: ALARM,
    )
    assert td.calls == []
    assert result["historical_evidence"]["coverage"] == "complete"
    assert result["historical_evidence"]["tdengine_queried"] is False
    assert all(item["source"] == "redis" for item in result["historical_evidence"]["tags"])
    assert result["post_fault_live"]["status"] == "skipped"
    assert control.commands == []


@pytest.mark.asyncio
async def test_insufficient_history_stays_visible_when_live_read_succeeds() -> None:
    history = Frames({"QC100": []})
    td = TDengine(rows=[])
    control = Control({
        "status": "completed",
        "result_json": json.dumps({
            "points": [{"tag": "DB1.DBB0", "value": 7, "quality": 0, "timestamp": ALARM + 10, "source": "live_once"}],
            "read_at_ms": ALARM + 10,
            "plc_read_ms": 2,
            "scheduler_wait_ms": 1,
            "merge_stats": {"merged_block_count": 1},
        }),
    })
    result = await batch_read(_payload(), history=history, tdengine=td, control=control, now_ms=lambda: ALARM)
    assert result["historical_evidence"]["coverage"] == "insufficient"
    assert result["post_fault_live"]["status"] == "completed"
    assert result["post_fault_live"]["points"][0]["value"] == 7
    assert {item["tag"] for item in result["missing"]} == {"DB1.DBB0", "DB1.DBB1"}
    assert td.calls, "空 Redis 窗口也要查 TDengine"


@pytest.mark.asyncio
async def test_collector_timeout_is_reported_without_hiding_history() -> None:
    history = Frames({"QC100": [_frame(ALARM, {"DB1.DBB0": 1, "DB1.DBB1": 1})]})
    control = Control({"status": "failed", "error": "collector_timeout"})
    result = await batch_read(
        _payload(historyBeforeMs=0, historyAfterMs=0),
        history=history,
        tdengine=TDengine(),
        control=control,
        now_ms=lambda: ALARM,
    )
    # 窗口退化为报警时刻本身，单帧可以包住两端。
    assert result["historical_evidence"]["coverage"] == "complete"
    assert result["post_fault_live"]["status"] == "failed"
    assert result["post_fault_live"]["error"] == "collector_timeout"


@pytest.mark.asyncio
async def test_tdengine_sql_uses_alarm_window() -> None:
    captured = []

    class Client:
        async def fetch_all(self, sql, database=None):
            captured.append((sql, database))
            return [(ALARM - 1000, 4), (ALARM + 1000, 5)]

    source = TDengineWindowSource(Client(), database="device_data")
    result = await source.query_range("QC100", ["HoistSpeed"], ALARM - 5000, ALARM + 5000)
    assert captured and "ts >= " in captured[0][0]
    assert str(ALARM - 5000) in captured[0][0]
    assert str(ALARM + 5000) in captured[0][0]
    assert result["rows"][0]["source"] == "tdengine"
    assert result["rows"][0]["tag"] == "HoistSpeed"


def test_fault_backfill_filter_supports_cursor_and_time_range() -> None:
    events = [
        {"event_id": "a", "device_id": "QC100", "collected_at": 10, "event_type": "alarm"},
        {"event_id": "b", "device_id": "QC100", "collected_at": 20, "event_type": "recovery"},
        {"event_id": "c", "device_id": "QC200", "collected_at": 15, "event_type": "alarm"},
    ]
    page = filter_fault_events(events, device_id="QC100", since_event_id="a", start_ms=20, end_ms=20)
    assert page["cursor_found"] is True
    assert [item["event_id"] for item in page["events"]] == ["b"]
    missing = filter_fault_events(events, since_event_id="missing")
    assert missing["cursor_found"] is False
    assert missing["events"] == []


@pytest.mark.asyncio
async def test_websocket_fault_push_does_not_reread_latest() -> None:
    manager = WsPushManager(send_timeout_seconds=1, min_push_interval_seconds=0, full_sync_interval_seconds=30)
    sent = []

    async def broadcast(key, message):
        sent.append((key, message))

    manager._broadcast = broadcast
    manager._subscribers[("QC100", "g001")] = {object()}
    event = {
        "event_id": "fe-1",
        "device_id": "QC100",
        "event_type": "alarm",
        "address": "DB1.DBX0.0",
        "curr_value": 1,
    }
    await manager._notify_fault(json.dumps(event))
    assert sent[0][1]["type"] == "diagnosis.alarm"
    assert sent[0][1]["event"]["event_id"] == "fe-1"
    assert "values" not in sent[0][1]
