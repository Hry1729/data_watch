"""Backend 自动发现/校准后台任务的单元测试。

覆盖：
- 内容摘要只跟配置字段有关（忽略 update_time、在线状态、分组计数）；
- 摘要对 address/type/enable/group/column/mapping 变化敏感；
- 只调度摘要变化的设备；
- 多 Worker 用 DB 锁互斥，拿不到锁不做事；
- 单设备失败不影响其它设备；
- 每轮校准数量有上限；
- 事务内复查摘要，已被其它路径校准则跳过；
- 校准成功后写回的是"校准前"摘要（并发写入不会被误标为已校准）；
- 只有实际写入才广播 Ingest 缓存失效。
"""

from __future__ import annotations

import pytest

from app.services import catalog_reconcile as cr


# ---------------------------------------------------------------------------
# 行构造（只保留摘要关心的字段；额外字段用于验证"忽略运行时字段"）
# ---------------------------------------------------------------------------


def _device(
    device_id: int = 63,
    device_code: str = "asc7181",
    *,
    type_id: int = 4,
    type_code: str = " ASC",
    enable: int = 1,
    **extra,
):
    return {
        "device_id": device_id,
        "device_code": device_code,
        "type_id": type_id,
        "type_code": type_code,
        "enable": enable,
        **extra,
    }


def _group(
    group_id: int = 9,
    device_id: int = 63,
    group_code: str = "g001",
    *,
    max_point_count: int = 3072,
    **extra,
):
    return {
        "id": group_id,
        "device_id": device_id,
        "group_code": group_code,
        "max_point_count": max_point_count,
        **extra,
    }


def _point(
    point_id: int = 101,
    device_id: int = 63,
    *,
    var_seq: int = 1,
    var_type: str = "DINT",
    address: str = "DB1.0",
    scan_rate: int = 1000,
    is_storage: int = 1,
    column: str = "asc1",
    group_id: int = 9,
    group_index: int = 1,
    enable: int = 1,
    deleted: int = 0,
    **extra,
):
    return {
        "id": point_id,
        "device_id": device_id,
        "var_seq": var_seq,
        "var_type": var_type,
        "var_address": address,
        "scan_rate": scan_rate,
        "is_storage": is_storage,
        "td_column_name": column,
        "point_group_id": group_id,
        "group_index": group_index,
        "enable": enable,
        "deleted": deleted,
        **extra,
    }


def _mapping(
    point_id: int = 101,
    *,
    device_code: str = "asc7181",
    group_code: str = "g001",
    column: str = "asc1",
    var_type: str = "DINT",
    **extra,
):
    return {
        "point_id": point_id,
        "device_code": device_code,
        "group_code": group_code,
        "td_column_name": column,
        "var_type": var_type,
        **extra,
    }


def _digest(**overrides):
    rows = {
        "device": _device(),
        "groups": [_group()],
        "points": [_point()],
        "mappings": [_mapping()],
    }
    rows.update(overrides)
    return cr.compute_digest(**rows)


# ---------------------------------------------------------------------------
# 摘要内容
# ---------------------------------------------------------------------------


def test_digest_ignores_runtime_and_counter_fields():
    """update_time、在线状态、var_name、分组计数等不参与摘要。"""
    base = _digest()
    noisy = _digest(
        device=_device(status=3, update_time="2026-01-01 00:00:00"),
        groups=[
            _group(
                active_point_count=9,
                disabled_point_count=8,
                deleted_point_count=7,
                used_column_count=9,
                next_column_index=9,
                status="full",
                update_time="2026-01-01 00:00:00",
            )
        ],
        points=[_point(var_name="renamed", update_time="2026-01-01 00:00:00")],
        mappings=[_mapping(stable_name="sdasc", child_table="asc7181")],
    )
    assert noisy == base


def test_digest_is_order_independent():
    second_group = _group(group_id=10, group_code="g002", max_point_count=100)
    second_point = _point(point_id=102, group_id=10, group_index=1, column="asc2")
    second_mapping = _mapping(point_id=102, group_code="g002", column="asc2")

    forward = _digest(
        groups=[_group(), second_group],
        points=[_point(), second_point],
        mappings=[_mapping(), second_mapping],
    )
    reverse = _digest(
        groups=[second_group, _group()],
        points=[second_point, _point()],
        mappings=[second_mapping, _mapping()],
    )
    assert forward == reverse


@pytest.mark.parametrize(
    "field,value",
    [
        ("address", "DB2.0"),
        ("var_type", "REAL"),
        ("scan_rate", 500),
        ("is_storage", 0),
        ("column", "asc9"),
        ("group_id", 10),
        ("group_index", 2),
        ("enable", 0),
        ("deleted", 1),
        ("var_seq", 2),
    ],
)
def test_digest_changes_when_point_config_changes(field: str, value):
    changed = _point()
    changed[{"address": "var_address", "column": "td_column_name", "group_id": "point_group_id"}.get(field, field)] = value
    assert _digest(points=[changed]) != _digest()


@pytest.mark.parametrize(
    "field,value",
    [("group_code", "g002"), ("max_point_count", 100)],
)
def test_digest_changes_when_group_config_changes(field: str, value):
    group = _group()
    group[field] = value
    assert _digest(groups=[group]) != _digest()


@pytest.mark.parametrize(
    "field,value",
    [("device_code", "other"), ("type_id", 5), ("type_code", "QC"), ("enable", 0)],
)
def test_digest_changes_when_device_config_changes(field: str, value):
    device = _device()
    device[field] = value
    assert _digest(device=device) != _digest()


def test_digest_changes_when_mapping_missing_or_different():
    assert _digest(mappings=[]) != _digest()
    assert _digest(mappings=[_mapping(column="asc9")]) != _digest()


def test_mapping_belongs_to_device_by_device_code_even_if_point_missing():
    """孤儿映射按 device_code 归属，摘要能发现它被删/改。"""
    rows = [_mapping(point_id=999, device_code="asc7181", column="asc9")]
    digests = cr.build_digests(
        devices=[_device()],
        groups=[],
        points=[],
        mappings=rows,
    )
    assert digests[63] == cr.compute_digest(
        device=_device(), groups=[], points=[], mappings=rows
    )


# ---------------------------------------------------------------------------
# 变更选择
# ---------------------------------------------------------------------------


def test_select_changed_reports_missing_and_different():
    current = {1: "a", 2: "b", 3: "c"}
    stored = {1: "a", 2: "old"}
    assert cr.select_changed(current, stored) == [2, 3]


# ---------------------------------------------------------------------------
# 扫描编排
# ---------------------------------------------------------------------------


class _Result:
    def __init__(self, value):
        self._value = value

    def scalar_one(self):
        return self._value

    def scalar_one_or_none(self):
        return self._value


class _FakeConn:
    def __init__(self, engine):
        self.engine = engine

    async def execute(self, statement, params=None):
        sql = str(statement)
        self.engine.sqls.append(sql)
        if "GET_LOCK" in sql:
            return _Result(self.engine.lock_result)
        return _Result(None)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False


class _FakeEngine:
    def __init__(self, lock_result: int = 1):
        self.lock_result = lock_result
        self.sqls: list[str] = []

    def connect(self):
        return _FakeConn(self)

    def begin(self):
        return _FakeConn(self)


@pytest.fixture(autouse=True)
def _reset_schema_flag(monkeypatch):
    monkeypatch.setattr(cr, "_schema_ready", False)


@pytest.mark.asyncio
async def test_scan_skips_when_another_worker_holds_the_lock():
    engine = _FakeEngine(lock_result=0)
    called: list[str] = []

    async def discover(session_factory):
        called.append("discover")
        return []

    stats = await cr.run_scan_once(
        engine=engine, session_factory=object(), discover=discover
    )

    assert stats["skipped"] == "lock_busy"
    assert called == []
    assert not any("RELEASE_LOCK" in sql for sql in engine.sqls)


@pytest.mark.asyncio
async def test_scan_calibrates_changed_devices_and_publishes_after_write():
    discovered = [
        {"device_id": 1, "device_code": "a", "digest": "x"},
        {"device_id": 2, "device_code": "b", "digest": "y"},
    ]

    async def discover(session_factory):
        return discovered

    async def calibrate(device, *, session_factory):
        return {"deviceId": device["device_id"], "applied": device["device_id"] == 1}

    published: list[str] = []

    async def publish():
        published.append("published")

    stats = await cr.run_scan_once(
        engine=_FakeEngine(),
        session_factory=object(),
        discover=discover,
        calibrate=calibrate,
        publish=publish,
    )

    assert stats["calibrated"] == [1]
    assert stats["unchanged"] == [2]
    assert stats["errors"] == []
    assert published == ["published"]


@pytest.mark.asyncio
async def test_scan_does_not_publish_when_nothing_was_written():
    async def discover(session_factory):
        return [{"device_id": 1, "device_code": "a", "digest": "x"}]

    async def calibrate(device, *, session_factory):
        return {"deviceId": 1, "applied": False}

    published: list[str] = []

    async def publish():
        published.append("published")

    await cr.run_scan_once(
        engine=_FakeEngine(),
        session_factory=object(),
        discover=discover,
        calibrate=calibrate,
        publish=publish,
    )

    assert published == []


@pytest.mark.asyncio
async def test_scan_isolates_a_failing_device():
    async def discover(session_factory):
        return [
            {"device_id": 1, "device_code": "bad", "digest": "x"},
            {"device_id": 2, "device_code": "good", "digest": "y"},
        ]

    async def calibrate(device, *, session_factory):
        if device["device_id"] == 1:
            raise RuntimeError("broken config")
        return {"deviceId": 2, "applied": True}

    published: list[str] = []

    async def publish():
        published.append("published")

    stats = await cr.run_scan_once(
        engine=_FakeEngine(),
        session_factory=object(),
        discover=discover,
        calibrate=calibrate,
        publish=publish,
    )

    assert [item["deviceId"] for item in stats["errors"]] == [1]
    assert stats["calibrated"] == [2]
    assert published == ["published"]


@pytest.mark.asyncio
async def test_scan_limits_calibrations_per_round(monkeypatch):
    monkeypatch.setattr(cr, "MAX_CALIBRATIONS_PER_SCAN", 2)
    devices = [
        {"device_id": index, "device_code": f"d{index}", "digest": "x"}
        for index in range(1, 4)
    ]

    async def discover(session_factory):
        return devices

    calibrated: list[int] = []

    async def calibrate(device, *, session_factory):
        calibrated.append(device["device_id"])
        return {"deviceId": device["device_id"], "applied": False}

    async def publish():
        return None

    stats = await cr.run_scan_once(
        engine=_FakeEngine(),
        session_factory=object(),
        discover=discover,
        calibrate=calibrate,
        publish=publish,
    )

    assert calibrated == [1, 2]
    assert stats["limited"] is True


# ---------------------------------------------------------------------------
# 单设备校准
# ---------------------------------------------------------------------------


class _SessionResult:
    def __init__(self, value):
        self._value = value

    def scalar_one(self):
        return self._value

    def scalar_one_or_none(self):
        return self._value


class _FakeSession:
    def __init__(self, stored_digest):
        self.stored_digest = stored_digest
        self.sqls: list[str] = []
        self.params: list[dict | None] = []
        self.committed = False
        self.rolled_back = False

    async def execute(self, statement, params=None):
        sql = str(statement)
        self.sqls.append(sql)
        self.params.append(params)
        if "FOR UPDATE" in sql:
            return _SessionResult(1)
        if "FROM device_config_digest" in sql:
            return _SessionResult(self.stored_digest)
        return _SessionResult(None)

    async def commit(self):
        self.committed = True

    async def rollback(self):
        self.rolled_back = True


class _FakeSessionFactory:
    def __init__(self, session):
        self.session = session

    def __call__(self):
        session = self.session

        class _Context:
            async def __aenter__(self):
                return session

            async def __aexit__(self, *args):
                return False

        return _Context()


class _ServiceStub:
    def __init__(self, result=None, error=None):
        self.result = result or {"applied": False}
        self.error = error
        self.calls: list[tuple] = []

    async def resync_point_storage(self, device_code, *, apply, actor, auto):
        self.calls.append((device_code, apply, actor, auto))
        if self.error is not None:
            raise self.error
        return self.result


@pytest.mark.asyncio
async def test_calibrate_skips_when_transaction_recheck_sees_same_digest(monkeypatch):
    session = _FakeSession(stored_digest="same")
    service = _ServiceStub()

    async def fake_digest(session_arg, device_id):
        return "same"

    monkeypatch.setattr(cr, "_compute_digest_for_device", fake_digest)
    monkeypatch.setattr(cr, "_make_service", lambda session_arg: service)

    result = await cr.calibrate_device(
        {"device_id": 1, "device_code": "a"},
        session_factory=_FakeSessionFactory(session),
    )

    assert result["applied"] is False
    assert result["skipped"] == "reconciled"
    assert service.calls == []
    assert not session.committed


@pytest.mark.asyncio
async def test_calibrate_stores_precalibration_digest_after_success(monkeypatch):
    session = _FakeSession(stored_digest=None)
    service = _ServiceStub(result={"applied": True})

    async def fake_digest(session_arg, device_id):
        return "before-calibration"

    monkeypatch.setattr(cr, "_compute_digest_for_device", fake_digest)
    monkeypatch.setattr(cr, "_make_service", lambda session_arg: service)

    result = await cr.calibrate_device(
        {"device_id": 1, "device_code": "a"},
        session_factory=_FakeSessionFactory(session),
    )

    assert result["applied"] is True
    assert service.calls == [("a", True, cr.ACTOR, True)]
    assert session.committed is True
    upserts = [
        params
        for sql, params in zip(session.sqls, session.params)
        if "INSERT INTO device_config_digest" in sql
    ]
    assert upserts and upserts[-1]["digest"] == "before-calibration"


@pytest.mark.asyncio
async def test_calibrate_failure_rolls_back_and_keeps_digest_for_retry(monkeypatch):
    session = _FakeSession(stored_digest="old")
    service = _ServiceStub(error=RuntimeError("boom"))

    async def fake_digest(session_arg, device_id):
        return "new"

    monkeypatch.setattr(cr, "_compute_digest_for_device", fake_digest)
    monkeypatch.setattr(cr, "_make_service", lambda session_arg: service)

    with pytest.raises(RuntimeError):
        await cr.calibrate_device(
            {"device_id": 1, "device_code": "a"},
            session_factory=_FakeSessionFactory(session),
        )

    assert session.rolled_back is True
    assert session.committed is False
    assert not any("INSERT INTO device_config_digest" in sql for sql in session.sqls)


# ---------------------------------------------------------------------------
# 失效广播
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_publish_invalidation_covers_assignments_and_mappings(monkeypatch):
    calls: list[dict] = []

    async def fake_publish(payload):
        calls.append(payload)

    monkeypatch.setattr(
        "app.api.routes.distributed_nodes._publish_control_invalidation", fake_publish
    )

    await cr._publish_invalidation()

    assert calls == [{"scope": "assignments"}, {"scope": "mappings"}]
