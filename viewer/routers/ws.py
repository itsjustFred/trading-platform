"""Viewer ``ws`` HTTP routes (moved from ``viewer/main.py``, S07 part 3)."""

from __future__ import annotations

import asyncio
import json
import time
from contextlib import suppress
from typing import (
    Any,
    Awaitable,
    Callable,
)

from fastapi import (
    APIRouter,
    HTTPException,
    WebSocket,
    WebSocketDisconnect,
)

from live_runner.accounts_store import get_latest_live_balances
from viewer import http_helpers as _vh
from viewer import state as _viewer_state

router = APIRouter()


_TASK_LOG_WS_CHUNK_BYTES = 64 * 1024

_TASK_LOG_WS_MAX_BYTES = 2 * 1024 * 1024

def _task_status(task_id: str) -> str | None:
    normalized = str(task_id or "").strip()
    if _vh._TASK_ID_RE.fullmatch(normalized) is None:
        return None
    with _vh.DATA_TASKS_LOCK:
        task = _vh.DATA_TASKS.get(normalized)
        return _vh._task_status_or_manual(task.get("status")) if task else None

_LIVE_WS_HEARTBEAT_SECONDS = 15.0

_LIVE_WS_ACCOUNTS_POLL_SECONDS = 5.0

_LIVE_WS_SIGNALS_POLL_SECONDS = 3.0

_LIVE_WS_EXECUTIONS_POLL_SECONDS = 3.0

_LIVE_WS_POSITIONS_POLL_SECONDS = 3.0

async def _consume_live_ws_messages(
    websocket: WebSocket,
    *,
    queue: asyncio.Queue[dict[str, Any]],
    topic: str,
) -> None:
    try:
        while True:
            raw_payload = await websocket.receive_text()
            if not raw_payload:
                continue
            try:
                inbound = json.loads(raw_payload)
            except json.JSONDecodeError:
                continue
            if not isinstance(inbound, dict):
                continue
            msg_type = str(inbound.get("type") or "").strip().lower()
            if msg_type == "ping":
                await _vh._queue_live_ws_message(
                    queue,
                    {"type": "pong", "topic": topic, "ts": time.time()},
                )
    except WebSocketDisconnect:
        await _vh._queue_live_ws_message(queue, {"type": "_disconnect"})
    except Exception:
        await _vh._queue_live_ws_message(queue, {"type": "_disconnect"})

async def _stream_live_payload(
    websocket: WebSocket,
    *,
    topic: str,
    fetch_payload: Callable[[], Awaitable[dict[str, Any]]],
    poll_seconds: float,
) -> None:
    await websocket.accept()
    queue: asyncio.Queue[dict[str, Any]] | None = None
    consumer_task: asyncio.Task[None] | None = None

    try:
        initial_payload = await fetch_payload()
    except Exception as exc:
        error_message = _vh._live_ws_error_detail(exc)
        await websocket.send_json(
            _vh._redact_ws_message({"type": "error", "topic": topic, "error": error_message})
        )

        with suppress(Exception):
            await websocket.close(code=1008)
        return

    await websocket.send_json(
        _vh._redact_ws_message(
            {
                "type": "snapshot",
                "topic": topic,
                "data": initial_payload,
                "ts": time.time(),
            }
        )
    )

    queue = await _viewer_state._LIVE_STREAM_BROKER.subscribe(
        topic=topic,
        fetch_payload=fetch_payload,
        poll_seconds=poll_seconds,
        seed_payload=initial_payload,
    )
    consumer_task = asyncio.create_task(
        _consume_live_ws_messages(websocket, queue=queue, topic=topic),
        name=f"ws-live-consumer-{topic}",
    )
    try:
        while True:
            try:
                outbound = await asyncio.wait_for(queue.get(), timeout=_LIVE_WS_HEARTBEAT_SECONDS)
                if outbound.get("type") == "_disconnect":
                    return
            except asyncio.TimeoutError:
                outbound = {"type": "ping", "topic": topic, "ts": time.time()}
            await websocket.send_json(_vh._redact_ws_message(outbound))
    except WebSocketDisconnect:
        return
    except Exception:
        return
    finally:
        if consumer_task is not None:
            consumer_task.cancel()
            with suppress(asyncio.CancelledError):
                await consumer_task
        if queue is not None:
            await _viewer_state._LIVE_STREAM_BROKER.unsubscribe(topic, queue)

def _live_accounts_stream_payload() -> dict[str, Any]:
    accounts = _vh._cached_live_accounts_payload(force_refresh=True)
    enriched_accounts: list[dict[str, Any]] = []
    # One batched query for all accounts instead of get_latest_live_balance
    # per account (N+1) on every stream tick.
    balances_by_account = get_latest_live_balances(
        [str(item.get("id") or "").strip() for item in accounts]
    )
    for account in accounts:
        item = dict(account)
        account_id = str(item.get("id") or "").strip()
        latest_balance = balances_by_account.get(account_id) if account_id else None
        if latest_balance is not None:
            timestamp_iso, timestamp_unix = _vh._serialize_live_timestamp(latest_balance.timestamp)
            item["balance"] = float(latest_balance.balance)
            item["equity"] = float(latest_balance.equity)
            item["balance_timestamp"] = timestamp_iso
            item["balance_time"] = timestamp_unix
        else:
            fallback_balance = _vh._safe_float(item.get("balance"), 0.0)
            item["balance"] = fallback_balance
            item["equity"] = _vh._safe_float(item.get("equity"), fallback_balance)
            item["balance_timestamp"] = ""
            item["balance_time"] = 0.0
        enriched_accounts.append(item)
    return {"accounts": enriched_accounts}

@router.websocket("/ws/live/accounts")
async def live_accounts_socket(websocket: WebSocket) -> None:
    await _stream_live_payload(
        websocket,
        topic="live.accounts",
        fetch_payload=lambda: asyncio.to_thread(_live_accounts_stream_payload),
        poll_seconds=_LIVE_WS_ACCOUNTS_POLL_SECONDS,
    )

@router.websocket("/ws/live/{account_id}/positions")
async def live_positions_socket(websocket: WebSocket, account_id: str) -> None:
    await _stream_live_payload(
        websocket,
        topic=f"live.positions.{account_id}",
        fetch_payload=lambda: _vh._live_positions_payload(account_id),
        poll_seconds=_LIVE_WS_POSITIONS_POLL_SECONDS,
    )

@router.websocket("/ws/live/{account_id}/signals")
async def live_signals_socket(websocket: WebSocket, account_id: str) -> None:
    await _stream_live_payload(
        websocket,
        topic=f"live.signals.{account_id}",
        fetch_payload=lambda: _vh._live_signals_payload(account_id, limit=200),
        poll_seconds=_LIVE_WS_SIGNALS_POLL_SECONDS,
    )

@router.websocket("/ws/live/{account_id}/executions")
async def live_executions_socket(websocket: WebSocket, account_id: str) -> None:
    await _stream_live_payload(
        websocket,
        topic=f"live.executions.{account_id}",
        fetch_payload=lambda: _vh._live_trades_payload(account_id),
        poll_seconds=_LIVE_WS_EXECUTIONS_POLL_SECONDS,
    )

@router.websocket("/ws/tasks/{job_id}")
async def task_log_socket(websocket: WebSocket, job_id: str) -> None:
    try:
        task_id, _task, log_path = _vh._task_for_log_access(job_id)
    except HTTPException:
        await websocket.close(code=1008)
        return
    await websocket.accept()

    position = 0
    total_sent = 0
    pending = ""
    idle_cycles = 0

    try:
        while True:
            if log_path.is_file() and not log_path.is_symlink():
                try:
                    size = log_path.stat().st_size
                    if size < position:
                        position = 0
                    with log_path.open("rb") as handle:
                        handle.seek(position)
                        remaining = min(_TASK_LOG_WS_CHUNK_BYTES, _TASK_LOG_WS_MAX_BYTES - total_sent)
                        chunk = handle.read(max(0, remaining))
                        position = handle.tell()
                except OSError:
                    chunk = b""
                if chunk:
                    total_sent += len(chunk)
                    pending += chunk.decode("utf-8", errors="replace")
                    complete_lines = pending.splitlines(keepends=True)
                    if complete_lines and not complete_lines[-1].endswith(("\n", "\r")):
                        pending = complete_lines.pop()
                    else:
                        pending = ""
                    for raw_line in complete_lines:
                        await websocket.send_text(_vh.redact_text(raw_line.rstrip("\r\n")))
                idle_cycles = 0
            else:
                idle_cycles += 1

            status = _task_status(task_id)
            if status in _vh.FINAL_TASK_STATUSES:
                if pending:
                    await websocket.send_text(_vh.redact_text(pending))
                await websocket.send_text(f"[task:{task_id}] status={status}")
                await websocket.close()
                return

            if total_sent >= _TASK_LOG_WS_MAX_BYTES:
                await websocket.send_text("[task:log] output limit reached")
                await websocket.close(code=1009)
                return

            if idle_cycles > 120 and status is None:
                await websocket.send_text(f"[task:{task_id}] no log stream available")
                await websocket.close(code=1000)
                return

            await asyncio.sleep(0.5)
    except (WebSocketDisconnect, OSError, ValueError):
        return

