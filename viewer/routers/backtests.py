"""Viewer ``backtests`` HTTP routes (moved from ``viewer/main.py``, S07 part 3)."""

from __future__ import annotations

import asyncio
import errno
import json
import math
import os
import re
import stat
import subprocess
import sys
import tempfile
import threading
import traceback
import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import (
    Any,
    BinaryIO,
    NamedTuple,
)

import numpy as np
import pandas as pd
from fastapi import (
    APIRouter,
    HTTPException,
    Query,
)
from fastapi.responses import StreamingResponse
from pydantic import Field as PydanticField
from sqlmodel import SQLModel

from data_tools.signal_import import load_signals_from_csv
from live_runner.ledger.store import list_live_signals_for_replay
from risk.config import RiskConfig
from runner.agent_process import build_backtest_child_env
from runner.capm import (
    align_return_series,
    calculate_capm,
)
from runner.engines.base import native_strategy_parameter_errors
from runner.engines.signal_replay_adapter import (
    ReplaySignal,
    SignalReplayAdapter,
)
from runner.grid_identity import (
    data_staleness_reason,
    read_identity,
)
from runner.job_viewer import legacy_cost_parameters
from shared import backtest_store
from shared.backtest_store import (
    list_backtest_fingerprint_rows,
)
from viewer import http_helpers as _vh
from viewer import state as _viewer_state
from viewer.http_helpers import logger

router = APIRouter()


MATRIX_RESULTS_DIR = _vh.DATA_DIR / "backtests" / "matrix_runner"

MATRIX_GRID_OVERVIEW_FILE = "matrix-grid-overview.json"

MATRIX_GRID_OVERVIEW_PATH = _vh.PROJECT_ROOT / "frontend" / "public" / MATRIX_GRID_OVERVIEW_FILE

NOT_FOUND_DETAIL = "Not found"

BARS_BEFORE = _vh.legacy_viewer.BARS_BEFORE

BARS_AFTER = _vh.legacy_viewer.BARS_AFTER

REPLAY_MAX_BARS_WITHOUT_TRADES = 15_000

REPLAY_TARGET_BARS = 50_000

REPLAY_MIN_BARS_PER_EVENT = 4

REPLAY_MAX_BARS_PER_EVENT = (BARS_BEFORE * 2) + (BARS_AFTER * 3)

class CapmScatterPoint(SQLModel):
    x: float
    y: float

class CapmRegressionLine(SQLModel):
    slope: float
    intercept: float

class CapmResponse(SQLModel):
    alpha: float | None
    beta: float | None
    r_squared: float | None
    p_value: float | None
    scatter_data: list[CapmScatterPoint]
    regression_line: CapmRegressionLine | None
    benchmark_symbol: str

class SignalReplayInput(SQLModel):
    timestamp: str
    symbol: str
    action: str
    entry_price: float
    stop_loss: float | None = None
    take_profit: float | None = None
    timeframe: str | None = None
    source: str | None = None
    signal_metadata: dict[str, Any] = PydanticField(default_factory=dict, alias="metadata")

class BacktestRunSignalsRequest(SQLModel):
    signals: list[SignalReplayInput] = []
    signal_source: str | None = None
    signal_processor: str | None = None
    account_id: str | None = None
    start_date: str
    end_date: str
    timeframe: str = "1h"
    capital: float = 100000.0
    risk_per_trade_pct: float | None = None
    max_position_pct: float | None = None
    max_positions: int | None = None
    # #240: per-position notional ceiling as a fraction of equity; values
    # above 1 are leverage bounded by max_leverage (1x when unset).
    max_notional_per_trade: float | None = None
    max_leverage: float | None = None
    auto_download: bool = True
    # #130: optional fill-price slippage declaration (same spellings as the
    # CLI); absent means the per-asset-class auto model.
    slippage: str | None = None
    slippage_bps: float | None = None
    slippage_default_bps: float | None = None
    # #361/#84: the replay adapter fails closed without an explicit fee
    # declaration; the viewer requires the caller to declare costs up front —
    # fees_zero for a conscious no-cost run, or fee_rate/fee_flat_per_trade.
    fee_rate: float | bool | None = None
    fee_flat_per_trade: float | bool | None = None
    fees_zero: bool = False

class BacktestRunFromSignalsRequest(SQLModel):
    signal_source: str = "csv"
    filepath: str = ""
    signal_processor: str | None = None
    account_id: str | None = None
    start_date: str
    end_date: str
    timeframe: str = ""
    capital: float = 100000.0
    risk_per_trade_pct: float | None = None
    max_position_pct: float | None = None
    max_positions: int | None = None
    max_notional_per_trade: float | None = None
    max_leverage: float | None = None
    auto_download: bool = True
    slippage: str | None = None
    slippage_bps: float | None = None
    slippage_default_bps: float | None = None
    fee_rate: float | bool | None = None
    fee_flat_per_trade: float | bool | None = None
    fees_zero: bool = False

class BacktestsListResponse(SQLModel):
    items: list[dict[str, Any]]
    page: int
    per_page: int
    total: int
    pages: int = 1
    sort: str
    order: str

class BacktestsDuplicatesResponse(SQLModel):
    groups: list[dict[str, Any]]
    total_groups: int
    total_backtests: int

class BacktestsDeduplicateResponse(SQLModel):
    dry_run: bool = False
    deleted_ids: list[str]
    kept_ids: list[str]
    candidate_ids: list[str] = PydanticField(default_factory=list)
    skipped_ids: list[str] = PydanticField(default_factory=list)
    groups_affected: int
    items: list[dict[str, Any]] = PydanticField(default_factory=list)

class BacktestsBulkDeleteRequest(SQLModel):
    ids: list[str]

class BacktestsRemoveEmptyRequest(SQLModel):
    """Two-phase bulk delete of backtests with zero trades.

    Phase 1 (default, ``dry_run=True``) ignores ``ids`` and returns the exact
    candidate list without deleting anything. Phase 2 (``dry_run=False``)
    requires the ``ids`` returned by phase 1; every id is re-checked against
    the zero-trades criterion before its deletion.
    """

    dry_run: bool = True
    ids: list[str] = PydanticField(default_factory=list)

class BacktestsDeduplicateRequest(SQLModel):
    """Two-phase bulk delete of duplicate backtests.

    Same contract as :class:`BacktestsRemoveEmptyRequest`; the deletion
    criterion is "member of a duplicate group that is not the kept (newest)
    entry".
    """

    dry_run: bool = True
    ids: list[str] = PydanticField(default_factory=list)

def _load_stored_result(backtest_id: str) -> _vh.BacktestResult | None:
    """Stored result, or ``None`` when it is missing or breaks the Trade contract."""
    try:
        return _vh._load_stored_result_or_raise(backtest_id)
    except _vh._StoredResultViolatesContract:
        return None

def _normalize_backtest_sort(value: str) -> str:
    normalized = str(value or "created_at").strip().lower()
    if normalized in {
        "created_at",
        "strategy_name",
        "trade_count",
        "total_return",
        "sharpe_ratio",
        "cagr",
        "psr",
        "p_value",
        "max_drawdown",
        "win_rate",
    }:
        return normalized
    return "created_at"

_BACKTEST_MEASURED_SORT_FIELDS = {
    "trade_count",
    "win_rate",
    "total_return",
    "sharpe_ratio",
    "cagr",
    "psr",
    "p_value",
    "max_drawdown",
}

def _backtest_sort_key(item: dict[str, Any], sort_field: str) -> Any:
    # The measured branch derives from _BACKTEST_MEASURED_SORT_FIELDS so a new
    # numeric field cannot be added to the set yet still sort as a string.
    if sort_field in _BACKTEST_MEASURED_SORT_FIELDS:
        value = item.get(sort_field)
        if value is None:
            return None
        if sort_field == "trade_count":
            return int(_vh._safe_float(value, 0.0) or 0)
        if sort_field == "win_rate":
            return _vh._normalize_win_rate(value)
        numeric = _vh._safe_float(value, float("nan"))
        return numeric if math.isfinite(numeric) else None
    return str(item.get(sort_field, "") or "")

def _empty_backtest_candidates() -> list[dict[str, Any]]:
    """Backtests with zero trades, with display info for the confirm dialog."""
    candidates: list[dict[str, Any]] = []
    for item in _vh._snapshot_backtest_meta_cache():
        backtest_id = str(item.get("id") or "").strip()
        if not backtest_id:
            continue
        trade_count = max(int(_vh._safe_float(item.get("trade_count"), 0.0)), 0)
        if trade_count != 0:
            continue
        candidates.append(
            {
                "id": backtest_id,
                "display_name": str(item.get("display_name") or ""),
                "strategy_name": str(item.get("strategy_name") or ""),
                "symbols": [
                    str(symbol)
                    for symbol in (item.get("symbols") or [])
                    if str(symbol).strip()
                ],
                "timeframe": str(item.get("timeframe") or ""),
                "trade_count": trade_count,
                "created_at": str(item.get("created_at") or ""),
            }
        )
    return candidates

def _empty_backtest_skip_reason(backtest_id: str) -> str:
    """Re-check the zero-trades criterion; "" when deletion may proceed.

    Reads the database row fresh instead of the metadata cache so a backtest
    that gained trades (or was deleted) between the dry run and the confirm
    call is skipped, not deleted.
    """
    try:
        row = _vh.load_backtest_metadata_row(backtest_id)
    except Exception:
        return "recheck_failed"
    if row is None:
        return "not_found"
    trade_count = max(int(_vh._safe_float(row.get("trade_count"), 0.0)), 0)
    if trade_count != 0:
        return "no_longer_empty"
    return ""

def _duplicate_backtest_members() -> list[dict[str, Any]]:
    """Flatten duplicate backtest groups into per-member entries.

    Every member of a group with at least two entries carries the group's
    display info, the id of the kept (newest) entry, and whether it is that
    kept entry itself. Ordered newest group first, like
    :func:`_group_duplicate_backtests`.
    """
    groups, _ = _group_duplicate_backtests()
    meta_by_id = {
        str(item.get("id") or ""): item for item in _vh._snapshot_backtest_meta_cache()
    }
    members: list[dict[str, Any]] = []
    for group in groups:
        backtests = group.get("backtests", [])
        if len(backtests) < 2:
            continue
        kept_id = str(backtests[0].get("id") or "")
        for entry in backtests:
            entry_id = str(entry.get("id") or "")
            if not entry_id:
                continue
            meta = meta_by_id.get(entry_id, {})
            members.append(
                {
                    "id": entry_id,
                    "display_name": str(meta.get("display_name") or ""),
                    "strategy_name": str(group.get("strategy_name") or ""),
                    "symbols": [
                        str(symbol)
                        for symbol in (group.get("symbols") or [])
                        if str(symbol).strip()
                    ],
                    "timeframe": str(group.get("timeframe") or ""),
                    "trade_count": max(
                        int(_vh._safe_float(meta.get("trade_count"), 0.0)), 0
                    ),
                    "created_at": str(entry.get("created_at") or ""),
                    "fingerprint": str(group.get("fingerprint") or ""),
                    "kept_id": kept_id,
                    "is_kept": entry_id == kept_id,
                }
            )
    return members

def _remove_backtest_meta_cache(backtest_id: str) -> None:
    normalized_id = str(backtest_id or "").strip()
    if not normalized_id:
        return
    with _viewer_state._BACKTEST_META_CACHE_LOCK:
        _viewer_state._BACKTEST_META_CACHE.pop(normalized_id, None)
    _remove_backtest_equity_preview_cache(normalized_id)

def _remove_backtest_equity_preview_cache(backtest_id: str) -> None:
    normalized_id = str(backtest_id or "").strip()
    if not normalized_id:
        return
    with _viewer_state._BACKTEST_EQUITY_PREVIEW_CACHE_LOCK:
        stale_keys = [
            key
            for key in _viewer_state._BACKTEST_EQUITY_PREVIEW_CACHE
            if key[0] == normalized_id
        ]
        for key in stale_keys:
            _viewer_state._BACKTEST_EQUITY_PREVIEW_CACHE.pop(key, None)

def _cached_backtest_equity_preview(backtest_id: str, *, limit: int = 80) -> list[float]:
    normalized_id = str(backtest_id or "").strip()
    if not normalized_id:
        return []

    try:
        normalized_limit = int(limit)
    except (TypeError, ValueError):
        normalized_limit = 80
    normalized_limit = max(1, min(normalized_limit, 200))

    cache_key = (normalized_id, normalized_limit)
    with _viewer_state._BACKTEST_EQUITY_PREVIEW_CACHE_LOCK:
        cached = _viewer_state._BACKTEST_EQUITY_PREVIEW_CACHE.get(cache_key)
        if cached is not None:
            return list(cached)

    points = _vh.load_backtest_equity_preview_points(normalized_id, normalized_limit)
    values: list[float] = []
    for point in points:
        try:
            values.append(float(point.equity))
        except (TypeError, ValueError):
            continue

    with _viewer_state._BACKTEST_EQUITY_PREVIEW_CACHE_LOCK:
        _viewer_state._BACKTEST_EQUITY_PREVIEW_CACHE[cache_key] = list(values)
    return values

def _backtest_summary_from_meta(meta: dict[str, Any]) -> dict[str, Any]:
    strategy_name = str(meta.get("strategy_name") or "unknown")
    display_name = str(
        meta.get("display_name")
        or meta.get("notes")
        or meta.get("strategy_name")
        or "unknown"
    ).strip() or "unknown"
    symbols = [str(item) for item in meta.get("symbols", []) if str(item).strip()]
    timeframe = _vh.normalize_timeframe(str(meta.get("timeframe") or ""))
    start = str(meta.get("start_date") or "")
    end = str(meta.get("end_date") or "")
    total_return_decimal = _vh._optional_float(meta.get("total_return"))
    # _optional_float, not _safe_float: an undefined total_pnl (null in the
    # stored stats) is unmeasured, not a measured 0.00 profit.
    total_pnl = _vh._optional_float(meta.get("total_pnl"))
    initial_capital = _vh._safe_float(meta.get("initial_capital"), 0.0)
    net_profit_pct = (
        total_pnl / initial_capital * 100.0
        if total_pnl is not None and initial_capital > 0
        else (
            total_return_decimal * 100.0
            if total_return_decimal is not None
            else None
        )
    )
    # An undefined CAGR (ruined run, #132) stays undefined: falling back to the
    # total return would publish a measured-looking annualised figure.
    cagr_decimal = (
        _vh._optional_float(meta.get("cagr"))
        if "cagr" in meta
        else total_return_decimal
    )
    sharpe_ratio = _vh._optional_float(meta.get("sharpe_ratio"))
    psr = _vh._optional_float(meta.get("psr"))
    p_value = _vh._optional_float(meta.get("p_value"))
    max_drawdown_decimal = _magnitude_or_none(meta.get("max_drawdown"))
    trade_count = max(int(meta.get("trade_count", 0) or 0), 0)
    backtest_id = str(meta.get("id") or "").strip()
    win_rate = _vh._normalize_win_rate(meta.get("win_rate"))

    return {
        "id": backtest_id,
        "filename": f"{meta.get('id', '')}.trades.json",
        "title": display_name,
        "notes": str(meta.get("notes") or ""),
        "strategy": display_name,
        "strategy_slug": strategy_name,
        "strategy_display_name": display_name,
        "strategy_file": "",
        "engine": str(meta.get("engine") or "unknown"),
        "symbols": symbols,
        "timeframes": [timeframe] if timeframe else [],
        "trade_count": trade_count,
        "start": start,
        "end": end,
        "created_at": str(meta.get("created_at") or ""),
        "sharpe": sharpe_ratio,
        "sharpe_ratio": sharpe_ratio,
        "cagr": round(cagr_decimal * 100.0, 2) if cagr_decimal is not None else None,
        "max_drawdown_pct": (
            round(max_drawdown_decimal * 100.0, 2)
            if max_drawdown_decimal is not None
            else None
        ),
        "net_profit": round(total_pnl, 6) if total_pnl is not None else None,
        "net_profit_pct": _vh._round_optional(net_profit_pct, 2),
        "psr": _vh._round_optional(psr, 4),
        "p_value": _vh._round_optional(p_value, 6),
        "win_rate": round(win_rate, 6) if win_rate is not None else None,
        # A ruined run's undefined metrics must stay distinguishable from a
        # measured result in the list, not only on the detail page (#132).
        "ruined": bool(meta.get("ruined", False)),
        "equity_mini": [],
    }

def _magnitude_or_none(value: object) -> float | None:
    """Absolute value of a measured metric; ``None`` when it was not measured."""
    measured = _vh._optional_float(value)
    return None if measured is None else abs(measured)

def _backtest_all_item_from_meta(meta: dict[str, Any]) -> dict[str, Any]:
    win_rate = _vh._normalize_win_rate(meta.get("win_rate"))
    tags = [
        str(tag).strip()
        for tag in (meta.get("tags") if isinstance(meta.get("tags"), list) else [])
        if str(tag).strip()
    ]
    display_name = str(
        meta.get("display_name")
        or meta.get("notes")
        or meta.get("strategy_name")
        or "unknown"
    ).strip() or "unknown"
    return {
        "id": str(meta.get("id") or "").strip(),
        "strategy_name": display_name,
        "strategy_slug": str(meta.get("strategy_name") or "unknown"),
        "symbols": [str(item) for item in meta.get("symbols", []) if str(item).strip()],
        "timeframe": _vh.normalize_timeframe(str(meta.get("timeframe") or "")),
        "total_return": _vh._optional_float(meta.get("total_return")),
        "sharpe_ratio": _vh._optional_float(meta.get("sharpe_ratio")),
        "psr": _vh._optional_float(meta.get("psr")),
        "p_value": _vh._optional_float(meta.get("p_value")),
        "cagr": _vh._optional_float(meta.get("cagr")),
        "max_drawdown": _magnitude_or_none(meta.get("max_drawdown")),
        "trade_count": max(int(meta.get("trade_count", 0) or 0), 0),
        "win_rate": win_rate,
        "ruined": bool(meta.get("ruined", False)),
        "start_date": str(meta.get("start_date") or ""),
        "end_date": str(meta.get("end_date") or ""),
        "created_at": str(meta.get("created_at") or ""),
        "tags": tags,
    }

def _backtest_all_item_with_equity_preview(meta: dict[str, Any], *, preview_limit: int = 50) -> dict[str, Any]:
    payload = _backtest_all_item_from_meta(meta)
    backtest_id = str(payload.get("id") or "").strip()
    if not backtest_id:
        payload["equity_preview"] = []
        return payload
    payload["equity_preview"] = _vh._cached_backtest_equity_preview_only(backtest_id, limit=preview_limit)
    return payload

def _backtest_fingerprint(item: dict[str, Any]) -> str:
    strategy_name = str(item.get("strategy_name") or "").strip().lower()
    symbols = sorted(
        {str(symbol).strip().upper() for symbol in item.get("symbols", []) if str(symbol).strip()}
    )
    timeframe = _vh.normalize_timeframe(str(item.get("timeframe") or "").strip())
    start_date = str(item.get("start_date") or "").strip()
    end_date = str(item.get("end_date") or "").strip()
    engine = str(item.get("engine") or "unknown").strip().lower()
    return "|".join([strategy_name, ",".join(symbols), timeframe, start_date, end_date, engine])

def _backtest_meta_list_sorted(sort_field: str, order: str) -> list[dict[str, Any]]:
    items = _vh._snapshot_backtest_meta_cache()
    reverse = order == "desc"
    if sort_field in _BACKTEST_MEASURED_SORT_FIELDS:
        # Unmeasured metrics sort last in BOTH directions (never as 0.0).
        # This MUST stay a stable two-pass sort: collapsing it into one
        # ``reverse=reverse`` sort would invert the (1, 0.0) unmeasured
        # bucket to first place. Stable two-pass keeps the id tiebreak in
        # the requested direction.
        items.sort(key=lambda item: str(item.get("id") or ""), reverse=reverse)
        items.sort(
            key=lambda item: _vh._measured_last_sort_key(
                _backtest_sort_key(item, sort_field), descending=reverse
            )
        )
        return items
    items.sort(
        key=lambda item: (_backtest_sort_key(item, sort_field), str(item.get("id") or "")),
        reverse=reverse,
    )
    return items

def _filter_backtests_by_name(items: list[dict[str, Any]], name: str) -> list[dict[str, Any]]:
    needle = str(name or "").strip().lower()
    if not needle:
        return items

    filtered: list[dict[str, Any]] = []
    for item in items:
        values = [
            str(item.get("display_name") or ""),
            str(item.get("notes") or ""),
            str(item.get("strategy_name") or ""),
            str(item.get("id") or ""),
        ]
        if any(needle in value.lower() for value in values if value):
            filtered.append(item)
    return filtered

def _apply_backtest_numeric_filters(
    items: list[dict[str, Any]],
    *,
    total_return_min: float | None,
    total_return_max: float | None,
    sharpe_min: float | None,
    sharpe_max: float | None,
    psr_min: float | None,
    psr_max: float | None,
    p_value_min: float | None,
    p_value_max: float | None,
    cagr_min: float | None,
    cagr_max: float | None,
    win_rate_min: float | None,
    win_rate_max: float | None,
    max_drawdown_min: float | None,
    max_drawdown_max: float | None,
) -> list[dict[str, Any]]:
    filtered = items

    def in_range(value: float, lower: float | None, upper: float | None) -> bool:
        if lower is not None and value < lower:
            return False
        if upper is not None and value > upper:
            return False
        return True

    def maybe_fraction(value: float | None) -> float | None:
        if value is None:
            return None
        numeric = _vh._safe_float(value, value)
        if abs(numeric) > 1.0:
            return numeric / 100.0
        return numeric

    def maybe_win_rate(value: float | None) -> float | None:
        if value is None:
            return None
        numeric = _vh._safe_float(value, value)
        if abs(numeric) > 1.0:
            return numeric / 100.0
        return numeric

    total_return_min = maybe_fraction(total_return_min)
    total_return_max = maybe_fraction(total_return_max)
    max_drawdown_min = maybe_fraction(max_drawdown_min)
    max_drawdown_max = maybe_fraction(max_drawdown_max)
    win_rate_min = maybe_win_rate(win_rate_min)
    win_rate_max = maybe_win_rate(win_rate_max)

    if total_return_min is not None or total_return_max is not None:
        filtered = [
            item
            for item in filtered
            if item.get("total_return") is not None
            and in_range(
                _vh._safe_float(item.get("total_return"), 0.0),
                total_return_min,
                total_return_max,
            )
        ]
    if sharpe_min is not None or sharpe_max is not None:
        # An unmeasurable metric is not a metric of zero. These payload fields are
        # None by design - a run with too few daily returns has no Sharpe - and the
        # psr and p_value filters just below already skip None for exactly that
        # reason. Coercing to 0.0 made `?sharpe_max=1.0` return a backtest whose
        # Sharpe was never computed, rendering as null, and rank it worst-in-class
        # instead of excluding it: a screen meant to drop unmeasurable results
        # promoted them. The same argument applies to the four filters below.
        filtered = [
            item
            for item in filtered
            if item.get("sharpe_ratio") is not None
            and in_range(
                _vh._safe_float(item.get("sharpe_ratio"), 0.0), sharpe_min, sharpe_max
            )
        ]
    if psr_min is not None or psr_max is not None:
        filtered = [
            item
            for item in filtered
            if item.get("psr") is not None
            and in_range(float(item["psr"]), psr_min, psr_max)
        ]
    if p_value_min is not None or p_value_max is not None:
        filtered = [
            item
            for item in filtered
            if item.get("p_value") is not None
            and in_range(float(item["p_value"]), p_value_min, p_value_max)
        ]
    if cagr_min is not None or cagr_max is not None:
        filtered = [
            item
            for item in filtered
            if item.get("cagr") is not None
            and in_range(_vh._safe_float(item.get("cagr"), 0.0), cagr_min, cagr_max)
        ]
    if win_rate_min is not None or win_rate_max is not None:
        filtered = [
            item
            for item in filtered
            if item.get("win_rate") is not None
            and in_range(
                _vh._normalize_win_rate(item.get("win_rate")) or 0.0,
                win_rate_min,
                win_rate_max,
            )
        ]
    if max_drawdown_min is not None or max_drawdown_max is not None:
        filtered = [
            item
            for item in filtered
            if item.get("max_drawdown") is not None
            and in_range(
                abs(_vh._safe_float(item.get("max_drawdown"), 0.0)),
                max_drawdown_min,
                max_drawdown_max,
            )
        ]
    return filtered

def _group_duplicate_backtests() -> tuple[list[dict[str, Any]], int]:
    groups: dict[str, list[dict[str, Any]]] = {}
    total_items = 0
    for row in list_backtest_fingerprint_rows():
        fingerprint = _backtest_fingerprint(row)
        if not fingerprint:
            continue
        groups.setdefault(fingerprint, []).append(dict(row))

    duplicates: list[dict[str, Any]] = []
    for fingerprint, entries in groups.items():
        if len(entries) < 2:
            continue
        sorted_entries = sorted(
            entries,
            key=lambda item: (
                str(item.get("created_at") or ""),
                str(item.get("id") or ""),
            ),
            reverse=True,
        )
        total_items += len(sorted_entries)
        first = sorted_entries[0]
        duplicates.append(
            {
                "fingerprint": fingerprint,
                "strategy_name": str(first.get("strategy_name") or ""),
                "symbols": [str(symbol) for symbol in first.get("symbols", []) if str(symbol).strip()],
                "timeframe": _vh.normalize_timeframe(str(first.get("timeframe") or "")),
                "start_date": str(first.get("start_date") or ""),
                "end_date": str(first.get("end_date") or ""),
                "engine": str(first.get("engine") or "unknown"),
                "backtests": [
                    {
                        "id": str(item.get("id") or ""),
                        "created_at": str(item.get("created_at") or ""),
                    }
                    for item in sorted_entries
                ],
            }
        )

    duplicates.sort(
        key=lambda item: (
            item.get("backtests", [{}])[0].get("created_at", ""),
            item.get("backtests", [{}])[0].get("id", ""),
        ),
        reverse=True,
    )
    return duplicates, total_items

def _delete_backtest_with_artifacts(backtest_id: str) -> dict[str, Any]:
    normalized_id = _vh._safe_asset_id(backtest_id)
    if not normalized_id:
        return {
            "id": str(backtest_id or ""),
            "status": "not_found",
            "database": "absent",
            "artifact": "absent",
        }
    # The store owns the backtests path (#230 containment, same
    # ``safe_path_segment`` + ``safe_join(..., refuse_symlinks=True)`` contract
    # ``_contained_asset_path`` applies), so the delete route resolves its
    # artifact through it too rather than keeping a second implementation.
    json_path = backtest_store.artifact_path(normalized_id, backtests_dir=_vh.BACKTESTS_DIR)
    result = _vh._delete_asset_with_artifacts(
        normalized_id,
        kind="backtest",
        artifact_path=json_path,
        db_delete=_vh.delete_backtest,
    )
    if result.get("status") in {"deleted", "cleanup_pending"}:
        _remove_backtest_meta_cache(normalized_id)
    return result

def _parse_request_date(value: str, *, field_name: str, end_of_day: bool = False) -> datetime:
    text = str(value or "").strip()
    if not text:
        raise HTTPException(status_code=400, detail=f"{field_name} is required")
    parsed = pd.to_datetime(text, utc=True, errors="coerce")
    if pd.isna(parsed):
        raise HTTPException(status_code=400, detail=f"Invalid {field_name}: {value}")
    timestamp = pd.Timestamp(parsed)
    if end_of_day and re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
        timestamp = timestamp + pd.Timedelta(days=1) - pd.Timedelta(microseconds=1)
    return timestamp.to_pydatetime()

def _normalize_replay_signal_payload(
    payload: SignalReplayInput,
    *,
    default_timeframe: str,
) -> dict[str, Any]:
    signal_time = _parse_request_date(payload.timestamp, field_name="signals.timestamp")
    symbol = str(payload.symbol or "").strip().upper()
    if not symbol:
        raise HTTPException(status_code=400, detail="signals.symbol is required")
    action = str(payload.action or "").strip().lower()
    if action not in {"buy", "sell", "long", "short"}:
        raise HTTPException(status_code=400, detail=f"Unsupported signal action '{payload.action}'")
    entry_price = _vh._safe_float(payload.entry_price, 0.0)
    if entry_price <= 0:
        raise HTTPException(status_code=400, detail="signals.entry_price must be > 0")
    metadata = (
        payload.signal_metadata
        if isinstance(payload.signal_metadata, dict)
        else {}
    )
    return {
        "timestamp": signal_time,
        "symbol": symbol,
        "action": "buy" if action in {"buy", "long"} else "sell",
        "entry_price": entry_price,
        "stop_loss": payload.stop_loss,
        "take_profit": payload.take_profit,
        "timeframe": _vh.normalize_timeframe(str(payload.timeframe or metadata.get("timeframe") or default_timeframe))
        or default_timeframe,
        "source": str(payload.source or metadata.get("source") or "manual").lower(),
        "metadata": dict(metadata),
    }

def _signal_has_intraday_timestamp(payload: dict[str, Any]) -> bool:
    raw_timestamp = payload.get("timestamp")
    parsed = pd.to_datetime(raw_timestamp, utc=True, errors="coerce")
    if pd.isna(parsed):
        return False
    ts = pd.Timestamp(parsed)
    return bool(ts.hour or ts.minute or ts.second)

def _resolve_signal_replay_timeframe(
    *,
    requested_timeframe: str | None,
    normalized_signals: list[dict[str, Any]],
    fallback: str = "1h",
) -> str:
    requested = _vh.normalize_timeframe(str(requested_timeframe or "").strip())
    if requested:
        return requested

    intraday_timeframes = {"1m", "5m", "15m", "30m", "1h", "4h"}
    has_intraday = False
    for candidate in normalized_signals:
        signal_timeframe = _vh.normalize_timeframe(str(candidate.get("timeframe") or "").strip())
        if signal_timeframe in intraday_timeframes:
            has_intraday = True
            break
        if _signal_has_intraday_timestamp(candidate):
            has_intraday = True
            break

    if has_intraday:
        return "1m"
    if normalized_signals:
        return "1d"
    return _vh.normalize_timeframe(fallback) or fallback

def _signal_replay_task_name(source_label: str) -> str:
    return f"Signal replay ({source_label})"

def _returns_from_equity_curve(equity_curve: list[_vh.EquityPoint]) -> pd.Series:
    if len(equity_curve) < 2:
        raise ValueError("Backtest has insufficient equity history for CAPM")

    timestamps = pd.to_datetime([point.time for point in equity_curve], utc=True, errors="coerce")
    equities = pd.to_numeric([point.equity for point in equity_curve], errors="coerce")
    series = pd.Series(equities, index=timestamps).dropna()
    series = series[~series.index.isna()]
    series = series.sort_index().groupby(level=0).last()
    if len(series) < 2:
        raise ValueError("Backtest has insufficient equity history for CAPM")

    daily_equity = series.resample("1D").last().ffill()
    returns = daily_equity.pct_change().replace([math.inf, -math.inf], pd.NA).dropna()
    if returns.empty:
        raise ValueError("Backtest has no valid daily returns for CAPM")
    return returns

def _close_series_from_df(df: pd.DataFrame, *, symbol: str) -> pd.Series:
    if "close" not in df.columns:
        raise HTTPException(status_code=500, detail=f"Benchmark data for {symbol} has no close column")

    if "timestamp" in df.columns:
        timestamps = pd.to_datetime(df["timestamp"], utc=True, errors="coerce")
        close = pd.to_numeric(df["close"], errors="coerce")
        series = pd.Series(close.values, index=timestamps).dropna()
    elif isinstance(df.index, pd.DatetimeIndex):
        timestamps = pd.DatetimeIndex(df.index)
        if timestamps.tz is None:
            timestamps = timestamps.tz_localize("UTC")
        else:
            timestamps = timestamps.tz_convert("UTC")
        close = pd.to_numeric(df["close"], errors="coerce")
        series = pd.Series(close.values, index=timestamps).dropna()
    else:
        raise HTTPException(status_code=500, detail=f"Benchmark data for {symbol} has no timestamp column")

    series = series[~series.index.isna()].sort_index().groupby(level=0).last()
    if series.empty:
        raise HTTPException(status_code=404, detail=f"No benchmark price history for {symbol}")
    return series

def _benchmark_daily_returns(symbol: str, *, start: str = "", end: str = "") -> pd.Series:
    df_1d = _vh.legacy_viewer._load_ohlcv_df(symbol, "1d")
    series = _close_series_from_df(df_1d, symbol=symbol) if df_1d is not None else pd.Series(dtype=float)

    if series.empty:
        for fallback_timeframe in ["4h", "1h", "15m"]:
            fallback_df = _vh.legacy_viewer._load_ohlcv_df(symbol, fallback_timeframe)
            if fallback_df is None:
                continue
            intraday_close = _close_series_from_df(fallback_df, symbol=symbol)
            series = intraday_close.resample("1D").last().dropna()
            if not series.empty:
                logger.info("CAPM benchmark: using %s resampled to 1d", _vh._log_safe(fallback_timeframe))
                break

    if series.empty:
        raise HTTPException(status_code=404, detail=f"No data for {symbol}")

    start_ts = pd.to_datetime(start, utc=True, errors="coerce") if start else pd.NaT
    end_ts = pd.to_datetime(end, utc=True, errors="coerce") if end else pd.NaT
    if not pd.isna(start_ts):
        series = series[series.index >= start_ts]
    if not pd.isna(end_ts):
        series = series[series.index <= end_ts]

    returns = series.pct_change().replace([math.inf, -math.inf], pd.NA).dropna()
    if returns.empty:
        raise HTTPException(status_code=404, detail=f"No benchmark returns for {symbol} in selected range")
    return returns

def _default_benchmark_symbol(result: _vh.BacktestResult) -> str:
    data = result.meta.data if isinstance(result.meta.data, dict) else {}
    symbols = data.get("symbols") or []
    if isinstance(symbols, list) and symbols:
        return str(symbols[0]).strip().upper()
    return ""

def _contained_in_results_dir(path: Path) -> bool:
    """Whether ``path`` is a file directly inside the resolved results directory.

    The directory itself is refused: it is contained, and handing it out would
    send a caller (or a response) at a directory instead of a file.
    """
    try:
        _vh.safe_join(MATRIX_RESULTS_DIR, path, allow_absolute=True)
    except _vh.PathContainmentError:
        return False
    return True

def _matrix_result_path(filename: str) -> Path:
    """Return the resolved path of a matrix result file inside MATRIX_RESULTS_DIR.

    Separator and drive forms are refused up front so the same input is rejected
    on Linux, Windows and macOS alike; containment itself is
    :func:`shared.paths.safe_join`'s decision, which resolves symlinks and keeps
    the candidate inside the resolved results directory (#155).
    """
    normalized = str(filename or "").strip()
    if not normalized or "\\" in normalized or ":" in normalized:
        raise HTTPException(status_code=400, detail="Invalid matrix filename")
    try:
        return _vh.safe_join(MATRIX_RESULTS_DIR, normalized)
    except _vh.PathContainmentError:
        raise HTTPException(status_code=400, detail="Invalid matrix filename") from None

class _CheckedMatrixResult(NamedTuple):
    """A matrix result file opened from the path that containment approved."""

    path: Path
    handle: BinaryIO
    size: int

def _checked_matrix_result(filename: str, *, not_found_detail: str) -> _CheckedMatrixResult:
    """Open the matrix result file :func:`_matrix_result_path` just approved.

    Checking a path and opening it are two separate walks, so containment alone
    is a check-time promise: anything renamed inside the results directory in
    between the two would have been followed. The descriptor opened here is the
    one the response streams, so the file that is served is the file that was
    checked, and four things are refused instead of followed (#155):

    * ``O_NOFOLLOW``, where the platform provides it, makes the kernel refuse a
      final component that has become a symlink since the check;
    * the path is resolved *again* after the open and required to be contained,
      which covers a swapped directory component -- the same escape one level
      up, and one the kernel cannot see at the final component;
    * a regular file is required, so a name that resolves to a directory, or to
      a file that is gone, answers the caller instead of failing inside the
      response;
    * ``O_NONBLOCK`` keeps the open itself from blocking, so a FIFO or device
      planted under the name answers instead of stalling the request -- and with
      it the event loop every other request shares.

    ``O_NOFOLLOW`` is read through ``getattr`` because it is not in every
    platform's ``os`` module; where it is missing, the containment re-check is
    what closes that window. A rename that is undone before that re-check cannot
    be seen from here at all; excluding it needs the components opened one at a
    time relative to a directory descriptor (``dir_fd``), which is not available
    on every platform this runs on.
    """
    path = _matrix_result_path(filename)
    nofollow = getattr(os, "O_NOFOLLOW", 0)
    nonblock = getattr(os, "O_NONBLOCK", 0)
    # Windows opens in text mode unless O_BINARY is passed: reads would turn
    # CRLF into LF and stop at 0x1A, so the body would not match Content-Length.
    binary = getattr(os, "O_BINARY", 0)
    try:
        descriptor = os.open(path, os.O_RDONLY | binary | nofollow | nonblock)
    except OSError as exc:
        if exc.errno == getattr(errno, "ELOOP", None):
            # A symlink stands where the check found a regular file.
            raise HTTPException(status_code=400, detail="Invalid matrix filename") from exc
        raise HTTPException(status_code=404, detail=not_found_detail) from exc
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode):
            raise HTTPException(status_code=404, detail=not_found_detail)
        if not _contained_in_results_dir(Path(os.path.realpath(path))):
            raise HTTPException(status_code=400, detail="Invalid matrix filename")
    except HTTPException:
        os.close(descriptor)
        raise
    except OSError as exc:
        os.close(descriptor)
        raise HTTPException(status_code=404, detail=not_found_detail) from exc
    return _CheckedMatrixResult(path, os.fdopen(descriptor, "rb"), info.st_size)

class _MatrixCsvResponse(StreamingResponse):
    """Stream a matrix CSV from the descriptor that containment checked.

    ``FileResponse`` opens its path when the response is sent, so the bytes it
    serves come from a second, unchecked walk -- the window
    ``_checked_matrix_result`` exists to close. Streaming the open descriptor
    instead keeps the route declared as a CSV download.
    """

    media_type = "text/csv"

def _stream_matrix_result(handle: BinaryIO, chunk_size: int = 64 * 1024) -> Iterator[bytes]:
    """Yield the open descriptor's bytes in the order it reads them.

    A generator, so the reads run where ``StreamingResponse`` runs its content
    -- in a thread pool -- rather than on the event loop.
    """
    try:
        while True:
            chunk = handle.read(chunk_size)
            if not chunk:
                return
            yield chunk
    finally:
        handle.close()

def _matrix_result_response(filename: str, *, not_found_detail: str) -> _MatrixCsvResponse:
    """Serve a matrix result file, or say why there is nothing to serve."""
    checked = _checked_matrix_result(filename, not_found_detail=not_found_detail)
    return _MatrixCsvResponse(
        _stream_matrix_result(checked.handle),
        headers={
            "content-disposition": f'attachment; filename="{checked.path.name}"',
            "content-length": str(checked.size),
        },
    )

_ARTIFACT_IDENTITY_CACHE: dict[str, tuple[tuple[int, int], dict[str, Any] | None]] = {}
_ARTIFACT_IDENTITY_CACHE_LOCK = threading.Lock()


def _artifact_identity(artifact: Path) -> dict[str, Any] | None:
    """``read_identity`` for a grid artifact, re-read only when the file changes.

    Artifacts can hold tens of thousands of trades, so parsing all of them on
    every overview request took most of a minute. The identity lives inside
    the file, so (mtime, size) is a sound key; the data fingerprints it names
    are still re-checked by ``data_staleness_reason`` on every call.
    """
    key = str(artifact)
    try:
        stat = artifact.stat()
    except OSError:
        return read_identity(artifact)
    signature = (int(stat.st_mtime_ns), int(stat.st_size))
    with _ARTIFACT_IDENTITY_CACHE_LOCK:
        cached = _ARTIFACT_IDENTITY_CACHE.get(key)
    if cached is not None and cached[0] == signature:
        return cached[1]
    identity = read_identity(artifact)
    with _ARTIFACT_IDENTITY_CACHE_LOCK:
        _ARTIFACT_IDENTITY_CACHE[key] = (signature, identity)
    return identity


def _stale_grid_findings(
    rows: list[dict[str, Any]], *, source: str
) -> list[dict[str, Any]]:
    """Re-verify every served grid row against the data its numbers came from.

    A grid/matrix result is a cached artifact, and its numbers are only
    meaningful for the data that produced them. Each cell records a grid
    identity (config fingerprint + the fingerprint of every parquet it could
    have read, see ``runner/grid_identity.py``); this re-stats those files, so
    a re-downloaded or rewritten frame -- or a cell whose identity was never
    stamped, which is equally unknowable -- is reported instead of served as
    current.
    """
    findings: list[dict[str, Any]] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        # Only a row that claims a RESULT is verifiable. A failed cell carries
        # an `output` path for an artifact that was never written, and there is
        # nothing to be stale about; refusing the whole payload over it would
        # turn a loud failure into an outage.
        if str(row.get("status") or "") not in {"ok", "skipped_existing"}:
            continue
        output = str(row.get("output") or "").strip()
        if not output:
            continue
        label = ":".join(
            str(row.get(key) or "")
            for key in ("strategy", "symbol", "timeframe")
        ).strip(":")
        artifact = Path(output)
        if not artifact.exists():
            findings.append(
                {"row": label or output, "output": output, "reason": "artifact is gone"}
            )
            continue
        reason = data_staleness_reason(_artifact_identity(artifact))
        if reason:
            findings.append(
                {"row": label or output, "output": output, "reason": reason}
            )
    if findings:
        logger.warning(
            "Refusing to serve %s: %d grid row(s) no longer match the data they "
            "were computed from.",
            source,
            len(findings),
            extra={"data": {"findings": findings[:20]}},
        )
    return findings

def _refuse_stale_grid_rows(
    rows: list[dict[str, Any]], *, source: str
) -> None:
    """409 on a stale grid instead of a table that looks current.

    A warning would leave the trap armed: the operator still sees a Sharpe
    ranking and no reason to doubt it. The refusal names the rows and the
    reason so the fix ("re-run the grid") is obvious.
    """
    findings = _stale_grid_findings(rows, source=source)
    if not findings:
        return
    raise HTTPException(
        status_code=409,
        detail={
            "error": "stale_grid_results",
            "message": (
                f"{source} contains grid results that no longer match the data "
                "they were computed from; refusing to serve them as current. "
                "Re-run the grid/matrix to refresh them."
            ),
            "stale_rows": findings[:50],
            "stale_row_count": len(findings),
        },
    )

def _matrix_summary_payload() -> dict[str, Any]:
    summary_path = MATRIX_RESULTS_DIR / "matrix_summary.json"
    if not summary_path.exists():
        raise HTTPException(status_code=404, detail="No matrix summary found. Run `python -m runner.cli matrix` first.")
    try:
        payload = json.loads(summary_path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError) as exc:
        raise HTTPException(status_code=500, detail=_vh._internal_error_detail(exc, "matrix summary")) from exc
    runs = [row for row in payload.get("runs", []) if isinstance(row, dict)]
    _refuse_stale_grid_rows(runs, source="matrix summary")
    # A path, not an open file: these are informational strings describing where
    # the results would be, so a run that produced no CSV yet still answers. The
    # routes that serve them go through _checked_matrix_result.
    payload["matrix_csv"] = str(_matrix_result_path("matrix_matrix.csv"))
    payload["daily_equity_csv"] = str(_matrix_result_path("matrix_daily_equity.csv"))
    return payload

def _matrix_grid_overview_path() -> Path:
    candidates = [
        MATRIX_GRID_OVERVIEW_PATH,
        _vh.STATIC_DIR / MATRIX_GRID_OVERVIEW_FILE,
        _vh.PROJECT_ROOT / "frontend" / "public" / MATRIX_GRID_OVERVIEW_FILE,
    ]
    for path in candidates:
        if path.exists():
            return path
    return candidates[0]

def _load_matrix_grid_overview_payload() -> dict[str, Any]:
    path = _matrix_grid_overview_path()
    if not path.exists():
        raise HTTPException(
            status_code=404,
            detail="No matrix grid overview found. Run `python scripts/generate_matrix_grid_overview.py` first.",
        )
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError) as exc:
        raise HTTPException(status_code=500, detail=_vh._internal_error_detail(exc, "matrix grid overview")) from exc
    if not isinstance(payload, dict):
        raise HTTPException(status_code=500, detail="Invalid matrix grid overview payload")
    rows = [row for row in payload.get("rows", []) if isinstance(row, dict)]
    _refuse_stale_grid_rows(rows, source="matrix grid overview")
    payload["api_source"] = str(path)
    return payload

def _matrix_row_backtest_id(row: dict[str, Any]) -> str:
    backtest_id = str(row.get("backtest_id") or "").strip()
    if backtest_id:
        return backtest_id
    run_id = str(row.get("run_id") or "").strip()
    return run_id

def _matrix_grid_row_with_trades(row: dict[str, Any], *, trades_limit: int) -> dict[str, Any]:
    enriched = dict(row)
    backtest_id = _matrix_row_backtest_id(row)
    if backtest_id:
        enriched["backtest_id"] = backtest_id
        enriched["backtest_url"] = f"/backtests/{backtest_id}"
        enriched["trades_url"] = f"/api/backtest/{backtest_id}/trades"

    if not backtest_id or trades_limit <= 0:
        enriched.setdefault("trades", [])
        enriched["trade_sample_count"] = 0
        return enriched

    result = _load_stored_result(backtest_id)
    if result is None:
        enriched.setdefault("trades", [])
        enriched["trade_sample_count"] = 0
        enriched["trade_data_available"] = False
        return enriched

    trades = [_vh.legacy_viewer._trade_to_viewer(trade) for trade in result.trades[:trades_limit]]
    enriched["trades"] = trades
    enriched["trade_sample_count"] = len(trades)
    enriched["trade_data_available"] = bool(result.trades)
    enriched["total_trades"] = len(result.trades)
    return enriched

@router.get("/api/backtests/matrix/summary")
async def get_backtest_matrix_summary() -> dict[str, Any]:
    return await asyncio.to_thread(_matrix_summary_payload)

@router.get("/api/backtests/matrix/matrix.csv", response_class=_MatrixCsvResponse)
async def get_backtest_matrix_csv() -> _MatrixCsvResponse:
    return _matrix_result_response("matrix_matrix.csv", not_found_detail="Matrix CSV not found")

@router.get("/api/backtests/matrix/daily-equity.csv", response_class=_MatrixCsvResponse)
async def get_backtest_matrix_daily_equity_csv() -> _MatrixCsvResponse:
    return _matrix_result_response(
        "matrix_daily_equity.csv", not_found_detail="Matrix daily equity CSV not found"
    )

@router.get("/api/grid/{strategy_id:path}")
async def get_grid_strategy_detail(
    strategy_id: str,
    trades_limit: int = Query(default=3, ge=0, le=20),
) -> dict[str, Any]:
    # The staleness check reads every grid artifact; on the event loop it
    # froze every other request for as long as that took.
    return await asyncio.to_thread(_grid_strategy_payload, strategy_id, trades_limit)


def _grid_strategy_payload(strategy_id: str, trades_limit: int) -> dict[str, Any]:
    payload = _load_matrix_grid_overview_payload()
    normalized_strategy = str(strategy_id or "").strip()
    include_all = normalized_strategy.lower() in {"", "all", "*"}

    rows = [row for row in payload.get("rows", []) if isinstance(row, dict)]
    if not include_all:
        rows = [row for row in rows if str(row.get("strategy") or "") == normalized_strategy]
        if not rows:
            raise HTTPException(status_code=404, detail=f"Grid strategy '{strategy_id}' not found")

    payload = dict(payload)
    payload["rows"] = [
        _matrix_grid_row_with_trades(row, trades_limit=trades_limit)
        for row in rows
    ]
    if include_all:
        summaries = payload.get("strategy_summaries", [])
        payload["strategy_summaries"] = [item for item in summaries if isinstance(item, dict)]
    else:
        summaries = payload.get("strategy_summaries", [])
        payload["strategy_summaries"] = [
            item for item in summaries
            if isinstance(item, dict) and str(item.get("strategy") or "") == normalized_strategy
        ]
        payload["blocked_strategies"] = [
            item for item in payload.get("blocked_strategies", [])
            if isinstance(item, dict) and str(item.get("strategy") or "") == normalized_strategy
        ]
    payload["selected_strategy"] = None if include_all else normalized_strategy
    payload["counts"] = {
        **dict(payload.get("counts") or {}),
        "rows": len(payload["rows"]),
        # A cell reused by a resumed run is a good result too.
        "ok_rows": sum(
            1
            for row in payload["rows"]
            if str(row.get("status") or "") in {"ok", "skipped_existing"}
        ),
        "failed_rows": sum(1 for row in payload["rows"] if row.get("status") == "failed"),
        "symbols": sorted({str(row.get("symbol") or "") for row in payload["rows"] if row.get("symbol")}),
    }
    return payload

@router.get("/api/backtests")
async def list_backtests(
    page: int = Query(default=1, ge=1),
    per_page: int = Query(default=50, ge=1, le=50),
    sort: str = Query(default="created_at"),
    order: str = Query(default="desc"),
    name: str = Query(default=""),
    total_return_min: float | None = Query(default=None),
    total_return_max: float | None = Query(default=None),
    sharpe_min: float | None = Query(default=None),
    sharpe_max: float | None = Query(default=None),
    psr_min: float | None = Query(default=None),
    psr_max: float | None = Query(default=None),
    p_value_min: float | None = Query(default=None),
    p_value_max: float | None = Query(default=None),
    cagr_min: float | None = Query(default=None),
    cagr_max: float | None = Query(default=None),
    win_rate_min: float | None = Query(default=None),
    win_rate_max: float | None = Query(default=None),
    drawdown_min: float | None = Query(default=None),
    drawdown_max: float | None = Query(default=None),
    max_drawdown_min: float | None = Query(default=None),
    max_drawdown_max: float | None = Query(default=None),
) -> BacktestsListResponse:
    normalized_sort = _normalize_backtest_sort(sort)
    normalized_order = _vh._normalize_order(order, default="desc")
    sorted_items = _backtest_meta_list_sorted(normalized_sort, normalized_order)
    sorted_items = _filter_backtests_by_name(sorted_items, name)
    effective_max_drawdown_min = (
        max_drawdown_min if max_drawdown_min is not None else drawdown_min
    )
    effective_max_drawdown_max = (
        max_drawdown_max if max_drawdown_max is not None else drawdown_max
    )
    sorted_items = _apply_backtest_numeric_filters(
        sorted_items,
        total_return_min=total_return_min,
        total_return_max=total_return_max,
        sharpe_min=sharpe_min,
        sharpe_max=sharpe_max,
        psr_min=psr_min,
        psr_max=psr_max,
        p_value_min=p_value_min,
        p_value_max=p_value_max,
        cagr_min=cagr_min,
        cagr_max=cagr_max,
        win_rate_min=win_rate_min,
        win_rate_max=win_rate_max,
        max_drawdown_min=effective_max_drawdown_min,
        max_drawdown_max=effective_max_drawdown_max,
    )
    total = len(sorted_items)
    pages = max(1, math.ceil(total / per_page)) if per_page > 0 else 1
    offset = (page - 1) * per_page
    page_items = sorted_items[offset : offset + per_page]
    summaries = [_backtest_summary_from_meta(item) for item in page_items]
    return BacktestsListResponse(
        items=summaries,
        page=page,
        per_page=per_page,
        total=total,
        pages=pages,
        sort=normalized_sort,
        order=normalized_order,
    )

@router.get("/api/backtests/all")
async def list_backtests_all(
    include_equity_preview: bool = Query(default=False),
    preview_limit: int = Query(default=50, ge=1, le=100),
    name: str = Query(default=""),
) -> list[dict[str, Any]]:
    items = _vh._snapshot_backtest_meta_cache()
    items = _filter_backtests_by_name(items, name)
    items.sort(
        key=lambda item: (
            str(item.get("created_at") or ""),
            str(item.get("id") or ""),
        ),
        reverse=True,
    )
    if include_equity_preview:
        backtest_ids = [str(item.get("id") or "").strip() for item in items]
        _vh._bulk_warm_backtest_equity_preview(backtest_ids, limit=preview_limit)
        return [_backtest_all_item_with_equity_preview(item, preview_limit=preview_limit) for item in items]
    return [_backtest_all_item_from_meta(item) for item in items]

@router.get("/api/backtests/duplicates")
async def list_backtest_duplicates() -> BacktestsDuplicatesResponse:
    groups, total_backtests = _group_duplicate_backtests()
    return BacktestsDuplicatesResponse(
        groups=groups,
        total_groups=len(groups),
        total_backtests=total_backtests,
    )

@router.post("/api/backtests/deduplicate")
async def deduplicate_backtests(
    payload: BacktestsDeduplicateRequest | None = None,
) -> BacktestsDeduplicateResponse:
    """Two-phase bulk delete of duplicate backtests (dry-run + confirm).

    Phase 1 (default, ``dry_run=True``): returns ``candidate_ids`` — exactly
    the ids that would be deleted (every duplicate-group member except the
    kept newest entry) — plus per-candidate display info in ``items``. Nothing
    is deleted.

    Phase 2 (``dry_run=False``): requires ``ids``, the candidate id list from
    phase 1. Only submitted ids are deleted, and each id is re-checked against
    the criterion first: a member that is no longer in a duplicate group, is
    now the kept newest entry, or no longer exists is reported per item with
    status ``skipped`` and a ``reason`` and is not deleted. If the re-check
    itself raises, that id is skipped with reason ``recheck_failed`` and the
    rest of the request continues. ``kept_ids`` is the group snapshot taken
    when the request starts; the per-item reasons are authoritative. A
    phase-2 call without ``ids`` deletes nothing and returns HTTP 400.

    Deletion is journaled per item, so a failure in the middle leaves earlier
    items deleted; ``items`` reports every item (``deleted`` / ``skipped`` /
    ``failed``) and retrying with the same id list is safe (an id that is no
    longer a duplicate comes back as ``no_longer_duplicate``). Nothing outside
    the submitted list is ever touched.
    """
    request = payload or BacktestsDeduplicateRequest()
    members = _duplicate_backtest_members()
    kept_ids: list[str] = []
    seen_kept: set[str] = set()
    for member in members:
        member_id = str(member["id"])
        if member["is_kept"] and member_id not in seen_kept:
            seen_kept.add(member_id)
            kept_ids.append(member_id)
    candidates = [member for member in members if not member["is_kept"]]
    candidate_ids = [str(member["id"]) for member in candidates]

    if request.dry_run:
        return BacktestsDeduplicateResponse(
            dry_run=True,
            deleted_ids=[],
            kept_ids=kept_ids,
            candidate_ids=candidate_ids,
            skipped_ids=[],
            groups_affected=len(
                {str(member.get("fingerprint") or "") for member in candidates}
            ),
            items=[{**member, "status": "candidate"} for member in candidates],
        )

    if not request.ids:
        raise HTTPException(
            status_code=400,
            detail="dry_run=false requires the id list returned by the dry run",
        )

    deleted_ids: list[str] = []
    skipped_ids: list[str] = []
    affected_fingerprints: set[str] = set()
    items: list[dict[str, Any]] = []
    seen: set[str] = set()
    for raw_id in request.ids:
        backtest_id = str(raw_id or "").strip()
        if not backtest_id or backtest_id in seen:
            continue
        seen.add(backtest_id)
        try:
            member = _vh._current_duplicate_member(_duplicate_backtest_members, backtest_id)
        except Exception:
            # Fail closed for this id only: an unreadable re-check keeps it, and
            # the items already deleted stay reported.
            logger.exception(
                "Backtest duplicate re-check failed",
                extra={"data": {"backtest": _vh._log_safe(backtest_id)}},
            )
            items.append(_vh._bulk_delete_skipped_item(backtest_id, "recheck_failed"))
            skipped_ids.append(backtest_id)
            continue
        if member is None:
            items.append(_vh._bulk_delete_skipped_item(backtest_id, "no_longer_duplicate"))
            skipped_ids.append(backtest_id)
            continue
        if member.get("is_kept"):
            items.append(_vh._bulk_delete_skipped_item(backtest_id, "now_kept_entry"))
            skipped_ids.append(backtest_id)
            continue
        try:
            result = _delete_backtest_with_artifacts(backtest_id)
        except Exception as exc:
            logger.exception(
                "Backtest bulk delete failed",
                extra={"data": {"backtest": _vh._log_safe(backtest_id), "error": str(exc)}},
            )
            result = _vh._bulk_delete_failed_item(backtest_id, exc)
        items.append(result)
        if result.get("status") == "deleted":
            deleted_ids.append(backtest_id)
            affected_fingerprints.add(str(member.get("fingerprint") or ""))

    return BacktestsDeduplicateResponse(
        dry_run=False,
        deleted_ids=deleted_ids,
        kept_ids=kept_ids,
        candidate_ids=[],
        skipped_ids=skipped_ids,
        groups_affected=len(affected_fingerprints),
        items=items,
    )

@router.post("/api/backtests/remove-empty")
async def remove_empty_backtests(
    payload: BacktestsRemoveEmptyRequest | None = None,
) -> dict[str, Any]:
    """Two-phase bulk delete of backtests with zero trades (dry-run + confirm).

    Phase 1 (default, ``dry_run=True``): returns ``candidates`` (id, name,
    strategy, symbols, timeframe, trade count) and ``candidate_ids`` — exactly
    the backtests that would be deleted. Nothing is deleted.

    Phase 2 (``dry_run=False``): requires ``ids``, the candidate id list from
    phase 1. Only submitted ids are deleted, and each id is re-checked against
    the zero-trades criterion first (fresh database read, not the cache): a
    backtest that gained trades or no longer exists is reported per item with
    status ``skipped`` and a ``reason`` and is not deleted. A phase-2 call
    without ``ids`` deletes nothing and returns HTTP 400.

    Deletion is journaled per item, so a failure in the middle leaves earlier
    items deleted; ``items`` reports every item (``deleted`` / ``skipped`` /
    ``failed`` / ``cleanup_pending``) and retrying with the same id list is
    safe. Nothing outside the submitted list is ever touched.
    """
    request = payload or BacktestsRemoveEmptyRequest()
    if request.dry_run:
        candidates = _empty_backtest_candidates()
        return {
            "dry_run": True,
            "candidates": candidates,
            "candidate_ids": [str(candidate["id"]) for candidate in candidates],
        }

    if not request.ids:
        raise HTTPException(
            status_code=400,
            detail="dry_run=false requires the id list returned by the dry run",
        )

    deleted = 0
    skipped = 0
    failed = 0
    removed_ids: list[str] = []
    items: list[dict[str, Any]] = []
    seen: set[str] = set()
    for raw_id in request.ids:
        backtest_id = str(raw_id or "").strip()
        if not backtest_id or backtest_id in seen:
            continue
        seen.add(backtest_id)
        skip_reason = _empty_backtest_skip_reason(backtest_id)
        if skip_reason:
            items.append(_vh._bulk_delete_skipped_item(backtest_id, skip_reason))
            skipped += 1
            continue
        try:
            result = _delete_backtest_with_artifacts(backtest_id)
        except Exception as exc:
            logger.exception(
                "Backtest bulk delete failed",
                extra={"data": {"backtest": _vh._log_safe(backtest_id), "error": str(exc)}},
            )
            result = _vh._bulk_delete_failed_item(backtest_id, exc)
        items.append(result)
        if result.get("status") == "deleted":
            deleted += 1
            removed_ids.append(backtest_id)
        elif result.get("status") in {"failed", "cleanup_pending"}:
            failed += 1
    return {
        "dry_run": False,
        "deleted": deleted,
        "skipped": skipped,
        "failed": failed,
        "removed_ids": removed_ids,
        "items": items,
    }

@router.post("/api/backtests/delete-bulk")
async def delete_backtests_bulk(payload: BacktestsBulkDeleteRequest) -> dict[str, Any]:
    deleted = 0
    seen: set[str] = set()
    items: list[dict[str, Any]] = []
    for raw_id in payload.ids:
        backtest_id = str(raw_id or "").strip()
        if not backtest_id or backtest_id in seen:
            continue
        seen.add(backtest_id)
        result = _delete_backtest_with_artifacts(backtest_id)
        items.append(result)
        if result.get("status") == "deleted":
            deleted += 1
    return {"deleted": deleted, "items": items}

@router.get("/api/backtests/compare")
async def compare_two_backtests(ids: str = Query(default="")) -> dict[str, Any]:
    if not ids:
        raise HTTPException(status_code=400, detail="Provide ?ids=id1,id2")

    requested_ids = [item.strip() for item in ids.split(",") if item.strip()]
    unique_ids: list[str] = []
    seen: set[str] = set()
    for backtest_id in requested_ids:
        if backtest_id in seen:
            continue
        unique_ids.append(backtest_id)
        seen.add(backtest_id)

    if len(unique_ids) != 2:
        raise HTTPException(status_code=400, detail="Provide exactly 2 unique backtest IDs")

    backtest1 = _backtest_compare_payload(unique_ids[0])
    backtest2 = _backtest_compare_payload(unique_ids[1])
    stats1 = backtest1.get("stats", {})
    stats2 = backtest2.get("stats", {})

    def delta(metric: str) -> float | None:
        return _compare_stat_delta(stats1, stats2, metric)

    return {
        "ids": unique_ids,
        "backtest1": backtest1,
        "backtest2": backtest2,
        "comparison": {
            "delta_return": delta("total_return"),
            "delta_net_profit": delta("net_profit"),
            "delta_sharpe": delta("sharpe_ratio"),
            "delta_psr": delta("psr"),
            "delta_p_value": delta("p_value"),
            "delta_cagr": delta("cagr"),
            "delta_max_drawdown": delta("max_drawdown"),
            "delta_win_rate": delta("win_rate"),
            "delta_trade_count": delta("trade_count"),
        },
    }

@router.get("/api/backtest/{backtest_id}")
@router.get("/api/backtests/{backtest_id}")
async def get_backtest(
    backtest_id: str,
    include_trades: bool = Query(default=True),
    include_equity: bool = Query(default=False),
    include_indicators: bool = Query(default=False),
    include_drawings: bool = Query(default=False),
) -> dict[str, Any]:
    result = _vh._load_result(backtest_id)
    if result is None:
        raise HTTPException(status_code=404, detail=f"Backtest '{backtest_id}' not found")

    try:
        payload = result.to_dict()
        if not include_trades:
            payload.pop("trades", None)
        if not include_equity:
            payload.pop("equity_curve", None)
        if not include_indicators:
            payload.pop("indicators", None)
        if not include_drawings:
            payload.pop("drawings", None)
        return payload
    except Exception as exc:
        logger.exception("Failed to serialize backtest '%s': %s", backtest_id, exc)
        raise HTTPException(status_code=500, detail=_vh._internal_error_detail(exc, "backtest serialization")) from exc

@router.delete("/api/backtests/{backtest_id}")
async def delete_single_backtest(backtest_id: str) -> dict[str, Any]:
    result = _delete_backtest_with_artifacts(backtest_id)
    if result.get("status") == "not_found":
        raise HTTPException(status_code=404, detail=f"Backtest '{backtest_id}' not found")
    if result.get("status") == "cleanup_pending":
        raise HTTPException(
            status_code=503,
            detail={"error": "Backtest deletion is pending cleanup", "result": result},
        )
    if result.get("status") != "deleted":
        raise HTTPException(
            status_code=500,
            detail={"error": "Backtest deletion failed", "result": result},
        )
    return result

@router.patch("/api/backtests/{backtest_id}")
async def rename_backtest(backtest_id: str, payload: _vh.NameUpdateRequest) -> dict[str, Any]:
    result = _vh._load_result(backtest_id)
    if result is None:
        raise HTTPException(status_code=404, detail=f"Backtest '{backtest_id}' not found")

    updated_name = str(payload.name or "").strip()
    if not updated_name:
        raise HTTPException(status_code=400, detail="Backtest title cannot be empty")

    result.meta.notes = updated_name
    _vh.BACKTESTS_DIR.mkdir(parents=True, exist_ok=True)
    # The write side of the same id→path join the loader contains (#230): a
    # stored row loaded by id must never be written outside BACKTESTS_DIR.
    # The store owns the backtests path, so the rename routes through it
    # instead of a second containment implementation.
    output_path = backtest_store.artifact_path(backtest_id, backtests_dir=_vh.BACKTESTS_DIR)
    if output_path is None:
        raise HTTPException(status_code=400, detail="Invalid backtest id")
    try:
        backtest_store.save(result, path=output_path)
        _vh._upsert_backtest_meta_cache(backtest_id)
        return {
            "id": backtest_id,
            "title": updated_name,
            "notes": updated_name,
            "status": "updated",
        }
    except Exception as exc:
        logger.exception("Failed to rename backtest '%s': %s", backtest_id, exc)
        raise HTTPException(status_code=500, detail=_vh._internal_error_detail(exc, "backtest rename")) from exc

@router.put("/api/backtests/{backtest_id}/name")
async def rename_backtest_name(backtest_id: str, payload: _vh.NameUpdateRequest) -> dict[str, Any]:
    return await rename_backtest(backtest_id, payload)

@router.get("/api/backtest/{backtest_id}/info")
@router.get("/api/backtests/{backtest_id}/info")
async def get_backtest_info(backtest_id: str) -> dict[str, Any]:
    result = _vh._load_result(backtest_id)
    if result is None:
        raise HTTPException(status_code=404, detail=NOT_FOUND_DETAIL)
    return _vh.legacy_viewer._backtest_info_payload(result)

@router.get("/api/backtest/{backtest_id}/stats")
@router.get("/api/backtests/{backtest_id}/stats")
async def get_backtest_stats(backtest_id: str) -> dict[str, Any]:
    result = _vh._load_result(backtest_id)
    if result is None:
        raise HTTPException(status_code=404, detail=f"Backtest '{backtest_id}' not found")

    try:
        return await asyncio.to_thread(_vh.legacy_viewer._stats_payload_from_result, result)
    except Exception as exc:
        logger.exception("Failed to compute stats for '%s': %s", backtest_id, exc)
        raise HTTPException(status_code=500, detail=_vh._internal_error_detail(exc, "backtest stats")) from exc

@router.get("/api/backtest/{backtest_id}/equity")
@router.get("/api/backtests/{backtest_id}/equity")
async def get_equity_curve(
    backtest_id: str,
    max_points: int = Query(default=0, ge=0, le=20000),
    sampling: str = Query(default="none"),
) -> list[dict[str, float]]:
    result = _vh._load_result(backtest_id)
    if result is None:
        raise HTTPException(status_code=404, detail=NOT_FOUND_DETAIL)
    equity_curve = _vh.legacy_viewer._equity_to_viewer(result)
    equity_curve.sort(key=lambda point: _vh._safe_float(point.get("time"), 0.0))
    if max_points and max_points > 0 and str(sampling or "").strip().lower() in {"minmax", "min_max"}:
        return _downsample_equity_curve_minmax(equity_curve, max_points=max_points)
    return equity_curve

def _downsample_equity_curve_minmax(
    points: list[dict[str, float]] | list[dict[str, Any]],
    *,
    max_points: int,
) -> list[dict[str, float]]:
    """Downsample equity curve points while preserving drawdowns/peaks.

    Input points are expected to have at least: {time, equity}. Output stays compatible with frontend.
    """
    if not isinstance(points, list) or not points:
        return []
    try:
        limit = int(max_points)
    except (TypeError, ValueError):
        limit = 0
    if limit <= 0:
        return [dict(p) for p in points if isinstance(p, dict)]
    limit = max(10, min(limit, 20000))

    normalized: list[dict[str, float]] = []
    for raw in points:
        if not isinstance(raw, dict):
            continue
        t = _vh._safe_float(raw.get("time"), None)
        e = _vh._safe_float(raw.get("equity"), None)
        if t is None or e is None:
            continue
        if not math.isfinite(t) or not math.isfinite(e):
            continue
        normalized.append({"time": float(t), "equity": float(e)})

    if len(normalized) <= limit:
        return normalized

    # Keep endpoints stable.
    first = normalized[0]
    last = normalized[-1]

    # Reserve room for first/last.
    remaining = max(2, limit - 2)
    bucket_count = max(1, remaining // 2)

    n = len(normalized)
    step = n / bucket_count
    sampled: list[dict[str, float]] = [first]

    for bucket in range(bucket_count):
        start = int(bucket * step)
        end = int((bucket + 1) * step)
        if bucket == bucket_count - 1:
            end = n
        if start >= n:
            break
        if end <= start:
            end = min(n, start + 1)

        window = normalized[start:end]
        if not window:
            continue

        min_point = min(window, key=lambda p: p["equity"])
        max_point = max(window, key=lambda p: p["equity"])

        if min_point["time"] == max_point["time"] and min_point["equity"] == max_point["equity"]:
            sampled.append(min_point)
        else:
            # Add in chronological order to avoid artificial backtracking.
            if min_point["time"] <= max_point["time"]:
                sampled.extend([min_point, max_point])
            else:
                sampled.extend([max_point, min_point])

    sampled.append(last)

    # De-duplicate same-time points while keeping the later one.
    deduped: list[dict[str, float]] = []
    for p in sampled:
        if deduped and deduped[-1]["time"] == p["time"]:
            deduped[-1] = p
        else:
            deduped.append(p)

    if len(deduped) > limit:
        # If we still exceed, drop internal points evenly while preserving endpoints.
        inner = deduped[1:-1]
        if not inner:
            return [first, last]
        keep = max(0, limit - 2)
        if keep <= 0:
            return [first, last]
        step2 = len(inner) / keep
        reduced_inner = [inner[int(i * step2)] for i in range(keep)]
        return [first, *reduced_inner, last]

    return deduped

@router.get("/api/backtests/{backtest_id}/equity-preview")
async def get_backtest_equity_preview(
    backtest_id: str,
    limit: int = Query(default=50, ge=1, le=100),
) -> list[float]:
    normalized_id = str(backtest_id or "").strip()
    if not normalized_id:
        raise HTTPException(status_code=400, detail="Backtest id is required")

    _vh._ensure_backtest_meta_cache()
    with _viewer_state._BACKTEST_META_CACHE_LOCK:
        exists = normalized_id in _viewer_state._BACKTEST_META_CACHE
    if not exists:
        raise HTTPException(status_code=404, detail=f"Backtest '{normalized_id}' not found")
    return _cached_backtest_equity_preview(normalized_id, limit=limit)

@router.get("/api/backtests/equity-preview/batch")
async def get_backtest_equity_preview_batch(
    ids: str = Query(default=""),
    limit: int = Query(default=48, ge=1, le=100),
) -> dict[str, list[float]]:
    requested_ids: list[str] = []
    seen: set[str] = set()
    for raw_id in str(ids or "").split(","):
        backtest_id = raw_id.strip()
        if not backtest_id or backtest_id in seen:
            continue
        requested_ids.append(backtest_id)
        seen.add(backtest_id)
    if not requested_ids:
        return {}
    requested_ids = requested_ids[:100]

    _vh._ensure_backtest_meta_cache()
    with _viewer_state._BACKTEST_META_CACHE_LOCK:
        existing_ids = [
            backtest_id
            for backtest_id in requested_ids
            if backtest_id in _viewer_state._BACKTEST_META_CACHE
        ]
    if not existing_ids:
        return {}

    _vh._bulk_warm_backtest_equity_preview(existing_ids, limit=limit)
    return {
        backtest_id: _vh._cached_backtest_equity_preview_only(backtest_id, limit=limit)
        for backtest_id in existing_ids
    }

@router.get("/api/backtest/{backtest_id}/capm")
async def get_backtest_capm(
    backtest_id: str,
    benchmark: str = Query(default=""),
) -> CapmResponse:
    result = _vh._load_result(backtest_id)
    if result is None:
        raise HTTPException(status_code=404, detail=f"Backtest '{backtest_id}' not found")

    benchmark_symbol = str(benchmark or "").strip().upper() or _default_benchmark_symbol(result)
    if not benchmark_symbol:
        raise HTTPException(
            status_code=400,
            detail="No benchmark symbol provided and no backtest symbol available",
        )

    initial_capital = _vh._safe_float(result.meta.initial_capital, 100000.0) or 100000.0
    equity_curve = _vh._ensure_equity_curve(result, initial_capital=initial_capital)
    try:
        strategy_returns = _returns_from_equity_curve(equity_curve)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=_vh._public_value_error_detail(exc)) from exc

    benchmark_returns = _benchmark_daily_returns(
        benchmark_symbol,
        start=result.meta.backtest_start or "",
        end=result.meta.backtest_end or "",
    )

    try:
        capm = calculate_capm(strategy_returns, benchmark_returns)
        aligned = align_return_series(strategy_returns, benchmark_returns)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=_vh._public_value_error_detail(exc)) from exc

    scatter = [
        CapmScatterPoint(
            x=float(row.benchmark_return),
            y=float(row.strategy_return),
        )
        for row in aligned.itertuples(index=False)
    ]

    beta = _vh._optional_float(capm.get("beta"))
    alpha_annualized = _vh._optional_float(capm.get("alpha"))
    regression_line = (
        CapmRegressionLine(
            slope=beta,
            intercept=alpha_annualized / 252.0,
        )
        if beta is not None and alpha_annualized is not None
        else None
    )
    return CapmResponse(
        alpha=alpha_annualized,
        beta=beta,
        r_squared=_vh._optional_float(capm.get("r_squared")),
        p_value=_vh._optional_float(capm.get("p_value")),
        scatter_data=scatter,
        regression_line=regression_line,
        benchmark_symbol=benchmark_symbol,
    )

@router.get("/api/backtest/{backtest_id}/trades")
@router.get("/api/backtests/{backtest_id}/trades")
async def get_backtest_trades(
    backtest_id: str,
    offset: int = Query(default=0, ge=0),
    limit: int = Query(default=100, ge=1, le=100),
) -> list[dict[str, Any]]:
    result = _vh._load_result(backtest_id)
    if result is None:
        raise HTTPException(status_code=404, detail=NOT_FOUND_DETAIL)
    paged_trades = result.trades[offset : offset + limit]
    return [_vh.legacy_viewer._trade_to_viewer(trade) for trade in paged_trades]

def _normalize_indicator_payloads(indicators: list[Any]) -> list[dict[str, Any]]:
    normalized: list[dict[str, Any]] = []
    for raw_indicator in indicators:
        if hasattr(raw_indicator, "to_dict"):
            indicator = raw_indicator.to_dict()
        elif isinstance(raw_indicator, dict):
            indicator = dict(raw_indicator)
        else:
            indicator = None
        if not isinstance(indicator, dict):
            continue

        points = indicator.get("data")
        if not isinstance(points, list):
            continue

        points_by_time: dict[float, dict[str, Any]] = {}
        for point in points:
            if not isinstance(point, dict):
                continue
            raw_time = point.get("time")
            unix_time = (
                float(raw_time)
                if isinstance(raw_time, (int, float))
                else _vh.legacy_viewer._iso_to_unix(str(raw_time))
            )
            if not math.isfinite(unix_time) or unix_time <= 0:
                continue
            normalized_point = dict(point)
            normalized_point["time"] = float(unix_time)
            if "value" in normalized_point:
                raw_value = normalized_point.get("value")
                if raw_value is None:
                    normalized_point["value"] = None
                else:
                    try:
                        numeric_value = float(raw_value)
                    except (TypeError, ValueError):
                        continue
                    normalized_point["value"] = (
                        round(numeric_value, 6) if math.isfinite(numeric_value) else None
                    )
            points_by_time[float(unix_time)] = normalized_point
        indicator["data"] = [points_by_time[key] for key in sorted(points_by_time.keys())]

        if indicator.get("pane") in (None, ""):
            style = indicator.get("style")
            if isinstance(style, dict):
                pane_value = style.get("pane")
                if isinstance(pane_value, str) and pane_value.strip():
                    indicator["pane"] = pane_value

        normalized.append(indicator)
    return normalized

def _slice_indicators_to_time_range(
    indicators: list[dict[str, Any]],
    *,
    time_start: float,
    time_end: float,
) -> None:
    for indicator in indicators:
        points = indicator.get("data")
        if not isinstance(points, list):
            continue
        indicator["data"] = [
            point
            for point in points
            if time_start <= float(point.get("time", 0) or 0) <= time_end
        ]

def _to_unix_seconds(value: Any) -> float | None:
    if isinstance(value, (int, float)):
        numeric = float(value)
        if math.isfinite(numeric) and numeric > 0:
            return numeric
        return None
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            numeric = float(text)
            if math.isfinite(numeric) and numeric > 0:
                return numeric
        except (TypeError, ValueError):
            pass
        parsed = pd.to_datetime(text, utc=True, errors="coerce")
        if not pd.isna(parsed):
            return float(pd.Timestamp(parsed).timestamp())
    return None

def _trade_event_unix_seconds(trade_payload: dict[str, Any]) -> list[float]:
    timestamps: list[float] = []
    for unix_key, iso_key in (("entry_time", "entry_time_iso"), ("exit_time", "exit_time_iso")):
        unix_time = _to_unix_seconds(trade_payload.get(unix_key))
        if unix_time is None:
            unix_time = _to_unix_seconds(trade_payload.get(iso_key))
        if unix_time is not None:
            timestamps.append(unix_time)

    exits = trade_payload.get("exits")
    if isinstance(exits, list):
        for exit_payload in exits:
            if not isinstance(exit_payload, dict):
                continue
            unix_time = _to_unix_seconds(exit_payload.get("time"))
            if unix_time is None:
                unix_time = _to_unix_seconds(exit_payload.get("time_iso"))
            if unix_time is not None:
                timestamps.append(unix_time)
    return timestamps

def _replay_keep_mask_from_trades(df: pd.DataFrame, trade_payloads: list[dict[str, Any]]) -> np.ndarray:
    keep = np.zeros(len(df), dtype=bool)
    if "timestamp" not in df.columns:
        keep[:] = True
        return keep
    if len(df) <= REPLAY_MAX_BARS_WITHOUT_TRADES:
        keep[:] = True
        return keep

    event_seconds: list[float] = []
    for trade_payload in trade_payloads:
        event_seconds.extend(_trade_event_unix_seconds(trade_payload))
    if not event_seconds:
        keep[max(0, len(df) - REPLAY_MAX_BARS_WITHOUT_TRADES):] = True
        return keep

    event_array = np.array(event_seconds, dtype=np.float64)
    event_array = event_array[np.isfinite(event_array) & (event_array > 0)]
    if event_array.size == 0:
        keep[max(0, len(df) - REPLAY_MAX_BARS_WITHOUT_TRADES):] = True
        return keep
    event_ns = np.unique(np.round(event_array * 1_000_000_000.0).astype(np.int64))

    ts_series = pd.to_datetime(df["timestamp"], utc=True, errors="coerce")
    timestamp_values = ts_series.array.asi8.astype(np.int64, copy=False)
    unit = str(getattr(ts_series.dtype, "unit", "ns") or "ns").lower()
    to_ns_factor = {
        "s": 1_000_000_000,
        "ms": 1_000_000,
        "us": 1_000,
        "ns": 1,
    }.get(unit, 1)
    if to_ns_factor != 1:
        timestamp_values = timestamp_values.copy()
        valid_for_scale = timestamp_values != np.iinfo(np.int64).min
        timestamp_values[valid_for_scale] = timestamp_values[valid_for_scale] * to_ns_factor
    valid_ts = timestamp_values != np.iinfo(np.int64).min
    if not np.any(valid_ts):
        keep[max(0, len(df) - REPLAY_MAX_BARS_WITHOUT_TRADES):] = True
        return keep

    event_count = max(1, int(event_ns.size))
    budget_per_event = max(REPLAY_MIN_BARS_PER_EVENT, REPLAY_TARGET_BARS // event_count)
    bars_per_event = min(REPLAY_MAX_BARS_PER_EVENT, budget_per_event)
    window_before = max(1, round(bars_per_event * 0.6))
    window_after = max(1, bars_per_event - window_before)
    insert_idx = np.searchsorted(timestamp_values, event_ns, side="left")
    insert_idx = np.clip(insert_idx, 0, len(df) - 1)
    prev_idx = np.clip(insert_idx - 1, 0, len(df) - 1)
    current_delta = np.abs(timestamp_values[insert_idx] - event_ns)
    prev_delta = np.abs(timestamp_values[prev_idx] - event_ns)
    choose_prev = (insert_idx > 0) & (prev_delta <= current_delta)
    nearest_idx = np.where(choose_prev, prev_idx, insert_idx)

    starts = np.maximum(0, nearest_idx - window_before)
    ends = np.minimum(len(df), nearest_idx + window_after + 1)
    diff = np.zeros(len(df) + 1, dtype=np.int32)
    np.add.at(diff, starts, 1)
    np.add.at(diff, ends, -1)
    keep = np.cumsum(diff[:-1]) > 0
    keep &= valid_ts

    if not np.any(keep):
        keep[max(0, len(df) - REPLAY_MAX_BARS_WITHOUT_TRADES):] = True
    return keep

def _replay_timeframe(result: _vh.BacktestResult) -> str:
    """First configured timeframe for a result, normalized (default "1h")."""
    configured = result.meta.data.get("timeframes")
    raw = configured[0] if configured else "1h"
    return _vh.normalize_timeframe(str(raw or "1h"))

#: Bars kept around the backtest window, for the chart and indicator warm-up.
_BACKTEST_RANGE_PAD = pd.Timedelta(days=7)

def _load_backtest_ohlcv_df(
    symbol: str, timeframe: str, result: _vh.BacktestResult
) -> pd.DataFrame | None:
    """The whole series, or the backtest window when the series is too large (#805)."""
    df = _vh.legacy_viewer._load_ohlcv_df(symbol, timeframe)
    if df is not None:
        return df
    bounds = pd.to_datetime(
        pd.Series([str(result.meta.backtest_start or ""), str(result.meta.backtest_end or "")]),
        utc=True,
        errors="coerce",
        format="ISO8601",
    )
    if bounds.isna().any():
        return None
    return _vh.legacy_viewer._load_ohlcv_df(
        symbol,
        timeframe,
        time_range=(bounds[0] - _BACKTEST_RANGE_PAD, bounds[1] + _BACKTEST_RANGE_PAD),
    )

def _load_symbol_ohlcv_with_details(
    symbol: str, timeframe: str, result: _vh.BacktestResult
) -> tuple[pd.DataFrame | None, dict[str, Any] | None]:
    """Load a symbol frame, or the user-facing missing-data details for it."""
    df = _load_backtest_ohlcv_df(symbol, timeframe, result)
    if df is None or len(df) == 0:
        return None, _vh.legacy_viewer._missing_ohlcv_details(
            symbol,
            timeframe,
            backtest_start=str(result.meta.backtest_start or ""),
            backtest_end=str(result.meta.backtest_end or ""),
        )
    return df, None

def _detect_indicators_for_result(result: _vh.BacktestResult) -> list[dict[str, Any]]:
    """Indicator specs detected from the result's first strategy, resolved with the run's parameters."""
    strategy_identifier = result.meta.strategies[0] if result.meta.strategies else ""
    params = result.meta.parameters if isinstance(result.meta.parameters, dict) else {}
    return _vh.legacy_viewer._detect_indicators(strategy_identifier, params)

def _slice_replay_ohlcv(df: pd.DataFrame, trade_payloads: list[dict[str, Any]]) -> pd.DataFrame:
    if df is None or len(df) == 0:
        return df
    keep_mask = _replay_keep_mask_from_trades(df, trade_payloads)
    if keep_mask.size != len(df) or np.all(keep_mask):
        return df
    # reset_index so downstream consumers (indicator computation) never
    # confuse the preserved original labels with positional row indexes.
    return df.iloc[np.flatnonzero(keep_mask)].reset_index(drop=True)

def _slice_indicators_to_timestamps(indicators: list[dict[str, Any]], *, ohlcv_times: list[float]) -> None:
    if not ohlcv_times:
        for indicator in indicators:
            indicator["data"] = []
        return

    allowed_keys = {round(float(value), 6) for value in ohlcv_times if math.isfinite(float(value))}
    for indicator in indicators:
        points = indicator.get("data")
        if not isinstance(points, list):
            continue
        filtered: list[dict[str, Any]] = []
        for point in points:
            if not isinstance(point, dict):
                continue
            try:
                point_time = float(point.get("time", 0) or 0)
            except (TypeError, ValueError):
                continue
            if round(point_time, 6) in allowed_keys:
                filtered.append(point)
        indicator["data"] = filtered

def _collect_viewer_drawings(result: _vh.BacktestResult, symbol: str | None = None) -> list[dict[str, Any]]:
    drawings: list[dict[str, Any]] = []
    for drawing in result.drawings:
        if symbol and not _vh.legacy_viewer._drawing_matches_symbol(drawing, symbol):
            continue
        viewer_drawing = _vh.legacy_viewer._drawing_to_viewer(drawing)
        if viewer_drawing is not None:
            drawings.append(viewer_drawing)
    return drawings

@router.get("/api/backtest/{backtest_id}/trade/{trade_nr}")
async def get_trade_with_context(backtest_id: str, trade_nr: int) -> dict[str, Any]:
    return await asyncio.to_thread(_trade_context_payload, backtest_id, trade_nr)

def _resolve_trade(result: _vh.BacktestResult, trade_nr: int) -> tuple[Any, dict[str, Any]]:
    """Locate a trade on the result and build its viewer payload."""
    trade = next((item for item in result.trades if item.id == trade_nr), None)
    if trade is None:
        raise HTTPException(status_code=404, detail=f"Trade #{trade_nr} not found")
    return trade, _vh.legacy_viewer._trade_to_viewer(trade)

@dataclass(frozen=True)
class _TradeWindow:
    """OHLCV window around a trade's entry bar plus its source-frame bounds."""

    ohlcv: list[dict[str, Any]]
    df: pd.DataFrame
    start_idx: int
    end_idx: int

def _trade_window_ohlcv(result: _vh.BacktestResult, trade: Any) -> _TradeWindow:
    """OHLCV window around a trade's entry bar, plus the source frame and bounds."""
    timeframe = _replay_timeframe(result)
    symbol = str(trade.symbol or "").strip() or "SPY"
    df, details = _load_symbol_ohlcv_with_details(symbol, timeframe, result)
    if df is None:
        raise HTTPException(status_code=404, detail=details)

    ohlcv_start_idx = 0
    ohlcv_end_idx = 0
    entry_ts_raw = pd.to_datetime(trade.entry_time, utc=True, errors="coerce")
    entry_ts = pd.Timestamp(entry_ts_raw) if not pd.isna(entry_ts_raw) else None
    if entry_ts is not None:
        idx = df["timestamp"].searchsorted(entry_ts)
        ohlcv_start_idx = max(0, idx - _vh.legacy_viewer.BARS_BEFORE)
        ohlcv_end_idx = min(len(df), idx + _vh.legacy_viewer.BARS_AFTER)
        ohlcv = _vh.legacy_viewer._df_to_ohlcv_records(df.iloc[ohlcv_start_idx:ohlcv_end_idx])
    else:
        ohlcv = []
    return _TradeWindow(ohlcv=ohlcv, df=df, start_idx=ohlcv_start_idx, end_idx=ohlcv_end_idx)

def _trade_context_indicators(
    result: _vh.BacktestResult, window: _TradeWindow
) -> list[dict[str, Any]]:
    """Indicators for the trade window: payload ones, else auto-detected ones."""
    indicators = _normalize_indicator_payloads(list(result.indicators))
    if indicators or not window.ohlcv:
        return indicators

    detected = _detect_indicators_for_result(result)
    if not detected:
        return indicators

    ohlcv_times = [row["time"] for row in window.ohlcv]
    warmup_start = max(0, window.start_idx - 50)
    df_slice = window.df.iloc[warmup_start:window.end_idx].reset_index(drop=True)
    return _vh.legacy_viewer._compute_indicators(df_slice, detected, ohlcv_times)

def _trade_context_payload(backtest_id: str, trade_nr: int) -> dict[str, Any]:
    result = _vh._load_result(backtest_id)
    if result is None:
        raise HTTPException(status_code=404, detail=NOT_FOUND_DETAIL)
    try:
        trade, trade_payload = _resolve_trade(result, trade_nr)
        symbol = str(trade.symbol or "").strip() or "SPY"
        window = _trade_window_ohlcv(result, trade)
        indicators = _trade_context_indicators(result, window)
        drawings = _collect_viewer_drawings(result, symbol)

        if window.ohlcv and indicators:
            time_start = window.ohlcv[0]["time"]
            time_end = window.ohlcv[-1]["time"]
            _slice_indicators_to_time_range(indicators, time_start=time_start, time_end=time_end)

        return {
            "trade": trade_payload,
            "ohlcv": window.ohlcv,
            "symbol": symbol,
            "timeframe": _replay_timeframe(result),
            "indicators": indicators,
            "drawings": drawings,
            "total_trades": len(result.trades),
        }
    except HTTPException:
        raise
    except Exception as exc:
        logger.exception(
            "Trade viewer context failed for backtest '%s' trade #%s: %s",
            backtest_id,
            trade_nr,
            exc,
        )
        raise HTTPException(status_code=500, detail="Failed to load trade context") from exc

@router.get("/api/backtest/{backtest_id}/replay")
async def get_backtest_replay(backtest_id: str) -> dict[str, Any]:
    return await asyncio.to_thread(_replay_payload, backtest_id)

def _replay_symbols(result: _vh.BacktestResult) -> list[str]:
    """Symbols to load for a replay: from trades, else the configured ones."""
    from_trades = sorted({trade.symbol for trade in result.trades if trade.symbol})
    return from_trades or list(result.meta.data.get("symbols", []))

def _replay_ohlcv_by_symbol(
    result: _vh.BacktestResult, timeframe: str, trades: list[dict[str, Any]], symbols: list[str]
) -> tuple[dict[str, list[dict[str, Any]]], dict[str, dict[str, Any]]]:
    """Per-symbol replay OHLCV; symbols without data are reported separately."""
    ohlcv_by_symbol: dict[str, list[dict[str, Any]]] = {}
    missing_ohlcv: dict[str, dict[str, Any]] = {}

    for symbol in symbols:
        df, details = _load_symbol_ohlcv_with_details(symbol, timeframe, result)
        if df is None:
            missing_ohlcv[symbol] = details
            continue
        symbol_trades = [
            trade for trade in trades if str(trade.get("symbol") or "").upper() == symbol.upper()
        ]
        replay_df = _slice_replay_ohlcv(df, symbol_trades)
        ohlcv_by_symbol[symbol] = _vh.legacy_viewer._df_to_ohlcv_records(replay_df)
    return ohlcv_by_symbol, missing_ohlcv

def _replay_indicators(
    result: _vh.BacktestResult,
    timeframe: str,
    ohlcv_by_symbol: dict[str, list[dict[str, Any]]],
    primary_symbol: str,
) -> list[dict[str, Any]]:
    """Indicators for the replay: payload ones, else auto-detected on the primary symbol."""
    indicators = _normalize_indicator_payloads(list(result.indicators))
    if indicators:
        return indicators

    detected = _detect_indicators_for_result(result)
    if not detected:
        return indicators

    df = _load_backtest_ohlcv_df(primary_symbol, timeframe, result)
    if df is None or len(df) == 0:
        return indicators

    # On all bars, as the strategy did: a long replay only shows windows around the
    # trades, and an EMA or Supertrend run over those joined pieces is a different line.
    ohlcv_times = [row["time"] for row in ohlcv_by_symbol[primary_symbol]]
    return _vh.legacy_viewer._compute_indicators(df, detected, ohlcv_times)

def _replay_payload(backtest_id: str) -> dict[str, Any]:
    result = _vh._load_result(backtest_id)
    if result is None:
        raise HTTPException(status_code=404, detail=NOT_FOUND_DETAIL)
    try:
        trades = [_vh.legacy_viewer._trade_to_viewer(trade) for trade in result.trades]
        timeframe = _replay_timeframe(result)
        symbols = _replay_symbols(result)

        ohlcv_by_symbol, missing_ohlcv = _replay_ohlcv_by_symbol(
            result, timeframe, trades, symbols
        )
        if not ohlcv_by_symbol:
            detail = next(iter(missing_ohlcv.values()), {"message": "No OHLCV data available"})
            raise HTTPException(status_code=404, detail=detail)

        primary_symbol = next(iter(ohlcv_by_symbol))
        indicators = _replay_indicators(result, timeframe, ohlcv_by_symbol, primary_symbol)

        if indicators and ohlcv_by_symbol.get(primary_symbol):
            symbol_ohlcv = ohlcv_by_symbol[primary_symbol]
            _slice_indicators_to_timestamps(
                indicators,
                ohlcv_times=[float(item.get("time", 0) or 0) for item in symbol_ohlcv],
            )

        drawings = _collect_viewer_drawings(result)

        return {
            "trades": trades,
            "ohlcv_by_symbol": ohlcv_by_symbol,
            "timeframe": timeframe,
            "symbols": symbols,
            "primary_symbol": primary_symbol,
            "indicators": indicators,
            "drawings": drawings,
            "missing_ohlcv": missing_ohlcv,
            "total_trades": len(result.trades),
        }
    except HTTPException:
        raise
    except Exception as exc:
        logger.exception("Trade replay payload failed for backtest '%s': %s", _vh._log_safe(backtest_id), exc)
        raise HTTPException(status_code=500, detail="Failed to load trade replay") from exc

@router.get("/api/backtest/{backtest_id}/ohlcv")
async def get_backtest_ohlcv(backtest_id: str) -> dict[str, Any]:
    return await asyncio.to_thread(_backtest_ohlcv_payload, backtest_id)

def _backtest_ohlcv_payload(backtest_id: str) -> dict[str, Any]:
    result = _vh._load_result(backtest_id)
    if result is None:
        raise HTTPException(status_code=404, detail=NOT_FOUND_DETAIL)

    symbols = result.meta.data.get("symbols", [])
    timeframe = (
        result.meta.data.get("timeframes", ["1h"])[0] if result.meta.data.get("timeframes") else "1h"
    )
    timeframe = _vh.normalize_timeframe(timeframe)

    ohlcv_data: dict[str, Any] = {}
    for symbol in symbols[:10]:
        df = _load_backtest_ohlcv_df(symbol, timeframe, result)
        if df is not None:
            ohlcv_data[symbol] = _vh.legacy_viewer._df_to_ohlcv_records(df)
    return ohlcv_data

@router.get("/api/compare")
async def compare_backtests_endpoint(ids: str = Query(default="")) -> dict[str, Any]:
    return await asyncio.to_thread(_compare_backtests_payload, ids)

def _compare_backtests_payload(ids: str) -> dict[str, Any]:
    if not ids:
        raise HTTPException(status_code=400, detail="Provide ?ids=id1,id2,id3")

    backtest_ids = [item.strip() for item in ids.split(",") if item.strip()]
    strategies: list[dict[str, Any]] = []

    for backtest_id in backtest_ids:
        result = _vh._load_result(backtest_id)
        if result is None:
            continue

        try:
            stats = _vh.legacy_viewer._canonical_stats_from_result(result)
            equity = _vh.legacy_viewer._equity_to_viewer(result)
            eq_pairs = [[point["time"], point["equity"]] for point in equity]
            eq_values = [point["equity"] for point in equity]
            drawdown = _vh.legacy_viewer.compute_drawdown_pct(eq_values)
            dd_pairs = [[equity[idx]["time"], round(drawdown[idx], 4)] for idx in range(len(drawdown))]
            strategies.append(
                {
                    "id": backtest_id,
                    "name": (
                        f"{result.meta.strategies[0] if result.meta.strategies else 'unknown'} "
                        f"({result.meta.engine})"
                    ),
                    "equity_curve": eq_pairs,
                    "drawdown_curve": dd_pairs,
                    "symbols": list((result.meta.data or {}).get("symbols") or []),
                    "stats": stats,
                    "trades": {
                        "total_trades": len(result.trades),
                        "winning_trades": sum(
                            1 for trade in result.trades if _vh.legacy_viewer._trade_net_pnl(trade) > 0
                        ),
                        "losing_trades": sum(
                            1 for trade in result.trades if _vh.legacy_viewer._trade_net_pnl(trade) <= 0
                        ),
                    },
                }
            )
        except Exception as exc:
            logger.warning("Could not load %s for comparison: %s", backtest_id, exc)

    return _vh.legacy_viewer.compare_backtests(strategies)

def _compare_stat_delta(
    left: dict[str, Any], right: dict[str, Any], metric: str
) -> float | None:
    """``right - left`` for a compare metric, or ``None`` when either side is unknown.

    Coercing an absent side to 0.0 manufactured a delta out of a value that was
    never measured, so the comparison read as a real change. A metric the
    producer named in ``undefined_metrics`` is not a zero, and it cannot be
    compared.
    """
    left_value = left.get(metric)
    right_value = right.get(metric)
    if left_value is None or right_value is None:
        return None
    return round(_vh._safe_float(right_value, 0.0) - _vh._safe_float(left_value, 0.0), 6)

def _backtest_compare_payload(backtest_id: str) -> dict[str, Any]:
    result = _vh._load_result(backtest_id)
    if result is None:
        raise HTTPException(status_code=404, detail=f"Backtest '{backtest_id}' not found")

    raw = _vh.legacy_viewer._canonical_stats_from_result(result)
    equity_curve = _vh.legacy_viewer._equity_to_viewer(result)
    display_name = str(
        result.meta.notes
        or (result.meta.strategies[0] if result.meta.strategies else "")
        or backtest_id
    ).strip() or backtest_id
    symbols = [
        str(symbol).strip().upper()
        for symbol in ((result.meta.data or {}).get("symbols", []) if isinstance(result.meta.data, dict) else [])
        if str(symbol).strip()
    ]
    timeframe = _vh.normalize_timeframe(
        str(
            ((result.meta.data or {}).get("timeframes", ["1h"])[0])
            if isinstance(result.meta.data, dict) and (result.meta.data or {}).get("timeframes")
            else "1h"
        )
    )
    win_rate_value = _vh._normalize_win_rate(
        _vh.legacy_viewer._defined_stat_value(raw, "win_rate")
    )
    winning_trades = sum(
        1 for trade in result.trades if _vh.legacy_viewer._trade_net_pnl(trade) > 0
    )
    losing_trades = max(len(result.trades) - winning_trades, 0)
    max_drawdown = _vh.legacy_viewer._defined_stat_value(
        raw, "max_drawdown_pct", scale=100.0, digits=6
    )

    return {
        "id": backtest_id,
        "name": display_name,
        "strategy_name": str(result.meta.strategies[0] if result.meta.strategies else ""),
        "engine": str(result.meta.engine or "unknown"),
        "symbols": symbols,
        "timeframe": timeframe,
        "stats": {
            # Every value here goes through resolve_defined_stat: a metric the
            # producer could not compute is published as null, not as the old
            # 0.0 / 1.0 default that made an unmeasured run look comparable.
            "total_return": _vh.legacy_viewer._defined_stat_value(
                raw, "total_return", digits=6
            ),
            "net_profit": _vh.legacy_viewer._defined_stat_value(raw, "total_pnl", digits=6),
            "sharpe_ratio": _vh.legacy_viewer._defined_stat_value(raw, "sharpe_ratio", digits=6),
            "psr": _vh.legacy_viewer._defined_stat_value(raw, "psr", scale=100.0, digits=6),
            "p_value": _vh.legacy_viewer._defined_stat_value(raw, "p_value", digits=6),
            "cagr": _vh.legacy_viewer._defined_stat_value(raw, "cagr", scale=100.0, digits=6),
            "max_drawdown": abs(max_drawdown) if max_drawdown is not None else None,
            "win_rate": (
                round(win_rate_value * 100.0, 6)
                if win_rate_value is not None
                else None
            ),
            "trade_count": int(_vh._safe_float(raw.get("total_trades"), len(result.trades))),
        },
        "equity_curve": equity_curve,
        "trade_distribution": {
            "total_trades": len(result.trades),
            "winning_trades": winning_trades,
            "losing_trades": losing_trades,
        },
    }

@router.post("/api/backtests/run", status_code=202)
async def run_backtest(payload: _vh.BacktestRunRequest) -> dict[str, Any]:
    try:
        threading.Thread(target=_vh._dolthub_pull, daemon=True).start()
    except RuntimeError:
        pass

    strategy = str(payload.strategy or "").strip()
    symbols = list(payload.symbols or [])
    if not strategy or not symbols:
        raise HTTPException(status_code=400, detail="strategy and symbols required")

    # Legacy spellings (US100 -> NAS100) resolve to the canonical names the
    # OHLCV store publishes, so the availability check, the download and the
    # runner all read the same dataset (#488).
    from data_tools.dukascopy.convert import canonical_symbol

    symbols = list(
        dict.fromkeys(
            canonical_symbol(str(symbol)) or str(symbol).strip().upper()
            for symbol in symbols
        )
    )

    params = payload.parameters or {}
    if not isinstance(params, dict):
        raise HTTPException(status_code=400, detail="'parameters' must be an object")

    strategy_path = _vh._strategy_path(strategy)
    if strategy_path is None:
        raise HTTPException(status_code=404, detail=f"Strategy '{strategy}' not found")

    engine = str(payload.engine or "native").strip() or "native"
    if engine.casefold() == "native":
        try:
            parameter_errors = native_strategy_parameter_errors(strategy_path, params)
        except ValueError as exc:
            # Unreadable/non-literal STRATEGY_META is a client-fixable refusal,
            # not a server fault.
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if parameter_errors:
            raise HTTPException(status_code=400, detail="; ".join(parameter_errors))
    timeframe = _vh.normalize_timeframe(str(payload.timeframe or "1d"))
    data_source = str(payload.data_source or "").strip()
    if data_source:
        # ``runner.cli run`` has no --data-source flag and data preparation
        # does not consume one either — the field was a dead end that used
        # to reach the child as an unrecognized argument. Refuse it at the
        # edge instead of queueing a run that cannot honour it (#556 review).
        raise HTTPException(
            status_code=400,
            detail=(
                "data_source is not supported: backtests always read the "
                "pinned OHLCV store dataset; omit the field"
            ),
        )
    start = str(payload.start or "")
    end = str(payload.end or "")
    capital = float(payload.capital or 100000.0)
    risk_pct = payload.risk_per_trade_pct
    max_position_pct = payload.max_position_pct
    max_leverage = payload.max_leverage
    # #635: explicit cost declarations, validated (and checked against
    # ``parameters``) by ``BacktestRunRequest``; ``None`` = not declared.
    cost_fields: dict[str, Any] = {
        "fees": payload.fees,
        "slippage": payload.slippage,
        "slippage_bps": payload.slippage_bps,
        "slippage_default_bps": payload.slippage_default_bps,
    }
    modeling_resolution = str(
        payload.modeling_resolution or payload.intrabar_resolution or "open_close"
    )
    # #431: the validated rule set as the JSON object the CLI ``--rules`` flag
    # and the job spec's ``rules`` section both read; ``None`` = rule-free.
    rules_payload: dict[str, Any] | None = (
        payload.rules.model_dump(mode="json") if payload.rules is not None else None
    )

    task_id = str(uuid.uuid4())[:8]
    _vh.TASK_LOGS_DIR.mkdir(parents=True, exist_ok=True)
    log_file = _vh._task_log_path(task_id)
    stage_total = 6
    record = _vh._create_task_record(
        task_id,
        name=f"Backtest {strategy_path.stem}",
        description=(
            f"Run {strategy_path.stem} on {', '.join(symbols)} "
            f"({timeframe}, engine={engine})."
        ),
        kind="backtest",
        source=engine,
        total_items=stage_total,
        log_file=log_file,
        control_mode="thread",
        supports_control=False,
    )
    with _vh.DATA_TASKS_LOCK:
        _vh.DATA_TASKS[task_id] = record
    _vh._set_task_status(task_id, "queued")

    _vh._register_job(
        task_id,
        {
            "status": "queued",
            "result": None,
            "error": None,
            "task_id": task_id,
            "job_id": task_id,
        },
    )
    restart_config = {
        "strategy": strategy,
        "engine": engine,
        "symbols": symbols,
        "timeframe": timeframe,
        "data_source": data_source,
        "start": start,
        "end": end,
        "capital": capital,
        "risk_per_trade_pct": risk_pct,
        "max_position_pct": max_position_pct,
        "max_leverage": max_leverage,
        "modeling_resolution": payload.modeling_resolution,
        "intrabar_resolution": payload.intrabar_resolution,
        "parameters": dict(params),
        **cost_fields,
        "rules": rules_payload,
    }
    _vh._update_task_fields(
        task_id,
        restart_config=restart_config,
        task_spec={
            "version": _vh._RECOVERY_SPEC_VERSION,
            "kind": "backtest",
            "operation": "run",
            "parameters": restart_config,
        },
    )

    job_spec_file: str | None = None

    def _build_command(env: dict[str, str]) -> list[str]:
        env["PYTHONUNBUFFERED"] = "1"
        cmd = [
            sys.executable,
            "-u",
            "-m",
            "runner.cli",
            "run",
            "--engine",
            engine,
            "--strategy",
            str(strategy_path),
            "--symbols",
            *symbols,
            "--timeframe",
            timeframe,
            "--capital",
            str(capital),
            "--progress-stdout",
        ]
        if start:
            cmd.extend(["--start", start])
        if end:
            cmd.extend(["--end", end])
        # #635: the cost fields ride into ``--params`` under the engine's
        # cost keys (the legacy path's only cost channel); with none set
        # this is ``params`` unchanged.
        cli_params = legacy_cost_parameters(params, **cost_fields)
        if cli_params:
            cmd.extend(["--params", json.dumps(cli_params)])
        if risk_pct is not None:
            cmd.extend(["--risk-pct", str(risk_pct)])
        if max_position_pct is not None:
            cmd.extend(["--max-position-pct", str(max_position_pct)])
        if max_leverage is not None:
            cmd.extend(["--max-leverage", str(max_leverage)])
        if modeling_resolution:
            cmd.extend(["--intrabar-resolution", modeling_resolution])
        if rules_payload is not None:
            cmd.extend(["--rules", json.dumps(rules_payload)])
        _vh._update_task_fields(task_id, command=list(cmd))
        return cmd

    def _job_spec_command() -> list[str] | None:
        """``runner.job_viewer`` command for spec-expressible requests (#556).

        Returns ``None`` — keeping the ``runner.cli run`` fallback — for
        anything ``viewer_job_spec`` cannot express without changing the
        run's semantics (see ``runner/job_viewer.py``). The gate runs AFTER
        data preparation so the manifest pin covers freshly downloaded
        data, and any gate failure falls back rather than breaking
        dispatch.
        """
        nonlocal job_spec_file
        try:
            from runner.job_viewer import ViewerJobSpecRequest, viewer_job_spec

            spec = viewer_job_spec(
                ViewerJobSpecRequest(
                    strategy_path=strategy_path,
                    engine=engine,
                    symbols=symbols,
                    timeframe=timeframe,
                    start=start,
                    end=end,
                    capital=capital,
                    risk_per_trade_pct=risk_pct,
                    max_position_pct=max_position_pct,
                    max_leverage=max_leverage,
                    modeling_resolution=modeling_resolution,
                    parameters=params,
                    **cost_fields,
                    rules=rules_payload,
                ),
                data_dir=str(_vh.DATA_DIR),
                strategies_dir=_vh.STRATEGIES_DIR,
                data_source=data_source,
            )
        except Exception:  # except-kind: fallback - a gate error keeps legacy dispatch
            logger.exception("job-spec dispatch gate failed; using runner.cli run")
            return None
        if spec is None:
            return None
        spec_file = tempfile.NamedTemporaryFile(
            "w",
            suffix=".job.json",
            prefix="viewer-job-",
            delete=False,
            encoding="utf-8",
        )
        with spec_file:
            spec_file.write(spec.model_dump_json(by_alias=True))
        job_spec_file = spec_file.name
        cmd = [
            sys.executable,
            "-u",
            "-m",
            "runner.job_viewer",
            "run",
            "--spec",
            spec_file.name,
            "--name",
            strategy_path.stem,
            "--data-dir",
            str(_vh.DATA_DIR),
            "--backtests-dir",
            str(_vh.BACKTESTS_DIR),
            "--strategies-dir",
            str(_vh.STRATEGIES_DIR),
            "--progress-stdout",
        ]
        _vh._update_task_fields(task_id, command=list(cmd))
        return cmd

    def _dispatch_command(env: dict[str, str]) -> list[str]:
        return _job_spec_command() or _build_command(env)

    def _run() -> None:
        env = build_backtest_child_env()
        # Publish the legacy command before data preparation so the task
        # record carries it while downloads run; _dispatch_command may
        # replace it with the job-spec command once the store is pinned.
        _build_command(env)

        latest_message = ""
        output_path = ""
        backtest_id = ""
        stage_progress = 0.0
        watchdog_timed_out = threading.Event()

        def report_stage(
            handle,
            *,
            percent: float,
            message: str,
            write_log_line: bool = True,
        ) -> None:
            nonlocal stage_progress
            if percent <= stage_progress:
                return
            stage_progress = percent
            _vh._update_task_progress(
                task_id,
                percent=percent,
                current=message,
                total=stage_total,
            )
            if write_log_line:
                _vh._write_task_log_line(
                    handle,
                    task_id,
                    f"[{_vh._task_timestamp()}] {message}",
                    stream="task",
                    source="backtest",
                    ingest_task_progress=False,
                )

        def report_download_phase(percent: float, message: str) -> None:
            report_stage(handle, percent=percent, message=message)

        with log_file.open("a", encoding="utf-8", buffering=1) as handle:
            try:
                _vh._set_task_status(task_id, "running")
                _vh._set_job_status(task_id, "running")
                report_stage(handle, percent=10.0, message="Loading market data...")

                _vh._prepare_backtest_runner_data(
                    task_id=task_id,
                    handle=handle,
                    symbols=symbols,
                    timeframe=timeframe,
                    start=start,
                    end=end,
                    report_stage=report_stage,
                    report_download_phase=report_download_phase,
                )

                # Dispatch is decided here, after data preparation: the
                # job-spec gate pins the manifest of the store as it now
                # stands (post-download), and inexpressible requests keep
                # the legacy runner.cli run command (#556).
                cmd = _dispatch_command(env)

                proc, latest_message, output_path, backtest_id = _vh._run_backtest_process(
                    task_id=task_id,
                    handle=handle,
                    cmd=cmd,
                    env=env,
                    output_path=output_path,
                    backtest_id=backtest_id,
                    report_stage=report_stage,
                    watchdog_timed_out=watchdog_timed_out,
                )
                _vh._update_task_fields(task_id, pid=proc.pid, process=proc)

                if proc.stdout is not None:
                    for raw_line in proc.stdout:
                        line = raw_line.rstrip("\n")
                        if line:
                            _vh._write_task_log_line(
                                handle,
                                task_id,
                                line,
                                stream="stdout",
                                source="backtest",
                                ingest_task_progress=False,
                            )
                        outcome = _vh._consume_backtest_line(
                            line,
                            output_path=output_path,
                            backtest_id=backtest_id,
                        )
                        if outcome is None:
                            continue
                        parsed_message, stage, output_path, backtest_id = outcome
                        latest_message = parsed_message
                        if stage is not None:
                            percent, message = stage
                            report_stage(handle, percent=percent, message=message)

                        if parsed_message.lower().startswith("saved to:"):
                            output_path = parsed_message[len(_vh.SAVED_TO_PREFIX):].strip()
                            if output_path:
                                filename = Path(output_path).name
                                if filename.endswith(_vh.BACKTEST_TRADES_SUFFIX):
                                    filename_id = filename[: -len(_vh.BACKTEST_TRADES_SUFFIX)]
                                    backtest_id = filename_id
                                    if filename_id:
                                        loaded_result = _vh._load_result(filename_id)
                                        if loaded_result is not None:
                                            meta_id = str(getattr(loaded_result.meta, "id", "") or "").strip()
                                            if meta_id:
                                                backtest_id = meta_id
                                _vh._update_task_fields(
                                    task_id,
                                    output_path=output_path,
                                    backtest_id=backtest_id or None,
                                )

                # The watchdog owns the child-lifetime deadline; this wait only
                # collects the exit status after EOF (or after the kill).
                try:
                    returncode = proc.wait(timeout=30)
                except subprocess.TimeoutExpired as exc:
                    if proc.poll() is None:
                        watchdog_timed_out.set()
                        _vh._kill_process_group(proc)
                    raise subprocess.SubprocessError(
                        f"Backtest timed out after {_vh.BACKTEST_WATCHDOG_TIMEOUT_SECONDS:.0f} seconds"
                    ) from exc
                if watchdog_timed_out.is_set():
                    # The watchdog killed the child, so its returncode is the
                    # signal that terminated it (-9), not a real exit status.
                    raise subprocess.SubprocessError(
                        f"Backtest timed out after {_vh.BACKTEST_WATCHDOG_TIMEOUT_SECONDS:.0f} seconds"
                    )
                if returncode == 0:
                    report_stage(handle, percent=96.0, message=_vh.SAVING_RESULTS_MESSAGE)
                    # Re-resolve on the finish path too: the child's SQLite
                    # write may have failed while the artifact landed, and
                    # the database may have been locked at the moment the
                    # "Saved to:" line was parsed. The import is idempotent,
                    # so a child that wrote its row correctly is untouched.
                    if output_path:
                        # Merge rather than overwrite: _resolve_backtest_output_id
                        # refuses a non-artifact payload with ("", ""), and
                        # blanking the tracked values here would lose the path
                        # the stdout loop already recorded. _update_saved_backtest
                        # keeps the previous value when the new one is empty.
                        output_path, backtest_id = _vh._update_saved_backtest(
                            output_path, output_path, backtest_id
                        )
                    result_payload = {
                        "output_path": output_path or None,
                        "backtest_id": backtest_id or None,
                    }
                    compact_result = {key: value for key, value in result_payload.items() if value}
                    final_trade_count = _vh._count_backtest_trades(backtest_id, latest_message)
                    _vh._upsert_backtest_meta_cache(backtest_id or "")
                    _vh._update_task_fields(task_id, result=compact_result)
                    report_stage(
                        handle,
                        percent=100.0,
                        message=f"Completed - {final_trade_count} trades found",
                    )
                    _vh._write_task_log_line(
                        handle,
                        task_id,
                        f"[{_vh._task_timestamp()}] Backtest completed successfully.",
                        stream="task",
                        source="backtest",
                        ingest_task_progress=False,
                    )
                    _vh._mark_task_finished(task_id, status="completed", returncode=0)
                    _vh._finish_job(task_id, status="completed", result=compact_result, error=None)
                else:
                    error_text = latest_message or f"Backtest command exited with code {returncode}"
                    _vh._write_task_log_line(
                        handle,
                        task_id,
                        f"[{_vh._task_timestamp()}] Backtest failed: {error_text}",
                        stream="stderr",
                        log_level="error",
                        source="backtest",
                        ingest_task_progress=False,
                    )
                    _vh._mark_task_finished(
                        task_id,
                        status="failed",
                        returncode=returncode,
                        error=error_text,
                    )
                    _vh._finish_job(task_id, status="failed", result=None, error=error_text)
            except Exception as exc:
                _vh._write_task_log_line(
                    handle,
                    task_id,
                    f"[{_vh._task_timestamp()}] Backtest failed: {exc}",
                    stream="stderr",
                    log_level="error",
                    source="backtest",
                    ingest_task_progress=False,
                )
                _vh._write_task_traceback(handle, task_id, traceback.format_exc(), source="backtest")
                _vh._mark_task_finished(task_id, status="failed", returncode=1, error=str(exc))
                _vh._finish_job(task_id, status="failed", result=None, error=str(exc))
            finally:
                _vh._update_task_fields(task_id, process=None)
                if job_spec_file:
                    Path(job_spec_file).unlink(missing_ok=True)

    thread = threading.Thread(target=_run, daemon=True)
    _vh._update_task_fields(task_id, thread=thread)
    thread.start()
    return {"task_id": task_id, "job_id": task_id, "status": "queued"}

def _validate_signal_processor_name(signal_processor: Any) -> str:
    """Normalize the requested signal processor; raises 400 when unknown."""
    signal_processor_name = str(signal_processor or "").strip().lower()
    if signal_processor_name:
        try:
            _vh.get_signal_processor(signal_processor_name, {})
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=_vh._public_value_error_detail(exc)) from exc
    return signal_processor_name

def _validate_positive_payload_float(value: Any, *, default: float, field: str) -> float:
    """Normalize an optional positive float payload field; raises 400 when invalid."""
    normalized = float(value) if value is not None else default
    if normalized <= 0:
        raise HTTPException(status_code=400, detail=f"{field} must be > 0")
    return normalized

def _validate_optional_positive_payload_float(value: Any, *, field: str) -> float | None:
    """Like :func:`_validate_positive_payload_float` but preserves ``None``."""
    if value is None:
        return None
    normalized = float(value)
    if not math.isfinite(normalized) or normalized <= 0:
        raise HTTPException(status_code=400, detail=f"{field} must be a finite number > 0")
    return normalized

async def _collect_source_signals(
    *,
    normalized_source: str,
    account_id: str,
    start_dt: datetime,
    end_dt: datetime,
    default_timeframe: str,
) -> tuple[list[dict[str, Any]], str]:
    """Load replay signals from a live signal source (discord/internal)."""
    if normalized_source not in {"discord", "internal"}:
        raise HTTPException(
            status_code=400,
            detail="signal_source must be 'discord' or 'internal' when signals are omitted",
        )
    deployments = await asyncio.to_thread(_vh.list_live_deployments)
    candidate_deployment_ids = [
        str(deployment.id)
        for deployment in deployments
        if str(deployment.signal_source or "internal").lower() == normalized_source
        and (not account_id or str(deployment.account_id) == account_id)
    ]
    if not candidate_deployment_ids:
        raise HTTPException(
            status_code=404,
            detail="No deployments found for requested signal_source/account_id",
        )
    db_signals = await asyncio.to_thread(
        list_live_signals_for_replay,
        deployment_ids=candidate_deployment_ids,
        source=normalized_source,
        start=start_dt,
        end=end_dt,
        limit=20000,
    )
    normalized_signals = []
    for row in db_signals:
        signal_time = row.get("timestamp")
        if not isinstance(signal_time, datetime):
            continue
        if signal_time < start_dt or signal_time > end_dt:
            continue
        normalized_signals.append(
            {
                "timestamp": signal_time,
                "symbol": str(row.get("symbol") or "").strip().upper(),
                "action": str(row.get("action") or "").strip().lower(),
                "entry_price": _vh._safe_float(row.get("entry_price"), 0.0),
                "stop_loss": row.get("stop_loss"),
                "take_profit": row.get("take_profit"),
                "timeframe": _vh.normalize_timeframe(str(row.get("timeframe") or default_timeframe))
                or default_timeframe,
                "source": str(row.get("source") or normalized_source or "internal").lower(),
                "metadata": (
                    dict(row.get("metadata")) if isinstance(row.get("metadata"), dict) else {}
                ),
            }
        )
    return normalized_signals, normalized_source

def _validated_signal_replay_request(
    payload: BacktestRunSignalsRequest,
) -> tuple[
    list[dict[str, Any]],
    str,
    str,
    str,
    str,
    float,
    float,
    int,
    float | None,
    float | None,
]:
    """Validate a run-signals request; returns the normalized request fields."""
    direct_signals_payload = list(payload.signals or [])
    source_name = str(payload.signal_source or "").strip().lower()
    valid_sources = {"discord", "internal", "csv", "discord-history", "manual"}
    if source_name and source_name not in valid_sources:
        raise HTTPException(
            status_code=400,
            detail="signal_source must be one of: discord, internal, csv, discord-history, manual",
        )
    normalized_source = source_name if source_name in {"discord", "internal"} else ""
    account_id = str(payload.account_id or "").strip()
    signal_processor_name = _validate_signal_processor_name(payload.signal_processor)
    if not direct_signals_payload and not normalized_source:
        raise HTTPException(
            status_code=400,
            detail="Provide either 'signals' or 'signal_source'",
        )

    risk_per_trade_pct = _validate_positive_payload_float(
        payload.risk_per_trade_pct, default=0.01, field="risk_per_trade_pct"
    )
    max_position_pct = _validate_positive_payload_float(
        payload.max_position_pct, default=0.05, field="max_position_pct"
    )
    max_positions = int(payload.max_positions or 5)
    if max_positions <= 0:
        raise HTTPException(status_code=400, detail="max_positions must be > 0")
    # #240: optional leverage declarations — the notional ceiling and the
    # broker maximum it is bounded by. Both fail closed downstream when unset.
    max_notional_per_trade = _validate_optional_positive_payload_float(
        payload.max_notional_per_trade, field="max_notional_per_trade"
    )
    max_leverage = _validate_optional_positive_payload_float(
        payload.max_leverage, field="max_leverage"
    )
    return (
        direct_signals_payload,
        source_name,
        normalized_source,
        account_id,
        signal_processor_name,
        risk_per_trade_pct,
        max_position_pct,
        max_positions,
        max_notional_per_trade,
        max_leverage,
    )

def _validated_signal_replay_fee_params(payload: BacktestRunSignalsRequest) -> dict[str, Any]:
    """Resolve the replay fee declaration (#361), failing closed like #84.

    ``SignalReplayAdapter.run`` refuses to run without an explicit fee model
    (``resolve_fee_model`` raises on missing config), so the viewer requires
    the caller to declare costs in the request — ``fees_zero`` for a conscious
    no-cost run, or ``fee_rate``/``fee_flat_per_trade`` mirroring the CLI
    flags — instead of letting every replay task die inside the worker with a
    config error. The flags conflict exactly like ``--fees-zero`` does on the
    CLI.
    """
    fee_rate = payload.fee_rate
    fee_flat_per_trade = payload.fee_flat_per_trade
    # #361: reject bool/negative/NaN/inf declarations here — this boundary
    # mirrors ``NotionalFeeModel``/``resolve_fee_model`` validation so a bad
    # request is a 400 instead of a silent zero-cost run or non-finite fees.
    for field_name, value in (
        ("fee_rate", fee_rate),
        ("fee_flat_per_trade", fee_flat_per_trade),
    ):
        if value is not None and (
            isinstance(value, bool)
            or not math.isfinite(float(value))
            or float(value) < 0.0
        ):
            raise HTTPException(
                status_code=400,
                detail=f"{field_name} must be a finite, non-negative number",
            )
    if payload.fees_zero:
        if fee_rate is not None or fee_flat_per_trade is not None:
            raise HTTPException(
                status_code=400,
                detail="fees_zero conflicts with fee_rate/fee_flat_per_trade",
            )
        return {"fees": "zero"}
    fee_params: dict[str, Any] = {}
    if fee_rate is not None:
        fee_params["fee_rate"] = float(fee_rate)
    if fee_flat_per_trade is not None:
        fee_params["fee_flat_per_trade"] = float(fee_flat_per_trade)
    if not fee_params:
        raise HTTPException(
            status_code=400,
            detail=(
                "fee configuration required: pass fee_rate/fee_flat_per_trade "
                "or fees_zero=true (#84 fail-closed)"
            ),
        )
    return fee_params

@dataclass(frozen=True)
class _SignalReplayTaskSpec:
    """Validated replay request fields bundled for task registration (S107)."""

    symbols: list[str]
    normalized_signals: list[dict[str, Any]]
    replay_source_label: str
    account_id: str
    signal_processor_name: str
    risk_per_trade_pct: float
    max_position_pct: float
    max_positions: int
    max_notional_per_trade: float | None
    max_leverage: float | None
    timeframe: str
    start_dt: datetime
    end_dt: datetime
    fee_params: dict[str, Any]

def _register_signal_replay_task(
    *,
    payload: BacktestRunSignalsRequest,
    spec: _SignalReplayTaskSpec,
) -> tuple[str, Any, int]:
    """Create the replay task record, restart config and job placeholder."""
    task_id = str(uuid.uuid4())[:8]
    _vh.TASK_LOGS_DIR.mkdir(parents=True, exist_ok=True)
    log_file = _vh._task_log_path(task_id)
    stage_total = 5
    record = _vh._create_task_record(
        task_id,
        name=_signal_replay_task_name(spec.replay_source_label),
        description=(
            f"Replay {len(spec.normalized_signals)} signals "
            f"for {', '.join(spec.symbols)} ({spec.timeframe})."
        ),
        kind="backtest",
        source="signal-replay",
        total_items=stage_total,
        log_file=log_file,
        control_mode="thread",
        supports_control=False,
    )
    with _vh.DATA_TASKS_LOCK:
        _vh.DATA_TASKS[task_id] = record
    _vh._set_task_status(task_id, "queued")
    _vh._update_task_fields(
        task_id,
        restart_config={
            "signal_source": spec.replay_source_label,
            "account_id": spec.account_id,
            "start_date": spec.start_dt.date().isoformat(),
            "end_date": spec.end_dt.date().isoformat(),
            "timeframe": spec.timeframe,
            "capital": float(payload.capital or 100000.0),
            "risk_per_trade_pct": spec.risk_per_trade_pct,
            "max_position_pct": spec.max_position_pct,
            "max_positions": spec.max_positions,
            "max_notional_per_trade": spec.max_notional_per_trade,
            "max_leverage": spec.max_leverage,
            "signal_processor": spec.signal_processor_name or None,
            "signal_count": len(spec.normalized_signals),
            "fee_params": dict(spec.fee_params),
        },
    )
    _vh._running_jobs[task_id] = {
        "status": "queued",
        "result": None,
        "error": None,
        "task_id": task_id,
        "job_id": task_id,
    }
    return task_id, log_file, stage_total

async def _gather_replay_signals(
    *,
    payload_signals: list[dict[str, Any]],
    source_name: str,
    normalized_source: str,
    account_id: str,
    start_dt: datetime,
    end_dt: datetime,
    default_timeframe: str,
) -> tuple[list[dict[str, Any]], str]:
    """Collect, normalize and validate the signals to replay; returns (signals, source)."""
    if payload_signals:
        normalized_signals: list[dict[str, Any]] = [
            _normalize_replay_signal_payload(item, default_timeframe=default_timeframe)
            for item in payload_signals
        ]
        replay_source_label = source_name or str(
            normalized_signals[0].get("source") if normalized_signals else "manual"
        )
        replay_source_label = replay_source_label.strip().lower() or "manual"
    else:
        normalized_signals, replay_source_label = await _collect_source_signals(
            normalized_source=normalized_source,
            account_id=account_id,
            start_dt=start_dt,
            end_dt=end_dt,
            default_timeframe=default_timeframe,
        )
        replay_source_label = replay_source_label or normalized_source

    normalized_signals = [
        item
        for item in normalized_signals
        if str(item.get("symbol") or "").strip()
        and str(item.get("action") or "") in {"buy", "sell"}
        and _vh._safe_float(item.get("entry_price"), 0.0) > 0
    ]
    if not normalized_signals:
        raise HTTPException(status_code=400, detail="No valid signals to replay")
    return normalized_signals, replay_source_label

@router.post("/api/backtests/run-signals", status_code=202)
async def run_backtest_signals(payload: BacktestRunSignalsRequest) -> dict[str, Any]:
    requested_timeframe = _vh.normalize_timeframe(str(payload.timeframe or "").strip()) or ""
    start_dt = _parse_request_date(payload.start_date, field_name="start_date")
    end_dt = _parse_request_date(payload.end_date, field_name="end_date", end_of_day=True)
    if start_dt > end_dt:
        raise HTTPException(status_code=400, detail="start_date must be <= end_date")

    (
        direct_signals_payload,
        source_name,
        normalized_source,
        account_id,
        signal_processor_name,
        risk_per_trade_pct,
        max_position_pct,
        max_positions,
        max_notional_per_trade,
        max_leverage,
    ) = _validated_signal_replay_request(payload)
    # #361: resolve the fee declaration BEFORE registering the task — a
    # missing/conflicting declaration is a 400, not a task that dies in the
    # worker on the adapter's fail-closed fee check.
    fee_params = _validated_signal_replay_fee_params(payload)

    default_timeframe = requested_timeframe or "1h"
    normalized_signals, replay_source_label = await _gather_replay_signals(
        payload_signals=direct_signals_payload,
        source_name=source_name,
        normalized_source=normalized_source,
        account_id=account_id,
        start_dt=start_dt,
        end_dt=end_dt,
        default_timeframe=default_timeframe,
    )
    timeframe = _resolve_signal_replay_timeframe(
        requested_timeframe=requested_timeframe,
        normalized_signals=normalized_signals,
        fallback=default_timeframe,
    )

    symbols = sorted({str(item["symbol"]).strip().upper() for item in normalized_signals})
    start_str = start_dt.date().isoformat()
    end_str = end_dt.date().isoformat()
    task_id, log_file, stage_total = _register_signal_replay_task(
        payload=payload,
        spec=_SignalReplayTaskSpec(
            symbols=symbols,
            normalized_signals=normalized_signals,
            replay_source_label=replay_source_label,
            account_id=account_id,
            signal_processor_name=signal_processor_name,
            risk_per_trade_pct=risk_per_trade_pct,
            max_position_pct=max_position_pct,
            max_positions=max_positions,
            max_notional_per_trade=max_notional_per_trade,
            max_leverage=max_leverage,
            timeframe=timeframe,
            start_dt=start_dt,
            end_dt=end_dt,
            fee_params=fee_params,
        ),
    )
    _vh._set_task_status(task_id, "queued")
    _vh._register_job(
        task_id,
        {
            "status": "queued",
            "result": None,
            "error": None,
            "task_id": task_id,
            "job_id": task_id,
        },
    )

    def _run_signal_replay() -> None:
        stage_progress = 0.0

        def report_stage(
            handle: Any,
            *,
            percent: float,
            message: str,
            write_log_line: bool = True,
        ) -> None:
            nonlocal stage_progress
            if percent <= stage_progress:
                return
            stage_progress = percent
            _vh._update_task_progress(
                task_id,
                percent=percent,
                current=message,
                total=stage_total,
            )
            if write_log_line:
                _vh._write_task_log_line(
                    handle,
                    task_id,
                    f"[{_vh._task_timestamp()}] {message}",
                    stream="task",
                    source="backtest",
                    ingest_task_progress=False,
                )

        with log_file.open("a", encoding="utf-8", buffering=1) as handle:
            try:
                _vh._set_task_status(task_id, "running")
                _vh._set_job_status(task_id, "running")
                report_stage(handle, percent=10.0, message="Preparing signal replay...")

                if bool(payload.auto_download):
                    _vh._ensure_backtest_data_availability(
                        symbols=symbols,
                        timeframe=timeframe,
                        start=start_str,
                        end=end_str,
                        progress_callback=lambda p, m: report_stage(
                            handle, percent=min(45.0, max(12.0, p)), message=m
                        ),
                        log_callback=lambda message: _vh._write_task_log_line(
                            handle,
                            task_id,
                            f"[{_vh._task_timestamp()}] {message}",
                            stream="task",
                            source="backtest",
                            ingest_task_progress=False,
                        ),
                    )
                report_stage(handle, percent=45.0, message="Loading OHLCV data...")

                ohlcv_by_symbol: dict[str, pd.DataFrame] = {}
                missing_symbols: list[str] = []
                for symbol in symbols:
                    # The replay prices fills, so it needs the stored spread.
                    frame = _vh.legacy_viewer._load_ohlcv_df(
                        symbol,
                        timeframe,
                        ask_side=True,
                        time_range=(start_dt, end_dt),
                    )
                    if frame is None or frame.empty:
                        missing_symbols.append(symbol)
                        continue
                    frame.columns = [str(col).lower() for col in frame.columns]
                    if "timestamp" not in frame.columns:
                        missing_symbols.append(symbol)
                        continue
                    frame["timestamp"] = pd.to_datetime(frame["timestamp"], utc=True, errors="coerce")
                    frame = frame.dropna(subset=["timestamp"])
                    frame = frame[
                        (frame["timestamp"] >= pd.Timestamp(start_dt))
                        & (frame["timestamp"] <= pd.Timestamp(end_dt))
                    ]
                    if frame.empty:
                        missing_symbols.append(symbol)
                        continue
                    ohlcv_by_symbol[symbol] = frame.reset_index(drop=True)

                if missing_symbols:
                    raise RuntimeError(
                        f"Missing OHLCV data for replay symbols: {', '.join(sorted(missing_symbols))}"
                    )

                replay_signals = [
                    ReplaySignal.from_payload(item, default_timeframe=timeframe)
                    for item in normalized_signals
                ]
                report_stage(handle, percent=60.0, message="Replaying signals...")

                # #130: classify each replayed symbol from its OHLCV path
                # (same convention as the native adapter) and forward any
                # declared slippage params, so viewer replays price fills
                # with the same model a CLI run would.
                asset_class_by_symbol = {
                    symbol: _vh.legacy_viewer.ohlcv_asset_class(symbol, timeframe)
                    for symbol in symbols
                }
                slippage_params: dict[str, Any] = {}
                if payload.slippage is not None:
                    slippage_params["slippage"] = str(payload.slippage)
                if payload.slippage_bps is not None:
                    slippage_params["slippage_bps"] = float(payload.slippage_bps)
                if payload.slippage_default_bps is not None:
                    slippage_params["slippage_default_bps"] = float(
                        payload.slippage_default_bps
                    )
                risk_config_kwargs: dict[str, Any] = {
                    "max_risk_per_trade": risk_per_trade_pct,
                    "max_total_exposure": max_position_pct,
                    "max_positions": max_positions,
                    "default_sl_atr_multiplier": 2.0,
                }
                if max_notional_per_trade is not None:
                    # #240/N01: unset stays None on the RiskConfig — replay
                    # resolves it to the declared-leverage bound.
                    risk_config_kwargs["max_notional_per_trade"] = max_notional_per_trade
                adapter = SignalReplayAdapter(
                    risk_config=RiskConfig(**risk_config_kwargs),
                    max_leverage=max_leverage,
                    initial_capital=float(payload.capital or 100000.0),
                    default_timeframe=timeframe,
                    signal_processor_name=signal_processor_name or None,
                    slippage_params=slippage_params,
                    asset_class_by_symbol=asset_class_by_symbol,
                    fee_params=fee_params,
                )
                result = adapter.run(
                    signals=replay_signals,
                    ohlcv_by_symbol=ohlcv_by_symbol,
                    timeframe=timeframe,
                    backtest_start=start_str,
                    backtest_end=end_str,
                    metadata={
                        "signal_source": replay_source_label,
                        "signal_processor": signal_processor_name or None,
                        "account_id": account_id or None,
                        "signal_count": len(replay_signals),
                        # The adapter merges metadata into BacktestMeta.parameters,
                        # so the saved result records which cost model produced it.
                        "fee_params": dict(fee_params),
                    },
                    progress_callback=lambda percent, _message: report_stage(
                        handle,
                        percent=min(92.0, 60.0 + (percent * 0.32)),
                        message="Replaying signals...",
                        write_log_line=False,
                    ),
                )
                result.meta.tags = sorted(
                    {
                        *(result.meta.tags or []),
                        "signal-replay",
                        "signal_replay",
                    }
                )
                if replay_source_label:
                    result.meta.tags.append(f"source:{replay_source_label}")
                if account_id:
                    result.meta.tags.append(f"account:{account_id}")
                result.meta.tags = sorted({str(tag).strip() for tag in result.meta.tags if str(tag).strip()})

                report_stage(handle, percent=96.0, message=_vh.SAVING_RESULTS_MESSAGE)
                _vh.BACKTESTS_DIR.mkdir(parents=True, exist_ok=True)
                output_path = backtest_store.artifact_path(
                    result.meta.id, backtests_dir=_vh.BACKTESTS_DIR
                )
                if output_path is None:
                    # Containment refused the path (e.g. a symlink at that
                    # name): re-joining it by hand would write exactly where
                    # the check said not to (#656).
                    raise RuntimeError(
                        f"Refusing to save signal replay {result.meta.id}: "
                        "no contained artifact path (unsafe id or a symlink at that name)"
                    )
                try:
                    backtest_store.save(result, path=output_path)
                except backtest_store.BacktestSqlitePersistError as exc:
                    # The artifact landed; only the row is missing. Same rule as
                    # the CLI and grid paths: a transient SQLite lock must not
                    # fail a replay that succeeded — the store is JSON-only
                    # until the next import, and the viewer's read path serves
                    # the artifact.
                    logger.warning(
                        "Signal replay %s persisted to JSON but not SQLite: %s",
                        result.meta.id,
                        exc,
                        exc_info=True,
                    )
                    # Best-effort back-fill, exactly like the run task's finish
                    # path, so the replay is not absent from the list and the
                    # equity preview until the next restart (#656).
                    _vh._import_artifact_row(result)
                _vh._upsert_backtest_meta_cache(result.meta.id)
                compact_result = {
                    "output_path": str(output_path),
                    "backtest_id": result.meta.id,
                    "trade_count": len(result.trades),
                }
                _vh._update_task_fields(task_id, result=compact_result, backtest_id=result.meta.id)
                report_stage(
                    handle,
                    percent=100.0,
                    message=f"Completed - {len(result.trades)} trades found",
                )
                _vh._mark_task_finished(task_id, status="completed", returncode=0)
                _vh._finish_job(task_id, status="completed", result=compact_result, error=None)
            except Exception as exc:
                _vh._write_task_log_line(
                    handle,
                    task_id,
                    f"[{_vh._task_timestamp()}] Signal replay failed: {exc}",
                    stream="stderr",
                    log_level="error",
                    source="backtest",
                    ingest_task_progress=False,
                )
                _vh._write_task_traceback(handle, task_id, traceback.format_exc(), source="backtest")
                _vh._mark_task_finished(task_id, status="failed", returncode=1, error=str(exc))
                _vh._finish_job(task_id, status="failed", result=None, error=str(exc))

    thread = threading.Thread(target=_run_signal_replay, daemon=True)
    _vh._update_task_fields(task_id, thread=thread)
    thread.start()
    return {"task_id": task_id, "job_id": task_id, "status": "queued"}

def _replay_signal_payload(
    signal: dict[str, Any], signal_time: pd.Timestamp, source_label: str, file_path: str
) -> dict[str, Any]:
    """Normalise one raw CSV signal row into the replay payload shape."""
    action = str(signal.get("action") or "").strip().lower()
    entry_price = _vh._safe_float(signal.get("entry_price"), 0.0)
    metadata = dict(signal.get("metadata") or {})
    metadata["signal_source_label"] = f"CSV: {Path(file_path).name}"
    metadata["signal_filepath"] = str(Path(file_path).expanduser())
    return {
        "timestamp": pd.Timestamp(signal_time).isoformat(),
        "symbol": str(signal.get("symbol") or "").strip().upper(),
        "action": action,
        "entry_price": entry_price,
        "stop_loss": signal.get("stop_loss"),
        "take_profit": signal.get("take_profit"),
        "timeframe": _vh.normalize_timeframe(str(signal.get("timeframe") or "")) or "",
        "source": source_label,
        "metadata": metadata,
    }

async def _load_and_filter_csv_signals(
    file_path: str, start_dt: datetime, end_dt: datetime
) -> tuple[list[dict[str, Any]], list[SignalReplayInput]]:
    """Load a contained signal CSV and keep only replayable rows in range."""
    try:
        loaded_signals = await asyncio.to_thread(load_signals_from_csv, file_path)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail="Signal CSV not found") from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=_vh._public_value_error_detail(exc)) from exc

    if not loaded_signals:
        raise HTTPException(status_code=400, detail="CSV file contains no replayable signals")

    source_label = f"csv:{Path(file_path).name}"
    filtered_signals: list[dict[str, Any]] = []
    signal_inputs: list[SignalReplayInput] = []
    for row in loaded_signals:
        signal_time = pd.to_datetime(row.get("timestamp"), utc=True, errors="coerce")
        if pd.isna(signal_time):
            continue
        signal_dt = pd.Timestamp(signal_time).to_pydatetime()
        if signal_dt < start_dt or signal_dt > end_dt:
            continue

        action = str(row.get("action") or "").strip().lower()
        if action not in {"buy", "sell", "long", "short"}:
            continue
        if _vh._safe_float(row.get("entry_price"), 0.0) <= 0:
            continue

        signal_payload = _replay_signal_payload(row, signal_time, source_label, file_path)
        filtered_signals.append(signal_payload)
        signal_inputs.append(
            SignalReplayInput(
                timestamp=str(signal_payload["timestamp"]),
                symbol=str(signal_payload["symbol"]),
                action=str(signal_payload["action"]),
                entry_price=float(signal_payload["entry_price"]),
                stop_loss=signal_payload.get("stop_loss"),
                take_profit=signal_payload.get("take_profit"),
                timeframe=str(signal_payload["timeframe"] or ""),
                source=str(signal_payload["source"]),
                metadata=dict(signal_payload["metadata"]),
            )
        )
    return filtered_signals, signal_inputs

@router.post(
    "/api/backtests/run-from-signals",
    status_code=202,
    responses={
        400: {
            "description": (
                "Invalid signal_source, filepath, date range, missing/conflicting "
                "fee declaration, or no replayable signals"
            )
        },
        403: {"description": "Signal CSV is outside the OHLCV data directory"},
    },
)
async def run_backtest_from_signals(payload: BacktestRunFromSignalsRequest) -> dict[str, Any]:
    source = str(payload.signal_source or "csv").strip().lower()
    if source in {"discord-history", "discord"}:
        replay_payload = BacktestRunSignalsRequest(
            signal_source="discord",
            signal_processor=payload.signal_processor,
            account_id=payload.account_id,
            start_date=payload.start_date,
            end_date=payload.end_date,
            timeframe=_vh.normalize_timeframe(str(payload.timeframe or "1m")) or "1m",
            capital=float(payload.capital or 100000.0),
            risk_per_trade_pct=payload.risk_per_trade_pct,
            max_position_pct=payload.max_position_pct,
            max_positions=payload.max_positions,
            max_notional_per_trade=payload.max_notional_per_trade,
            max_leverage=payload.max_leverage,
            auto_download=payload.auto_download,
            slippage=payload.slippage,
            slippage_bps=payload.slippage_bps,
            slippage_default_bps=payload.slippage_default_bps,
            fee_rate=payload.fee_rate,
            fee_flat_per_trade=payload.fee_flat_per_trade,
            fees_zero=payload.fees_zero,
        )
        return await run_backtest_signals(replay_payload)

    if source != "csv":
        raise HTTPException(status_code=400, detail="signal_source must be 'csv' or 'discord-history'")

    file_path = str(payload.filepath or "").strip()
    if not file_path:
        raise HTTPException(status_code=400, detail="filepath is required for csv signal_source")

    csv_path = _vh._contained_client_data_file(file_path, allowed_suffix=".csv")
    if csv_path is None:
        raise HTTPException(
            status_code=403,
            detail="Signal CSV must be inside the OHLCV data directory",
        )
    file_path = str(csv_path)

    start_dt = _parse_request_date(payload.start_date, field_name="start_date")
    end_dt = _parse_request_date(payload.end_date, field_name="end_date", end_of_day=True)
    if start_dt > end_dt:
        raise HTTPException(status_code=400, detail="start_date must be <= end_date")

    filtered_signals, signal_inputs = await _load_and_filter_csv_signals(
        file_path, start_dt, end_dt
    )
    if not signal_inputs:
        raise HTTPException(status_code=400, detail="No replayable CSV signals in selected date range")

    timeframe = _resolve_signal_replay_timeframe(
        requested_timeframe=payload.timeframe,
        normalized_signals=filtered_signals,
        fallback="1h",
    )
    replay_payload = BacktestRunSignalsRequest(
        signals=signal_inputs,
        signal_source=None,
        signal_processor=payload.signal_processor,
        account_id=payload.account_id,
        start_date=payload.start_date,
        end_date=payload.end_date,
        timeframe=timeframe,
        capital=float(payload.capital or 100000.0),
        risk_per_trade_pct=payload.risk_per_trade_pct,
        max_position_pct=payload.max_position_pct,
        max_positions=payload.max_positions,
        max_notional_per_trade=payload.max_notional_per_trade,
        max_leverage=payload.max_leverage,
        auto_download=payload.auto_download,
        slippage=payload.slippage,
        slippage_bps=payload.slippage_bps,
        slippage_default_bps=payload.slippage_default_bps,
        fee_rate=payload.fee_rate,
        fee_flat_per_trade=payload.fee_flat_per_trade,
        fees_zero=payload.fees_zero,
    )
    return await run_backtest_signals(replay_payload)

@router.get("/api/backtests/run/{job_id}/status")
async def get_backtest_run_status(job_id: str) -> dict[str, Any]:
    task = _vh._snapshot_task(job_id)
    if task is not None and task.get("kind") == "backtest":
        progress = dict(task.get("progress_detail") or {})
        progress.setdefault("percent", float(task.get("progress", 0.0) or 0.0))
        return {
            "job_id": job_id,
            "task_id": job_id,
            "status": str(task.get("status", "unknown")),
            "result": task.get("result"),
            "error": task.get("error"),
            "progress": progress,
        }

    _vh.legacy_viewer.evict_jobs()
    job = _vh.legacy_viewer.get_job(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="Job not found")
    return job

