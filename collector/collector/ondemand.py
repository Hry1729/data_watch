"""一次性批量读取：复用设备上已经连着的驱动和 S7 合包规划。

不新建 PLC 连接，也不写正式点表。驱动自己的 ``_read_lock`` / ``_client_lock``
仍由 ``driver.read`` 持有，调度器不会把正在进行的读取消掉。
"""

from __future__ import annotations

import importlib
import re
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

from core.quality_codes import QUALITY_BAD, QUALITY_GOOD
from drivers.base import MISSING_RESULT, ReadBlock

_DB_WIDTH = {
    "DBX": "BOOL",
    "DBB": "BYTE",
    "DBW": "INT",
    "DBD": "REAL",
}
_AREA_WIDTH = {
    "": "BOOL",
    "B": "BYTE",
    "W": "INT",
    "D": "REAL",
}
_BYTE_WIDTH = {
    "BOOL": 1,
    "BYTE": 1,
    "INT": 2,
    "WORD": 2,
    "DINT": 4,
    "DWORD": 4,
    "REAL": 4,
    "FLOAT": 4,
}


@dataclass(frozen=True)
class TagSpec:
    tag: str
    address: str
    data_type: str
    variable_id: str


def infer_data_type(address: str) -> str:
    text = str(address or "").strip().lstrip("%")
    db = re.match(r"^DB\d+\.(DBX|DBB|DBW|DBD)\d+(?:\.\d+)?$", text, re.IGNORECASE)
    if db:
        return _DB_WIDTH[db.group(1).upper()]
    area = re.match(r"^[IQM]([BWD])?\d+(?:\.\d+)?$", text, re.IGNORECASE)
    if area:
        return _AREA_WIDTH[(area.group(1) or "").upper()]
    return "BYTE"


def parse_tag_specs(items: Iterable[Any]) -> list[TagSpec]:
    """地址去重，保留第一次出现的数据类型。"""
    specs: list[TagSpec] = []
    seen: set[str] = set()
    for item in items:
        if isinstance(item, str):
            address = item.strip()
            data_type = infer_data_type(address)
            variable_id = address
            tag = address
        elif isinstance(item, Mapping):
            address = str(item.get("address") or item.get("ioAddress") or item.get("tag") or "").strip()
            variable_id = str(item.get("variableId") or item.get("variable_id") or item.get("id") or address).strip()
            tag = str(item.get("tag") or variable_id or address).strip()
            explicit = item.get("dataType") or item.get("data_type")
            data_type = str(explicit).upper() if explicit else infer_data_type(address)
        else:
            continue
        if not address or address in seen:
            continue
        seen.add(address)
        specs.append(TagSpec(tag=tag or address, address=address, data_type=data_type or "BYTE", variable_id=variable_id or address))
    return specs


def _s7_planner():
    try:
        return importlib.import_module("s7.planner")
    except ImportError:
        root = Path(__file__).resolve().parents[2] / "packages" / "s7"
        if str(root) not in sys.path:
            sys.path.insert(0, str(root))
        return importlib.import_module("s7.planner")


def _block_bytes(block: ReadBlock) -> int:
    kind = str(getattr(block, "data_type", "BYTE") or "BYTE").upper()
    count = int(getattr(block, "count", 1) or 1)
    if kind == "BYTE":
        return count
    return count * _BYTE_WIDTH.get(kind, 1)


def merge_stats(requested: int, specs: Sequence[TagSpec], blocks: Sequence[ReadBlock]) -> dict[str, Any]:
    sizes = [_block_bytes(block) for block in blocks]
    histogram: dict[str, int] = {}
    for size in sizes:
        key = str(size)
        histogram[key] = histogram.get(key, 0) + 1
    return {
        "requested_tag_count": int(requested),
        "deduplicated_tag_count": len(specs),
        "merged_block_count": len(blocks),
        "total_bytes": int(sum(sizes)),
        "pdu_distribution": sizes,
        "pdu_histogram": histogram,
    }


def build_plan(device: Any, specs: Sequence[TagSpec], *, requested: int | None = None) -> dict[str, Any]:
    from device.device import Variable

    variables = [
        Variable(
            variable_id=spec.variable_id,
            address=spec.address,
            data_type=spec.data_type,
        )
        for spec in specs
    ]
    hooks = getattr(device, "external_driver_hooks", None)
    planner = getattr(hooks, "build_read_plan", None) if hooks is not None else None
    decode = getattr(hooks, "decode_read_results", None) if hooks is not None else None
    protocol = str(getattr(device, "protocol", "s7") or "s7").lower()
    if planner is None and protocol in {"", "s7"}:
        module = _s7_planner()
        planner = module.build_read_plan
        if decode is None:
            decode = module.decode_read_results
    if planner is None:
        blocks = [ReadBlock(spec.address, count=1, data_type=spec.data_type) for spec in specs]
        result_map = {
            spec.variable_id: {"block_address": spec.address, "byte_offset": 0, "data_type": spec.data_type}
            for spec in specs
        }
    else:
        connection_config = dict(getattr(device, "connection_config", {}) or {})
        connection_config.setdefault("device_id", getattr(device, "device_id", ""))
        try:
            blocks, result_map = planner(variables, connection_config=connection_config)
        except TypeError:
            blocks, result_map = planner(variables)
    return {
        "blocks": list(blocks),
        "result_map": result_map,
        "decode": decode,
        "specs": list(specs),
        "merge_stats": merge_stats(requested if requested is not None else len(specs), specs, list(blocks)),
    }


def _json_value(value: Any) -> Any:
    if isinstance(value, bool):
        return value
    if isinstance(value, (bytes, bytearray)):
        return list(value)
    return value


async def read_live(device: Any, items: Iterable[Any], *, timeout_s: float | None = None) -> dict[str, Any]:
    """对一台已经连接的设备做一次性合包读。"""
    import asyncio

    raw_items = list(items)
    specs = parse_tag_specs(raw_items)
    if device is None or getattr(device, "driver", None) is None:
        raise RuntimeError("device_not_connected")
    driver = device.driver
    if not getattr(driver, "is_connected", False):
        raise RuntimeError("device_not_connected")
    plan = build_plan(device, specs, requested=len(raw_items))
    started = time.perf_counter()
    read = driver.read(plan["blocks"])
    if timeout_s is not None and timeout_s > 0:
        raw = await asyncio.wait_for(read, timeout=timeout_s)
    else:
        raw = await read
    plc_read_ms = (time.perf_counter() - started) * 1000
    batch_meta: dict[str, dict[str, Any]] = {}
    plain: dict[str, Any] = {}
    for address, value in dict(raw or {}).items():
        if isinstance(value, dict) and "payload" in value:
            batch_meta[address] = value
            plain[address] = value.get("payload")
        else:
            plain[address] = value
    decoded: dict[str, Any] = {}
    decode = plan["decode"]
    if decode is not None and plan["result_map"]:
        decoded = decode(plain, plan["result_map"])
    read_at_ms = int(time.time() * 1000)
    block_ids = {
        block.address: f"blk-{index}"
        for index, block in enumerate(plan["blocks"])
    }
    points = []
    for spec in specs:
        value = decoded.get(spec.variable_id, MISSING_RESULT)
        mapping = (plan["result_map"] or {}).get(spec.variable_id) or {}
        block_address = str(mapping.get("block_address") or spec.address)
        meta = batch_meta.get(block_address) or {}
        sampled_at = int(meta.get("sampled_at_ms") or read_at_ms)
        batch_id = str(meta.get("batch_id") or block_ids.get(block_address) or f"blk-{block_address}")
        if value is MISSING_RESULT or value is None:
            points.append(
                {
                    "tag": spec.tag,
                    "address": spec.address,
                    "variable_id": spec.variable_id,
                    "value": None,
                    "quality": QUALITY_BAD,
                    "timestamp": sampled_at,
                    "sampled_at_ms": sampled_at,
                    "batch_id": batch_id,
                    "source": "live_once",
                }
            )
            continue
        points.append(
            {
                "tag": spec.tag,
                "address": spec.address,
                "variable_id": spec.variable_id,
                "value": _json_value(value),
                "quality": QUALITY_GOOD,
                "timestamp": sampled_at,
                "sampled_at_ms": sampled_at,
                "batch_id": batch_id,
                "source": "live_once",
            }
        )
    return {
        "points": points,
        "merge_stats": plan["merge_stats"],
        "plc_read_ms": round(plc_read_ms, 3),
        "read_at_ms": read_at_ms,
    }
