"""points resync：直接改库后按 device_variable 校准存储映射。"""
from __future__ import annotations

from typing import Any
from unittest.mock import MagicMock

import pytest

from app.core.exceptions import ApiError
from app.services.catalog import CatalogService


class _Result:
    def __init__(self, rows=None, scalar=None, lastrowid=0):
        self._rows = rows or []
        self._scalar = scalar
        self.lastrowid = lastrowid

    def mappings(self):
        return self

    def first(self):
        return self._rows[0] if self._rows else None

    def all(self):
        return list(self._rows)

    def scalar_one(self):
        return self._scalar

    def scalar_one_or_none(self):
        return self._scalar


class _FakeSession:
    """按 SQL 片段路由的假会话，记录所有写语句。

    分组行保留在内存里并跟随“推进 next_column_index / 标记 full”的写语句变化，
    这样分配器在列名被占用时的跳列循环能收敛（真实库里是 UPDATE 生效后的结果）。
    """

    def __init__(self, *, device, points, mappings, groups, next_group_id=100):
        self.device = device
        self.points = points
        self.mappings = mappings
        self.groups = [dict(group) for group in groups]
        self._next_group_id = next_group_id
        self.writes: list[tuple[str, dict]] = []
        self.committed = False
        self.rolled_back = False

    def _group_by_id(self, group_id):
        for group in self.groups:
            if group.get("id") == group_id:
                return group
        return None

    async def execute(self, statement, params: dict[str, Any] | None = None):
        sql = " ".join(str(statement).split())
        params = params or {}

        if sql.startswith("INSERT INTO device_point_group"):
            group_id = self._next_group_id
            self._next_group_id += 1
            self.groups.append(
                {
                    "id": group_id,
                    "device_id": params.get("device_id"),
                    "group_no": params.get("group_no"),
                    "group_code": params.get("group_code"),
                    "max_point_count": 3072,
                    "active_point_count": 0,
                    "disabled_point_count": 0,
                    "deleted_point_count": 0,
                    "used_column_count": 0,
                    "next_column_index": 1,
                    "status": "active",
                    "config_version": 1,
                }
            )
            self.writes.append((sql, params))
            return _Result(lastrowid=group_id)

        if sql.startswith("UPDATE device_point_group"):
            group = self._group_by_id(params.get("group_id", params.get("point_group_id")))
            if group is not None:
                if "next_column_index = next_column_index + 1" in sql:
                    group["next_column_index"] = int(group.get("next_column_index") or 1) + 1
                if "used_column_count = used_column_count + 1" in sql:
                    group["used_column_count"] = int(group.get("used_column_count") or 0) + 1
                if "status = 'full'" in sql:
                    group["status"] = "full"
                if "config_version = config_version + 1" in sql:
                    group["config_version"] = int(group.get("config_version") or 1) + 1
                for key, param in (
                    ("active_point_count", "active"),
                    ("disabled_point_count", "disabled"),
                    ("deleted_point_count", "deleted"),
                    ("used_column_count", "used"),
                    ("next_column_index", "next"),
                ):
                    if f"{key} = :{param}" in sql:
                        group[key] = params.get(param)
            self.writes.append((sql, params))
            return _Result(lastrowid=1)

        if sql.startswith("UPDATE device_variable") and "td_column_name = :td_column_name" in sql:
            for point in self.points:
                if int(point["point_id"]) == int(params.get("point_id")):
                    point["point_group_id"] = params.get("point_group_id")
                    point["group_index"] = params.get("group_index")
                    point["td_column_name"] = params.get("td_column_name")
                    break
            self.writes.append((sql, params))
            return _Result(lastrowid=1)

        if sql.startswith(("UPDATE", "DELETE", "INSERT")):
            self.writes.append((sql, params))
            return _Result(lastrowid=1)
        if "FROM device AS d" in sql and "LEFT JOIN device_type" in sql:
            return _Result(rows=[self.device] if self.device else [])
        if "information_schema.TABLES" in sql:
            return _Result(scalar=1)
        if "FROM device_variable AS dv" in sql:
            return _Result(rows=self.points)
        if "FROM point_storage_mapping" in sql:
            return _Result(rows=self.mappings)
        if (
            "FROM device_point_group" in sql
            and "next_column_index" in sql
            and "FOR UPDATE" not in sql
        ):
            return _Result(rows=self.groups)
        if "FROM device_point_group" in sql and "FOR UPDATE" in sql:
            code = params.get("group_code")
            for group in self.groups:
                if group.get("group_code") == code:
                    return _Result(rows=[group])
            return _Result(rows=[])
        if "SELECT point_group_id, group_index, td_column_name" in sql:
            return _Result(rows=[p for p in self.points if p.get("point_group_id")])
        if "TRIM(td_column_name) = :column" in sql:
            column = params.get("column")
            for point in self.points:
                if str(point.get("td_column_name") or "").strip() == column:
                    return _Result(scalar=point["point_id"])
            return _Result(scalar=None)
        if "sys_node" in sql or "device_assignment" in sql:
            return _Result(scalar=0)
        return _Result(scalar=0)

    async def commit(self):
        self.committed = True

    async def rollback(self):
        self.rolled_back = True


def _group(
    group_id,
    group_code,
    *,
    group_no=1,
    max_point_count=3072,
    active_point_count=0,
    disabled_point_count=0,
    deleted_point_count=0,
    used_column_count=0,
    next_column_index=1,
    status="active",
):
    return {
        "id": group_id,
        "group_code": group_code,
        "group_no": group_no,
        "max_point_count": max_point_count,
        "active_point_count": active_point_count,
        "disabled_point_count": disabled_point_count,
        "deleted_point_count": deleted_point_count,
        "used_column_count": used_column_count,
        "next_column_index": next_column_index,
        "status": status,
    }


def _point(
    point_id,
    col,
    *,
    group_id=9,
    group_index=None,
    deleted=0,
    enable=1,
    group_code=None,
    group_device_id=None,
):
    # group_id=9 是本测试设备的真实分组；其它取值模拟坏数据/无分组。
    if group_id == 9:
        group_code = group_code or "g001"
        group_device_id = group_device_id if group_device_id is not None else 63
    return {
        "point_id": point_id,
        "point_group_id": group_id,
        "group_index": group_index,
        "td_column_name": col,
        "var_type": "DINT",
        "deleted": deleted,
        "enable": enable,
        "group_code": group_code if group_id else None,
        "group_device_id": group_device_id if group_id else None,
    }


def _mapping(point_id, col, stable="sdasc", type_code="asc", group_code="g001"):
    return {
        "point_id": point_id,
        "device_code": "asc7181",
        "device_type_code": type_code,
        "stable_name": stable,
        "child_table": "asc7181",
        "group_code": group_code,
        "td_column_name": col,
        "var_type": "DINT",
    }


def _service(session) -> CatalogService:
    service = CatalogService(session=session, tdengine=MagicMock())
    service._distributed_node_tables_available = _async_false  # type: ignore[method-assign]
    return service


async def _async_false(*_args, **_kwargs):
    return False


DEVICE = {"device_id": 63, "device_code": "asc7181", "type_id": 4, "type_code": " ASC"}
QC_DEVICE = {"device_id": 991177, "device_code": "qc129", "type_id": 9, "type_code": "qc"}


# ---------------------------------------------------------------------------
# 既有行为
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_check_reports_sql_edit_damage_without_writing():
    session = _FakeSession(
        device=DEVICE,
        points=[_point(101, "asc1", group_index=1), _point(102, " asc2", group_index=None)],
        mappings=[_mapping(55, " asc2", stable="sd asc", type_code=" asc")],  # 删掉的旧点留下的孤儿
        groups=[_group(9, "g001")],
    )

    report = await _service(session).resync_point_storage("asc7181", apply=False, actor="admin")

    assert report["applied"] is False
    assert report["typeCodeFixed"] == {"from": " ASC", "to": "ASC"}
    assert report["trimmedColumns"] == [{"pointId": 102, "from": " asc2", "to": "asc2"}]
    assert report["orphansRemoved"] == [55]
    assert sorted(report["inserted"]) == [101, 102]
    assert report["groupCountersFixed"] == [{"groupCode": "g001", "nextColumnIndex": 3}]
    assert session.writes == []
    assert session.committed is False


@pytest.mark.asyncio
async def test_apply_fixes_mapping_and_bumps_config_version():
    session = _FakeSession(
        device=DEVICE,
        points=[_point(101, "asc1", group_index=1), _point(102, " asc2")],
        mappings=[_mapping(55, " asc2", stable="sd asc", type_code=" asc")],
        groups=[_group(9, "g001")],
    )

    report = await _service(session).resync_point_storage("asc7181", apply=True, actor="admin")

    assert report["applied"] is True and report["configVersionBumped"] is True
    assert session.committed is True
    sqls = [sql for sql, _ in session.writes]
    assert any(sql.startswith("UPDATE device_type SET type_code = TRIM(type_code)") for sql in sqls)
    assert any("SET td_column_name = TRIM(td_column_name)" in sql for sql in sqls)
    assert any(sql.startswith("DELETE FROM point_storage_mapping") for sql in sqls)
    inserts = [params for sql, params in session.writes if sql.startswith("INSERT INTO point_storage_mapping")]
    assert {p["td_column_name"] for p in inserts} == {"asc1", "asc2"}
    assert {p["stable_name"] for p in inserts} == {"sdasc"}
    assert any("variable_config_version" in sql for sql in sqls)
    assert any(
        "device_point_group" in sql and "config_version = config_version + 1" in sql
        for sql in sqls
    )


@pytest.mark.asyncio
async def test_apply_allocates_column_for_point_inserted_without_one():
    session = _FakeSession(
        device={**DEVICE, "type_code": "asc"},
        points=[_point(101, "asc1", group_index=1), _point(103, None, group_id=None)],
        mappings=[_mapping(101, "asc1")],
        groups=[_group(9, "g001", next_column_index=2)],
    )

    report = await _service(session).resync_point_storage("asc7181", apply=True, actor="admin")

    assert report["allocated"][0]["pointId"] == 103
    assert report["allocated"][0]["tdColumnName"] == "asc2"
    updates = [params for sql, params in session.writes if sql.startswith("UPDATE device_variable SET point_group_id")]
    assert updates and updates[0]["td_column_name"] == "asc2"


@pytest.mark.asyncio
async def test_bulk_allocation_advances_next_column_after_each_point():
    """连续补列时必须推进库里的下一个列号，否则每点都从旧列号重扫，退化为 O(N²)。"""
    session = _FakeSession(
        device={**DEVICE, "type_code": "asc"},
        points=[_point(200 + i, None, group_id=None) for i in range(4)],
        mappings=[],
        groups=[_group(9, "g001")],
    )

    report = await _service(session).resync_point_storage(
        "asc7181", apply=True, actor="admin", auto=True
    )

    assert [entry["tdColumnName"] for entry in report["allocated"]] == [
        "asc1",
        "asc2",
        "asc3",
        "asc4",
    ]
    advances = [
        int(params["next"])
        for sql, params in session.writes
        if sql.startswith("UPDATE device_point_group")
        and "next_column_index = :next" in sql
        and "active_point_count" not in sql
    ]
    assert advances == [2, 3, 4, 5]
    assert not any(
        "next_column_index = next_column_index + 1" in sql for sql, _ in session.writes
    )


@pytest.mark.asyncio
async def test_bulk_allocation_respects_group_capacity():
    """补列时已分配列要计入组容量，超出容量后落到下一组，而不是把组塞爆。"""
    session = _FakeSession(
        device={**DEVICE, "type_code": "asc"},
        points=[_point(200 + i, None, group_id=None) for i in range(4)],
        mappings=[],
        groups=[_group(9, "g001", max_point_count=3)],
    )

    report = await _service(session).resync_point_storage(
        "asc7181", apply=True, actor="admin", auto=True
    )

    assert [entry["tdColumnName"] for entry in report["allocated"]] == [
        "asc1",
        "asc2",
        "asc3",
        "asc4",
    ]
    assert [entry["groupCode"] for entry in report["allocated"]] == [
        "g001",
        "g001",
        "g001",
        "g002",
    ]
    groups = {group["group_code"]: group for group in session.groups}
    assert groups["g001"]["used_column_count"] == 3
    assert groups["g002"]["used_column_count"] == 1


@pytest.mark.asyncio
async def test_allocate_group_is_not_full_just_because_column_index_exceeds_capacity():
    """设备列号跨组唯一：组的下一个列号大于单组容量时不能误判为已满。"""
    session = _FakeSession(
        device=QC_DEVICE,
        points=[_point(300 + i, f"qc{i}", group_id=77) for i in range(1, 4)],
        mappings=[],
        groups=[_group(9, "g001", max_point_count=3, next_column_index=4)],
    )

    slot = await _service(session)._allocate_point_slot_for_update(
        device_id=991177, group_code="g001", actor="it", type_code="qc"
    )

    assert slot == {
        "point_group_id": 9,
        "group_code": "g001",
        "group_index": 4,
        "td_column_name": "qc4",
    }
    assert not any(sql.startswith("INSERT INTO device_point_group") for sql, _ in session.writes)
    assert not any("SET status = 'full'" in sql for sql, _ in session.writes)


@pytest.mark.asyncio
async def test_allocate_collision_probe_does_not_consume_group_capacity():
    """跳列只推进下一个列号；若顺带占用容量，多组设备会误判满并无限建组。"""
    session = _FakeSession(
        device=QC_DEVICE,
        points=[_point(300 + i, f"qc{i}", group_id=77) for i in range(1, 4)],
        mappings=[],
        groups=[_group(9, "g001", max_point_count=3)],
    )

    slot = await _service(session)._allocate_point_slot_for_update(
        device_id=991177, group_code="g001", actor="it", type_code="qc"
    )

    assert slot["point_group_id"] == 9
    assert slot["td_column_name"] == "qc4"
    assert session.groups[0]["used_column_count"] == 0
    assert session.groups[0]["next_column_index"] == 4
    assert not any(sql.startswith("INSERT INTO device_point_group") for sql, _ in session.writes)


@pytest.mark.asyncio
async def test_clean_device_is_a_no_op():
    session = _FakeSession(
        device={**DEVICE, "type_code": "asc"},
        points=[_point(101, "asc1", group_index=1)],
        mappings=[_mapping(101, "asc1")],
        groups=[
            _group(
                9,
                "g001",
                active_point_count=1,
                used_column_count=1,
                next_column_index=2,
            )
        ],
    )

    report = await _service(session).resync_point_storage("asc7181", apply=True, actor="admin")

    assert report["applied"] is False
    assert session.writes == []


@pytest.mark.asyncio
async def test_column_taken_by_other_point_is_reported_not_overwritten():
    session = _FakeSession(
        device={**DEVICE, "type_code": "asc"},
        points=[_point(101, "asc1", group_index=1), _point(102, "asc1", group_index=1)],
        mappings=[_mapping(101, "asc1")],
        groups=[_group(9, "g001", next_column_index=2)],
    )

    report = await _service(session).resync_point_storage("asc7181", apply=False, actor="admin")

    assert report["conflicts"] and report["conflicts"][0]["pointId"] == 102


@pytest.mark.asyncio
async def test_unknown_device_is_404():
    session = _FakeSession(device=None, points=[], mappings=[], groups=[])
    with pytest.raises(ApiError) as exc_info:
        await _service(session).resync_point_storage("nope", apply=False, actor="admin")
    assert exc_info.value.code == 404


# ---------------------------------------------------------------------------
# 复现：直接插库（qc129 形态）
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_direct_insert_uses_device_id_as_group_creates_own_group_and_keeps_columns():
    """点位的 point_group_id 被写成设备 ID、库里没有对应分组：补组、回挂、保留列名。"""
    session = _FakeSession(
        device=QC_DEVICE,
        points=[
            _point(201, "qc1", group_id=991177),
            _point(202, "qc2", group_id=991177),
            _point(203, "qc3", group_id=991177),
        ],
        mappings=[],
        groups=[],
    )

    report = await _service(session).resync_point_storage(
        "qc129", apply=True, actor="admin", auto=True
    )

    assert report["mode"] == "auto"
    assert report["groupsCreated"] == [{"groupId": 100, "groupCode": "g001"}]
    assert [item["pointId"] for item in report["attached"]] == [201, 202, 203]
    assert report["allocated"] == []
    assert report["inserted"] == [201, 202, 203]
    assert report["configVersionBumped"] is True

    attach_updates = [
        params
        for sql, params in session.writes
        if sql.startswith("UPDATE device_variable SET point_group_id")
    ]
    assert {params["point_id"] for params in attach_updates} == {201, 202, 203}
    assert all(params["point_group_id"] == 100 for params in attach_updates)
    # 关键：补分组不得改写原有列名
    assert not any("td_column_name = :td_column_name" in sql for sql, _ in session.writes)

    inserts = [
        params
        for sql, params in session.writes
        if sql.startswith("INSERT INTO point_storage_mapping")
    ]
    assert {(params["point_id"], params["td_column_name"]) for params in inserts} == {
        (201, "qc1"),
        (202, "qc2"),
        (203, "qc3"),
    }
    assert {params["group_code"] for params in inserts} == {"g001"}
    assert report["groupsRecounted"] == [
        {
            "groupCode": "g001",
            "activePointCount": 3,
            "disabledPointCount": 0,
            "deletedPointCount": 0,
            "usedColumnCount": 3,
            "nextColumnIndex": 4,
        }
    ]
    assert session.committed is True


@pytest.mark.asyncio
async def test_point_on_other_devices_group_is_reattached_and_reported():
    session = _FakeSession(
        device=DEVICE,
        points=[
            _point(104, "asc1", group_id=77, group_index=1, group_code="g001", group_device_id=99)
        ],
        mappings=[],
        groups=[_group(9, "g001")],
    )

    report = await _service(session).resync_point_storage(
        "asc7181", apply=True, actor="admin", auto=True
    )

    assert any("其它设备" in conflict["reason"] for conflict in report["conflicts"])
    assert [item["pointId"] for item in report["attached"]] == [104]
    updates = [
        params
        for sql, params in session.writes
        if sql.startswith("UPDATE device_variable SET point_group_id")
    ]
    assert updates and updates[0]["point_group_id"] == 9
    inserts = [
        params
        for sql, params in session.writes
        if sql.startswith("INSERT INTO point_storage_mapping")
    ]
    assert [(params["point_id"], params["group_code"]) for params in inserts] == [(104, "g001")]


# ---------------------------------------------------------------------------
# 复现：永久映射与分组计数
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_existing_permanent_mapping_is_not_overwritten_in_auto_mode():
    session = _FakeSession(
        device={**DEVICE, "type_code": "asc"},
        points=[_point(101, "asc1", group_index=1)],
        mappings=[_mapping(101, "asc9")],  # 历史绑定与当前点位列名不一致
        groups=[
            _group(
                9,
                "g001",
                active_point_count=1,
                used_column_count=1,
                next_column_index=2,
            )
        ],
    )

    report = await _service(session).resync_point_storage(
        "asc7181", apply=True, actor="admin", auto=True
    )

    assert any(
        conflict["pointId"] == 101 and "映射" in conflict["reason"]
        for conflict in report["conflicts"]
    )
    assert 101 not in report["inserted"] and 101 not in report["updated"]
    assert not any(sql.startswith("UPDATE point_storage_mapping") for sql, _ in session.writes)
    assert report["applied"] is False


@pytest.mark.asyncio
async def test_group_counters_follow_enabled_disabled_deleted_and_occupied_columns():
    session = _FakeSession(
        device={**DEVICE, "type_code": "asc"},
        points=[
            _point(101, "asc1", group_index=1),
            _point(102, "asc2", group_index=2),
            _point(103, "asc3", group_index=3, enable=0),
            _point(104, "asc5", group_index=5, deleted=1),
        ],
        mappings=[
            _mapping(101, "asc1"),
            _mapping(102, "asc2"),
            _mapping(103, "asc3"),
            _mapping(104, "asc5"),
        ],
        groups=[_group(9, "g001")],
    )

    report = await _service(session).resync_point_storage(
        "asc7181", apply=True, actor="admin", auto=True
    )

    assert report["groupsRecounted"] == [
        {
            "groupCode": "g001",
            "activePointCount": 2,
            "disabledPointCount": 1,
            "deletedPointCount": 1,
            "usedColumnCount": 4,
            "nextColumnIndex": 6,
        }
    ]
    counter_updates = [
        params for sql, params in session.writes if "active_point_count = :active" in sql
    ]
    assert counter_updates
    assert counter_updates[0]["active"] == 2
    assert counter_updates[0]["disabled"] == 1
    assert counter_updates[0]["deleted"] == 1
    assert counter_updates[0]["used"] == 4
    assert counter_updates[0]["next"] == 6


@pytest.mark.asyncio
async def test_full_group_spills_to_next_group_without_duplicate_column():
    session = _FakeSession(
        device={**DEVICE, "type_code": "asc"},
        points=[
            _point(101, "asc1", group_index=1),
            _point(102, "asc2", group_index=2),
            _point(103, None, group_id=None),
        ],
        mappings=[_mapping(101, "asc1"), _mapping(102, "asc2")],
        groups=[
            _group(
                9,
                "g001",
                max_point_count=2,
                used_column_count=2,
                next_column_index=3,
            )
        ],
    )

    report = await _service(session).resync_point_storage(
        "asc7181", apply=True, actor="admin", auto=True
    )

    assert report["groupsCreated"] == [{"groupId": 100, "groupCode": "g002"}]
    assert report["allocated"] == [
        {"pointId": 103, "groupCode": "g002", "tdColumnName": "asc3"}
    ]
    updates = [
        params
        for sql, params in session.writes
        if sql.startswith("UPDATE device_variable SET point_group_id")
    ]
    assert updates
    assert updates[-1]["point_group_id"] == 100
    assert updates[-1]["td_column_name"] == "asc3"


# ---------------------------------------------------------------------------
# 自动模式安全边界
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_auto_mode_never_edits_shared_or_existing_configuration():
    session = _FakeSession(
        device=DEVICE,  # type_code 带前导空格，属于共享类型配置
        points=[_point(101, " asc2", group_index=1)],
        mappings=[_mapping(101, "asc2"), _mapping(55, "asc9")],  # 55 是孤儿映射
        groups=[_group(9, "g001", next_column_index=2)],
    )

    report = await _service(session).resync_point_storage(
        "asc7181", apply=True, actor="admin", auto=True
    )

    assert report["mode"] == "auto"
    assert report["typeCodeFixed"] is None
    assert report["trimmedColumns"] == []
    assert report["orphansRemoved"] == []
    assert not any(sql.startswith("UPDATE device_type") for sql, _ in session.writes)
    assert not any("SET td_column_name = TRIM(td_column_name)" in sql for sql, _ in session.writes)
    assert not any(
        sql.startswith("DELETE FROM point_storage_mapping") for sql, _ in session.writes
    )
