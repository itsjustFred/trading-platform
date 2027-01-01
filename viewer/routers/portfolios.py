"""Viewer ``portfolios`` HTTP routes (moved from ``viewer/main.py``, S07 part 3)."""

from __future__ import annotations

import asyncio
import json
import math
import os
import re
import tempfile
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import (
    datetime,
    timezone,
)
from pathlib import Path
from typing import Any

import pandas as pd
from fastapi import (
    APIRouter,
    HTTPException,
    Query,
)
from pydantic import Field as PydanticField
from sqlmodel import SQLModel

from runner import stats as runner_stats
from shared.backtest_store import (
    load_portfolio as load_portfolio_record,
)
from shared.backtest_store import (
    save_portfolio as save_portfolio_record,
)
from shared.loss_breaker import run_used_loss_breaker
from shared.models import Portfolio as PortfolioModel
from viewer import http_helpers as _vh
from viewer import state as _viewer_state
from viewer.http_helpers import logger
from viewer.portfolio_drawdown import (
    BASIS_BARS,
    BASIS_DAILY,
    DRAWDOWN_BASIS_KEY,
    BarPathUnavailable,
    ComponentPath,
    component_path,
    portfolio_max_drawdown,
)

router = APIRouter()



class PortfolioStrategyConfig(SQLModel):
    backtest_id: str = ""
    name: str = ""
    risk_per_trade_pct: float = 1.0
    max_positions: int = 99

class PortfolioComponentConfig(SQLModel):
    strategy_name: str = ""
    symbol: str = ""
    timeframe: str = "1h"
    weight: float = 1.0
    risk_config: dict[str, Any] = PydanticField(default_factory=dict)
    settings: dict[str, Any] = PydanticField(default_factory=dict)
    backtest_id: str | None = None

class CreatePortfolioRequest(SQLModel):
    name: str = "Untitled"
    account_capital: float = 100000.0
    strategies: list[PortfolioStrategyConfig] = []
    components: list[PortfolioComponentConfig] = []

class PortfoliosDuplicatesResponse(SQLModel):
    groups: list[dict[str, Any]]
    total_groups: int
    total_portfolios: int

class PortfoliosDeduplicateResponse(SQLModel):
    dry_run: bool = False
    deleted_ids: list[str]
    kept_ids: list[str]
    candidate_ids: list[str] = PydanticField(default_factory=list)
    skipped_ids: list[str] = PydanticField(default_factory=list)
    groups_affected: int
    items: list[dict[str, Any]] = PydanticField(default_factory=list)

class PortfoliosBulkDeleteRequest(SQLModel):
    ids: list[str]

class PortfoliosRemoveEmptyRequest(SQLModel):
    """Two-phase bulk delete of portfolios without components.

    Same contract as :class:`BacktestsRemoveEmptyRequest`.
    """

    dry_run: bool = True
    ids: list[str] = PydanticField(default_factory=list)

class PortfoliosDeduplicateRequest(SQLModel):
    """Two-phase bulk delete of duplicate portfolios.

    Same contract as :class:`BacktestsDeduplicateRequest`.
    """

    dry_run: bool = True
    ids: list[str] = PydanticField(default_factory=list)

def _normalize_portfolio_sort(value: str) -> str:
    normalized = str(value or "created_at").strip().lower()
    aliases = {
        "sharpe": "sharpe_ratio",
        "max_drawdown_pct": "max_drawdown",
        "total_trades": "trade_count",
    }
    normalized = aliases.get(normalized, normalized)
    if normalized in {
        "created_at",
        "total_return",
        "sharpe_ratio",
        "psr",
        "p_value",
        "cagr",
        "max_drawdown",
        "win_rate",
        "trade_count",
    }:
        return normalized
    return "created_at"

_PORTFOLIO_MEASURED_SORT_FIELDS = {
    "trade_count",
    "total_return",
    "sharpe_ratio",
    "psr",
    "p_value",
    "cagr",
    "max_drawdown",
    "win_rate",
}

def _portfolio_sort_key(item: dict[str, Any], sort_field: str) -> Any:
    if sort_field in {"trade_count"}:
        value = item.get(sort_field)
        if value is None:
            return None
        return int(_vh._safe_float(value, 0.0) or 0)
    if sort_field == "created_at":
        return str(item.get("created_at") or "")
    if sort_field in _PORTFOLIO_MEASURED_SORT_FIELDS:
        value = item.get(sort_field)
        if value is None:
            return None
        numeric = _vh._safe_float(value, float("nan"))
        return numeric if math.isfinite(numeric) else None
    return str(item.get(sort_field) or "")

def _ensure_portfolio_meta_cache() -> None:
    with _viewer_state._PORTFOLIO_META_CACHE_LOCK:
        if _viewer_state._PORTFOLIO_META_CACHE_WARMED:
            return
    _vh._refresh_portfolio_meta_cache()

def _snapshot_portfolio_meta_cache() -> list[dict[str, Any]]:
    _ensure_portfolio_meta_cache()
    with _viewer_state._PORTFOLIO_META_CACHE_LOCK:
        return [dict(item) for item in _viewer_state._PORTFOLIO_META_CACHE.values()]

def _upsert_portfolio_meta_cache_from_payload(payload: dict[str, Any]) -> None:
    portfolio_id = str(payload.get("id") or "").strip()
    if not portfolio_id:
        return
    summary = _vh._portfolio_summary_from_payload(payload)
    with _viewer_state._PORTFOLIO_META_CACHE_LOCK:
        _viewer_state._PORTFOLIO_META_CACHE[portfolio_id] = summary
        _viewer_state._PORTFOLIO_META_CACHE_WARMED = True

def _remove_portfolio_meta_cache(portfolio_id: str) -> None:
    normalized_id = str(portfolio_id or "").strip()
    if not normalized_id:
        return
    with _viewer_state._PORTFOLIO_META_CACHE_LOCK:
        _viewer_state._PORTFOLIO_META_CACHE.pop(normalized_id, None)

def _filter_portfolios_by_name(items: list[dict[str, Any]], name: str) -> list[dict[str, Any]]:
    needle = str(name or "").strip().lower()
    if not needle:
        return items
    filtered: list[dict[str, Any]] = []
    for item in items:
        values = [
            str(item.get("name") or ""),
            str(item.get("id") or ""),
        ]
        if any(needle in value.lower() for value in values if value):
            filtered.append(item)
    return filtered

def _portfolio_fingerprint(payload: dict[str, Any]) -> str:
    components = payload.get("components") if isinstance(payload.get("components"), list) else []
    component_fingerprints: list[str] = []
    for component in components:
        if not isinstance(component, dict):
            continue
        strategy_name = _vh._normalize_strategy_key(component.get("strategy_name"))
        symbol = _vh._normalize_symbol_key(component.get("symbol"))
        timeframe = _vh._normalize_timeframe_key(component.get("timeframe"))
        weight = round(_vh._safe_float(component.get("weight"), 0.0), 8)
        backtest_id = str(component.get("backtest_id") or "").strip()
        component_fingerprints.append(
            f"{strategy_name}|{symbol}|{timeframe}|{weight:.8f}|{backtest_id}"
        )
    component_fingerprints.sort()
    account_capital = round(_vh._safe_float(payload.get("account_capital"), 0.0), 2)
    return f"{account_capital:.2f}|{';'.join(component_fingerprints)}"

class _PortfolioRecheck:
    """The stored portfolios for the re-checks of one bulk delete.

    Every confirmed id is checked against the current store. Reading all
    portfolios for each id made a bulk delete quadratic, so they are read again
    only when something changed besides what this request deleted itself.
    """

    def __init__(self) -> None:
        self._payloads: list[dict[str, Any]] | None = None
        self._state: _vh.PortfolioStoreState | None = None

    def payloads(self) -> list[dict[str, Any]]:
        # Taken before the read: a write in between shows as a change next time.
        state = _vh._portfolio_store_state()
        if self._payloads is None or state is None or state != self._state:
            self._payloads = None
            self._payloads = _vh._snapshot_portfolio_payloads()
            self._state = state
        return self._payloads

    def forget(self, portfolio_id: str) -> None:
        """Expect ``portfolio_id`` to be gone: this request deleted it."""
        if self._payloads is None or self._state is None:
            return
        self._payloads = [
            payload for payload in self._payloads if str(payload.get("id") or "") != portfolio_id
        ]
        self._state.files.pop(f"{portfolio_id}.json", None)
        self._state.records.pop(portfolio_id, None)

_BULK_DELETE_RECHECK: ContextVar[_PortfolioRecheck | None] = ContextVar(
    "portfolio_bulk_delete_recheck", default=None
)

@contextmanager
def _bulk_delete_recheck() -> Iterator[_PortfolioRecheck]:
    recheck = _PortfolioRecheck()
    token = _BULK_DELETE_RECHECK.set(recheck)
    try:
        yield recheck
    finally:
        _BULK_DELETE_RECHECK.reset(token)

def _current_portfolio_payloads() -> list[dict[str, Any]]:
    recheck = _BULK_DELETE_RECHECK.get()
    return recheck.payloads() if recheck is not None else _vh._snapshot_portfolio_payloads()

def _group_duplicate_portfolios() -> tuple[list[dict[str, Any]], int]:
    grouped: dict[str, list[dict[str, Any]]] = {}
    for payload in _current_portfolio_payloads():
        fingerprint = _portfolio_fingerprint(payload)
        if not fingerprint:
            continue
        grouped.setdefault(fingerprint, []).append(payload)

    duplicates: list[dict[str, Any]] = []
    total_items = 0
    for fingerprint, entries in grouped.items():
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
                "name": str(first.get("name") or ""),
                "account_capital": _vh._safe_float(first.get("account_capital"), 0.0),
                "component_count": len(first.get("components", []))
                if isinstance(first.get("components"), list)
                else 0,
                "portfolios": [
                    {
                        "id": str(item.get("id") or ""),
                        "name": str(item.get("name") or ""),
                        "created_at": str(item.get("created_at") or ""),
                    }
                    for item in sorted_entries
                ],
            }
        )

    duplicates.sort(
        key=lambda item: (
            item.get("portfolios", [{}])[0].get("created_at", ""),
            item.get("portfolios", [{}])[0].get("id", ""),
        ),
        reverse=True,
    )
    return duplicates, total_items

def _delete_portfolio_with_artifacts(portfolio_id: str) -> dict[str, Any]:
    normalized_id = _vh._safe_asset_id(portfolio_id)
    if not normalized_id:
        return {
            "id": str(portfolio_id or ""),
            "status": "not_found",
            "database": "absent",
            "artifact": "absent",
        }
    path = _vh._contained_asset_path(_vh.PORTFOLIOS_DIR, normalized_id, ".json")
    result = _vh._delete_asset_with_artifacts(
        normalized_id,
        kind="portfolio",
        artifact_path=path,
        db_delete=_vh.delete_portfolio_record,
    )
    if result.get("status") in {"deleted", "cleanup_pending"}:
        _remove_portfolio_meta_cache(normalized_id)
    return result

def _empty_portfolio_candidates() -> list[dict[str, Any]]:
    """Portfolios without components, with display info for the confirm dialog."""
    candidates: list[dict[str, Any]] = []
    for portfolio in _vh._snapshot_portfolio_payloads():
        portfolio_id = str(portfolio.get("id") or "").strip()
        components = portfolio.get("components")
        has_components = isinstance(components, list) and len(components) > 0
        if not portfolio_id or has_components:
            continue
        candidates.append(
            {
                "id": portfolio_id,
                "name": str(portfolio.get("name") or ""),
                "component_count": 0,
                "created_at": str(portfolio.get("created_at") or ""),
            }
        )
    return candidates

def _empty_portfolio_skip_reason(portfolio_id: str) -> str:
    """Re-check the no-components criterion; "" when deletion may proceed.

    The payloads are current (files and database records), so a portfolio that
    gained components (or was deleted) between the phases is skipped.
    """
    try:
        payloads = _current_portfolio_payloads()
    except Exception:
        return "recheck_failed"
    by_id = {str(payload.get("id") or ""): payload for payload in payloads}
    payload = by_id.get(portfolio_id)
    if payload is None:
        return "not_found"
    components = payload.get("components")
    if isinstance(components, list) and len(components) > 0:
        return "no_longer_empty"
    return ""

def _duplicate_portfolio_members() -> list[dict[str, Any]]:
    """Flatten duplicate portfolio groups into per-member entries.

    Same shape as :func:`_duplicate_backtest_members` with portfolio display
    info (name, component count) instead of backtest info.
    """
    groups, _ = _group_duplicate_portfolios()
    members: list[dict[str, Any]] = []
    for group in groups:
        portfolios = group.get("portfolios", [])
        if len(portfolios) < 2:
            continue
        kept_id = str(portfolios[0].get("id") or "")
        for entry in portfolios:
            entry_id = str(entry.get("id") or "")
            if not entry_id:
                continue
            members.append(
                {
                    "id": entry_id,
                    "name": str(entry.get("name") or ""),
                    "component_count": max(int(_vh._safe_float(group.get("component_count"), 0.0)), 0),
                    "created_at": str(entry.get("created_at") or ""),
                    "fingerprint": str(group.get("fingerprint") or ""),
                    "kept_id": kept_id,
                    "is_kept": entry_id == kept_id,
                }
            )
    return members

def _cached_backtest_strategy_matches(
    item: dict[str, Any],
    *,
    strategy_entry: Any,
    normalized_strategy: str,
) -> bool:
    item_strategy = _vh._normalize_strategy_key(item.get("strategy_name"))
    if strategy_entry is not None and _vh.matches_strategy_identifier(
        strategy_entry, str(item.get("strategy_name") or "")
    ):
        return True
    return item_strategy == normalized_strategy

def _latest_matching_cached_backtest(
    *,
    strategy_entry: Any,
    normalized_strategy: str,
    normalized_symbol: str,
    normalized_timeframe: str,
) -> tuple[str, str] | None:
    """Newest backtest from the meta cache matching strategy/symbol/timeframe."""
    best_candidate: tuple[str, str] | None = None
    for item in _vh._snapshot_backtest_meta_cache():
        backtest_id = str(item.get("id") or "").strip()
        if not backtest_id:
            continue
        if not _cached_backtest_strategy_matches(
            item,
            strategy_entry=strategy_entry,
            normalized_strategy=normalized_strategy,
        ):
            continue

        item_symbols = [str(raw).strip().upper() for raw in (item.get("symbols") or []) if str(raw).strip()]
        if normalized_symbol and item_symbols and normalized_symbol not in item_symbols:
            continue
        item_timeframe = _vh._normalize_timeframe_key(item.get("timeframe"))
        if normalized_timeframe and item_timeframe and normalized_timeframe != item_timeframe:
            continue

        created_at = str(item.get("created_at") or "")
        if best_candidate is None or created_at > best_candidate[0]:
            best_candidate = (created_at, backtest_id)
    return best_candidate

def _file_backtest_strategy_matches(
    raw_strategies: list[Any],
    *,
    strategy_entry: Any,
    normalized_strategy: str,
) -> bool:
    if strategy_entry is not None and any(
        _vh.matches_strategy_identifier(strategy_entry, strategy_value)
        for strategy_value in raw_strategies
    ):
        return True
    return any(
        _vh._normalize_strategy_key(strategy_value) == normalized_strategy
        for strategy_value in raw_strategies
    )

def _latest_matching_file_backtest(
    *,
    strategy_name: str,
    strategy_entry: Any,
    normalized_strategy: str,
    normalized_symbol: str,
    normalized_timeframe: str,
) -> str:
    """Newest trade file on disk matching strategy/symbol/timeframe (meta cache miss)."""
    if not _vh.BACKTESTS_DIR.exists():
        raise HTTPException(
            status_code=404,
            detail=(
                f"No backtest found for component '{strategy_name}' "
                f"({normalized_symbol or 'N/A'} {normalized_timeframe})"
            ),
        )

    for file_path in _vh.BACKTESTS_DIR.glob(f"*{_vh.BACKTEST_TRADES_SUFFIX}"):
        try:
            payload_data = json.loads(file_path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            continue
        meta = payload_data.get("meta", {})
        raw_strategies = meta.get("strategies", [])
        if not isinstance(raw_strategies, list) or not raw_strategies:
            continue

        if not _file_backtest_strategy_matches(
            raw_strategies,
            strategy_entry=strategy_entry,
            normalized_strategy=normalized_strategy,
        ):
            continue

        data_payload = meta.get("data", {}) if isinstance(meta.get("data"), dict) else {}
        symbols_payload = [
            _vh._normalize_symbol_key(raw_symbol)
            for raw_symbol in (data_payload.get("symbols") or [])
            if _vh._normalize_symbol_key(raw_symbol)
        ]
        if normalized_symbol and symbols_payload and normalized_symbol not in symbols_payload:
            continue

        timeframes_payload = data_payload.get("timeframes") or []
        if (
            isinstance(timeframes_payload, list)
            and timeframes_payload
            and normalized_timeframe
            not in {_vh._normalize_timeframe_key(raw) for raw in timeframes_payload}
        ):
            continue

        return file_path.name.removesuffix(_vh.BACKTEST_TRADES_SUFFIX)

    raise HTTPException(
        status_code=404,
        detail=(
            f"No backtest found for component '{strategy_name}' "
            f"({normalized_symbol or 'N/A'} {normalized_timeframe})"
        ),
    )

def _resolve_component_backtest_id(
    *,
    strategy_name: str,
    symbol: str,
    timeframe: str,
    explicit_backtest_id: str = "",
) -> str:
    explicit_id = str(explicit_backtest_id or "").strip()
    if explicit_id:
        return explicit_id

    strategy_entry = _vh._safe_strategy_entry(strategy_name)
    normalized_strategy = _vh._normalize_strategy_key(strategy_name)
    normalized_symbol = _vh._normalize_symbol_key(symbol)
    normalized_timeframe = _vh._normalize_timeframe_key(timeframe)

    best_candidate = _latest_matching_cached_backtest(
        strategy_entry=strategy_entry,
        normalized_strategy=normalized_strategy,
        normalized_symbol=normalized_symbol,
        normalized_timeframe=normalized_timeframe,
    )

    if best_candidate is not None:
        return best_candidate[1]

    file_candidate = _latest_matching_file_backtest(
        strategy_name=strategy_name,
        strategy_entry=strategy_entry,
        normalized_strategy=normalized_strategy,
        normalized_symbol=normalized_symbol,
        normalized_timeframe=normalized_timeframe,
    )
    if file_candidate:
        return file_candidate

    raise HTTPException(
        status_code=404,
        detail=(
            f"No backtest found for component '{strategy_name}' "
            f"({normalized_symbol or 'N/A'} {normalized_timeframe})"
        ),
    )

def _resolve_strategy_backtest_id(
    strategy_name: str,
    *,
    explicit_backtest_id: str = "",
) -> str:
    explicit_id = str(explicit_backtest_id or "").strip()
    if explicit_id:
        return explicit_id

    strategy_entry = _vh._safe_strategy_entry(strategy_name)
    normalized_strategy = _vh._normalize_strategy_key(strategy_name)

    best_candidate: tuple[str, str] | None = None
    for item in _vh._snapshot_backtest_meta_cache():
        backtest_id = str(item.get("id") or "").strip()
        if not backtest_id:
            continue
        strategy_matches = False
        if strategy_entry is not None:
            strategy_matches = _vh.matches_strategy_identifier(strategy_entry, str(item.get("strategy_name") or ""))
        if not strategy_matches:
            strategy_matches = _vh._normalize_strategy_key(item.get("strategy_name")) == normalized_strategy
        if not strategy_matches:
            continue
        created_at = str(item.get("created_at") or "")
        if best_candidate is None or created_at > best_candidate[0]:
            best_candidate = (created_at, backtest_id)

    if best_candidate is not None:
        return best_candidate[1]

    if not _vh.BACKTESTS_DIR.exists():
        raise HTTPException(
            status_code=404,
            detail=f"No backtest found for strategy '{strategy_name}'",
        )

    for file_path in _vh.BACKTESTS_DIR.glob(f"*{_vh.BACKTEST_TRADES_SUFFIX}"):
        try:
            payload_data = json.loads(file_path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            continue

        meta = payload_data.get("meta", {})
        raw_strategies = meta.get("strategies", [])
        if not isinstance(raw_strategies, list) or not raw_strategies:
            continue

        strategy_matches = False
        if strategy_entry is not None:
            strategy_matches = any(
                _vh.matches_strategy_identifier(strategy_entry, strategy_value)
                for strategy_value in raw_strategies
            )
        if not strategy_matches:
            strategy_matches = any(
                _vh._normalize_strategy_key(strategy_value) == normalized_strategy
                for strategy_value in raw_strategies
            )
        if not strategy_matches:
            continue

        return file_path.name.removesuffix(_vh.BACKTEST_TRADES_SUFFIX)

    raise HTTPException(
        status_code=404,
        detail=f"No backtest found for strategy '{strategy_name}'",
    )

def _resolve_component_payloads(payload: CreatePortfolioRequest) -> list[dict[str, Any]]:
    if payload.components:
        resolved: list[dict[str, Any]] = []
        for index, raw in enumerate(payload.components, start=1):
            strategy_name = str(raw.strategy_name or "").strip()
            symbol = _vh._normalize_symbol_key(raw.symbol)
            timeframe = _vh._normalize_timeframe_key(raw.timeframe)
            if not strategy_name:
                raise HTTPException(status_code=400, detail=f"Component #{index} is missing strategy_name")
            if not symbol:
                raise HTTPException(status_code=400, detail=f"Component #{index} is missing symbol")
            weight = _vh._safe_float(raw.weight, 1.0)
            if not math.isfinite(weight) or weight <= 0:
                raise HTTPException(status_code=400, detail=f"Component #{index} has invalid weight")
            risk_config = dict(raw.risk_config or {})
            settings = dict(raw.settings or {})
            backtest_id = _resolve_component_backtest_id(
                strategy_name=strategy_name,
                symbol=symbol,
                timeframe=timeframe,
                explicit_backtest_id=str(raw.backtest_id or "").strip(),
            )
            resolved.append(
                {
                    "component_id": f"component-{index:03d}",
                    "strategy_name": strategy_name,
                    "symbol": symbol,
                    "timeframe": timeframe,
                    "weight": weight,
                    "risk_config": risk_config,
                    "settings": settings,
                    "backtest_id": backtest_id,
                    "legacy_risk_per_trade_pct": weight,
                    "legacy_max_positions": int(_vh._safe_float(risk_config.get("max_positions"), 99)),
                }
            )
        return resolved

    strategy_configs = [item.model_dump() for item in payload.strategies]
    if not strategy_configs:
        return []

    resolved_legacy: list[dict[str, Any]] = []
    for index, strategy_config in enumerate(strategy_configs, start=1):
        strategy_name = str(strategy_config.get("name") or "").strip()
        if not strategy_name:
            raise HTTPException(status_code=400, detail=f"Strategy row #{index} is missing name")
        weight = _vh._safe_float(strategy_config.get("risk_per_trade_pct"), 1.0)
        if not math.isfinite(weight) or weight <= 0:
            raise HTTPException(status_code=400, detail=f"Strategy row #{index} has invalid risk_per_trade_pct")
        backtest_id = _resolve_strategy_backtest_id(
            strategy_name,
            explicit_backtest_id=str(strategy_config.get("backtest_id") or "").strip(),
        )
        result = _vh._load_result(backtest_id)
        if result is None:
            raise HTTPException(status_code=404, detail=f"Backtest '{backtest_id}' not found")
        result_symbol = (
            _vh._normalize_symbol_key((result.meta.data or {}).get("symbols", [None])[0])
            if isinstance(result.meta.data, dict)
            else ""
        )
        result_timeframe = (
            _vh._normalize_timeframe_key((result.meta.data or {}).get("timeframes", ["1h"])[0])
            if isinstance(result.meta.data, dict)
            else "1h"
        )
        resolved_legacy.append(
            {
                "component_id": f"component-{index:03d}",
                "strategy_name": strategy_name,
                "symbol": result_symbol,
                "timeframe": result_timeframe,
                "weight": weight,
                "risk_config": {"max_positions": int(strategy_config.get("max_positions", 99))},
                "settings": {},
                "backtest_id": backtest_id,
                "legacy_risk_per_trade_pct": weight,
                "legacy_max_positions": int(strategy_config.get("max_positions", 99)),
            }
        )
    return resolved_legacy

def _portfolio_trades_filtered(
    *,
    portfolio: dict[str, Any],
    strategy: str = "",
    symbol: str = "",
    timeframe: str = "",
) -> list[dict[str, Any]]:
    trades = portfolio.get("trades", [])
    if not isinstance(trades, list):
        return []
    components = portfolio.get("components") if isinstance(portfolio.get("components"), list) else []
    component_by_id = {
        str(component.get("component_id") or "").strip(): component
        for component in components
        if isinstance(component, dict) and str(component.get("component_id") or "").strip()
    }

    strategy_filter = _vh._normalize_strategy_key(strategy)
    symbol_filter = _vh._normalize_symbol_key(symbol)
    timeframe_filter = _vh._normalize_timeframe_key(timeframe) if str(timeframe or "").strip() else ""

    filtered: list[dict[str, Any]] = []
    for trade in trades:
        if not isinstance(trade, dict):
            continue
        normalized_trade = dict(trade)
        component_id = str(normalized_trade.get("component_id") or "").strip()
        component = component_by_id.get(component_id)

        strategy_name = str(normalized_trade.get("strategy_name") or normalized_trade.get("strategy") or "").strip()
        if not strategy_name and component is not None:
            strategy_name = str(component.get("strategy_name") or "").strip()
        normalized_symbol = _vh._normalize_symbol_key(normalized_trade.get("symbol"))
        if not normalized_symbol and component is not None:
            normalized_symbol = _vh._normalize_symbol_key(component.get("symbol"))
        normalized_timeframe = _vh._normalize_timeframe_key(normalized_trade.get("timeframe"))
        if not normalized_timeframe and component is not None:
            normalized_timeframe = _vh._normalize_timeframe_key(component.get("timeframe"))
        if not normalized_timeframe:
            normalized_timeframe = "1h"

        if strategy_filter and _vh._normalize_strategy_key(strategy_name) != strategy_filter:
            continue
        if symbol_filter and normalized_symbol != symbol_filter:
            continue
        if timeframe_filter and normalized_timeframe != timeframe_filter:
            continue

        normalized_trade["component_id"] = component_id
        normalized_trade["strategy_name"] = strategy_name
        normalized_trade["strategy"] = strategy_name
        normalized_trade["symbol"] = normalized_symbol
        normalized_trade["timeframe"] = normalized_timeframe
        normalized_trade = _vh._normalize_portfolio_trade_fields(normalized_trade)
        label_parts = [part for part in [normalized_symbol, normalized_timeframe] if part]
        normalized_trade["strategy_label"] = (
            f"{strategy_name} ({', '.join(label_parts)})" if strategy_name and label_parts else strategy_name
        )
        if not str(normalized_trade.get("id") or "").strip():
            nr = normalized_trade.get("nr")
            if nr is not None and component_id:
                normalized_trade["id"] = f"{component_id}-{nr}"
            elif nr is not None:
                normalized_trade["id"] = str(nr)
            else:
                normalized_trade["id"] = uuid.uuid4().hex[:10]
        filtered.append(normalized_trade)

    filtered.sort(key=_vh._component_trade_time)
    return filtered

def _portfolio_identifier(name: str, *, now: datetime | None = None) -> str:
    timestamp = (now or datetime.now(timezone.utc)).strftime("%Y%m%d%H%M%S")
    slug = re.sub(r"[^a-z0-9]+", "-", str(name or "").strip().lower()).strip("-")
    return f"{slug or 'portfolio'}-{timestamp}"

def _portfolio_record_to_payload(record: Any) -> dict[str, Any]:
    if hasattr(record, "model_dump"):
        source = record.model_dump()
    elif isinstance(record, dict):
        source = dict(record)
    else:
        source = {}
    return _vh._normalize_portfolio_payload(source)

def _portfolio_payload_to_model(payload: dict[str, Any]) -> PortfolioModel:
    normalized = _vh._normalize_portfolio_payload(payload)
    components: list[_vh.PortfolioComponentModel] = []
    for component in normalized.get("components", []):
        if not isinstance(component, dict):
            continue
        settings = {
            **dict(component.get("settings") or {}),
            "component_id": str(component.get("component_id") or ""),
            "legacy_risk_per_trade_pct": _vh._safe_float(component.get("legacy_risk_per_trade_pct"), 1.0),
            "legacy_max_positions": int(_vh._safe_float(component.get("legacy_max_positions"), 99)),
            "return_contribution": _vh._safe_float(component.get("return_contribution"), 0.0),
            "return_contribution_pct": _vh._safe_float(component.get("return_contribution_pct"), 0.0),
            "drawdown_contribution": _vh._safe_float(component.get("drawdown_contribution"), 0.0),
            "drawdown_contribution_pct": _vh._safe_float(component.get("drawdown_contribution_pct"), 0.0),
            "trade_count": int(_vh._safe_float(component.get("trade_count"), 0)),
            "win_rate": _vh._safe_float(component.get("win_rate"), 0.0),
            "wins": int(_vh._safe_float(component.get("wins"), 0)),
            "correlation_to_portfolio": component.get("correlation_to_portfolio"),
        }
        components.append(
            _vh.PortfolioComponentModel(
                strategy_name=str(component.get("strategy_name") or ""),
                symbol=str(component.get("symbol") or ""),
                timeframe=str(component.get("timeframe") or "1h"),
                weight=_vh._safe_float(component.get("weight"), 1.0),
                risk_config=dict(component.get("risk_config") or {}),
                settings=settings,
                backtest_id=str(component.get("backtest_id") or "") or None,
            )
        )

    return PortfolioModel(
        id=str(normalized.get("id") or ""),
        name=str(normalized.get("name") or ""),
        created_at=str(normalized.get("created_at") or ""),
        account_capital=_vh._safe_float(normalized.get("account_capital"), 100000.0),
        components=components,
        combined_stats=dict(normalized.get("combined_stats") or {}),
        combined_equity=list(normalized.get("combined_equity") or []),
        strategy_contributions=list(normalized.get("strategy_contributions") or []),
        component_contributions=list(normalized.get("component_contributions") or []),
        trades=list(normalized.get("trades") or []),
    )

@router.get("/api/portfolios/compare")
async def compare_portfolios(ids: str = Query(default="")) -> dict[str, Any]:
    if not ids:
        raise HTTPException(status_code=400, detail="Provide ?ids=id1,id2")

    portfolio_ids = [item.strip() for item in ids.split(",") if item.strip()]
    portfolios: list[dict[str, Any]] = []
    for portfolio_id in portfolio_ids:
        path = _vh._contained_asset_path(_vh.PORTFOLIOS_DIR, portfolio_id, ".json")
        if path is not None and path.exists():
            portfolios.append(_vh._normalize_portfolio_payload(json.loads(path.read_text(encoding="utf-8"))))
            continue
        record = load_portfolio_record(portfolio_id)
        if record is not None:
            portfolios.append(_portfolio_record_to_payload(record))
    return {"portfolios": portfolios}

@router.get("/api/portfolios")
async def list_portfolios(
    name: str = Query(default=""),
    sort: str = Query(default="created_at"),
    order: str = Query(default="desc"),
) -> list[dict[str, Any]]:
    normalized_sort = _normalize_portfolio_sort(sort)
    normalized_order = _vh._normalize_order(order, default="desc")
    summaries = _snapshot_portfolio_meta_cache()
    summaries = _filter_portfolios_by_name(summaries, name)
    descending = normalized_order == "desc"
    if normalized_sort in _PORTFOLIO_MEASURED_SORT_FIELDS:
        # Unmeasured metrics sort last in BOTH directions (never as 0.0).
        summaries.sort(key=lambda item: str(item.get("id") or ""), reverse=descending)
        summaries.sort(
            key=lambda item: _vh._measured_last_sort_key(
                _portfolio_sort_key(item, normalized_sort), descending=descending
            )
        )
        return summaries
    summaries.sort(
        key=lambda item: (_portfolio_sort_key(item, normalized_sort), str(item.get("id") or "")),
        reverse=descending,
    )
    return summaries

@router.get("/api/portfolios/duplicates")
async def list_portfolio_duplicates() -> PortfoliosDuplicatesResponse:
    groups, total_portfolios = _group_duplicate_portfolios()
    return PortfoliosDuplicatesResponse(
        groups=groups,
        total_groups=len(groups),
        total_portfolios=total_portfolios,
    )

@router.post("/api/portfolios/deduplicate")
async def deduplicate_portfolios(
    payload: PortfoliosDeduplicateRequest | None = None,
) -> PortfoliosDeduplicateResponse:
    """Two-phase bulk delete of duplicate portfolios (dry-run + confirm).

    Phase 1 (default, ``dry_run=True``): returns ``candidate_ids`` — exactly
    the ids that would be deleted (every duplicate-group member except the
    kept newest entry) — plus per-candidate display info in ``items``. Nothing
    is deleted.

    Phase 2 (``dry_run=False``): requires ``ids``, the candidate id list from
    phase 1. Only submitted ids are deleted, and each id is re-checked against
    the criterion first: a portfolio that is no longer in a duplicate group,
    is now the kept newest entry, or no longer exists is reported per item
    with status ``skipped`` and a ``reason`` and is not deleted. If the
    re-check itself raises, that id is skipped with reason ``recheck_failed``
    and the rest of the request continues. ``kept_ids`` is the group snapshot
    taken when the request starts; the per-item reasons are authoritative. A
    phase-2 call without ``ids`` deletes nothing and returns HTTP 400.

    Deletion is journaled per item, so a failure in the middle leaves earlier
    items deleted; ``items`` reports every item (``deleted`` / ``skipped`` /
    ``failed``) and retrying with the same id list is safe (an id that is no
    longer a duplicate comes back as ``no_longer_duplicate``). Nothing outside
    the submitted list is ever touched.
    """
    request = payload or PortfoliosDeduplicateRequest()
    members = _duplicate_portfolio_members()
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
        return PortfoliosDeduplicateResponse(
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
    with _bulk_delete_recheck() as recheck:
        for raw_id in request.ids:
            portfolio_id = str(raw_id or "").strip()
            if not portfolio_id or portfolio_id in seen:
                continue
            seen.add(portfolio_id)
            try:
                member = _vh._current_duplicate_member(_duplicate_portfolio_members, portfolio_id)
            except Exception:
                # Fail closed for this id only: an unreadable re-check keeps it, and
                # the items already deleted stay reported.
                logger.exception(
                    "Portfolio duplicate re-check failed",
                    extra={"data": {"portfolio": _vh._log_safe(portfolio_id)}},
                )
                items.append(_vh._bulk_delete_skipped_item(portfolio_id, "recheck_failed"))
                skipped_ids.append(portfolio_id)
                continue
            if member is None:
                items.append(_vh._bulk_delete_skipped_item(portfolio_id, "no_longer_duplicate"))
                skipped_ids.append(portfolio_id)
                continue
            if member.get("is_kept"):
                items.append(_vh._bulk_delete_skipped_item(portfolio_id, "now_kept_entry"))
                skipped_ids.append(portfolio_id)
                continue
            try:
                result = _delete_portfolio_with_artifacts(portfolio_id)
            except Exception as exc:
                logger.exception(
                    "Portfolio bulk delete failed",
                    extra={"data": {"portfolio": _vh._log_safe(portfolio_id), "error": str(exc)}},
                )
                result = _vh._bulk_delete_failed_item(portfolio_id, exc)
            items.append(result)
            if result.get("status") == "deleted":
                recheck.forget(portfolio_id)
                deleted_ids.append(portfolio_id)
                affected_fingerprints.add(str(member.get("fingerprint") or ""))

    return PortfoliosDeduplicateResponse(
        dry_run=False,
        deleted_ids=deleted_ids,
        kept_ids=kept_ids,
        candidate_ids=[],
        skipped_ids=skipped_ids,
        groups_affected=len(affected_fingerprints),
        items=items,
    )

@router.post("/api/portfolios/remove-empty")
async def remove_empty_portfolios(
    payload: PortfoliosRemoveEmptyRequest | None = None,
) -> dict[str, Any]:
    """Two-phase bulk delete of portfolios without components (dry-run + confirm).

    Phase 1 (default, ``dry_run=True``): returns ``candidates`` (id, name,
    component count) and ``candidate_ids`` — exactly the portfolios that
    would be deleted. Nothing is deleted.

    Phase 2 (``dry_run=False``): requires ``ids``, the candidate id list from
    phase 1. Only submitted ids are deleted, and each id is re-checked against
    the no-components criterion first: a portfolio that gained components or
    no longer exists is reported per item with status ``skipped`` and a
    ``reason`` and is not deleted. A phase-2 call without ``ids`` deletes
    nothing and returns HTTP 400.

    Deletion is journaled per item, so a failure in the middle leaves earlier
    items deleted; ``items`` reports every item (``deleted`` / ``skipped`` /
    ``failed`` / ``cleanup_pending``) and retrying with the same id list is
    safe. Nothing outside the submitted list is ever touched.
    """
    request = payload or PortfoliosRemoveEmptyRequest()
    if request.dry_run:
        candidates = _empty_portfolio_candidates()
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
    with _bulk_delete_recheck() as recheck:
        for raw_id in request.ids:
            portfolio_id = str(raw_id or "").strip()
            if not portfolio_id or portfolio_id in seen:
                continue
            seen.add(portfolio_id)
            skip_reason = _empty_portfolio_skip_reason(portfolio_id)
            if skip_reason:
                items.append(_vh._bulk_delete_skipped_item(portfolio_id, skip_reason))
                skipped += 1
                continue
            try:
                result = _delete_portfolio_with_artifacts(portfolio_id)
            except Exception as exc:
                logger.exception(
                    "Portfolio bulk delete failed",
                    extra={"data": {"portfolio": _vh._log_safe(portfolio_id), "error": str(exc)}},
                )
                result = _vh._bulk_delete_failed_item(portfolio_id, exc)
            items.append(result)
            if result.get("status") == "deleted":
                recheck.forget(portfolio_id)
                deleted += 1
                removed_ids.append(portfolio_id)
            elif result.get("status") in {"failed", "cleanup_pending"}:
                failed += 1

    remaining = len(_vh._snapshot_portfolio_payloads())
    return {
        "dry_run": False,
        "deleted": deleted,
        "skipped": skipped,
        "failed": failed,
        "remaining": remaining,
        "removed_ids": removed_ids,
        "items": items,
    }

def _weighted_trade_value(value: Any, weight: float) -> float | None:
    if value is None:
        return None
    return round(_vh._safe_float(value, 0.0) * weight, 6)

def _loss_breaker_refusal(gated_ids: list[str], unreadable: dict[str, str]) -> str:
    """Error text for runs that cannot be combined because of ``rules.loss_breaker``."""
    parts = ["Cannot combine these backtests in one portfolio."]
    if gated_ids:
        names = ", ".join(f"'{backtest_id}'" for backtest_id in gated_ids)
        parts.append(
            f"{names} ran with rules.loss_breaker: such a run measures the breaker on "
            "its own curve against its full starting capital, so losses spread over "
            "the portfolio never trip it."
        )
    parts.extend(
        f"The rules stored for '{backtest_id}' cannot be read, so it may have used "
        f"rules.loss_breaker too ({reason})."
        for backtest_id, reason in unreadable.items()
    )
    parts.append("Use backtests without the rule, or a portfolio with one component.")
    return " ".join(parts)

def _build_portfolio_components_from_backtests(
    component_payloads: list[dict[str, Any]],
    *,
    account_capital: float,
    bar_paths: dict[str, ComponentPath | str] | None = None,
) -> tuple[list[dict[str, Any]], list[pd.Series], list[dict[str, Any]]]:
    """Load each component backtest and derive its returns, trades and stats.

    ``bar_paths`` receives each component's equity on its bars, or the reason
    why there is none.

    More than one component refuses runs that used ``rules.loss_breaker``: each
    gated only its own curve, never the combined account (#901).
    """
    gated_ids: list[str] = []
    unreadable_rules: dict[str, str] = {}
    component_returns: list[pd.Series] = []
    components: list[dict[str, Any]] = []
    all_trades_timed: list[dict[str, Any]] = []

    for component_payload in component_payloads:
        component_id = str(component_payload.get("component_id") or "").strip()
        strategy_name = str(component_payload.get("strategy_name") or "").strip()
        symbol = _vh._normalize_symbol_key(component_payload.get("symbol"))
        timeframe = _vh._normalize_timeframe_key(component_payload.get("timeframe"))
        weight = _vh._safe_float(component_payload.get("weight"), 1.0)
        risk_config = dict(component_payload.get("risk_config") or {})
        settings = dict(component_payload.get("settings") or {})
        backtest_id = str(component_payload.get("backtest_id") or "").strip()
        if not component_id or not strategy_name or not backtest_id:
            continue

        result = _vh._load_result(backtest_id)
        if result is None:
            raise HTTPException(status_code=404, detail=f"Backtest '{backtest_id}' not found")

        if len(component_payloads) > 1:
            try:
                used_loss_breaker = run_used_loss_breaker(result.meta.data)
            except ValueError as exc:
                unreadable_rules[backtest_id] = str(exc)
                continue
            if used_loss_breaker:
                if backtest_id not in gated_ids:
                    gated_ids.append(backtest_id)
                continue

        initial_capital = _vh._safe_float(result.meta.initial_capital, account_capital) or account_capital
        equity_curve = _vh._ensure_equity_curve(result, initial_capital=initial_capital)
        if len(equity_curve) < 1:
            continue

        equity_df = pd.DataFrame([point.to_dict() for point in equity_curve])
        if "time" not in equity_df.columns or "equity" not in equity_df.columns:
            continue
        equity_df["time"] = pd.to_datetime(equity_df["time"], utc=True, errors="coerce")
        equity_df["equity"] = pd.to_numeric(equity_df["equity"], errors="coerce")
        equity_df = equity_df.dropna(subset=["time", "equity"])
        if equity_df.empty:
            continue
        equity_df = equity_df.sort_values("time").drop_duplicates(subset=["time"], keep="last")
        equity_df.set_index("time", inplace=True)

        daily_equity = equity_df["equity"].resample("D").last().ffill()
        if daily_equity.empty:
            continue
        daily_returns = daily_equity.pct_change().replace([math.inf, -math.inf], pd.NA).fillna(0.0)
        weighted_returns = daily_returns * weight
        weighted_returns.name = component_id
        component_returns.append(weighted_returns)
        if bar_paths is not None:
            try:
                bar_paths[component_id] = component_path(
                    result,
                    equity_df["equity"],
                    daily_equity,
                    weight=weight,
                    initial_capital=initial_capital,
                    data_root=_vh.DATA_DIR,
                )
            except BarPathUnavailable as exc:
                bar_paths[component_id] = str(exc)
            except (ValueError, TypeError, KeyError, OSError) as exc:
                # A damaged dataset or an odd old trade must not block the portfolio.
                logger.warning("No bar equity for %s: %s", _vh._log_safe(backtest_id), exc)
                bar_paths[component_id] = (
                    f"its trades or price data cannot be read ({type(exc).__name__})"
                )

        component_equity = account_capital
        for component_return in weighted_returns:
            component_equity *= 1.0 + _vh._safe_float(component_return, 0.0)
        component_return_contribution = (component_equity - account_capital) / account_capital if account_capital else 0.0

        component_max_drawdown = abs(_vh._safe_float(result.stats.get("max_drawdown_pct"), 0.0)) * weight
        component_wins = 0
        component_trade_count = 0

        for trade in result.trades:
            viewer_trade = _vh.legacy_viewer._trade_to_viewer(trade)
            trade_payload: dict[str, Any] = dict(viewer_trade)
            trade_payload.update(
                {
                    "component_id": component_id,
                    "strategy_name": strategy_name,
                    "strategy": strategy_name,
                    "symbol": symbol or _vh._normalize_symbol_key(viewer_trade.get("symbol")),
                    "timeframe": timeframe,
                    "backtest_id": backtest_id,
                    "pnl": round(_vh._safe_float(viewer_trade.get("pnl"), 0.0) * weight, 6),
                    "net_pnl": _weighted_trade_value(viewer_trade.get("net_pnl"), weight),
                    "gross_pnl": _weighted_trade_value(viewer_trade.get("gross_pnl"), weight),
                    "fees": _weighted_trade_value(viewer_trade.get("fees"), weight),
                }
            )
            trade_payload["time"] = _vh._component_trade_time(trade_payload)
            trade_id = f"{component_id}-{trade_payload.get('nr')}"
            trade_payload["id"] = trade_id
            if _vh._safe_float(trade_payload.get("pnl"), 0.0) > 0:
                component_wins += 1
            component_trade_count += 1
            all_trades_timed.append(trade_payload)

        component_win_rate = (component_wins / component_trade_count * 100.0) if component_trade_count else 0.0
        components.append(
            {
                "component_id": component_id,
                "strategy_name": strategy_name,
                "symbol": symbol,
                "timeframe": timeframe,
                "weight": weight,
                "risk_config": risk_config,
                "settings": settings,
                "backtest_id": backtest_id,
                "return_contribution": component_return_contribution,
                "drawdown_contribution": component_max_drawdown,
                "trade_count": component_trade_count,
                "win_rate": component_win_rate,
                "wins": component_wins,
                "legacy_risk_per_trade_pct": _vh._safe_float(
                    component_payload.get("legacy_risk_per_trade_pct"),
                    weight,
                ),
                "legacy_max_positions": int(
                    _vh._safe_float(
                        component_payload.get("legacy_max_positions"),
                        _vh._safe_float(risk_config.get("max_positions"), 99),
                    )
                ),
            }
        )
    if gated_ids or unreadable_rules:
        raise HTTPException(
            status_code=400, detail=_loss_breaker_refusal(gated_ids, unreadable_rules)
        )
    return components, component_returns, all_trades_timed

def _component_correlations_to_portfolio(
    component_returns: list[pd.Series],
) -> dict[str, float | None]:
    """Correlation of each component's daily returns to the combined portfolio.

    Built from the same weighted daily return streams the combined equity sums,
    so it reflects each component's volatility (the pairwise
    ``correlation_matrix`` alone cannot). A stream without variance has an
    undefined correlation and maps to ``None``, never to ``0``.

    Streams are aligned the way the combined equity is (``fillna(0.0)``): a
    component without a bar on a day contributes a 0 return to the portfolio
    that day, so its correlation is taken against that same stream rather
    than over the overlap only.
    """
    if not component_returns:
        return {}
    combined_df = pd.concat(component_returns, axis=1).fillna(0.0)
    portfolio_returns = combined_df.sum(axis=1)
    correlations: dict[str, float | None] = {}
    for column in combined_df.columns:
        value = combined_df[column].corr(portfolio_returns)
        correlations[str(column)] = (
            round(float(value), 4) if value is not None and math.isfinite(float(value)) else None
        )
    return correlations


# Shared with the read path (``_normalize_portfolio_payload``), which applies
# them to portfolios stored before the combined stats came from the trades.
_portfolio_trade_win_rate = _vh._portfolio_trade_win_rate
_portfolio_trade_profit_factor = _vh._portfolio_trade_profit_factor


def _portfolio_combined_metrics(
    component_returns: list[pd.Series],
    *,
    account_capital: float,
    now: datetime,
) -> tuple[dict[str, Any], list[_vh.legacy_viewer.EquityPoint], dict[str, Any]]:
    """Combine component return streams into portfolio metrics and equity curve."""
    if component_returns:
        combined_df = pd.concat(component_returns, axis=1).fillna(0.0)
        portfolio_daily_returns = combined_df.sum(axis=1)
        if len(combined_df.columns) > 1:
            correlation_matrix = combined_df.corr().round(4).fillna(0.0).to_dict()
        else:
            first = combined_df.columns[0]
            correlation_matrix = {first: {first: 1.0}}

        current_equity = account_capital
        combined_equity_points: list[_vh.legacy_viewer.EquityPoint] = []
        for timestamp, daily_return in portfolio_daily_returns.items():
            current_equity *= 1.0 + _vh._safe_float(daily_return, 0.0)
            combined_equity_points.append(
                _vh.legacy_viewer.EquityPoint(time=pd.Timestamp(timestamp).isoformat(), equity=current_equity)
            )

        stats_result = _vh.legacy_viewer.compute_stats(
            trades=[],
            initial_capital=account_capital,
            equity_curve=combined_equity_points,
        )
    else:
        correlation_matrix = {}
        combined_equity_points = [
            _vh.legacy_viewer.EquityPoint(time=now.isoformat(), equity=account_capital)
        ]
        stats_result = {
            "sharpe_ratio": 0.0,
            "sortino_ratio": 0.0,
            "cagr": 0.0,
            "max_drawdown_pct": 0.0,
            "total_pnl": 0.0,
            "win_rate": 0.0,
            "profit_factor": 0.0,
            "calmar_ratio": 0.0,
            "total_return": 0.0,
            "max_drawdown_duration": 0,
            "psr": None,
            "p_value": None,
        }

    return correlation_matrix, combined_equity_points, stats_result


def _apply_bar_drawdown(
    stats_result: dict[str, Any],
    bar_paths: dict[str, ComponentPath | str],
    *,
    account_capital: float,
) -> dict[str, Any]:
    """Replace the daily drawdown by the one on bars; returns what it is based on.

    All components or none: with one of them on daily closes, a loss of the
    others inside a day would be shown without the gain that offset it.
    """
    daily = _vh.resolve_defined_stat(stats_result, "max_drawdown_pct", None)
    reasons = {key: path for key, path in bar_paths.items() if isinstance(path, str)}
    paths = [path for path in bar_paths.values() if isinstance(path, ComponentPath)]
    if reasons or not paths or daily is None:
        return {"basis": BASIS_DAILY, "reasons": reasons}
    drawdown = portfolio_max_drawdown(paths, account_capital)
    stats_result["max_drawdown_pct"] = drawdown
    cagr = _vh.resolve_defined_stat(stats_result, "cagr", None)
    if cagr is not None:
        stats_result["calmar_ratio"] = runner_stats._safe_calmar_ratio(float(cagr), drawdown)
    return {"basis": BASIS_BARS, "reasons": {}, "daily_max_drawdown": daily}


_PORTFOLIO_NOT_FOUND_DETAIL = "Portfolio not found"

@router.post(
    "/api/portfolios",
    status_code=201,
    responses={
        400: {
            "description": (
                "Invalid account_capital, no valid components, or several components "
                "of which one ran with rules.loss_breaker"
            )
        },
        500: {"description": "Failed to resolve the portfolio output path"},
    },
)
async def create_portfolio(payload: CreatePortfolioRequest) -> dict[str, Any]:
    name = str(payload.name or "Untitled").strip() or "Untitled"
    account_capital = float(payload.account_capital or 100000.0)
    if not math.isfinite(account_capital) or account_capital <= 0:
        raise HTTPException(status_code=400, detail="account_capital must be positive")

    component_payloads = _resolve_component_payloads(payload)
    allows_empty_portfolio = len(component_payloads) == 0

    component_returns: list[pd.Series] = []
    components: list[dict[str, Any]] = []
    all_trades_timed: list[dict[str, Any]] = []

    bar_paths: dict[str, ComponentPath | str] = {}
    # In a thread: rebuilding the components' equity reads their price data.
    components, component_returns, all_trades_timed = await asyncio.to_thread(
        _build_portfolio_components_from_backtests,
        component_payloads,
        account_capital=account_capital,
        bar_paths=bar_paths,
    )

    if not component_returns and not allows_empty_portfolio:
        raise HTTPException(status_code=400, detail="No valid components found")

    now = datetime.now(timezone.utc)
    correlation_matrix, combined_equity_points, stats_result = _portfolio_combined_metrics(
        component_returns,
        account_capital=account_capital,
        now=now,
    )
    drawdown_basis = await asyncio.to_thread(
        _apply_bar_drawdown,
        stats_result,
        bar_paths,
        account_capital=account_capital,
    )

    correlations_to_portfolio = _component_correlations_to_portfolio(component_returns)
    for component in components:
        component["correlation_to_portfolio"] = correlations_to_portfolio.get(
            str(component.get("component_id") or "")
        )
    trade_win_rate = _portfolio_trade_win_rate(all_trades_timed)

    portfolio_id = _portfolio_identifier(name, now=now)
    # Resolve and containment-check the output path before any DB write, so
    # an id that cannot map inside PORTFOLIOS_DIR fails before half-applying
    # (same ordering as rename_portfolio). The explicit parent check keeps
    # the sanitiser visible at the write sink for static analysis.
    portfolios_base = _vh.PORTFOLIOS_DIR.resolve()
    output_path = _vh._contained_asset_path(_vh.PORTFOLIOS_DIR, portfolio_id, ".json")
    if output_path is None or output_path.parent != portfolios_base:
        raise HTTPException(status_code=500, detail="Failed to resolve portfolio path")
    all_trades_timed.sort(key=_vh._component_trade_time)

    portfolio = {
        "id": portfolio_id,
        "name": name,
        "created_at": now.isoformat(),
        "account_capital": account_capital,
        "components": components,
        "combined_stats": _vh.legacy_viewer.PortfolioStats(
            # resolve_defined_stat, not .get(key, 0): compute_stats omits a metric
            # it could not compute and names it in undefined_metrics, so a plain 0
            # default reports "measured as zero" for a number that was never
            # measured. psr below already worked this way; the rest did not.
            sharpe=_vh.resolve_defined_stat(stats_result, "sharpe_ratio", 0),
            sortino=_vh.resolve_defined_stat(stats_result, "sortino_ratio", 0),
            cagr=_vh.resolve_defined_stat(stats_result, "cagr", 0),
            max_drawdown=_vh.resolve_defined_stat(stats_result, "max_drawdown_pct", 0),
            net_profit=stats_result.get("total_pnl", 0),
            win_rate=(
                trade_win_rate if trade_win_rate is not None else stats_result.get("win_rate", 0)
            ),
            profit_factor=_portfolio_trade_profit_factor(all_trades_timed),
            calmar=_vh.resolve_defined_stat(stats_result, "calmar_ratio", 0),
            total_return=stats_result.get("total_return", 0),
            max_drawdown_duration=stats_result.get("max_drawdown_duration", 0),
            psr=stats_result.get("psr"),
            p_value=_vh.resolve_defined_stat(stats_result, "p_value", None),
            correlation_matrix=correlation_matrix,
            extras={DRAWDOWN_BASIS_KEY: drawdown_basis},
        ).to_dict(),
        "combined_equity": [point.to_dict() for point in combined_equity_points],
        "trades": all_trades_timed,
    }

    normalized_portfolio = _vh._normalize_portfolio_payload(portfolio)
    db_components: list[_vh.PortfolioComponentModel] = []
    for component in normalized_portfolio.get("components", []):
        if not isinstance(component, dict):
            continue
        component_model = _vh.PortfolioComponentModel(
            strategy_name=str(component.get("strategy_name") or ""),
            symbol=str(component.get("symbol") or ""),
            timeframe=str(component.get("timeframe") or "1h"),
            weight=_vh._safe_float(component.get("weight"), 1.0),
            risk_config=dict(component.get("risk_config") or {}),
            settings={
                **dict(component.get("settings") or {}),
                "component_id": str(component.get("component_id") or ""),
                "legacy_risk_per_trade_pct": _vh._safe_float(component.get("legacy_risk_per_trade_pct"), 1.0),
                "legacy_max_positions": int(_vh._safe_float(component.get("legacy_max_positions"), 99)),
                "return_contribution": _vh._safe_float(component.get("return_contribution"), 0.0),
                "return_contribution_pct": _vh._safe_float(component.get("return_contribution_pct"), 0.0),
                "drawdown_contribution": _vh._safe_float(component.get("drawdown_contribution"), 0.0),
                "drawdown_contribution_pct": _vh._safe_float(component.get("drawdown_contribution_pct"), 0.0),
                "trade_count": int(_vh._safe_float(component.get("trade_count"), 0)),
                "win_rate": _vh._safe_float(component.get("win_rate"), 0.0),
                "wins": int(_vh._safe_float(component.get("wins"), 0)),
                "correlation_to_portfolio": component.get("correlation_to_portfolio"),
            },
            backtest_id=str(component.get("backtest_id") or "") or None,
        )
        db_components.append(component_model)

    save_portfolio_record(
        portfolio=PortfolioModel(
            id=str(normalized_portfolio.get("id") or portfolio_id),
            name=str(normalized_portfolio.get("name") or name),
            created_at=str(normalized_portfolio.get("created_at") or now.isoformat()),
            account_capital=_vh._safe_float(normalized_portfolio.get("account_capital"), account_capital),
            components=db_components,
            combined_stats=dict(normalized_portfolio.get("combined_stats") or {}),
            combined_equity=list(normalized_portfolio.get("combined_equity") or []),
            strategy_contributions=list(normalized_portfolio.get("strategy_contributions") or []),
            component_contributions=list(normalized_portfolio.get("component_contributions") or []),
            trades=list(normalized_portfolio.get("trades") or []),
        )
    )

    _vh.PORTFOLIOS_DIR.mkdir(parents=True, exist_ok=True)
    output_path.write_text(json.dumps(normalized_portfolio, indent=2), encoding="utf-8")
    _upsert_portfolio_meta_cache_from_payload(normalized_portfolio)
    return normalized_portfolio

def _load_portfolio_payload(portfolio_id: str) -> dict[str, Any]:
    path = _vh._contained_asset_path(_vh.PORTFOLIOS_DIR, portfolio_id, ".json")
    if path is not None and path.exists():
        return _vh._normalize_portfolio_payload(json.loads(path.read_text(encoding="utf-8")))

    record = load_portfolio_record(portfolio_id)
    if record is None:
        raise HTTPException(status_code=404, detail=_PORTFOLIO_NOT_FOUND_DETAIL)
    return _portfolio_record_to_payload(record)

@router.post("/api/portfolios/delete-bulk")
async def delete_portfolios_bulk(payload: PortfoliosBulkDeleteRequest) -> dict[str, Any]:
    deleted = 0
    seen: set[str] = set()
    items: list[dict[str, Any]] = []
    for raw_id in payload.ids:
        portfolio_id = str(raw_id or "").strip()
        if not portfolio_id or portfolio_id in seen:
            continue
        seen.add(portfolio_id)
        result = _delete_portfolio_with_artifacts(portfolio_id)
        items.append(result)
        if result.get("status") == "deleted":
            deleted += 1
    return {"deleted": deleted, "items": items}

@router.get(
    "/api/portfolios/{portfolio_id}",
    responses={404: {"description": _PORTFOLIO_NOT_FOUND_DETAIL}},
)
async def get_portfolio(portfolio_id: str) -> dict[str, Any]:
    payload = _load_portfolio_payload(portfolio_id)
    payload["combined_stats"] = _vh.legacy_viewer.PortfolioStats.from_dict(
        payload.get("combined_stats", {})
    ).to_dict()
    return payload

def _existing_portfolio_json_path(portfolio_id: str) -> Path | None:
    """The on-disk ``{id}.json`` for an already-validated portfolio id.

    The target is found by enumerating ``PORTFOLIOS_DIR`` and matching the
    file stem, so the returned ``Path`` is a directory-listing fact rather
    than a join of client-supplied input — the write sink never receives a
    tainted path (SonarCloud pythonsecurity:S2083). Symlinked entries are
    skipped: the read side (``_contained_asset_path``) already refuses them,
    so a symlink must not become writable through the rename path.
    """
    base = _vh.PORTFOLIOS_DIR.resolve()
    for path in _vh.PORTFOLIOS_DIR.glob(_vh.JSON_FILE_GLOB):
        if path.stem != portfolio_id or path.is_symlink():
            continue
        resolved = path.resolve()
        if resolved.parent == base:
            return resolved
    return None

def _write_portfolio_json_atomically(output_path: Path, payload: dict[str, Any]) -> None:
    """Serialise ``payload`` onto ``output_path`` without a torn write.

    ``json.dump`` used to run before the file was opened on main, so a
    non-serialisable value left the original intact; streaming into
    ``open("w")`` truncates first and a mid-dump ``TypeError`` leaves a
    permanently unreadable portfolio JSON (``_load_portfolio_payload`` has
    no DB fallback once the file is corrupt). The document is serialised
    into a temp file in the same directory and ``os.replace``d, so readers
    see the old file or the new one, never a fragment. The temp file is
    unlinked on any failure. ``output_path`` is the directory-enumerated
    handle from ``_existing_portfolio_json_path``, never a join of client
    input (SonarCloud pythonsecurity:S2083).
    """
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=output_path.parent,
            prefix=f".{output_path.name}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            tmp_path = Path(handle.name)
            json.dump(payload, handle, indent=2)
        os.replace(tmp_path, output_path)
        tmp_path = None
    finally:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)

@router.patch(
    "/api/portfolios/{portfolio_id}",
    responses={
        400: {"description": "Portfolio name cannot be empty"},
        404: {"description": _PORTFOLIO_NOT_FOUND_DETAIL},
        500: {"description": "Portfolio rename failed"},
    },
)
async def rename_portfolio(portfolio_id: str, payload: _vh.NameUpdateRequest) -> dict[str, Any]:
    updated_name = str(payload.name or "").strip()
    if not updated_name:
        raise HTTPException(status_code=400, detail="Portfolio name cannot be empty")

    portfolio_payload = _load_portfolio_payload(portfolio_id)
    portfolio_payload["name"] = updated_name
    normalized_portfolio = _vh._normalize_portfolio_payload(portfolio_payload)
    normalized_portfolio["name"] = updated_name

    # Resolve the write target by enumerating PORTFOLIOS_DIR instead of
    # joining the client-supplied id, so the Path handed to write_text is a
    # filesystem fact, not a tainted join. The safe-id guard keeps the same
    # fail-closed ordering as create_portfolio: an id that cannot name a
    # file inside PORTFOLIOS_DIR 404s before the DB write. A portfolio that
    # exists only as a DB record has no JSON to update — the record save
    # below already persists the rename, so the file write is skipped
    # rather than 404ing a rename that succeeded.
    safe_id = _vh._safe_asset_id(portfolio_id)
    if not safe_id:
        raise HTTPException(status_code=404, detail=_PORTFOLIO_NOT_FOUND_DETAIL)
    output_path = _existing_portfolio_json_path(safe_id)

    try:
        save_portfolio_record(_portfolio_payload_to_model(normalized_portfolio))
        _vh.PORTFOLIOS_DIR.mkdir(parents=True, exist_ok=True)
        if output_path is not None:
            # Off the event loop: the serialise-and-swap is synchronous file
            # I/O (SonarCloud pythonsecurity:S7493), and the temp-file +
            # os.replace inside keeps the write atomic and the sink
            # enumerated rather than client-derived (S2083).
            await asyncio.to_thread(
                _write_portfolio_json_atomically, output_path, normalized_portfolio
            )
    except Exception as exc:
        logger.exception(
            "Failed to rename portfolio",
            extra={"data": {"portfolio": _vh._log_safe(portfolio_id), "error": str(exc)}},
        )
        raise HTTPException(status_code=500, detail=_vh._internal_error_detail(exc, "portfolio rename")) from exc

    _upsert_portfolio_meta_cache_from_payload(normalized_portfolio)
    return {"id": portfolio_id, "name": updated_name, "status": "updated"}

@router.put(
    "/api/portfolios/{portfolio_id}/name",
    responses={
        400: {"description": "Portfolio name cannot be empty"},
        404: {"description": _PORTFOLIO_NOT_FOUND_DETAIL},
        500: {"description": "Portfolio rename failed"},
    },
)
async def rename_portfolio_name(portfolio_id: str, payload: _vh.NameUpdateRequest) -> dict[str, Any]:
    return await rename_portfolio(portfolio_id, payload)

@router.get(
    "/api/portfolios/{portfolio_id}/contributions",
    responses={404: {"description": _PORTFOLIO_NOT_FOUND_DETAIL}},
)
async def get_portfolio_contributions(
    portfolio_id: str,
    group_by: str = Query(default="component"),
) -> list[dict[str, Any]]:
    portfolio = _load_portfolio_payload(portfolio_id)
    return _vh._compute_portfolio_contributions(portfolio=portfolio, group_by=group_by)

@router.get(
    "/api/portfolios/{portfolio_id}/trades",
    responses={404: {"description": _PORTFOLIO_NOT_FOUND_DETAIL}},
)
async def get_portfolio_trades(
    portfolio_id: str,
    strategy: str = Query(default=""),
    symbol: str = Query(default=""),
    timeframe: str = Query(default=""),
) -> list[dict[str, Any]]:
    portfolio = _load_portfolio_payload(portfolio_id)
    return _portfolio_trades_filtered(
        portfolio=portfolio,
        strategy=strategy,
        symbol=symbol,
        timeframe=timeframe,
    )

@router.delete(
    "/api/portfolios/{portfolio_id}",
    responses={
        404: {"description": _PORTFOLIO_NOT_FOUND_DETAIL},
        500: {"description": "Portfolio deletion failed"},
        503: {"description": "Portfolio deletion is pending cleanup"},
    },
)
async def delete_portfolio(portfolio_id: str) -> dict[str, Any]:
    result = _delete_portfolio_with_artifacts(portfolio_id)
    if result.get("status") == "not_found":
        raise HTTPException(status_code=404, detail=_PORTFOLIO_NOT_FOUND_DETAIL)
    if result.get("status") == "cleanup_pending":
        raise HTTPException(
            status_code=503,
            detail={"error": "Portfolio deletion is pending cleanup", "result": result},
        )
    if result.get("status") != "deleted":
        raise HTTPException(
            status_code=500,
            detail={"error": "Portfolio deletion failed", "result": result},
        )
    return result

