"""Viewer ``strategies`` HTTP routes (moved from ``viewer/main.py``, S07 part 3)."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException

from signal_bots.registry import list_signal_processor_options
from viewer import http_helpers as _vh
from viewer.http_helpers import logger
from viewer.routers.backtests import _backtest_all_item_from_meta

router = APIRouter()

_LIST_METRICS = ("sharpe_ratio", "psr", "p_value", "total_return", "max_drawdown")

def _strategy_detail_payload(entry: _vh.StrategyEntry) -> dict[str, Any]:
    """Strategy payload whose backtests carry the id and metrics of `/api/backtests/all`.

    ``id`` stays the artifact name for older clients; ``run_id`` is the id the
    list uses. A run the list does not have gets null for both id and metrics.
    """
    payload = _vh.legacy_viewer._strategy_payload(entry)
    listed = {str(meta.get("id") or ""): meta for meta in _vh._snapshot_backtest_meta_cache()}
    for backtest in payload["backtests"]:
        meta = listed.get(backtest["run_id"] or "")
        item = _backtest_all_item_from_meta(meta) if meta is not None else {}
        backtest["run_id"] = item.get("id")
        backtest.update({metric: item.get(metric) for metric in _LIST_METRICS})
    return payload


@router.get("/api/strategies")
async def list_strategies() -> list[dict[str, Any]]:
    return await asyncio.to_thread(_vh._cached_strategies_payload)

@router.get("/api/signal-processors")
async def list_signal_processors() -> list[dict[str, str]]:
    return await asyncio.to_thread(list_signal_processor_options)

def _codegen_gate_strategy_path(relative_file: str) -> Path:
    """Resolve a strategy relative file inside the strategies dir (traversal-safe)."""
    normalized = str(relative_file or "").strip()
    try:
        return _vh.safe_join(_vh.STRATEGIES_DIR, normalized)
    except _vh.PathContainmentError:
        raise _invalid_strategy_file_path_error() from None

def _invalid_strategy_file_path_error() -> HTTPException:
    """Build the 400 raised when a strategy path fails traversal checks."""
    return HTTPException(status_code=400, detail="Invalid strategy file path")

def _require_existing_strategy(relative_file: str) -> Path:
    """Traversal-safe resolve plus 404 when the file does not exist."""
    path = _codegen_gate_strategy_path(relative_file)
    if not path.exists():
        raise HTTPException(status_code=404, detail=f"Strategy '{relative_file}' not found")
    return path

@router.get(
    "/api/strategies/{relative_file:path}/approval",
    responses={
        400: {"description": "Invalid strategy file path"},
        404: {"description": "Strategy not found"},
    },
)
async def get_strategy_approval(relative_file: str) -> dict[str, Any]:
    """Report whether a strategy file's current content is covered by a human approval."""
    from runner.approval_gate import is_strategy_approved

    path = _require_existing_strategy(relative_file)
    approved = await asyncio.to_thread(
        is_strategy_approved, path, strategies_root=_vh.STRATEGIES_DIR
    )
    return {"approved": approved}

@router.post(
    "/api/strategies/{relative_file:path}/approve",
    responses={
        400: {"description": "Invalid strategy file path"},
        404: {"description": "Strategy not found"},
        500: {"description": "Could not record the approval"},
    },
)
async def approve_strategy(relative_file: str) -> dict[str, Any]:
    """Record a SHA256-bound human approval for a generated strategy file."""
    from runner.approval_gate import approve_strategy as record_approval

    path = _require_existing_strategy(relative_file)
    try:
        record = await asyncio.to_thread(
            record_approval, path, approved_by="human", strategies_root=_vh.STRATEGIES_DIR
        )
    except OSError:
        logger.exception("Failed to record approval for the requested strategy file")
        raise HTTPException(
            status_code=500,
            detail="Could not record the strategy approval; see server logs.",
        ) from None
    return {
        "approved": True,
        "file": record["file"],
        "sha256": record["sha256"],
        "approved_by": record["approved_by"],
        "approved_at": record["approved_at"],
    }

@router.get("/api/strategies/{name:path}")
async def get_strategy(name: str) -> dict[str, Any]:
    entry = _vh._safe_strategy_entry(name)
    if entry is None:
        raise HTTPException(status_code=404, detail=f"Strategy '{name}' not found")
    try:
        return _strategy_detail_payload(entry)
    except Exception as exc:
        logger.exception("Failed to build strategy payload for %s: %s", name, exc)
        raise HTTPException(status_code=500, detail=_vh._internal_error_detail(exc, "strategy payload")) from exc

@router.patch("/api/strategies/{name:path}")
async def rename_strategy(name: str, payload: _vh.NameUpdateRequest) -> dict[str, Any]:
    entry = _vh._safe_strategy_entry(name)
    if entry is None:
        raise HTTPException(status_code=404, detail=f"Strategy '{name}' not found")

    updated_name = str(payload.name or "").strip()
    if not updated_name:
        raise HTTPException(status_code=400, detail="Strategy name cannot be empty")

    try:
        _vh.legacy_viewer.update_strategy_display_name(entry.file_path, updated_name, _vh.STRATEGIES_DIR)
        refreshed = _vh._safe_strategy_entry(entry.slug)
        if refreshed is None:
            raise HTTPException(
                status_code=500, detail=f"Strategy '{name}' could not be reloaded after rename"
            )
        return _strategy_detail_payload(refreshed)
    except HTTPException:
        raise
    except Exception as exc:
        logger.exception(
            "Failed to rename strategy",
            extra={"data": {"strategy": _vh._log_safe(name), "error": str(exc)}},
        )
        raise HTTPException(status_code=500, detail=_vh._internal_error_detail(exc, "strategy rename")) from exc

