"""Shared contracts used by Data Watch runtime components."""

# stream_envelope 依赖 msgspec。Backend 测试环境没有这个包，
# 但诊断控制契约（diagnosis_control）不需要它。缺 msgspec 时仍允许导入本包的其它模块。
try:
    from .stream_envelope import (
        build_latest_updates,
        build_stream_fields,
        decode_latest_value,
        encode_latest_mapping,
        latest_key,
        shard_number,
        stream_key,
        validate_envelope,
    )
except ModuleNotFoundError as exc:
    if getattr(exc, "name", None) != "msgspec":
        raise

__all__ = [
    "build_latest_updates",
    "build_stream_fields",
    "decode_latest_value",
    "encode_latest_mapping",
    "latest_key",
    "shard_number",
    "stream_key",
    "validate_envelope",
]
