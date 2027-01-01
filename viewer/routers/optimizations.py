"""Viewer ``optimizations`` HTTP routes (moved from ``viewer/main.py``, S07 part 3)."""

from __future__ import annotations

import json
import logging
import threading
import traceback
import uuid
from typing import Any

from fastapi import APIRouter, HTTPException
from pydantic import ValidationError

from viewer import http_helpers as _vh
from viewer.http_helpers import logger

router = APIRouter()


OPTIMIZATIONS_DIR = _vh.legacy_viewer.OPTIMIZATIONS_DIR

_optimization_summary_payload = _vh.legacy_viewer._optimization_summary_payload

_load_optimization_payload = _vh.legacy_viewer._load_optimization_payload

_ThreadBoundTaskLogHandler = _vh.legacy_viewer._ThreadBoundTaskLogHandler

execute_optimization = _vh.legacy_viewer.execute_optimization

OptimizationConfig = _vh.legacy_viewer.OptimizationConfig

with_room_on_this_machine = _vh.legacy_viewer.with_room_on_this_machine

@router.post("/api/optimizations/run", status_code=202)
async def run_optimization_job(payload: dict[str, Any]) -> dict[str, Any]:
    try:
        config = with_room_on_this_machine(OptimizationConfig.model_validate(payload))
    except ValidationError as exc:
        # include_context=False: a ``value_error`` entry carries the raised
        # exception in ``ctx``, which is not JSON-serializable and would turn
        # this 400 into a 500.
        raise HTTPException(
            status_code=400,
            detail={
                "error": "Invalid optimization payload",
                "details": exc.errors(include_context=False),
            },
        ) from exc

    task_id = str(uuid.uuid4())[:8]
    _vh.TASK_LOGS_DIR.mkdir(parents=True, exist_ok=True)
    log_file = _vh._task_log_path(task_id)
    record = _vh._create_task_record(
        task_id,
        name="Parameter optimization",
        description=(
            f"Optimize {config.base_backtest_id} for {config.target_metric} "
            f"across {config.n_trials} trials."
        ),
        kind="optimization",
        source="optuna",
        total_items=config.n_trials,
        log_file=log_file,
        control_mode="thread",
        supports_control=False,
    )
    with _vh.DATA_TASKS_LOCK:
        _vh.DATA_TASKS[task_id] = record
    _vh._set_task_status(task_id, "queued")

    def _run() -> None:
        optuna_logger = logging.getLogger("optuna")
        with log_file.open("a", encoding="utf-8", buffering=1) as handle:
            log_handler = _ThreadBoundTaskLogHandler(
                task_id=task_id,
                handle=handle,
                source="optimization",
            )
            log_handler.setFormatter(logging.Formatter("[%(asctime)s] %(message)s", "%Y-%m-%d %H:%M:%S"))
            optuna_logger.addHandler(log_handler)
            try:
                _vh._set_task_status(task_id, "running")
                _vh._write_task_log_line(
                    handle,
                    task_id,
                    (
                        f"[{_vh._task_timestamp()}] Starting optimization for "
                        f"{config.base_backtest_id} ({config.target_metric})."
                    ),
                    stream="task",
                    source="optimization",
                )

                def report_progress(percent: float, message: str) -> None:
                    _vh._update_task_progress(
                        task_id,
                        percent=percent,
                        current=message,
                        total=config.n_trials,
                    )
                    _vh._write_task_log_line(
                        handle,
                        task_id,
                        message,
                        stream="task",
                        source="optimization",
                    )

                optimization_payload = execute_optimization(config, progress_callback=report_progress)
                _vh._update_task_fields(
                    task_id,
                    optimization_id=optimization_payload.get("id"),
                    optimization_file=optimization_payload.get("file"),
                )
                _vh._write_task_log_line(
                    handle,
                    task_id,
                    (
                        f"[{_vh._task_timestamp()}] Optimization saved to "
                        f"{optimization_payload.get('file', '')}."
                    ),
                    stream="task",
                    source="optimization",
                )
                _vh._mark_task_finished(task_id, status="completed")
            except Exception as exc:
                _vh._write_task_log_line(
                    handle,
                    task_id,
                    f"[{_vh._task_timestamp()}] Optimization failed: {exc}",
                    stream="stderr",
                    log_level="error",
                    source="optimization",
                )
                _vh._write_task_traceback(handle, task_id, traceback.format_exc(), source="optimization")
                _vh._mark_task_finished(task_id, status="failed", returncode=1, error=str(exc))
            finally:
                optuna_logger.removeHandler(log_handler)

    thread = threading.Thread(target=_run, daemon=True)
    _vh._update_task_fields(task_id, thread=thread)
    thread.start()
    return {"task_id": task_id, "job_id": task_id, "status": "queued"}

@router.get("/api/optimizations")
async def list_optimizations() -> list[dict[str, Any]]:
    results: list[dict[str, Any]] = []
    if not OPTIMIZATIONS_DIR.exists():
        return results

    for path in sorted(OPTIMIZATIONS_DIR.glob(_vh.JSON_FILE_GLOB)):
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
            results.append(_optimization_summary_payload(payload, path))
        except (OSError, TypeError, ValueError) as exc:
            logger.warning("Could not read optimization %s: %s", path, exc)

    results.sort(
        key=lambda item: (
            item.get("created_at") or "",
            item.get("id") or "",
        ),
        reverse=True,
    )
    return results

@router.get("/api/optimizations/{optimization_id}")
async def get_optimization(optimization_id: str) -> dict[str, Any]:
    try:
        payload = _load_optimization_payload(optimization_id)
    except (OSError, TypeError, ValueError) as exc:
        logger.exception(
            "Failed to load optimization",
            extra={"data": {"optimization": _vh._log_safe(optimization_id), "error": str(exc)}},
        )
        raise HTTPException(status_code=500, detail=_vh._internal_error_detail(exc, "optimization load")) from exc

    if payload is None:
        raise HTTPException(status_code=404, detail=f"Optimization '{optimization_id}' not found")
    return payload

