"""Backend 自动发现与校准后台任务。

直接改 MySQL 插入设备/点位会绕过 App 的配置链：没有测点组、没有列名、
没有 point_storage_mapping、也没有递增配置版本。本任务按固定周期：

  1. 读取所有设备的点位/分组/永久映射，逐设备计算**内容摘要**；
  2. 摘要与上次校准后保存的摘要不同（或从未校准过）的设备才进入校准；
  3. 每台设备在一个事务里复查摘要，再调用 points resync（auto 模式）；
  4. 校准成功后写回摘要；必要时（有实际写入）广播 Ingest 控制缓存失效。

摘要只包含配置内容（设备类型/启用、点位地址/类型/周期/存储/组/列名/启用/删除、
分组编码/容量、永久映射），**不包含** update_time、在线状态、计数器和
next_column_index，避免校准器自己的计数写入造成版本自增死循环。

写回的是**校准前**的摘要：如果校准期间 App 又提交了新配置，下一轮摘要仍会
不一致并重新校准，不会把并发写入误标成"已校准"。代价是真正发生补写的设备
会在下一轮再做一次无副作用的复查。

多 Worker/多实例用 MySQL 命名锁（GET_LOCK）协调，同一时刻只有一个扫描器；
拿不到锁直接跳过本轮。单设备失败只记录（日志按设备限速），下一轮重试。
本任务不写 device_assignment、不选择采集节点：未分配节点的新设备仍显示待分配。
"""

from __future__ import annotations

import asyncio
from collections import defaultdict
import hashlib
import logging
import time
from collections.abc import Sequence
from typing import TYPE_CHECKING, Any

from sqlalchemy import bindparam, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.db.mysql import get_mysql_engine, get_mysql_session_factory

if TYPE_CHECKING:  # pragma: no cover
    from sqlalchemy.ext.asyncio import AsyncEngine

logger = logging.getLogger("backend.catalog_reconcile")

ACTOR = "catalog_reconcile"
SCAN_INTERVAL_SECONDS = 10.0
STARTUP_DELAY_SECONDS = 5.0
# 每轮最多校准多少台设备：发现阶段每轮都做，校准按上限分批，避免一次卡住事件循环。
MAX_CALIBRATIONS_PER_SCAN = 20
# 摘要算法版本：算法变化后旧摘要全部失效，重新校准一轮。
DIGEST_VERSION = "v1"
_ERROR_LOG_INTERVAL_SECONDS = 60.0
_LOCK_NAME_PREFIX = "datawatch:catalog_reconcile"

_CREATE_DIGEST_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS device_config_digest (
    device_id BIGINT NOT NULL PRIMARY KEY,
    digest CHAR(64) NOT NULL,
    update_time DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
"""

_schema_ready = False
_last_error_log: dict[int, float] = {}
_task: asyncio.Task[None] | None = None


def _int(value: Any) -> int:
    return int(value or 0)


def _text(value: Any) -> str:
    return "" if value is None else str(value)


def compute_digest(
    *,
    device: dict[str, Any],
    groups: Sequence[dict[str, Any]],
    points: Sequence[dict[str, Any]],
    mappings: Sequence[dict[str, Any]],
) -> str:
    """一台设备配置内容的稳定摘要（字段顺序、行顺序无关）。"""
    lines = [
        f"{DIGEST_VERSION}|device|{_int(device.get('device_id'))}|"
        f"{_text(device.get('device_code')).strip()}|"
        f"{_int(device.get('type_id'))}|{_text(device.get('type_code'))}|"
        f"{_int(device.get('enable'))}"
    ]
    for group in groups:
        lines.append(
            f"{DIGEST_VERSION}|group|{_int(group.get('id'))}|"
            f"{_text(group.get('group_code')).strip().lower()}|"
            f"{_int(group.get('max_point_count'))}"
        )
    for point in points:
        lines.append(
            f"{DIGEST_VERSION}|point|{_int(point.get('id'))}|"
            f"{_int(point.get('var_seq'))}|{_text(point.get('var_type'))}|"
            f"{_text(point.get('var_address'))}|{_int(point.get('scan_rate'))}|"
            f"{_int(point.get('is_storage'))}|{_text(point.get('td_column_name'))}|"
            f"{_int(point.get('point_group_id'))}|{_int(point.get('group_index'))}|"
            f"{_int(point.get('enable'))}|{_int(point.get('deleted'))}"
        )
    for mapping in mappings:
        lines.append(
            f"{DIGEST_VERSION}|mapping|{_int(mapping.get('point_id'))}|"
            f"{_text(mapping.get('device_code')).strip()}|"
            f"{_text(mapping.get('group_code')).strip().lower()}|"
            f"{_text(mapping.get('td_column_name'))}|{_text(mapping.get('var_type'))}"
        )
    payload = "\n".join(sorted(lines)).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def build_digests(
    *,
    devices: Sequence[dict[str, Any]],
    groups: Sequence[dict[str, Any]],
    points: Sequence[dict[str, Any]],
    mappings: Sequence[dict[str, Any]],
) -> dict[int, str]:
    """按设备分组行并计算摘要。

    永久映射按 ``device_code`` 归属（与 writer 查询映射的口径一致）；
    device_code 匹配不上的映射不属于任何设备，不参与摘要。
    """
    device_by_id = {_int(row.get("device_id")): row for row in devices}
    code_to_id: dict[str, int] = {}
    for device_id, row in device_by_id.items():
        code_to_id.setdefault(_text(row.get("device_code")).strip(), device_id)

    groups_by_device: dict[int, list[dict[str, Any]]] = defaultdict(list)
    for row in groups:
        device_id = _int(row.get("device_id"))
        if device_id in device_by_id:
            groups_by_device[device_id].append(row)

    points_by_device: dict[int, list[dict[str, Any]]] = defaultdict(list)
    for row in points:
        device_id = _int(row.get("device_id"))
        if device_id in device_by_id:
            points_by_device[device_id].append(row)

    mappings_by_device: dict[int, list[dict[str, Any]]] = defaultdict(list)
    for row in mappings:
        device_id = code_to_id.get(_text(row.get("device_code")).strip())
        if device_id is not None:
            mappings_by_device[device_id].append(row)

    return {
        device_id: compute_digest(
            device=row,
            groups=groups_by_device[device_id],
            points=points_by_device[device_id],
            mappings=mappings_by_device[device_id],
        )
        for device_id, row in device_by_id.items()
    }


def select_changed(current: dict[int, str], stored: dict[int, str]) -> list[int]:
    """返回摘要缺失或变化的设备 ID（升序）。"""
    return sorted(
        device_id
        for device_id, digest in current.items()
        if stored.get(device_id) != digest
    )


async def _mapping_table_available(session: AsyncSession) -> bool:
    count = (
        await session.execute(
            text(
                """
                SELECT COUNT(*)
                FROM information_schema.TABLES
                WHERE TABLE_SCHEMA = DATABASE()
                  AND TABLE_NAME = 'point_storage_mapping'
                """
            )
        )
    ).scalar_one()
    return _int(count) > 0


async def discover_changed_devices(session_factory) -> list[dict[str, Any]]:
    """读取全量配置并返回摘要有变化的设备。"""
    async with session_factory() as session:
        devices = (
            await session.execute(
                text(
                    """
                    SELECT d.id AS device_id, d.device_code AS device_code,
                           d.type_id AS type_id, COALESCE(dt.type_code, '') AS type_code,
                           COALESCE(d.enable, 0) AS enable
                    FROM device AS d
                    LEFT JOIN device_type AS dt ON dt.id = d.type_id
                    ORDER BY d.id
                    """
                )
            )
        ).mappings().all()
        groups = (
            await session.execute(
                text(
                    """
                    SELECT id, device_id, group_code, max_point_count
                    FROM device_point_group
                    ORDER BY device_id, id
                    """
                )
            )
        ).mappings().all()
        points = (
            await session.execute(
                text(
                    """
                    SELECT id, device_id, var_seq, var_type, var_address, scan_rate,
                           is_storage, td_column_name, point_group_id, group_index,
                           COALESCE(enable, 0) AS enable, COALESCE(deleted, 0) AS deleted
                    FROM device_variable
                    ORDER BY device_id, id
                    """
                )
            )
        ).mappings().all()
        mappings: list[Any] = []
        if await _mapping_table_available(session):
            mappings = (
                await session.execute(
                    text(
                        """
                        SELECT point_id, device_code, group_code, td_column_name, var_type
                        FROM point_storage_mapping
                        ORDER BY point_id
                        """
                    )
                )
            ).mappings().all()
        stored_rows = (
            await session.execute(
                text("SELECT device_id, digest FROM device_config_digest")
            )
        ).mappings().all()

        current = build_digests(
            devices=devices, groups=groups, points=points, mappings=mappings
        )
        stored = {_int(row["device_id"]): str(row["digest"]) for row in stored_rows}
        changed_ids = select_changed(current, stored)

        stale_ids = [device_id for device_id in stored if device_id not in current]
        if stale_ids:
            await session.execute(
                text(
                    "DELETE FROM device_config_digest WHERE device_id IN :ids"
                ).bindparams(bindparam("ids", expanding=True)),
                {"ids": stale_ids},
            )
            await session.commit()

        device_by_id = {_int(row["device_id"]): row for row in devices}
        return [
            {
                "device_id": device_id,
                "device_code": _text(device_by_id[device_id]["device_code"]).strip(),
                "digest": current[device_id],
            }
            for device_id in changed_ids
        ]


async def _compute_digest_for_device(
    session: AsyncSession, device_id: int
) -> str | None:
    """单设备摘要（校准事务内复查用）；设备已不存在时返回 None。"""
    device = (
        await session.execute(
            text(
                """
                SELECT d.id AS device_id, d.device_code AS device_code,
                       d.type_id AS type_id, COALESCE(dt.type_code, '') AS type_code,
                       COALESCE(d.enable, 0) AS enable
                FROM device AS d
                LEFT JOIN device_type AS dt ON dt.id = d.type_id
                WHERE d.id = :device_id
                LIMIT 1
                """
            ),
            {"device_id": device_id},
        )
    ).mappings().first()
    if device is None:
        return None

    groups = (
        await session.execute(
            text(
                """
                SELECT id, device_id, group_code, max_point_count
                FROM device_point_group
                WHERE device_id = :device_id
                ORDER BY id
                """
            ),
            {"device_id": device_id},
        )
    ).mappings().all()
    points = (
        await session.execute(
            text(
                """
                SELECT id, device_id, var_seq, var_type, var_address, scan_rate,
                       is_storage, td_column_name, point_group_id, group_index,
                       COALESCE(enable, 0) AS enable, COALESCE(deleted, 0) AS deleted
                FROM device_variable
                WHERE device_id = :device_id
                ORDER BY id
                """
            ),
            {"device_id": device_id},
        )
    ).mappings().all()
    mappings: list[Any] = []
    if await _mapping_table_available(session):
        mappings = (
            await session.execute(
                text(
                    """
                    SELECT point_id, device_code, group_code, td_column_name, var_type
                    FROM point_storage_mapping
                    WHERE device_code = :device_code
                    ORDER BY point_id
                    """
                ),
                {"device_code": _text(device["device_code"]).strip()},
            )
        ).mappings().all()

    return compute_digest(
        device=device, groups=groups, points=points, mappings=mappings
    )


def _make_service(session: AsyncSession):
    from app.db.tdengine import get_tdengine_client
    from app.services.catalog import CatalogService

    return CatalogService(session, get_tdengine_client())


async def calibrate_device(
    device: dict[str, Any], *, session_factory=None
) -> dict[str, Any]:
    """在一个事务里复查摘要并校准一台设备；成功后才写回摘要。"""
    factory = session_factory or get_mysql_session_factory()
    device_id = _int(device["device_id"])
    async with factory() as session:
        try:
            # 与 App 对该设备的写入串行化；随后在事务内重新读取摘要，避免重复补组。
            await session.execute(
                text("SELECT id FROM device WHERE id = :device_id FOR UPDATE"),
                {"device_id": device_id},
            )
            stored = (
                await session.execute(
                    text(
                        "SELECT digest FROM device_config_digest WHERE device_id = :device_id"
                    ),
                    {"device_id": device_id},
                )
            ).scalar_one_or_none()
            current = await _compute_digest_for_device(session, device_id)

            if current is None:
                if stored is not None:
                    await session.execute(
                        text(
                            "DELETE FROM device_config_digest WHERE device_id = :device_id"
                        ),
                        {"device_id": device_id},
                    )
                    await session.commit()
                return {"deviceId": device_id, "applied": False, "skipped": "device_missing"}

            if stored is not None and str(stored) == current:
                return {"deviceId": device_id, "applied": False, "skipped": "reconciled"}

            service = _make_service(session)
            report = await service.resync_point_storage(
                str(device["device_code"]), apply=True, actor=ACTOR, auto=True
            )
            await session.execute(
                text(
                    """
                    INSERT INTO device_config_digest (device_id, digest)
                    VALUES (:device_id, :digest)
                    ON DUPLICATE KEY UPDATE digest = VALUES(digest), update_time = NOW()
                    """
                ),
                {"device_id": device_id, "digest": current},
            )
            await session.commit()
            return {
                "deviceId": device_id,
                "applied": bool(report.get("applied")),
                "report": report,
            }
        except Exception:
            await session.rollback()
            raise


async def _ensure_schema(engine: "AsyncEngine") -> None:
    global _schema_ready
    if _schema_ready:
        return
    async with engine.begin() as connection:
        await connection.execute(text(_CREATE_DIGEST_TABLE_SQL))
    _schema_ready = True


def _lock_name() -> str:
    return f"{_LOCK_NAME_PREFIX}:{get_settings().mysql_database}"[:64]


def _log_device_error(device_id: int, exc: Exception) -> None:
    now = time.monotonic()
    if now - _last_error_log.get(device_id, 0.0) < _ERROR_LOG_INTERVAL_SECONDS:
        return
    _last_error_log[device_id] = now
    logger.warning(
        "[catalog_reconcile] device=%s calibration failed: %s", device_id, exc
    )


async def _publish_invalidation() -> None:
    from app.api.routes.distributed_nodes import _publish_control_invalidation

    await _publish_control_invalidation({"scope": "assignments"})
    await _publish_control_invalidation({"scope": "mappings"})


async def run_scan_once(
    *,
    engine: "AsyncEngine" | None = None,
    session_factory=None,
    discover=None,
    calibrate=None,
    publish=None,
) -> dict[str, Any]:
    """执行一轮：拿锁 → 重建摘要 → 校准变化设备 → 必要时广播失效。"""
    engine = engine if engine is not None else get_mysql_engine()
    factory = session_factory if session_factory is not None else get_mysql_session_factory()
    discover = discover or discover_changed_devices
    calibrate = calibrate or calibrate_device
    publish = publish or _publish_invalidation

    lock_name = _lock_name()
    async with engine.connect() as lock_conn:
        acquired = (
            await lock_conn.execute(
                text("SELECT GET_LOCK(:name, 0)"), {"name": lock_name}
            )
        ).scalar_one()
        if _int(acquired) != 1:
            return {
                "skipped": "lock_busy",
                "discovered": 0,
                "calibrated": [],
                "unchanged": [],
                "errors": [],
                "limited": False,
            }
        try:
            await _ensure_schema(engine)
            changed = list(await discover(factory))
            selected = changed[:MAX_CALIBRATIONS_PER_SCAN]

            calibrated: list[int] = []
            unchanged: list[int] = []
            errors: list[dict[str, Any]] = []
            for device in selected:
                try:
                    result = await calibrate(device, session_factory=factory)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    device_id = _int(device["device_id"])
                    errors.append({"deviceId": device_id, "error": str(exc)})
                    _log_device_error(device_id, exc)
                    continue
                if result.get("applied"):
                    calibrated.append(_int(device["device_id"]))
                else:
                    unchanged.append(_int(device["device_id"]))

            if calibrated:
                try:
                    await publish()
                except asyncio.CancelledError:
                    raise
                except Exception:
                    logger.exception(
                        "[catalog_reconcile] failed to publish cache invalidation"
                    )

            return {
                "skipped": None,
                "discovered": len(changed),
                "calibrated": calibrated,
                "unchanged": unchanged,
                "errors": errors,
                "limited": len(changed) > len(selected),
            }
        finally:
            try:
                await lock_conn.execute(
                    text("SELECT RELEASE_LOCK(:name)"), {"name": lock_name}
                )
            except Exception:
                logger.warning("[catalog_reconcile] failed to release DB lock")


async def _run_loop() -> None:
    await asyncio.sleep(STARTUP_DELAY_SECONDS)
    while True:
        try:
            stats = await run_scan_once()
            if stats.get("calibrated") or stats.get("errors"):
                logger.info("[catalog_reconcile] scan result: %s", stats)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # 单轮失败不终止循环
            logger.warning("[catalog_reconcile] scan failed: %s", exc)
        await asyncio.sleep(SCAN_INTERVAL_SECONDS)


async def start_catalog_reconcile() -> None:
    global _task
    if _task is not None and not _task.done():
        return
    _task = asyncio.create_task(_run_loop())


async def stop_catalog_reconcile() -> None:
    global _task
    if _task is None:
        return
    _task.cancel()
    try:
        await _task
    except asyncio.CancelledError:
        pass
    _task = None
