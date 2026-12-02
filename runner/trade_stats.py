"""Stats computed from a normalised closed-trade list (#476).

Both sides of an MT5-vs-native parity run reduce to the same artefact — one
row per closed trade — before statistics are compared:

- native: ``trades.parquet`` written by ``runner.job`` (#541),
- MT5: the ``TradeExport.mqh`` deals CSV read by
  ``tools.mt5_ci.read_trade_export``.

:func:`compute_trade_list_stats` is the single definition both sides use, so
a stats difference can only come from the trades themselves. It routes through
``runner.stats.compute_stats`` — the same code the native engine's
``stats.json`` is built with — on a **realized-exit equity curve** rebuilt
from the trade list (initial capital plus cumulative net PnL booked at each
position's last exit, calendar-filled to the production daily shape). That is
the identical curve shape ``validation.statistics.cross_platform`` already
uses for MT5 parity Sharpes; the mark-to-market curve only exists on the
native side and cannot be reproduced from closed trades, so it is not the
parity basis.

The trade-list schema is the ``trades.parquet`` column set: ``trade_id``,
``symbol``, ``direction`` (``LONG``/``SHORT``), ``entry_time``,
``entry_price``, ``quantity``, ``exit_time``, ``exit_price``, ``exit_count``,
``pnl`` (gross), ``net_pnl``, ``fees``, ``exit_reason``, ``holding_bars``.
Only ``direction``, ``entry_time``, ``exit_time``, ``entry_price``,
``exit_price``, ``quantity`` and ``pnl`` are required; the rest default.
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Mapping
from datetime import datetime, timedelta, timezone
from typing import Any, TypeAlias

import pandas as pd

from runner.stats import DEFAULT_RISK_FREE_RATE, _net_trade_pnl, compute_stats
from shared.models import EquityPoint, Trade, TradeExit

#: ~100 years of daily equity points is already degenerate for a parity
#: curve; anything longer means a corrupt timestamp, not a real strategy.
#: Same bound as ``validation.statistics.cross_platform``.
_MAX_PARITY_CURVE_DAYS = 366 * 100

TradeListInput: TypeAlias = (
    list[Trade] | pd.DataFrame | Iterable[Mapping[str, Any]]
)

_DIRECTION_ALIASES = {
    "LONG": "LONG",
    "BUY": "LONG",
    "SHORT": "SHORT",
    "SELL": "SHORT",
}


def _iso_utc(value: Any, *, field_name: str, index: int) -> str:
    """Normalise one timestamp to an ISO-8601 UTC string for ``Trade``."""
    ts = pd.to_datetime(value, utc=True, errors="coerce")
    if pd.isna(ts):
        raise ValueError(f"trade row {index}: {field_name} is not a timestamp: {value!r}")
    return pd.Timestamp(ts).isoformat()


def _finite_float(value: Any, *, field_name: str, index: int) -> float:
    if value is None or (isinstance(value, float) and math.isnan(value)):
        raise ValueError(f"trade row {index}: {field_name} is missing")
    number = float(value)
    if not math.isfinite(number):
        raise ValueError(f"trade row {index}: {field_name} is not finite: {value!r}")
    return number


def _opt_float(row: Mapping[str, Any], key: str) -> float | None:
    value = row.get(key)
    if value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def trades_from_rows(rows: TradeListInput) -> list[Trade]:
    """Normalise trade-list rows into ``shared.models.Trade`` objects.

    Accepts an iterable of mappings (parquet ``to_dict("records")`` output,
    CSV reader rows), a ``pd.DataFrame``, or an already-normalised
    ``list[Trade]`` (returned unchanged). Each row becomes one ``Trade`` with
    a single aggregate ``TradeExit`` — partial exits are already collapsed by
    the schema, matching ``runner.job._trades_frame``.
    """
    if isinstance(rows, pd.DataFrame):
        records: Iterable[Mapping[str, Any]] = rows.to_dict("records")
    else:
        items = list(rows)
        if items and all(isinstance(item, Trade) for item in items):
            return items
        records = items

    trades: list[Trade] = []
    for index, row in enumerate(records):
        direction = _DIRECTION_ALIASES.get(str(row.get("direction", "")).strip().upper())
        if direction is None:
            raise ValueError(
                f"trade row {index}: direction must be LONG or SHORT, "
                f"got {row.get('direction')!r}"
            )
        pnl = _finite_float(row.get("pnl"), field_name="pnl", index=index)
        fees = _opt_float(row, "fees")
        net_pnl = _opt_float(row, "net_pnl")
        exit_reason = row.get("exit_reason")
        holding = row.get("holding_bars")
        trade_id = row.get("trade_id")
        trades.append(
            Trade(
                id=int(trade_id) if trade_id is not None else index,
                symbol=str(row.get("symbol") or ""),
                direction=direction,
                entry_time=_iso_utc(row.get("entry_time"), field_name="entry_time", index=index),
                entry_price=_finite_float(
                    row.get("entry_price"), field_name="entry_price", index=index
                ),
                quantity=_finite_float(row.get("quantity"), field_name="quantity", index=index),
                exits=[
                    TradeExit(
                        time=_iso_utc(row.get("exit_time"), field_name="exit_time", index=index),
                        price=_finite_float(
                            row.get("exit_price"), field_name="exit_price", index=index
                        ),
                        quantity=_finite_float(
                            row.get("quantity"), field_name="quantity", index=index
                        ),
                        pnl=net_pnl if net_pnl is not None else pnl - (fees or 0.0),
                        reason=str(exit_reason) if exit_reason else None,
                    )
                ],
                pnl=pnl,
                fees=fees,
                net_pnl=net_pnl,
                exit_reason=str(exit_reason) if exit_reason else None,
                holding_bars=int(holding) if holding is not None else None,
            )
        )
    return trades


def realized_exit_equity_curve(
    trades: list[Trade], initial_capital: float
) -> list[EquityPoint] | None:
    """Rebuild the realized-exit equity curve a trade list supports.

    Initial capital plus cumulative net PnL booked at each position's last
    exit, calendar-filled to the production ``attach_daily_equity`` shape —
    one point per calendar day, flat between exits — because that is the
    curve shape ``compute_stats`` annualises. This is the same construction
    ``validation.statistics.cross_platform`` applies to both sides of an MT5
    parity check; identical trade lists give identical curves.

    Fails closed (``None``) when the trade list cannot support the curve:
    fewer than two exits, an unparseable exit timestamp, or a non-finite PnL
    — a silently thinned curve would compare a different strategy.
    """
    exits: list[tuple[pd.Timestamp, float]] = []
    for trade in trades:
        if not trade.exits:
            continue
        exit_ts = pd.to_datetime(str(trade.exits[-1].time), utc=True, errors="coerce")
        if pd.isna(exit_ts):
            return None
        pnl = _net_trade_pnl(trade)
        if not math.isfinite(pnl):
            return None
        exits.append((pd.Timestamp(exit_ts), pnl))
    if len(exits) < 2:
        return None
    exits.sort(key=lambda item: item[0])

    start_candidates = []
    for trade in trades:
        entry_ts = pd.to_datetime(str(trade.entry_time), utc=True, errors="coerce")
        if not pd.isna(entry_ts):
            start_candidates.append(pd.Timestamp(entry_ts))
    start = min(start_candidates) if start_candidates else exits[0][0]

    pnl_by_day: dict[Any, float] = {}
    for exit_ts, pnl in exits:
        day = exit_ts.date()
        pnl_by_day[day] = pnl_by_day.get(day, 0.0) + pnl

    points = [EquityPoint(time=start.isoformat(), equity=float(initial_capital))]
    equity = float(initial_capital)
    day = start.date()
    last_day = exits[-1][0].date()
    if (last_day - day).days > _MAX_PARITY_CURVE_DAYS:
        return None
    while day <= last_day:
        equity += pnl_by_day.get(day, 0.0)
        # End-of-day stamp: always after the day's own timestamps, so the
        # daily resample in compute_stats books that day's exits on that day.
        points.append(
            EquityPoint(
                time=datetime.combine(day, datetime.max.time(), tzinfo=timezone.utc).isoformat(),
                equity=equity,
            )
        )
        day += timedelta(days=1)
    return points


def compute_trade_list_stats(
    trades: TradeListInput,
    *,
    initial_capital: float = 100_000.0,
    symbols: list[str] | tuple[str, ...] | None = None,
    data_source: str | None = None,
    asset_class: str | None = None,
    data_dir: str | None = None,
    risk_free_rate: float = DEFAULT_RISK_FREE_RATE,
) -> dict[str, Any]:
    """Canonical stats for a normalised trade list — the shared definition
    both sides of a parity run use (#476).

    Trade-derived metrics (counts, win rate, profit factor, PnL, consecutive
    runs, realized drawdown) come from the trades themselves; curve-derived
    metrics (Sharpe, Sortino, Calmar, CAGR, total return, drawdown) come from
    the realized-exit equity curve, so they are comparable across engines that
    never share a mark-to-market curve. ``symbols``/``data_source``/
    ``asset_class``/``data_dir`` are the venue context ``compute_stats`` uses
    to pick the trading-day calendar and annualisation convention — pass the
    same values for both sides of a comparison.
    """
    trade_list = trades_from_rows(trades)
    curve = (
        realized_exit_equity_curve(trade_list, float(initial_capital))
        if trade_list
        else None
    )
    return compute_stats(
        trade_list,
        initial_capital=float(initial_capital),
        equity_curve=curve,
        risk_free_rate=risk_free_rate,
        symbols=list(symbols) if symbols else None,
        data_source=data_source,
        asset_class=asset_class,
        data_dir=data_dir,
    )
