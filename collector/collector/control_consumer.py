"""消费诊断控制流。无论成功、超时还是过期，都会把 Hash 状态写成终态。"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any, Awaitable, Callable

from data_watch_shared.diagnosis_control import (
    COMMAND_BATCH_READ,
    COMMAND_TEMP_MONITOR_CREATE,
    COMMAND_TEMP_MONITOR_STOP,
    STATUS_ACCEPTED,
    STATUS_COMPLETED,
    STATUS_EXPIRED,
    STATUS_FAILED,
    STATUS_RUNNING,
    TERMINAL_STATUSES,
    loads_command,
)

logger = logging.getLogger("collector.control_consumer")

ReadLive = Callable[[str, list[Any], float | None], Awaitable[dict[str, Any]]]


class ControlConsumer:
    def __init__(
        self,
        *,
        bus: Any,
        scheduler: Any,
        read_live: ReadLive,
        now_ms: Callable[[], int] | None = None,
    ) -> None:
        self.bus = bus
        self.scheduler = scheduler
        self.read_live = read_live
        self._now_ms = now_ms or (lambda: int(time.time() * 1000))
        self._running = False

    def stop(self) -> None:
        self._running = False
        stop = getattr(self.bus, "stop", None)
        if callable(stop):
            stop()

    async def run(self) -> None:
        self._running = True
        try:
            while self._running:
                try:
                    await self.bus.ensure_group()
                    while self._running:
                        messages = await self.bus.read_pending()
                        if not messages:
                            messages = await self.bus.read_new()
                        if not messages:
                            await self.bus.wait_notify(0.2)
                            continue
                        for message_id, fields in messages:
                            await self.handle_delivery(message_id, fields)
                except asyncio.CancelledError:
                    raise
                except Exception:
                    # 控制面异常不能把 Collector 卡死；状态 Hash 由单条命令自己收口。
                    logger.exception("diagnosis control consumer restarting")
                    await asyncio.sleep(0.5)
        except asyncio.CancelledError:
            self.stop()
            raise

    async def handle_delivery(self, message_id: str, fields: dict[str, Any]) -> None:
        try:
            body = loads_command(fields.get("body") or fields)
        except (TypeError, ValueError, KeyError) as exc:
            logger.warning("discard malformed diagnosis command %s: %s", message_id, exc)
            await self.bus.ack(message_id)
            return
        request_id = str(body.get("request_id") or "")
        try:
            await self._handle_command(body)
        except Exception as exc:
            logger.exception("diagnosis command %s failed before state update", request_id)
            if request_id:
                await self._write_terminal(
                    request_id,
                    STATUS_FAILED,
                    error=f"collector_exception:{exc}",
                    command=str(body.get("command") or ""),
                    device_id=str(body.get("device_id") or ""),
                )
        finally:
            await self.bus.ack(message_id)

    async def _handle_command(self, body: dict[str, Any]) -> None:
        request_id = str(body.get("request_id") or "")
        device_id = str(body.get("device_id") or "")
        command = str(body.get("command") or "")
        if not request_id or not device_id:
            return
        current = await self.bus.read_state(request_id)
        if current.get("status") in TERMINAL_STATUSES:
            return
        now = self._now_ms()
        expires_at = int(body.get("expires_at_ms") or 0)
        if expires_at and now >= expires_at:
            await self._write_terminal(
                request_id,
                STATUS_EXPIRED,
                error="command_expired",
                command=command,
                device_id=device_id,
            )
            return
        ttl_ms = max(60_000, (expires_at - now) if expires_at else 60_000)
        claimed = await self.bus.claim_once(request_id, ttl_ms)
        if not claimed:
            await self.bus.write_state(request_id, {"duplicate_seen": "1"})
            return
        if command in {COMMAND_TEMP_MONITOR_CREATE, COMMAND_TEMP_MONITOR_STOP}:
            # 通道已经认识这两条命令，执行器在 PR2 才接上。
            await self._write_terminal(
                request_id,
                STATUS_FAILED,
                error="temp_monitor_execution_is_pr2",
                command=command,
                device_id=device_id,
            )
            return
        if command != COMMAND_BATCH_READ:
            await self._write_terminal(
                request_id,
                STATUS_FAILED,
                error="unsupported_command",
                command=command,
                device_id=device_id,
            )
            return
        await self.bus.write_state(
            request_id,
            {
                "status": STATUS_ACCEPTED,
                "command": command,
                "request_id": request_id,
                "device_id": device_id,
                "accepted_at_ms": str(now),
                "expires_at_ms": str(expires_at),
            },
        )
        payload = body.get("payload") if isinstance(body.get("payload"), dict) else {}
        addresses = list(payload.get("addresses") or [])
        variables = list(payload.get("variables") or [])
        items = addresses + variables
        timeout_s = _timeout_seconds(payload.get("timeout_ms"), expires_at, now)
        done = asyncio.Event()
        outcome: dict[str, Any] = {}

        async def job() -> None:
            wait_ms = max(0.0, (time.perf_counter() - enqueued) * 1000)
            try:
                await self.bus.write_state(
                    request_id,
                    {"status": STATUS_RUNNING, "scheduler_wait_ms": f"{wait_ms:.3f}"},
                )
                result = await asyncio.wait_for(
                    self.read_live(device_id, items, timeout_s),
                    timeout=timeout_s,
                )
                result = dict(result or {})
                result["scheduler_wait_ms"] = round(wait_ms, 3)
                outcome["result"] = result
                outcome["status"] = STATUS_COMPLETED
            except asyncio.TimeoutError:
                outcome["status"] = STATUS_FAILED
                outcome["error"] = "collector_timeout"
                outcome["scheduler_wait_ms"] = round(wait_ms, 3)
            except Exception as exc:
                outcome["status"] = STATUS_FAILED
                outcome["error"] = str(exc)
                outcome["scheduler_wait_ms"] = round(wait_ms, 3)
            finally:
                done.set()

        enqueued = time.perf_counter()
        mark = getattr(self.scheduler, "mark_device_available", None)
        if callable(mark):
            mark(device_id)
        submit = getattr(self.scheduler, "submit_ondemand", None)
        if not callable(submit):
            await self._write_terminal(
                request_id,
                STATUS_FAILED,
                error="scheduler_unavailable",
                command=command,
                device_id=device_id,
            )
            return
        submit(device_id, job)
        try:
            await asyncio.wait_for(done.wait(), timeout=timeout_s + 0.5)
        except asyncio.TimeoutError:
            outcome.setdefault("status", STATUS_FAILED)
            outcome.setdefault("error", "scheduler_timeout")
        await self._finish_execution(request_id, command, device_id, outcome)

    async def _finish_execution(
        self,
        request_id: str,
        command: str,
        device_id: str,
        outcome: dict[str, Any],
    ) -> None:
        import json

        status = str(outcome.get("status") or STATUS_FAILED)
        fields: dict[str, Any] = {
            "status": status,
            "command": command,
            "request_id": request_id,
            "device_id": device_id,
            "finished_at_ms": str(self._now_ms()),
        }
        if outcome.get("error"):
            fields["error"] = outcome["error"]
        if outcome.get("scheduler_wait_ms") is not None:
            fields["scheduler_wait_ms"] = outcome["scheduler_wait_ms"]
        result = outcome.get("result")
        if isinstance(result, dict):
            fields["result_json"] = json.dumps(result, ensure_ascii=False, separators=(",", ":"))
            if result.get("plc_read_ms") is not None:
                fields["plc_read_ms"] = result["plc_read_ms"]
            if result.get("scheduler_wait_ms") is not None:
                fields["scheduler_wait_ms"] = result["scheduler_wait_ms"]
        await self.bus.write_state(request_id, fields)
        logger.info(
            "diagnosis control finished request_id=%s status=%s scheduler_wait_ms=%s plc_read_ms=%s",
            request_id,
            status,
            fields.get("scheduler_wait_ms"),
            fields.get("plc_read_ms"),
        )

    async def _write_terminal(
        self,
        request_id: str,
        status: str,
        *,
        error: str,
        command: str,
        device_id: str,
    ) -> None:
        await self.bus.write_state(
            request_id,
            {
                "status": status,
                "error": error,
                "command": command,
                "request_id": request_id,
                "device_id": device_id,
                "finished_at_ms": str(self._now_ms()),
            },
        )
        logger.info(
            "diagnosis control finished request_id=%s status=%s error=%s",
            request_id,
            status,
            error,
        )


def _timeout_seconds(timeout_ms: Any, expires_at: int, now_ms: int) -> float:
    candidates = []
    try:
        if timeout_ms is not None:
            candidates.append(max(0.05, float(timeout_ms) / 1000.0))
    except (TypeError, ValueError):
        pass
    if expires_at:
        candidates.append(max(0.05, (expires_at - now_ms) / 1000.0))
    if not candidates:
        return 5.0
    return min(candidates)
