"""Viewer ``tasks`` HTTP routes (moved from ``viewer/main.py``, S07 part 3)."""

from __future__ import annotations

import asyncio
import signal
from collections import Counter
from typing import Annotated, Any

from fastapi import APIRouter, HTTPException, Query

from viewer import http_helpers as _vh

router = APIRouter()


PAUSABLE_TASK_STATUSES = frozenset({"running", "starting"})

_read_task_log = _vh.legacy_viewer._read_task_log

_task_log_message = _vh.legacy_viewer._task_log_message

_signal_process = _vh.legacy_viewer._signal_process

def _task_action_payload(task_id: str) -> dict[str, Any]:
    task = _vh._snapshot_task(task_id)
    if task is None:
        raise HTTPException(status_code=404, detail=_vh.TASK_NOT_FOUND_DETAIL)
    return _vh._serialize_task(task_id, task, include_log=True)

def _restart_interrupted_task(task_id: str) -> dict[str, Any]:
    task = _vh._get_task(task_id)
    if task is None:
        raise HTTPException(status_code=404, detail=_vh.TASK_NOT_FOUND_DETAIL)
    current_status = _vh._task_status_or_manual(task.get("status"))
    if current_status not in {"interrupted", "failed"}:
        raise HTTPException(
            status_code=409,
            detail="Only interrupted or failed tasks can be restarted",
        )

    record = _vh.get_background_task_record(task_id)
    if record is None:
        raise HTTPException(status_code=404, detail="Task persistence record not found")
    raw_config = dict(record.get("config_json") or {})
    task_type = str(record.get("type") or "").strip().lower()

    if task_type == "backtest":
        spec = _vh._parse_recovery_spec(raw_config, "backtest")
        if spec is None:
            _vh._mark_task_manual_required(
                record, task_id, raw_config, "missing typed backtest spec"
            )
            return _task_action_payload(task_id)
        try:
            request_payload = _vh._backtest_request_from_recovery_spec(spec)
        except (HTTPException, TypeError, ValueError) as exc:
            _vh._mark_task_manual_required(record, task_id, raw_config, str(exc))
            return _task_action_payload(task_id)
        # Resolved inside the function like the split's other collaborators
        # (``_helpers()``, ``_live_router()``): the attribute read happens at
        # call time, so a monkeypatch on ``viewer.routers.backtests`` keeps
        # propagating and no import-order edge can bind a partial module.
        from viewer.routers import backtests as _backtests_router

        try:
            restarted = _vh._run_backtest_sync(_backtests_router.run_backtest, request_payload)
        except Exception as exc:
            _vh._mark_task_manual_required(
                record,
                task_id,
                raw_config,
                f"backtest restart failed: {exc}",
            )
            return _task_action_payload(task_id)
        completed_config = _vh._strip_executable_command_fields(raw_config)
        _vh._update_task_fields(
            task_id,
            status="completed",
            progress=100.0,
            progress_detail={
                "completed": 1,
                "failed": 0,
                "total": 1,
                "percent": 100.0,
                "current": "Restarted as a new task",
            },
        )
        _vh.upsert_background_task_record(
            task_id=task_id,
            task_type=task_type,
            status="completed",
            config_json=completed_config,
            progress_message="Restarted as new task",
            name=str(record.get("name") or ""),
            description=str(record.get("description") or ""),
            source=str(record.get("source") or ""),
            created_at=str(record.get("created_at") or ""),
            updated_at=_vh._now_iso(),
        )
        payload = _task_action_payload(task_id)
        payload["restarted_task_id"] = (
            restarted.get("task_id") if isinstance(restarted, dict) else None
        )
        return payload

    if task_type == "data":
        spec = _vh._parse_recovery_spec(raw_config, "data")
        if spec is None:
            _vh._mark_task_manual_required(record, task_id, raw_config, "missing typed data spec")
            return _task_action_payload(task_id)
        if not _vh._dispatch_typed_data_recovery(record, task_id, raw_config, spec):
            return _task_action_payload(task_id)
        return _task_action_payload(task_id)

    raise HTTPException(status_code=409, detail=f"Task type '{task_type}' does not support restart")

#: Final states that still wait for the operator, so no list limit may hide them.
_NEEDS_OPERATOR_STATUSES = frozenset({"interrupted", "manual_required"})


def _within_finished_limit(
    snapshots: list[tuple[str, dict[str, Any]]], finished_limit: int
) -> list[tuple[str, dict[str, Any]]]:
    """Every open task plus the ``finished_limit`` newest finished ones.

    Open are unfinished tasks and those that wait for the operator.
    """
    settled = _vh.FINAL_TASK_STATUSES - _NEEDS_OPERATOR_STATUSES
    finished = sorted(
        (
            (str(task.get("created_at") or ""), task_id)
            for task_id, task in snapshots
            if _vh._task_status_or_manual(task.get("status")) in settled
        ),
        reverse=True,
    )
    dropped = {task_id for _created_at, task_id in finished[finished_limit:]}
    return [(task_id, task) for task_id, task in snapshots if task_id not in dropped]


@router.get("/api/data/tasks")
async def list_data_tasks(
    finished_limit: Annotated[
        int | None,
        Query(
            ge=0,
            description=(
                "Keep only this many finished tasks, the most recently created ones. "
                "Unfinished, interrupted and manual_required tasks are always returned. "
                "Omit for every task."
            ),
        ),
    ] = None,
    counts_only: Annotated[
        bool,
        Query(description="Return `status_counts` with an empty task list."),
    ] = False,
) -> dict[str, Any]:
    await asyncio.to_thread(_vh._hydrate_task_cache_once)

    if counts_only:
        with _vh.DATA_TASKS_LOCK:
            statuses = [task.get("status") for task in _vh.DATA_TASKS.values()]
        return {
            "tasks": [],
            "status_counts": dict(Counter(map(_vh._task_status_or_manual, statuses))),
        }
    with _vh.DATA_TASKS_LOCK:
        snapshots = [(task_id, dict(task)) for task_id, task in _vh.DATA_TASKS.items()]
    # Counted before the limit, so a shortened list can still show true totals.
    status_counts = Counter(
        _vh._task_status_or_manual(task.get("status")) for _task_id, task in snapshots
    )
    if finished_limit is not None:
        snapshots = _within_finished_limit(snapshots, finished_limit)
    payload: list[dict[str, Any]] = []
    for task_id, task in snapshots:
        status = _vh._task_status_or_manual(task.get("status"))
        include_log = status not in _vh.FINAL_TASK_STATUSES
        item = _vh._serialize_task(task_id, task, include_log=include_log, max_log_bytes=64)
        item.pop("log", None)
        payload.append(item)
    payload.sort(
        key=lambda item: (
            item.get("created_at") or "",
            item.get("id") or "",
        )
    )
    return {"tasks": payload, "status_counts": dict(status_counts)}

@router.get("/api/tasks")
async def list_tasks() -> dict[str, Any]:
    return await list_data_tasks()

@router.get("/api/data/tasks/{task_id}")
async def get_data_task(task_id: str) -> dict[str, Any]:
    task_id = _vh._validated_task_id(task_id)
    task = _vh._snapshot_task(task_id)
    if not task:
        raise HTTPException(status_code=404, detail=_vh.TASK_NOT_FOUND_DETAIL)
    return _vh._serialize_task(task_id, task, include_log=True)

@router.post("/api/data/tasks/{task_id}/restart")
async def restart_data_task(task_id: str) -> dict[str, Any]:
    task_id = _vh._validated_task_id(task_id)
    return await asyncio.to_thread(_restart_interrupted_task, task_id)

@router.post("/api/data/tasks/{task_id}/pause")
async def pause_data_task(task_id: str) -> dict[str, Any]:
    task_id = _vh._validated_task_id(task_id)
    task = _vh._get_task(task_id)
    if task is None:
        raise HTTPException(status_code=404, detail=_vh.TASK_NOT_FOUND_DETAIL)
    if not task.get("supports_control", False):
        raise HTTPException(status_code=409, detail="Task cannot be paused")
    if _vh._task_status_or_manual(task.get("status")) in _vh.FINAL_TASK_STATUSES:
        # Answer honestly: a finished task cannot be paused. Returning 200 here
        # reported success for a no-op while `can_pause` was already false.
        raise HTTPException(
            status_code=409,
            detail=f"Task already finished (status={task.get('status')!r})",
        )
    # Only a task that is actually pending or executing can be paused. Without
    # this guard an already paused task was silently "paused" again, so the UI
    # advertised can_pause for a task the endpoint would not act on.
    if _vh._task_status_or_manual(task.get("status")) not in PAUSABLE_TASK_STATUSES:
        raise HTTPException(
            status_code=409,
            detail=f"Task cannot be paused from status {task.get('status')!r}",
        )

    task["pause_event"].set()
    if task.get("control_mode") == "process":
        stop_signal = getattr(signal, "SIGSTOP", None)
        if stop_signal is not None:
            _signal_process(task, stop_signal)
    _vh._set_task_status(task_id, "paused")
    _task_log_message(task_id, "Task paused by user.")
    return _task_action_payload(task_id)

@router.post("/api/data/tasks/{task_id}/resume")
async def resume_data_task(task_id: str) -> dict[str, Any]:
    task_id = _vh._validated_task_id(task_id)
    task = _vh._get_task(task_id)
    if task is None:
        raise HTTPException(status_code=404, detail=_vh.TASK_NOT_FOUND_DETAIL)
    if not task.get("supports_control", False):
        raise HTTPException(status_code=409, detail="Task cannot be resumed")
    # Only a paused task can be resumed. Previously the endpoint only
    # short-circuited on final statuses, so POSTing resume against a `starting`
    # or `queued` task promoted it to `running`: the task was reported as
    # executing when it had not begun, and its elapsed/ETA figures were wrong.
    # A finished task cannot be resumed either, so it gets the same honest 409
    # rather than a 200 for a no-op that `can_resume` already hid.
    if _vh._task_status_or_manual(task.get("status")) != "paused":
        raise HTTPException(
            status_code=409,
            detail=f"Task is not paused (status={task.get('status')!r})",
        )

    task["pause_event"].clear()
    if task.get("control_mode") == "process":
        continue_signal = getattr(signal, "SIGCONT", None)
        if continue_signal is not None:
            _signal_process(task, continue_signal)
    _vh._set_task_status(task_id, "running")
    _task_log_message(task_id, "Task resumed by user.")
    return _task_action_payload(task_id)

@router.post("/api/data/tasks/{task_id}/cancel")
async def cancel_data_task(task_id: str) -> dict[str, Any]:
    task_id = _vh._validated_task_id(task_id)
    task = _vh._get_task(task_id)
    if task is None:
        raise HTTPException(status_code=404, detail=_vh.TASK_NOT_FOUND_DETAIL)
    if not task.get("supports_control", False):
        raise HTTPException(status_code=409, detail="Task cannot be cancelled")
    if _vh._task_status_or_manual(task.get("status")) in _vh.FINAL_TASK_STATUSES:
        return _task_action_payload(task_id)

    task["stop_event"].set()
    task["pause_event"].clear()
    if task.get("control_mode") == "process":
        process = task.get("process")
        if process is not None and process.poll() is None:
            process.kill()
    _vh._set_task_status(task_id, "cancelled")
    _task_log_message(task_id, "Task cancelled by user.")
    return _task_action_payload(task_id)

@router.get("/api/data/tasks/{task_id}/logs")
async def get_data_task_logs(task_id: str) -> dict[str, Any]:
    task_id, task, log_file = _vh._task_for_log_access(task_id)
    return {
        "logs": _read_task_log(log_file, max_bytes=64 * 1024),
        "status": _vh._task_status_or_manual(task.get("status")),
    }

@router.delete("/api/data/tasks/{task_id}")
async def delete_data_task(task_id: str) -> dict[str, Any]:
    task_id = _vh._validated_task_id(task_id)
    with _vh.DATA_TASKS_LOCK:
        task = _vh.DATA_TASKS.get(task_id)
        if task is None:
            raise HTTPException(status_code=404, detail=_vh.TASK_NOT_FOUND_DETAIL)
        if _vh._task_status_or_manual(task.get("status")) not in _vh.FINAL_TASK_STATUSES:
            raise HTTPException(
                status_code=409,
                detail="Only completed, failed, or cancelled tasks can be removed",
            )
        del _vh.DATA_TASKS[task_id]
    await asyncio.to_thread(_vh.delete_background_task_record, task_id)
    return {"task_id": task_id, "status": "deleted"}

