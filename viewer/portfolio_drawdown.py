"""Max drawdown of a combined portfolio on the bars of its components.

A portfolio combines daily returns, so its stored equity has one point per day
and hides a loss that recovers before the day closes. Here the path inside each
day is rebuilt from the components' trades and OHLCV data, used for the
drawdown, and dropped again.

Runs saved before the equity was marked to market (#196) have a second gap:
their curve moves only when a trade closes. For them the daily closes are
rebuilt too, so that the drawdown includes open positions. Only the drawdown
uses these; the portfolio's stored curve and its other figures do not.

Inside a day the portfolio follows the rule of the daily one: it starts the day
at the previous close and moves by the weighted sum of the components' moves
since *their* previous close.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from runner.engines.mtm_equity import (
    BASIS_MARK_TO_MARKET,
    EQUITY_CURVE_BASIS_KEY,
    closes_from_frame,
    mark_to_market_path,
)
from shared import ohlcv_store
from shared.models import BacktestResult

#: ``combined_stats`` key saying what the portfolio's max drawdown was measured on.
DRAWDOWN_BASIS_KEY = "max_drawdown_basis"
BASIS_BARS = "bars"
BASIS_DAILY = "daily"

_DAY = pd.Timedelta(days=1)
_BAR_UNITS = {"m": "min", "h": "h", "d": "D", "w": "W"}
#: A rebuilt day close may differ from the stored one by a cent, or by this
#: share of the equity. More means that the prices or trades are not the ones
#: the backtest ran on.
_CLOSE_TOLERANCE = 1e-5
#: How far a fill may lie outside its bar (slippage) before the price data
#: count as different from the run's, for example adjusted for a split since.
_FILL_TOLERANCE = 0.01


class BarPathUnavailable(Exception):
    """A component's path inside the days cannot be established; says why."""


@dataclass(frozen=True)
class ComponentPath:
    """Equity of one component on its bars, next to the daily closes."""

    weight: float
    #: One value per calendar day at midnight UTC.
    daily: pd.Series
    #: Equity before the first day.
    start: float
    #: Equity by bar time; the bar closes ``bar`` later.
    bars: pd.Series
    bar: pd.Timedelta


def component_path(
    result: BacktestResult,
    curve: pd.Series,
    daily: pd.Series,
    *,
    weight: float,
    initial_capital: float,
    data_root: Path,
) -> ComponentPath:
    """Path of one component; raises :class:`BarPathUnavailable` with the reason.

    ``curve`` is the stored equity by time and ``daily`` its daily closes.
    """
    timeframe, bar = _bar_length(result)
    data = result.meta.data or {}
    marked = data.get(EQUITY_CURVE_BASIS_KEY) == BASIS_MARK_TO_MARKET
    has_bars = len(curve) > curve.index.normalize().nunique() + 2
    if marked and (has_bars or bar >= _DAY):
        bars, start = curve, float(curve.iloc[0])
    else:
        start = initial_capital
        bars = _rebuilt_bars(result, timeframe, initial_capital, data_root)
        by_day = bars.groupby(bars.index.normalize()).last()
        # Before the first bar the account is untouched.
        rebuilt = by_day.reindex(daily.index, method="ffill").fillna(initial_capital)
        _check_closes(rebuilt, daily, None if marked else _days_with_open_trades(result))
        daily = rebuilt
        bars = bars[(bars.index >= daily.index[0]) & (bars.index < daily.index[-1] + _DAY)]
    return ComponentPath(weight=weight, daily=daily, start=start, bars=bars, bar=bar)


def portfolio_max_drawdown(paths: Sequence[ComponentPath], account_capital: float) -> float:
    """Max drawdown of the weighted sum of ``paths`` as a negative fraction."""
    # Combined as the portfolio's stored curve is, except for a component's first
    # day: that curve leaves its move out, which would hide a loss on it.
    returns = pd.concat(
        [path.weight * (path.daily / _previous_closes(path) - 1.0) for path in paths], axis=1
    )
    returns = returns.replace([np.inf, -np.inf], np.nan).fillna(0.0).sum(axis=1)
    closes = account_capital * (1.0 + returns).cumprod()

    moves = [_moves_since_previous_close(path, closes.index) for path in paths]
    times = moves[0].index
    for move in moves[1:]:
        times = times.union(move.index)
    total = np.zeros(len(times))
    for move in moves:
        total += move.reindex(times, method="ffill").to_numpy(dtype=float)
    opening = closes.shift(1).fillna(account_capital)
    inside = opening.reindex(times.normalize()).to_numpy(dtype=float) * (1.0 + total)
    ends = closes.index + _DAY - pd.Timedelta(microseconds=1)
    path = pd.concat([pd.Series(inside, index=times), pd.Series(closes.to_numpy(), index=ends)])
    equity = path.sort_index(kind="stable").to_numpy(dtype=float)
    peak = np.maximum.accumulate(equity)
    return float(np.min(equity / peak - 1.0))


def _previous_closes(path: ComponentPath) -> pd.Series:
    return path.daily.shift(1, fill_value=path.start)


def _moves_since_previous_close(path: ComponentPath, days: pd.DatetimeIndex) -> pd.Series:
    """Weighted move since the previous daily close, by the time it was known."""
    day = path.bars.index.normalize()
    base = _previous_closes(path).reindex(day).to_numpy(dtype=float)
    with np.errstate(divide="ignore", invalid="ignore"):
        move = path.weight * (path.bars.to_numpy(dtype=float) / base - 1.0)
    move = np.where(np.isfinite(move), move, 0.0)
    # A bar is stamped with its start, its close is known at its end.
    # It counts for the day of that stamp, also for a weekly bar, as in the daily returns.
    known = path.bars.index + path.bar
    day_end = day + _DAY - pd.Timedelta(microseconds=2)
    known = known.where(known < day_end, day_end)
    series = pd.concat([pd.Series(0.0, index=days), pd.Series(move, index=known)])
    series = series.sort_index(kind="stable")
    return series[~series.index.duplicated(keep="last")]


def _bar_length(result: BacktestResult) -> tuple[str, pd.Timedelta]:
    timeframes = (result.meta.data or {}).get("timeframes")
    raw = timeframes[0] if isinstance(timeframes, list) and timeframes else ""
    match = re.fullmatch(r"(\d+)([mhdw])", str(raw).strip().lower())
    if match is None or int(match[1]) == 0:
        raise BarPathUnavailable("its timeframe is not recorded")
    return match[0], pd.Timedelta(int(match[1]), unit=_BAR_UNITS[match[2]])


def _rebuilt_bars(
    result: BacktestResult, timeframe: str, initial_capital: float, data_root: Path
) -> pd.Series:
    data = result.meta.data or {}
    if not result.trades:
        raise BarPathUnavailable("it has no trades to rebuild its equity from")
    start, end = result.meta.backtest_start, result.meta.backtest_end
    if not start or not end:
        raise BarPathUnavailable("its test window is not recorded")
    closes: dict[str, pd.Series] = {}
    for symbol in sorted({trade.symbol for trade in result.trades}):
        _entry, frame = ohlcv_store.load_dataset(
            data_root,
            symbol,
            timeframe,
            start=start,
            end=end,
            data_source=_data_source(data, symbol),
        )
        series = closes_from_frame(frame)
        if series is None or series.dropna().empty:
            raise BarPathUnavailable(f"no {timeframe} price data for {symbol}")
        _check_fills(result, symbol, frame)
        closes[symbol] = series
    path = mark_to_market_path(result.trades, closes, initial_capital, start_time=start)
    return pd.Series(path.equity, index=path.grid)


def _data_source(data: dict[str, Any], symbol: str) -> str:
    recorded = data.get("datasets")
    entry = recorded.get(symbol) if isinstance(recorded, dict) else None
    source = entry.get("source") if isinstance(entry, dict) else None
    return str(source or data.get("data_source") or "")


def _days_with_open_trades(result: BacktestResult) -> set[pd.Timestamp]:
    """UTC days at whose end a trade is open: the old curves leave its P&L out."""
    days: set[pd.Timestamp] = set()
    for trade in result.trades:
        entry = pd.Timestamp(pd.to_datetime(trade.entry_time, utc=True)).normalize()
        for leg in trade.exits:
            last = pd.Timestamp(pd.to_datetime(leg.time, utc=True)).normalize()
            days.update(pd.date_range(entry, last - _DAY, freq="D"))
    return days


def _check_closes(
    rebuilt: pd.Series, daily: pd.Series, skipped_days: set[pd.Timestamp] | None
) -> None:
    """Refuse a rebuilt path that does not reproduce the stored day closes."""
    stored = daily.to_numpy(dtype=float)
    allowed = np.maximum(0.01, np.abs(stored) * _CLOSE_TOLERANCE)
    off = ~(np.abs(rebuilt.to_numpy(dtype=float) - stored) <= allowed)
    if skipped_days:
        off &= ~daily.index.isin(list(skipped_days))
    if off.any():
        day = daily.index[int(np.argmax(off))]
        raise BarPathUnavailable(
            f"its trades and today's price data do not give the stored equity of {day:%Y-%m-%d}"
        )


def _check_fills(result: BacktestResult, symbol: str, frame: pd.DataFrame) -> None:
    """Refuse price data in which the run's fills could not have happened."""
    index = pd.DatetimeIndex(pd.to_datetime(frame["timestamp"], utc=True))
    low = frame["low"].to_numpy(dtype=float) * (1.0 - _FILL_TOLERANCE)
    high = frame["high"].to_numpy(dtype=float) * (1.0 + _FILL_TOLERANCE)
    fills = [
        (time, float(price))
        for trade in result.trades
        if trade.symbol == symbol
        for time, price in (
            (trade.entry_time, trade.entry_price),
            *((leg.time, leg.price) for leg in trade.exits),
        )
    ]
    times = pd.DatetimeIndex(pd.to_datetime([time for time, _ in fills], utc=True, format="mixed"))
    bars = index.searchsorted(times, side="right") - 1
    for (time, price), bar in zip(fills, bars, strict=True):
        if bar < 0 or not low[bar] <= price <= high[bar]:
            raise BarPathUnavailable(
                f"today's {symbol} price data do not contain its fill of {str(time)[:10]}"
            )
