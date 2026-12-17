"""Collector 侧 Redis 控制总线：Stream 投递、Hash 状态、Pub/Sub 唤醒。"""

from __future__ import annotations

import asyncio
import logging
import threading
from typing import Any

import redis

from data_watch_shared.diagnosis_control import (
    CTRL_GROUP,
    CTRL_NOTIFY,
    CTRL_STREAM,
    once_key,
    state_key,
)

logger = logging.getLogger("collector.control_bus")


class RedisControlBus:
    def __init__(self, client: redis.Redis, *, consumer_name: str = "collector-1") -> None:
        self.redis = client
        self.consumer_name = consumer_name
        self._loop: asyncio.AbstractEventLoop | None = None
        self._notify: asyncio.Event | None = None
        self._thread: threading.Thread | None = None
        self._pubsub: Any = None
        self._running = False

    async def ensure_group(self) -> None:
        self._loop = asyncio.get_running_loop()
        self._notify = asyncio.Event()
        self._running = True

        def _create() -> None:
            try:
                self.redis.xgroup_create(CTRL_STREAM, CTRL_GROUP, id="0", mkstream=True)
            except redis.ResponseError as exc:
                if "BUSYGROUP" not in str(exc):
                    raise

        await asyncio.to_thread(_create)
        self._start_listener()

    def _start_listener(self) -> None:
        if self._thread is not None:
            return

        def _listen() -> None:
            while self._running:
                try:
                    pubsub = self.redis.pubsub()
                    self._pubsub = pubsub
                    pubsub.subscribe(CTRL_NOTIFY)
                    for message in pubsub.listen():
                        if not self._running:
                            break
                        if not isinstance(message, dict) or message.get("type") != "message":
                            continue
                        loop = self._loop
                        notify = self._notify
                        if loop is None or notify is None or loop.is_closed():
                            continue
                        loop.call_soon_threadsafe(notify.set)
                except Exception:
                    if self._running:
                        logger.warning("diagnosis control pubsub interrupted", exc_info=True)
                        time_sleep()
                finally:
                    try:
                        if self._pubsub is not None:
                            self._pubsub.close()
                    except Exception:
                        pass
                    self._pubsub = None

        def _listen_and_clear() -> None:
            try:
                _listen()
            finally:
                self._thread = None

        self._thread = threading.Thread(
            target=_listen_and_clear,
            name="diagnosis-control-notify",
            daemon=True,
        )
        self._thread.start()

    async def read_pending(self) -> list[tuple[str, dict[str, Any]]]:
        def _read() -> Any:
            return self.redis.xreadgroup(
                CTRL_GROUP,
                self.consumer_name,
                {CTRL_STREAM: "0"},
                count=32,
            )

        return _normalize(await asyncio.to_thread(_read))

    async def read_new(self) -> list[tuple[str, dict[str, Any]]]:
        def _read() -> Any:
            return self.redis.xreadgroup(
                CTRL_GROUP,
                self.consumer_name,
                {CTRL_STREAM: ">"},
                count=32,
            )

        return _normalize(await asyncio.to_thread(_read))

    async def ack(self, message_id: str) -> None:
        await asyncio.to_thread(self.redis.xack, CTRL_STREAM, CTRL_GROUP, message_id)

    async def claim_once(self, request_id: str, ttl_ms: int) -> bool:
        def _set() -> Any:
            return self.redis.set(once_key(request_id), "1", nx=True, px=max(1, int(ttl_ms)))

        return bool(await asyncio.to_thread(_set))

    async def write_state(self, request_id: str, fields: dict[str, Any]) -> None:
        mapping = {str(key): "" if value is None else str(value) for key, value in fields.items()}

        def _write() -> None:
            key = state_key(request_id)
            if mapping:
                self.redis.hset(key, mapping=mapping)
            self.redis.expire(key, 3600)

        await asyncio.to_thread(_write)

    async def read_state(self, request_id: str) -> dict[str, str]:
        def _read() -> dict[str, Any]:
            raw = self.redis.hgetall(state_key(request_id))
            return dict(raw or {})

        raw = await asyncio.to_thread(_read)
        return {str(key): str(value) for key, value in raw.items()}

    async def wait_notify(self, timeout: float) -> bool:
        notify = self._notify
        if notify is None:
            await asyncio.sleep(timeout)
            return False
        if notify.is_set():
            notify.clear()
            return True
        try:
            await asyncio.wait_for(notify.wait(), timeout=timeout)
        except TimeoutError:
            return False
        notify.clear()
        return True

    def stop(self) -> None:
        self._running = False
        pubsub = self._pubsub
        if pubsub is not None:
            try:
                pubsub.unsubscribe()
                pubsub.close()
            except Exception:
                logger.debug("diagnosis control pubsub close failed", exc_info=True)


def time_sleep() -> None:
    import time

    time.sleep(0.2)


def _normalize(raw: Any) -> list[tuple[str, dict[str, Any]]]:
    messages: list[tuple[str, dict[str, Any]]] = []
    for _stream, entries in raw or []:
        for message_id, fields in entries or []:
            if isinstance(message_id, bytes):
                message_id = message_id.decode("utf-8")
            decoded = {}
            for key, value in dict(fields or {}).items():
                if isinstance(key, bytes):
                    key = key.decode("utf-8")
                if isinstance(value, bytes):
                    value = value.decode("utf-8")
                decoded[str(key)] = value
            messages.append((str(message_id), decoded))
    # 组内 id 0 的读取在没有未确认消息时会返回空消息 id，丢掉它们。
    return [item for item in messages if item[0] and item[1]]
