"""点位存储映射校准（points resync）。

直接改库（INSERT/UPDATE device_variable、改 device_type.type_code）会绕过 App/API 的
配置链：不写 point_storage_mapping、不递增 device.variable_config_version、
列名可能带空格、测点组计数不前进。writer 因此找不到映射，整帧数据留在 PEL 不入库。

本模块按 device_variable 把一台设备的存储映射校准回一致状态：
  1. device_type.type_code 去空格（仅 manual）；
  2. device_variable.td_column_name 去空格（仅 manual）；
  3. 缺少分组/列名的有效点位补分配：补分组与分配列名分开处理，
     已有合法且唯一的列名一律保留，不会被重新分配覆盖；
  4. 删除已不存在点位的孤儿映射（仅 manual）；
  5. 补齐有效点位的 point_storage_mapping；已存在的永久映射只校验不覆盖（auto）；
  6. 测点组 active/disabled/deleted/used 与 next_column_index 按实际行重算；
  7. 有任何变更就递增受影响测点组的 config_version 与 device.variable_config_version：
     collector 热加载后新帧带新版本，writer 据此自动刷新映射。

auto 模式供后台自动校准使用，只做“补齐缺失”，不改共享类型配置、不裁剪列名、
不删除/覆盖历史永久映射；发现冲突只报告。
check 模式只返回报告不改库；apply 模式在一个事务里完成。
"""
from __future__ import annotations

import re
from typing import TYPE_CHECKING, Any

from sqlalchemy import bindparam, text

from app.core.exceptions import ApiError

if TYPE_CHECKING:  # pragma: no cover
    from app.services.catalog import CatalogService

_IDENT_SANITIZE_RE = re.compile(r"[^0-9a-z_]")
_IDENTIFIER_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_COLUMN_SUFFIX_RE = re.compile(r"\d+")


def _clean_type_code(value: Any) -> str:
    return _IDENT_SANITIZE_RE.sub("", str(value or "").strip().lower())


def _clean_column(value: Any) -> str:
    return str(value or "").strip()


def _max_column_suffix(columns: set[str], type_code: str) -> int:
    highest = 0
    for column in columns:
        lower = column.lower()
        if not type_code or not lower.startswith(type_code):
            continue
        match = _COLUMN_SUFFIX_RE.fullmatch(lower[len(type_code):])
        if match:
            highest = max(highest, int(match.group(0)))
    return highest


def _group_no(value: str) -> int:
    match = re.search(r"(\d+)$", value)
    return int(match.group(1)) if match else 1


async def resync_point_storage(
    service: "CatalogService",
    device_code: str,
    *,
    apply: bool,
    actor: str,
    auto: bool = False,
) -> dict[str, Any]:
    session = service.session
    code = str(device_code or "").strip()
    if not code:
        raise ApiError(400, "deviceCode is required")

    device = (
        await session.execute(
            text(
                """
                SELECT d.id AS device_id, d.device_code, d.type_id,
                       COALESCE(dt.type_code, '') AS type_code
                FROM device AS d
                LEFT JOIN device_type AS dt ON dt.id = d.type_id
                WHERE TRIM(d.device_code) = :code
                LIMIT 1
                """
            ),
            {"code": code},
        )
    ).mappings().first()
    if device is None:
        raise ApiError(404, f"设备 {code} 不存在")

    device_id = int(device["device_id"])
    real_code = str(device["device_code"])
    raw_type_code = str(device["type_code"] or "")
    type_code = _clean_type_code(raw_type_code)
    if not type_code:
        raise ApiError(400, f"设备 {real_code} 没有有效的设备类型编码")

    report: dict[str, Any] = {
        "deviceCode": real_code,
        "mode": "auto" if auto else "manual",
        "applied": False,
        "typeCodeFixed": None,
        "trimmedColumns": [],
        "allocated": [],
        "attached": [],
        "groupsCreated": [],
        "groupsRecounted": [],
        "inserted": [],
        "updated": [],
        "orphansRemoved": [],
        "groupCountersFixed": [],
        "conflicts": [],
        "configVersionBumped": False,
    }

    if not auto and (
        raw_type_code != raw_type_code.strip() or raw_type_code.strip().lower() != type_code
    ):
        report["typeCodeFixed"] = {"from": raw_type_code, "to": raw_type_code.strip()}

    points = (
        await session.execute(
            text(
                """
                SELECT dv.id AS point_id, dv.point_group_id, dv.group_index,
                       dv.td_column_name, COALESCE(dv.var_type, '') AS var_type,
                       COALESCE(dv.deleted, 0) AS deleted,
                       COALESCE(dv.enable, 1) AS enable,
                       dpg.group_code,
                       dpg.device_id AS group_device_id
                FROM device_variable AS dv
                LEFT JOIN device_point_group AS dpg ON dpg.id = dv.point_group_id
                WHERE dv.device_id = :device_id
                ORDER BY dv.id
                """
            ),
            {"device_id": device_id},
        )
    ).mappings().all()

    groups = (
        await session.execute(
            text(
                """
                SELECT id, group_code, group_no, max_point_count,
                       active_point_count, disabled_point_count, deleted_point_count,
                       used_column_count, next_column_index, status
                FROM device_point_group
                WHERE device_id = :device_id
                ORDER BY group_no, id
                """
            ),
            {"device_id": device_id},
        )
    ).mappings().all()

    mapping_available = await service._point_storage_mapping_available()
    own_mappings: dict[int, dict[str, Any]] = {}
    foreign_mappings: dict[int, dict[str, Any]] = {}
    if mapping_available:
        rows = (
            await session.execute(
                text(
                    """
                    SELECT point_id, device_code, device_type_code, stable_name,
                           child_table, group_code, td_column_name, var_type
                    FROM point_storage_mapping
                    WHERE device_code = :device_code
                    """
                ),
                {"device_code": real_code},
            )
        ).mappings().all()
        for row in rows:
            own_mappings[int(row["point_id"])] = dict(row)

        point_ids = [int(p["point_id"]) for p in points]
        if point_ids:
            stmt = text(
                """
                SELECT point_id, device_code, device_type_code, stable_name,
                       child_table, group_code, td_column_name, var_type
                FROM point_storage_mapping
                WHERE point_id IN :ids
                """
            ).bindparams(bindparam("ids", expanding=True))
            rows = (await session.execute(stmt, {"ids": point_ids})).mappings().all()
            for row in rows:
                point_id = int(row["point_id"])
                if point_id in own_mappings:
                    continue
                if _clean_column(row["device_code"]) == real_code:
                    own_mappings[point_id] = dict(row)
                else:
                    foreign_mappings[point_id] = dict(row)

    point_ids_all = {int(p["point_id"]) for p in points}
    if not auto:
        for point_id in sorted(set(own_mappings) - point_ids_all):
            report["orphansRemoved"].append(point_id)

    # 列名占用表：所有点位（含逻辑删除）+ 仍存在的永久映射，防止补分配撞列。
    column_owner: dict[str, int] = {}
    for point in sorted(points, key=lambda p: int(p["point_id"])):
        column = _clean_column(point["td_column_name"])
        if column:
            column_owner.setdefault(column, int(point["point_id"]))
    for point_id, mapping in own_mappings.items():
        if point_id in point_ids_all:
            column = _clean_column(mapping["td_column_name"])
            if column:
                column_owner.setdefault(column, point_id)

    # 测点组状态：id 来自数据库（新建组在 apply 时才有 id），计数按点位行重算。
    states: dict[str, dict[str, Any]] = {}
    group_order: list[str] = []
    for group in groups:
        group_code = str(group["group_code"] or "").strip().lower()
        if not group_code:
            continue
        group_order.append(group_code)
        states[group_code] = {
            "id": int(group["id"]),
            "max": int(group["max_point_count"] or 3072),
            "stored": {
                "active": int(group["active_point_count"] or 0),
                "disabled": int(group["disabled_point_count"] or 0),
                "deleted": int(group["deleted_point_count"] or 0),
                "used": int(group["used_column_count"] or 0),
                "next": int(group["next_column_index"] or 1),
                "status": str(group["status"] or "active"),
            },
            "active": 0,
            "disabled": 0,
            "deleted": 0,
            "columns": set(),
            "indices": set(),
            "index_owners": {},
            "next_floor": int(group["next_column_index"] or 1),
        }

    def _own_group_code(point: dict[str, Any]) -> str | None:
        if point["point_group_id"] is None or point["group_device_id"] is None:
            return None
        try:
            if int(point["group_device_id"]) != device_id:
                return None
        except (TypeError, ValueError):
            return None
        group_code = str(point["group_code"] or "").strip().lower()
        return group_code if group_code in states else None

    for point in points:
        group_code = _own_group_code(point)
        if group_code is None:
            continue
        state = states[group_code]
        if int(point["deleted"] or 0):
            state["deleted"] += 1
        elif int(point["enable"] or 0) == 1:
            state["active"] += 1
        else:
            state["disabled"] += 1
        column = _clean_column(point["td_column_name"])
        if column:
            state["columns"].add(column)
        index = int(point["group_index"] or 0)
        if index > 0:
            state["indices"].add(index)
            state["index_owners"].setdefault(index, int(point["point_id"]))

    def _ensure_planned_group(group_code: str) -> dict[str, Any]:
        if group_code in states:
            return states[group_code]
        states[group_code] = {
            "id": None,
            "max": 3072,
            "stored": None,
            "active": 0,
            "disabled": 0,
            "deleted": 0,
            "columns": set(),
            "indices": set(),
            "index_owners": {},
            "next_floor": 1,
        }
        group_order.append(group_code)
        report["groupsCreated"].append({"groupId": None, "groupCode": group_code})
        return states[group_code]

    def _next_group_code() -> str:
        highest = 0
        for group_code in group_order:
            highest = max(highest, _group_no(group_code))
        return f"g{highest + 1:03d}"

    def _pick_attach_group(column: str) -> str:
        for group_code in group_order:
            state = states[group_code]
            used = len(state["columns"]) + (0 if column in state["columns"] else 1)
            if used <= state["max"]:
                return group_code
        group_code = _next_group_code()
        _ensure_planned_group(group_code)
        return group_code

    def _pick_allocate_group() -> str:
        for group_code in group_order:
            if len(states[group_code]["columns"]) < states[group_code]["max"]:
                return group_code
        group_code = _next_group_code()
        _ensure_planned_group(group_code)
        return group_code

    def _free_index(state: dict[str, Any], point_id: int, preferred: int | None) -> int:
        if preferred and preferred > 0 and state["index_owners"].get(preferred) in (None, point_id):
            return preferred
        index = max(state["indices"], default=0) + 1
        while state["index_owners"].get(index) not in (None, point_id):
            index += 1
        return index

    def _plan_mapping(
        point_id: int, desired: dict[str, str]
    ) -> dict[str, Any] | None:
        if point_id in foreign_mappings:
            report["conflicts"].append(
                {"pointId": point_id, "reason": "点位已有其它设备的永久映射，未改写"}
            )
            return None
        current = own_mappings.get(point_id)
        if current is None:
            report["inserted"].append(point_id)
            return {"pointId": point_id, "action": "insert", "desired": desired}
        if _mapping_matches(current, desired):
            return None
        if auto:
            report["conflicts"].append(
                {
                    "pointId": point_id,
                    "reason": "永久映射与当前点位配置不一致（分组/列/类型），自动校准不覆盖历史绑定",
                }
            )
            return None
        report["updated"].append(point_id)
        return {"pointId": point_id, "action": "update", "desired": desired}

    attach_actions: list[dict[str, Any]] = []
    allocate_actions: list[dict[str, Any]] = []
    mapping_actions: list[dict[str, Any]] = []

    for point in points:
        point_id = int(point["point_id"])
        if int(point["deleted"] or 0):
            continue
        raw_column = point["td_column_name"]
        column = _clean_column(raw_column)
        if raw_column is not None and column and column != raw_column and not auto:
            report["trimmedColumns"].append(
                {"pointId": point_id, "from": raw_column, "to": column}
            )
        if column and not _IDENTIFIER_RE.match(column):
            report["conflicts"].append(
                {"pointId": point_id, "reason": f"列名不合法：{raw_column!r}，请手工修正"}
            )
            continue
        if column:
            owner = column_owner.get(column)
            if owner is not None and owner != point_id:
                report["conflicts"].append(
                    {"pointId": point_id, "reason": f"列名 {column} 已被点位 {owner} 占用"}
                )
                continue

        own_group = _own_group_code(point)
        if own_group is None and point["point_group_id"] is not None:
            if point["group_device_id"] is not None:
                report["conflicts"].append(
                    {
                        "pointId": point_id,
                        "reason": "点位指向其它设备的分组，已回挂到本设备分组",
                    }
                )
            elif point["group_code"]:
                report["conflicts"].append(
                    {
                        "pointId": point_id,
                        "reason": "点位指向的分组不存在，已回挂到本设备分组",
                    }
                )

        if not column:
            target = own_group or _pick_allocate_group()
            allocate_actions.append({"point": point, "groupCode": target})
            report["allocated"].append({"pointId": point_id, "groupCode": target})
            continue

        target = own_group or _pick_attach_group(column)
        state = _ensure_planned_group(target)
        preferred = None
        if own_group == target:
            old_index = int(point["group_index"] or 0)
            if old_index > 0:
                preferred = old_index
        if preferred is None:
            lower = column.lower()
            if type_code and lower.startswith(type_code):
                match = _COLUMN_SUFFIX_RE.fullmatch(lower[len(type_code):])
                if match:
                    preferred = int(match.group(0))
        index = _free_index(state, point_id, preferred)
        if own_group == target:
            old_index = int(point["group_index"] or 0)
            if old_index > 0 and old_index != index and state["index_owners"].get(old_index) == point_id:
                state["index_owners"].pop(old_index, None)
                state["indices"].discard(old_index)
        state["indices"].add(index)
        state["index_owners"][index] = point_id
        state["columns"].add(column)
        if own_group is None:
            if int(point["enable"] or 0) == 1:
                state["active"] += 1
            else:
                state["disabled"] += 1

        if own_group != target or int(point["group_index"] or 0) != index:
            report["attached"].append(
                {"pointId": point_id, "groupCode": target, "groupIndex": index}
            )
            attach_actions.append(
                {"pointId": point_id, "target": target, "index": index}
            )

        if mapping_available:
            desired = _desired_mapping(
                real_code, type_code, target, column, point["var_type"]
            )
            action = _plan_mapping(point_id, desired)
            if action is not None:
                mapping_actions.append(action)

    counter_changed = _plan_group_counters(states, type_code, report)

    changed = bool(
        report["typeCodeFixed"]
        or report["trimmedColumns"]
        or report["allocated"]
        or report["attached"]
        or report["groupsCreated"]
        or report["inserted"]
        or report["updated"]
        or report["orphansRemoved"]
        or counter_changed
    )
    if not apply or not changed:
        return report

    try:
        if report["typeCodeFixed"]:
            await session.execute(
                text("UPDATE device_type SET type_code = TRIM(type_code) WHERE id = :type_id"),
                {"type_id": int(device["type_id"])},
            )
        if report["trimmedColumns"]:
            await session.execute(
                text(
                    """
                    UPDATE device_variable
                    SET td_column_name = TRIM(td_column_name)
                    WHERE device_id = :device_id AND td_column_name <> TRIM(td_column_name)
                    """
                ),
                {"device_id": device_id},
            )
        if mapping_available and report["orphansRemoved"]:
            await session.execute(
                text(
                    "DELETE FROM point_storage_mapping WHERE device_code = :device_code AND point_id IN :ids"
                ).bindparams(bindparam("ids", expanding=True)),
                {"device_code": real_code, "ids": report["orphansRemoved"]},
            )

        # 计划中的新分组先落库拿到 id（只建组，不分配列）。
        for entry in report["groupsCreated"]:
            group_code = entry["groupCode"]
            if entry["groupId"] is not None:
                states[group_code]["id"] = int(entry["groupId"])
                continue
            row = await service._ensure_point_group_for_update(
                device_id=device_id, group_code=group_code, actor=actor
            )
            group_id = int(row["id"])
            entry["groupId"] = group_id
            state = states[group_code]
            state["id"] = group_id
            state["max"] = int(row.get("max_point_count") or 3072)
            state["stored"] = {
                "active": int(row.get("active_point_count") or 0),
                "disabled": int(row.get("disabled_point_count") or 0),
                "deleted": int(row.get("deleted_point_count") or 0),
                "used": int(row.get("used_column_count") or 0),
                "next": int(row.get("next_column_index") or 1),
                "status": str(row.get("status") or "active"),
            }

        # 先把计数/下一个列号追上实际占用，分配器才不会在已占列上来回跳。
        await _write_group_counters(session, states, type_code)

        for item in attach_actions:
            await session.execute(
                text(
                    """
                    UPDATE device_variable
                    SET point_group_id = :point_group_id, group_index = :group_index
                    WHERE id = :point_id
                    """
                ),
                {
                    "point_group_id": states[item["target"]]["id"],
                    "group_index": item["index"],
                    "point_id": item["pointId"],
                },
            )

        for item in allocate_actions:
            point = item["point"]
            point_id = int(point["point_id"])
            slot = await service._allocate_point_slot_for_update(
                device_id=device_id,
                group_code=item["groupCode"],
                actor=actor,
                type_code=type_code,
            )
            await session.execute(
                text(
                    """
                    UPDATE device_variable
                    SET point_group_id = :point_group_id, group_index = :group_index,
                        td_column_name = :td_column_name
                    WHERE id = :point_id
                    """
                ),
                {
                    "point_group_id": slot["point_group_id"],
                    "group_index": slot["group_index"],
                    "td_column_name": slot["td_column_name"],
                    "point_id": point_id,
                },
            )
            # 同一事务里连续分配时同步推进库里的下一个列号；否则下一轮分配还会从
            # 旧列号逐列试探已占列，批量补点位会退化成 O(N²)。
            await session.execute(
                text(
                    """
                    UPDATE device_point_group
                    SET next_column_index = :next,
                        used_column_count = used_column_count + 1,
                        update_time = NOW()
                    WHERE id = :point_group_id
                    """
                ),
                {
                    "next": int(slot["group_index"]) + 1,
                    "point_group_id": int(slot["point_group_id"]),
                },
            )
            for entry in report["allocated"]:
                if entry["pointId"] == point_id:
                    entry["groupCode"] = slot["group_code"]
                    entry["tdColumnName"] = slot["td_column_name"]
                    break

            group_code = str(slot["group_code"] or "").strip().lower()
            if group_code not in states:
                states[group_code] = {
                    "id": int(slot["point_group_id"]),
                    "max": 3072,
                    "stored": None,
                    "active": 0,
                    "disabled": 0,
                    "deleted": 0,
                    "columns": set(),
                    "indices": set(),
                    "index_owners": {},
                    "next_floor": 1,
                }
                group_order.append(group_code)
                report["groupsCreated"].append(
                    {"groupId": int(slot["point_group_id"]), "groupCode": group_code}
                )
            state = states[group_code]
            state["id"] = int(slot["point_group_id"])
            state["columns"].add(str(slot["td_column_name"]))
            state["indices"].add(int(slot["group_index"]))
            state["index_owners"][int(slot["group_index"])] = point_id
            state["next_floor"] = max(state["next_floor"], int(slot["group_index"]) + 1)
            if int(point["deleted"] or 0):
                state["deleted"] += 1
            elif int(point["enable"] or 1) == 1:
                state["active"] += 1
            else:
                state["disabled"] += 1
            if mapping_available:
                desired = _desired_mapping(
                    real_code,
                    type_code,
                    group_code,
                    str(slot["td_column_name"]),
                    point["var_type"],
                )
                action = _plan_mapping(point_id, desired)
                if action is not None:
                    mapping_actions.append(action)

        await _write_group_counters(session, states, type_code)
        _refresh_group_records(states, type_code, report)

        for action in mapping_actions:
            desired = action["desired"]
            if action["action"] == "insert":
                await service._insert_point_storage_mapping(
                    point_id=action["pointId"],
                    device_code=real_code,
                    device_type_code=type_code,
                    point_slot={
                        "group_code": desired["group_code"],
                        "td_column_name": desired["td_column_name"],
                    },
                    var_type=desired["var_type"],
                )
            else:
                await session.execute(
                    text(
                        """
                        UPDATE point_storage_mapping
                        SET device_code = :device_code, device_type_code = :device_type_code,
                            stable_name = :stable_name, child_table = :child_table,
                            group_code = :group_code, td_column_name = :td_column_name,
                            var_type = :var_type
                        WHERE point_id = :point_id
                        """
                    ),
                    {**desired, "point_id": action["pointId"]},
                )

        bumped: set[str] = set()
        for item in attach_actions:
            bumped.add(item["target"])
        for item in allocate_actions:
            group_code = next(
                (
                    entry["groupCode"]
                    for entry in report["allocated"]
                    if entry["pointId"] == int(item["point"]["point_id"])
                ),
                None,
            )
            if group_code:
                bumped.add(str(group_code).strip().lower())
        for action in mapping_actions:
            bumped.add(str(action["desired"]["group_code"]).strip().lower())

        group_ids = [
            states[group_code]["id"]
            for group_code in sorted(bumped)
            if group_code in states and states[group_code]["id"] is not None
        ]
        if group_ids:
            await session.execute(
                text(
                    """
                    UPDATE device_point_group
                    SET config_version = config_version + 1, update_time = NOW()
                    WHERE id IN :ids
                    """
                ).bindparams(bindparam("ids", expanding=True)),
                {"ids": group_ids},
            )
            await service._bump_device_variable_config(device_id)
            report["configVersionBumped"] = True
        await session.commit()
    except Exception:
        await session.rollback()
        raise

    report["applied"] = True
    return report


def _desired_mapping(
    device_code: str, type_code: str, group_code: str, column: str, var_type: Any
) -> dict[str, str]:
    return {
        "device_code": device_code,
        "device_type_code": type_code,
        "stable_name": f"sd{type_code}",
        "child_table": device_code,
        "group_code": group_code,
        "td_column_name": column,
        "var_type": str(var_type or ""),
    }


def _mapping_matches(current: dict[str, Any], desired: dict[str, str]) -> bool:
    return all(
        _clean_column(current.get(key)) == _clean_column(value)
        for key, value in desired.items()
    )


def _plan_group_counters(
    states: dict[str, dict[str, Any]], type_code: str, report: dict[str, Any]
) -> bool:
    """按当前点位行计算分组计数；返回是否需要写库（stored 与服务端不一致）。"""
    changed = False
    for group_code, state in states.items():
        desired = _desired_counters(state, type_code)
        stored = state["stored"]
        if stored is not None and all(stored.get(key) == desired[key] for key in desired):
            continue
        changed = True
        report["groupsRecounted"].append(
            {
                "groupCode": group_code,
                "activePointCount": desired["active"],
                "disabledPointCount": desired["disabled"],
                "deletedPointCount": desired["deleted"],
                "usedColumnCount": desired["used"],
                "nextColumnIndex": desired["next"],
            }
        )
        if stored is None or stored.get("next") != desired["next"]:
            report["groupCountersFixed"].append(
                {"groupCode": group_code, "nextColumnIndex": desired["next"]}
            )
    return changed


def _desired_counters(state: dict[str, Any], type_code: str) -> dict[str, Any]:
    used = len(state["columns"])
    next_index = max(
        int(state.get("next_floor") or 1),
        used + 1,
        _max_column_suffix(state["columns"], type_code) + 1,
    )
    status = "full" if state["max"] > 0 and used >= state["max"] else "active"
    return {
        "active": state["active"],
        "disabled": state["disabled"],
        "deleted": state["deleted"],
        "used": used,
        "next": next_index,
        "status": status,
    }


async def _write_group_counters(session, states: dict[str, dict[str, Any]], type_code: str) -> None:
    for state in states.values():
        if state["id"] is None:
            continue
        desired = _desired_counters(state, type_code)
        stored = state["stored"]
        if stored is not None and all(stored.get(key) == desired[key] for key in desired):
            continue
        await session.execute(
            text(
                """
                UPDATE device_point_group
                SET active_point_count = :active,
                    disabled_point_count = :disabled,
                    deleted_point_count = :deleted,
                    used_column_count = :used,
                    next_column_index = :next,
                    status = :status,
                    update_time = NOW()
                WHERE id = :group_id
                """
            ),
            {"group_id": state["id"], **desired},
        )
        state["stored"] = dict(desired)


def _refresh_group_records(
    states: dict[str, dict[str, Any]], type_code: str, report: dict[str, Any]
) -> None:
    """分配列后计数会再次变化，把已报告的记录更新为最终值。"""
    recorded = {entry["groupCode"]: entry for entry in report["groupsRecounted"]}
    for group_code, state in states.items():
        entry = recorded.get(group_code)
        if entry is None:
            continue
        desired = _desired_counters(state, type_code)
        entry.update(
            {
                "activePointCount": desired["active"],
                "disabledPointCount": desired["disabled"],
                "deletedPointCount": desired["deleted"],
                "usedColumnCount": desired["used"],
                "nextColumnIndex": desired["next"],
            }
        )
