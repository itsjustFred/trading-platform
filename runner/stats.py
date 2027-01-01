"""
Statistics module — computes performance metrics from a list of Trades.

Uses QuantStats for equity-curve-based metrics (Sharpe, Sortino, Calmar, etc.)
and manual calculations for trade-based metrics.

Pure functions: Trade list in → stats dict out.
Used by the runner (after backtest) and the viewer (if stats not pre-computed).
"""

from __future__ import annotations

import datetime as dt
import importlib.util
import logging
import math
from collections.abc import Mapping, Sequence
from enum import Enum
from functools import lru_cache
from pathlib import Path
from types import MappingProxyType, SimpleNamespace
from typing import Any, NamedTuple

import numpy as np
import pandas as pd

from runner import ratio_kernels
from runner.curve_times import curve_times, text_order_is_time_order
from shared import venue_calendar
from shared.constants import DATA_DIR
from shared.models import (
    EQUITY_STORAGE_META_KEY,
    BacktestResult,
    BacktestStats,
    EquityPoint,
    Trade,
)
from shared.ohlcv_store import DatasetEntry

logger = logging.getLogger(__name__)

MIN_CALMAR_DRAWDOWN = 0.001
SECONDS_PER_DAY = 24 * 60 * 60
#: Fallback annualisation density when the return series carries no readable
#: clock. The asset-class convention (``_resolve_return_convention``) is what
#: ``compute_stats`` actually annualises with; this constant only survives as
#: the default for direct helper calls (#229).
DAILY_RETURN_PERIODS_PER_YEAR = 252.0
#: 24/7 venues (crypto) have a trading day every calendar day, so their
#: daily-return series annualises at 365 rather than the 252 business-day
#: convention used for equities/FX/CFDs (maintainer decision 2026-11-22).
CRYPTO_RETURN_PERIODS_PER_YEAR = 365.0
DEFAULT_RISK_FREE_RATE = 0.0

#: Version of the stats convention behind published grid/matrix numbers: which
#: function computes them and which asset class it annualises with. It is part
#: of the grid identity (``runner.grid_identity``), so an artifact computed
#: under another convention is never reused or ranked against a current one.
#:
#: Portfolio optimizations and walk-forward reports carry it too (#282). Nothing
#: refuses an old one there; a report without it was computed under older rules.
#:
#: 1 (implicit): in-process grid cells annualised by symbol shape.
#: 2: every cell uses the canonical stats with the manifest asset class (#596).
STATS_CONVENTION_VERSION = 2

#: Reported in ``extras.equity_return_frequency`` when the equity curve's
#: timestamps cannot be resolved, i.e. when the return series has no known
#: period length. The reason is appended (see ``_describe_return_frequency``)
#: so a consumer can tell "the engine curve had no readable clock" apart from
#: the other ways a frequency can be unknown.
UNKNOWN_RETURN_FREQUENCY = "unknown"
UNPARSEABLE_EQUITY_TIMESTAMPS = "unparseable_equity_timestamps"


class StatSampleValidity(Enum):
    """Whether a statistic still means something on a short sample (#133, #695)."""

    #: Describes what happened in the run (counts, PnL, returns) or how it was
    #: measured. True for any sample length, so it is never withheld.
    FACTUAL = "factual"
    #: An estimate that is noise on too few daily observations. Withheld from an
    #: undersized out-of-sample holdout.
    SAMPLE_SIZE_DEPENDENT = "sample_size_dependent"
    #: Sample-size dependent too, but an undersized holdout still publishes it
    #: and names it in ``oos_short_sample_metrics``, so a reader is warned (#695).
    SAMPLE_SIZE_DEPENDENT_FLAGGED = "sample_size_dependent_flagged"


#: Sample validity of every key ``compute_stats`` emits, ``extras`` included. A
#: new metric needs an entry here; ``tests/test_stats.py`` fails without one.
#: ``runner/portfolio_optimizer.py::OOS_RISK_METRIC_KEYS`` and
#: ``runner/portfolio_optimizer.py::OOS_FLAGGED_METRIC_KEYS`` are derived from it.
STAT_SAMPLE_VALIDITY: Mapping[str, StatSampleValidity] = MappingProxyType(
    {
        "sharpe_ratio": StatSampleValidity.SAMPLE_SIZE_DEPENDENT,
        "sortino_ratio": StatSampleValidity.SAMPLE_SIZE_DEPENDENT,
        "calmar_ratio": StatSampleValidity.SAMPLE_SIZE_DEPENDENT,
        "max_drawdown_pct": StatSampleValidity.SAMPLE_SIZE_DEPENDENT,
        "psr": StatSampleValidity.SAMPLE_SIZE_DEPENDENT,
        # t-test on the same daily returns as the Sharpe ratio.
        "p_value": StatSampleValidity.SAMPLE_SIZE_DEPENDENT_FLAGGED,
        # Balance counterpart of the withheld ``max_drawdown_pct``.
        "max_drawdown_realized_pct": StatSampleValidity.SAMPLE_SIZE_DEPENDENT_FLAGGED,
        # Extrapolates a few days to a year; numerator of ``calmar_ratio``.
        "cagr": StatSampleValidity.SAMPLE_SIZE_DEPENDENT_FLAGGED,
        "max_drawdown_duration": StatSampleValidity.SAMPLE_SIZE_DEPENDENT_FLAGGED,
        # Trade figures. ``win_rate`` and ``profit_factor`` are thin on few
        # TRADES, which a minimum of daily observations does not measure;
        # ``total_trades`` is published next to them.
        "total_trades": StatSampleValidity.FACTUAL,
        "winners": StatSampleValidity.FACTUAL,
        "losers": StatSampleValidity.FACTUAL,
        "win_rate": StatSampleValidity.FACTUAL,
        "profit_factor": StatSampleValidity.FACTUAL,
        "total_pnl": StatSampleValidity.FACTUAL,
        "avg_winner": StatSampleValidity.FACTUAL,
        "avg_loser": StatSampleValidity.FACTUAL,
        "max_consecutive_wins": StatSampleValidity.FACTUAL,
        "max_consecutive_losses": StatSampleValidity.FACTUAL,
        "avg_holding_bars": StatSampleValidity.FACTUAL,
        # Not annualised: the return the account really made.
        "total_return": StatSampleValidity.FACTUAL,
        # How the run was measured.
        "risk_free_rate": StatSampleValidity.FACTUAL,
        "undefined_metrics": StatSampleValidity.FACTUAL,
        "equity_return_frequency": StatSampleValidity.FACTUAL,
        "equity_return_periods_per_year": StatSampleValidity.FACTUAL,
        "duplicate_equity_timestamps": StatSampleValidity.FACTUAL,
        "ruined": StatSampleValidity.FACTUAL,
        "ruin_time": StatSampleValidity.FACTUAL,
    }
)

#: Selects the quantstats definitions (``runner.ratio_kernels``) or the manual
#: ones. The package itself is only looked up: importing it costs over a second.
HAS_QUANTSTATS = importlib.util.find_spec("quantstats") is not None
#: Same call shape as the package: ``qs.stats.sharpe(returns, rf=, periods=)``.
qs = SimpleNamespace(stats=ratio_kernels)
if not HAS_QUANTSTATS:
    logger.warning("quantstats not installed — falling back to manual calculations")


#: ``(source, asset class)`` of the dataset behind one symbol.
SymbolVenue = tuple[str | None, str | None]


def compute_stats(
    trades: list[Trade],
    initial_capital: float = 100_000.0,
    equity_curve: list[EquityPoint] | None = None,
    risk_free_rate: float = DEFAULT_RISK_FREE_RATE,
    backtest_start: str | None = None,
    backtest_end: str | None = None,
    *,
    symbols: list[str] | tuple[str, ...] | None = None,
    data_source: str | None = None,
    asset_class: str | None = None,
    data_dir: str | Path | None = None,
    symbol_venues: Mapping[str, SymbolVenue] | None = None,
) -> dict[str, Any]:
    """Compute comprehensive performance metrics from a list of trades.

    Args:
        trades: List of Trade objects.
        initial_capital: Starting capital.
        equity_curve: Optional equity curve for drawdown/Sharpe calculation.
        risk_free_rate: Annual risk-free rate for Sharpe/Sortino.
        symbols: Traded symbols, used to resolve the venue calendar that
            decides which calendar days count as trading days (#229).
        data_source: Data source of the run (``meta.data.source`` /
            ``execution_context.data_source``), forwarded to venue-calendar
            resolution.
        asset_class: Book-level asset class, forwarded to venue-calendar
            resolution.
        data_dir: Data root for cached broker venue calendars.
        symbol_venues: Source and class per symbol; they win over the
            book-level ``data_source`` and ``asset_class``.

    Returns:
        Dictionary of metric name → value.
    """
    if not math.isfinite(float(initial_capital)) or float(initial_capital) <= 0:
        raise ValueError("initial_capital must be finite and > 0")
    if not math.isfinite(float(risk_free_rate)):
        raise ValueError("risk_free_rate must be finite")
    if not trades and not equity_curve:
        return _empty_stats(risk_free_rate)

    ruined = False
    ruin_time: str | None = None
    if equity_curve:
        # #132: at the first non-positive equity point the account is gone, so
        # every metric below must see the curve only up to and including it.
        # Dropping the later returns instead (the old behaviour) measured the
        # pre-ruin subset and let a blown-up strategy publish a good Sharpe.
        equity_curve, ruined, ruin_time = _truncate_at_ruin(equity_curve)

    if trades:
        # #84: net-based stats — gross t.pnl ignores fees and flatters every
        # selection metric. Prefer stored net_pnl, else subtract stored fees.
        pnls = [net_trade_pnl(t) for t in trades]
        winners = [p for p in pnls if p > 0]
        losers = [p for p in pnls if p < 0]

        total_trades = len(trades)
        win_count = len(winners)
        loss_count = len(losers)

        total_pnl = sum(pnls)
        win_rate = (win_count / total_trades) if total_trades > 0 else 0.0

        avg_winner = sum(winners) / win_count if win_count > 0 else 0.0
        avg_loser = sum(losers) / loss_count if loss_count > 0 else 0.0

        gross_profit = sum(winners)
        gross_loss = abs(sum(losers))
        profit_factor = gross_profit / gross_loss if gross_loss > 0 else float("inf")

        holding_bars_list = [t.holding_bars for t in trades if t.holding_bars is not None]
        avg_holding_bars = (
            sum(holding_bars_list) / len(holding_bars_list) if holding_bars_list else None
        )

        # Consecutive wins/losses
        max_consecutive_wins = _max_consecutive(pnls, positive=True)
        max_consecutive_losses = _max_consecutive(pnls, positive=False)
    else:
        # No trades, but equity curve exists
        total_trades = 0
        win_count = 0
        loss_count = 0
        win_rate = 0.0
        profit_factor = 0.0
        total_pnl = equity_curve[-1].equity - equity_curve[0].equity if equity_curve else 0.0
        avg_winner = 0.0
        avg_loser = 0.0
        avg_holding_bars = 0.0
        max_consecutive_wins = 0
        max_consecutive_losses = 0

    # Equity-curve-based metrics
    max_drawdown_pct = 0.0
    max_drawdown_duration = 0
    sharpe_ratio: float | None = 0.0
    sortino_ratio: float | None = 0.0
    calmar_ratio = 0.0
    cagr = 0.0
    total_return = 0.0
    psr = None  # Probabilistic Sharpe Ratio
    p_value: float | None = 1.0
    undefined_metrics: set[str] = set()
    return_frequency = "none"
    return_frequency_reason: str | None = None
    daily_return_series: pd.Series | None = None
    duplicate_timestamp_count = _duplicate_timestamp_count(equity_curve or [])

    annualization_periods = DAILY_RETURN_PERIODS_PER_YEAR
    trading_dates: set[dt.date] | None = None
    if equity_curve and len(equity_curve) > 1:
        equities = [e.equity for e in equity_curve]
        annualization_periods, trading_dates = _resolve_return_convention(
            equity_curve=equity_curve,
            symbols=symbols,
            data_source=data_source,
            asset_class=asset_class,
            data_dir=data_dir,
            symbol_venues=symbol_venues,
        )
        daily_return_series = _daily_returns_series_from_equity_curve(
            equity_curve, trading_dates=trading_dates
        )
        daily_returns = _daily_return_values(daily_return_series, equity_curve)
        p_value = _one_sided_p_value(daily_returns)
        cagr = _cagr_from_backtest_period(
            equity_curve=equity_curve,
            trades=trades,
            initial_capital=initial_capital,
            backtest_start=backtest_start,
            backtest_end=backtest_end,
        )
        if (
            daily_return_series is not None
            and not daily_return_series.empty
            and isinstance(daily_return_series.index, pd.DatetimeIndex)
        ):
            return_frequency = "daily"
            if len(daily_return_series) <= 1:
                undefined_metrics.update({"sharpe_ratio", "sortino_ratio", "psr", "p_value"})
        else:
            return_frequency = UNKNOWN_RETURN_FREQUENCY
            return_frequency_reason = UNPARSEABLE_EQUITY_TIMESTAMPS
            # Without a readable clock the observation spacing is unknown, so
            # the annualisation factor is unknown too: sqrt(252) is right for
            # daily bars and wrong by a large factor for hourly or weekly ones.
            # Sharpe, Sortino and PSR (which is built on Sharpe) are therefore
            # declared undefined below instead of being published as numbers
            # that look measured. The p-value is a t-test on the raw
            # observation returns and does not depend on the period, so it
            # stays defined. The reason is in `equity_return_frequency`.
            undefined_metrics.update({"sharpe_ratio", "sortino_ratio", "psr"})
            if len(daily_returns) <= 1:
                undefined_metrics.update({"sharpe_ratio", "sortino_ratio", "psr", "p_value"})

        # Environment-independent definitions (Cleanup 16-D1, F17): the two
        # code paths below previously published DIFFERENT metric definitions
        # for the same backtest depending on whether quantstats was installed.
        # Now both paths share one definition per metric:
        # - total_return: equity endpoints (E_end / E_start - 1), NOT the
        #   compounded product of resampled daily returns;
        # - calmar_ratio: CAGR (elapsed-time based, identical on both paths)
        #   divided by max drawdown;
        # - sharpe/sortino: daily-resampled trading-day returns — calendar-
        #   filled weekend/holiday zero-return rows dropped — annualized at
        #   252 for equities/FX/CFDs or 365 for 24/7 crypto (quantstats when
        #   available, manual fallback otherwise; #229 maintainer decision
        #   2026-11-22).
        max_drawdown_pct = -_max_drawdown_pct_manual(equities)
        total_return = (
            (equities[-1] / float(initial_capital)) - 1 if float(initial_capital) > 0 else 0
        )
        calmar_ratio = _safe_calmar_ratio(cagr, max_drawdown_pct)
        max_drawdown_duration = _max_drawdown_duration(equities)

        if HAS_QUANTSTATS:
            returns_series = daily_return_series
            qs_usable = returns_series is not None and not returns_series.empty
            if qs_usable and not isinstance(returns_series.index, pd.DatetimeIndex):
                # F17 third facet: QS needs a datetime index; a resampling
                # fallback that produced a bare RangeIndex makes every
                # _safe_qs call return 0.0 silently. Treat QS as unusable.
                qs_usable = False
            if not qs_usable:
                if return_frequency != UNKNOWN_RETURN_FREQUENCY:
                    undefined_metrics.update({"sharpe_ratio", "sortino_ratio", "psr", "p_value"})
                # else: unparseable timestamps; the ratios were already declared
                # undefined above and p_value is period-free.
            elif len(returns_series) > 1:
                sharpe_ratio = _safe_qs(
                    qs.stats.sharpe,
                    returns_series,
                    undefined_metrics=undefined_metrics,
                    metric_name="sharpe_ratio",
                    rf=risk_free_rate,
                    periods=annualization_periods,
                )
                if float(returns_series.std()) <= _CONSTANT_RETURNS_STD:
                    # quantstats divides by the rounding residue and returns ~1e14.
                    sharpe_ratio = None
                    undefined_metrics.add("sharpe_ratio")
                sortino_ratio = _safe_qs(
                    qs.stats.sortino,
                    returns_series,
                    undefined_metrics=undefined_metrics,
                    metric_name="sortino_ratio",
                    rf=risk_free_rate,
                    periods=annualization_periods,
                )
                # A failed QS call is unknown, not a measured 0: _safe_qs
                # names the metric in undefined_metrics so consumers render
                # n/a and rankers treat it as unrankable. The PSR helpers
                # return None rather than raising, so the None result is
                # named here — resolve_defined_stat only honours the name.
                psr = _probabilistic_sharpe(returns_series)
                if psr is None:
                    undefined_metrics.add("psr")
        else:
            if return_frequency == "daily" and len(daily_returns) > 1:
                sharpe_ratio = _sharpe_manual(
                    daily_returns, risk_free_rate, periods_per_year=annualization_periods
                )
                sortino_ratio = _sortino_manual(
                    daily_returns, risk_free_rate, periods_per_year=annualization_periods
                )
                psr = _probabilistic_sharpe(pd.Series(daily_returns, dtype=float))
                if psr is None:
                    undefined_metrics.add("psr")
            elif return_frequency == UNKNOWN_RETURN_FREQUENCY:
                pass  # ratios already declared undefined above; p_value is period-free
            else:
                undefined_metrics.update({"sharpe_ratio", "sortino_ratio", "psr", "p_value"})
    else:
        undefined_metrics.update(
            {
                "max_drawdown_pct",
                "max_drawdown_duration",
                "sharpe_ratio",
                "sortino_ratio",
                "calmar_ratio",
                "cagr",
                "total_return",
                "psr",
                "p_value",
            }
        )

    if ruined:
        # #132: the return series ends at zero, so it describes no tradable
        # path. Publishing ratios measured on the pre-ruin subset is exactly
        # the failure this flag exists to prevent; `undefined_metrics` names
        # them so a consumer cannot read a null as "not computed yet".
        #
        # CAGR and Calmar are undefined too: an account that reached zero has
        # no annualised growth rate. Publishing the 0.0 that the CAGR guard
        # returns would rank a liquidated run above every honest losing run
        # for a consumer that maximises CAGR or Calmar.
        undefined_metrics.update(
            {"sharpe_ratio", "sortino_ratio", "psr", "p_value", "cagr", "calmar_ratio"}
        )
        sharpe_ratio = None
        sortino_ratio = None
        psr = None
        p_value = None
        cagr = None
        calmar_ratio = None

        # A non-finite terminating point also makes the drawdown unmeasurable:
        # the manual loop cannot compare NaN against the peak, so its 0.0 (or an
        # unbounded value for -inf) is an artefact of the comparison, not a
        # measurement. A *finite* ruin keeps the measured drawdown - that is the
        # whole loss, -1.0 at zero equity.
        if equity_curve and not math.isfinite(float(equity_curve[-1].equity)):
            undefined_metrics.add("max_drawdown_pct")
            max_drawdown_pct = None

    # Fail closed on endpoint figures the curve cannot measure. A terminal point
    # that is non-finite - unreadable (normalised to NaN by `_truncate_at_ruin`),
    # or stored NaN/inf - makes the endpoint arithmetic NaN/inf. That is not a
    # measurement, and the app's JSON response refuses NaN/inf, so publishing it
    # would 500 the artifact page exactly as the unguarded cast did (#139/#250).
    # Name them in `undefined_metrics` and publish null, the convention every
    # other uncomputable metric follows. A *finite* ruin keeps its endpoint
    # ratio (≈ -1.0): there the final equity is known.
    total_pnl = _finite_or_undefined(total_pnl, "total_pnl", undefined_metrics)
    total_return = _finite_or_undefined(total_return, "total_return", undefined_metrics)

    # A non-finite value is not a measurement: an unreadable/NaN/inf equity
    # point can leak NaN through the manual fallbacks or a degenerate QS
    # result, and a published NaN either 500s the JSON response or reads as
    # a number. Name them so the nulling below publishes undefined, not NaN.
    # This list is explicit on purpose: a NEW published metric must be added
    # here (or routed through `_finite_or_undefined` like total_pnl/
    # total_return above) or its NaN would ship as a number.
    for _metric_name, _metric_value in (
        ("sharpe_ratio", sharpe_ratio),
        ("sortino_ratio", sortino_ratio),
        ("psr", psr),
        ("cagr", cagr),
        ("calmar_ratio", calmar_ratio),
        ("max_drawdown_pct", max_drawdown_pct),
    ):
        if _metric_value is not None and not math.isfinite(float(_metric_value)):
            undefined_metrics.add(_metric_name)
    if p_value is not None and not math.isfinite(float(p_value)):
        # p_value keeps its pinned default on the undefined paths that name
        # it, so it is handled here rather than through the nulling chain.
        undefined_metrics.add("p_value")
        p_value = None

    # A metric named in `undefined_metrics` must publish null, not the 0.0
    # its local variable initialised to: ranking and the cross-platform
    # parity check read the value, and a fabricated 0.0 is a measurement
    # they cannot distinguish from an honest zero (#349 review).
    # p_value keeps its pinned 1.0 default: "no evidence against the null"
    # is a conservative publication, unlike a fabricated 0.0 ratio.
    if "sharpe_ratio" in undefined_metrics:
        sharpe_ratio = None
    if "sortino_ratio" in undefined_metrics:
        sortino_ratio = None
    if "psr" in undefined_metrics:
        psr = None
    if "cagr" in undefined_metrics:
        cagr = None
    if "calmar_ratio" in undefined_metrics:
        calmar_ratio = None
    if "max_drawdown_pct" in undefined_metrics:
        max_drawdown_pct = None

    return BacktestStats(
        total_trades=total_trades,
        winners=win_count,
        losers=loss_count,
        win_rate=round(win_rate, 4),
        profit_factor=round(profit_factor, 4) if profit_factor != float("inf") else None,
        total_pnl=round(total_pnl, 2) if total_pnl is not None else None,
        avg_winner=round(avg_winner, 2),
        avg_loser=round(avg_loser, 2),
        max_consecutive_wins=max_consecutive_wins,
        max_consecutive_losses=max_consecutive_losses,
        avg_holding_bars=round(avg_holding_bars, 1) if avg_holding_bars is not None else None,
        max_drawdown_pct=(
            round(float(max_drawdown_pct), 6) if max_drawdown_pct is not None else None
        ),
        max_drawdown_duration=max_drawdown_duration,
        sharpe_ratio=round(float(sharpe_ratio), 4) if sharpe_ratio is not None else None,
        sortino_ratio=round(float(sortino_ratio), 4) if sortino_ratio is not None else None,
        calmar_ratio=round(float(calmar_ratio), 4) if calmar_ratio is not None else None,
        cagr=round(float(cagr), 6) if cagr is not None else None,
        total_return=round(float(total_return), 6) if total_return is not None else None,
        psr=round(float(psr), 4) if psr is not None else None,
        p_value=round(float(p_value), 6) if p_value is not None else None,
        extras={
            "risk_free_rate": float(risk_free_rate),
            "undefined_metrics": sorted(undefined_metrics),
            "equity_return_frequency": _describe_return_frequency(
                return_frequency, return_frequency_reason
            ),
            # #229: the annualisation convention Sharpe/Sortino were
            # computed with — 252 for equities/FX/CFDs, 365 for an all-crypto
            # (24/7) book, from the asset-class classification. Rows written
            # before this field existed used the old fixed sqrt(252) on the
            # unfiltered calendar-filled series.
            "equity_return_periods_per_year": (
                round(annualization_periods, 4)
                if daily_return_series is not None
                else None
            ),
            "duplicate_equity_timestamps": duplicate_timestamp_count,
            # Balance (closed-trade, realized) drawdown next to the headline
            # ``max_drawdown_pct``, which is measured on the MARK-TO-MARKET
            # equity curve (MT5 reports both "balance" and "equity" drawdown).
            "max_drawdown_realized_pct": _realized_max_drawdown_pct(
                trades, float(initial_capital)
            ),
            "ruined": ruined,
            "ruin_time": ruin_time,
        },
    ).to_dict()


def book_asset_class(
    meta_data: dict[str, Any],
    execution_context: dict[str, Any],
    symbols: list[str],
    data_source: str | None,
    data_dir: str | Path | None,
) -> str | None:
    """Best-effort book-level asset class for the Sharpe convention (#229).

    Explicit ``asset_class`` metadata wins. Otherwise the class is recovered
    from the manifest OHLCV store's dataset entry via
    ``runner.engines.contract`` — the same classification the data path
    itself carries. A book only gets a class when EVERY symbol resolves to
    the same one; a mixed or partially unresolvable book returns ``None``
    so the venue calendar falls back to per-symbol shape heuristics instead
    of applying one class to instruments it does not describe.
    """
    explicit = meta_data.get("asset_class") or execution_context.get("asset_class")
    if explicit:
        return str(explicit)
    if not data_dir or not symbols:
        return None

    timeframes = meta_data.get("timeframes") or []
    classes: set[str] = set()
    for symbol in symbols:
        symbol_class = ""
        for timeframe in timeframes or [""]:
            resolved = _ohlcv_asset_class_for(
                str(data_dir), symbol, timeframe, data_source or ""
            )
            if resolved is None:
                continue
            symbol_class = resolved
            break
        if not symbol_class:
            return None
        classes.add(symbol_class)
    return classes.pop() if len(classes) == 1 else None


@lru_cache(maxsize=8192)
def _ohlcv_asset_class_for(
    data_dir: str, symbol: str, timeframe: str, data_source: str
) -> str | None:
    """Asset class carried by the selected OHLCV dataset's manifest entry.

    ``None`` means no dataset resolved (try the next timeframe); ``""``
    means a dataset resolved but carries no class; any other value is the
    manifest's ``asset_class``. The lookup reads the source manifests, so
    it is cached — optimizer loops call this once per trial per symbol.
    The cache is process-local: OHLCV downloaded while a long-lived
    viewer/daemon process runs is not seen until restart.
    """
    from shared import ohlcv_store

    try:
        entry = ohlcv_store.find_dataset(
            data_dir, symbol, timeframe, data_source=data_source
        )
    except Exception:  # except-kind: best-effort - failure degrades to None ("try next timeframe")
        logger.debug("OHLCV asset-class lookup failed for %s", symbol, exc_info=True)
        return None
    if entry is None:
        return None
    return entry.asset_class


def datasets_meta(
    entries: Mapping[str, DatasetEntry | None],
) -> dict[str, dict[str, str]]:
    """``meta.data["datasets"]``: source and class of the dataset read per symbol.

    The engine records it, because only the engine knows which dataset an
    unfiltered lookup selected. Without it a run that names no source (the CLI,
    the optimizer) annualises by symbol shape while a grid cell of the same
    data uses the manifest class (#596).
    """
    return {
        symbol: {
            "source": str(entry.source or "") if entry is not None else "",
            "asset_class": str(entry.asset_class or "") if entry is not None else "",
        }
        for symbol, entry in entries.items()
    }


def _recorded_symbol_venues(
    meta_data: Mapping[str, Any],
    data_source: str | None,
    asset_class: str | None,
) -> dict[str, SymbolVenue]:
    """Source and class per symbol from ``datasets_meta``; empty without a record.

    A source the run named and an explicit book class win over the record.
    """
    datasets = meta_data.get("datasets")
    if not isinstance(datasets, dict):
        return {}
    venues: dict[str, SymbolVenue] = {}
    for symbol, record in datasets.items():
        fields = record if isinstance(record, dict) else {}
        venues[str(symbol).strip().upper()] = (
            data_source or str(fields.get("source") or "") or None,
            asset_class or str(fields.get("asset_class") or "") or None,
        )
    return venues


def venue_context(
    meta_data: Mapping[str, Any], trade_symbols: Sequence[str] = ()
) -> dict[str, Any]:
    """The venue arguments ``compute_stats`` takes, from an artifact's ``meta.data``.

    ``execution_context`` is written at run time and wins; the datasets the
    engine recorded come next, one venue per symbol, so a book that mixes
    sources or classes keeps every symbol's own calendar. ``source`` is the
    fallback for older artifacts only: the engines write a constant there.
    """
    execution_context = meta_data.get("execution_context")
    if not isinstance(execution_context, dict):
        execution_context = {}
    symbols = (
        execution_context.get("symbols") or meta_data.get("symbols") or trade_symbols
    )
    symbol_list = [str(symbol) for symbol in symbols if str(symbol or "").strip()]
    named_source = execution_context.get("data_source") or None
    explicit_class = (
        meta_data.get("asset_class") or execution_context.get("asset_class") or None
    )
    symbol_venues = _recorded_symbol_venues(meta_data, named_source, explicit_class)
    data_source = named_source
    if data_source is None and not symbol_venues:
        data_source = meta_data.get("source") or None
    data_dir = execution_context.get("data_dir") or meta_data.get("data_dir")
    return {
        "symbols": symbol_list or None,
        "data_source": data_source,
        "asset_class": book_asset_class(
            dict(meta_data), execution_context, symbol_list, data_source, data_dir
        ),
        "data_dir": data_dir,
        "symbol_venues": symbol_venues,
    }


def _result_venue_context(result: BacktestResult) -> dict[str, Any]:
    """``venue_context`` of a result, naming its trades' symbols if no other are."""
    return venue_context(
        result.meta.data or {},
        [trade.symbol for trade in result.trades if getattr(trade, "symbol", "")],
    )


def record_data_dir(result: BacktestResult, data_dir: str | Path) -> None:
    """Record the store a direct ``engine.run`` read, for the stats of its result.

    The engine names the dataset but not the store, and the broker schedule cached
    for a symbol lives there. A caller that computes stats without this counts
    Monday to Friday where the CLI and the grid count the schedule's days (#834).
    Empty means the default store, as in ``BacktestConfig.data_dir``.
    """
    result.meta.data["data_dir"] = str(data_dir or DATA_DIR)


def compute_stats_for_result(
    result: BacktestResult, risk_free_rate: float = DEFAULT_RISK_FREE_RATE
) -> dict[str, Any]:
    """Convenience: compute stats from a BacktestResult.

    A result whose curve was compacted for storage returns its stored stats:
    they were computed from the full curve, and recomputing them from the
    daily one would shrink the drawdown and could lose a ruin.
    """
    if (result.meta.data or {}).get(EQUITY_STORAGE_META_KEY):
        return dict(result.stats or {})
    return compute_stats(
        trades=result.trades,
        initial_capital=result.meta.initial_capital,
        equity_curve=result.equity_curve or None,
        risk_free_rate=risk_free_rate,
        backtest_start=result.meta.backtest_start or None,
        backtest_end=result.meta.backtest_end or None,
        **_result_venue_context(result),
    )


def daily_returns_for_result(result: BacktestResult) -> pd.Series | None:
    """The dated daily returns ``compute_stats_for_result`` measures its Sharpe on.

    Same curve (cut at ruin), same trading days and same first-day base, for a
    caller that pools the returns of several results (#282). ``None`` when the
    curve has no readable clock or fewer than two points: it has no daily returns.
    """
    curve, _ruined, _ruin_time = _truncate_at_ruin(result.equity_curve or [])
    if len(curve) < 2:
        return None
    _periods, trading_dates = _resolve_return_convention(
        equity_curve=curve, **_result_venue_context(result)
    )
    returns = _daily_returns_series_from_equity_curve(curve, trading_dates=trading_dates)
    if returns is None or not isinstance(returns.index, pd.DatetimeIndex):
        return None
    return returns


def merge_canonical_stats(
    result: BacktestResult,
    risk_free_rate: float = DEFAULT_RISK_FREE_RATE,
) -> None:
    """Merge freshly computed canonical stats over engine-provided stats.

    Engines may return arbitrary (stale or partially canonical) stats dicts;
    for every key the canonical values computed here from the persisted
    trades/equity curve **win**, engine-only keys are kept. Enforcing that
    ordering in one named helper keeps call sites from re-introducing the
    engine-wins merge by accident (pre-mortem 16-B #1).
    """
    result.stats = {**result.stats, **compute_stats_for_result(result, risk_free_rate)}


# ─── QuantStats helpers ──────────────────────────────────────────────────────


def _truncate_at_ruin(
    equity_curve: list[EquityPoint],
) -> tuple[list[EquityPoint], bool, str | None]:
    """Cut an equity curve at its first non-positive point, in time order (#132).

    Returns the curve truncated **inclusive** of that point, whether ruin
    happened, and the point's original ``time`` string. Zero or negative
    equity means the account is gone: nothing after that point is a path the
    strategy could have traded, so no equity metric may see it, and no return
    metric can be measured over a series that ends in ruin.

    A non-finite equity (NaN/inf) also counts as ruin and fails closed: it is
    not a tradeable account, and silently skipping it would let a corrupt
    curve publish measured-looking ratios and pass the live-deployment gate.
    An unreadable equity (``None``, text that is not a number, an integer
    outside float64 range) is treated the same way: legacy artifacts store the
    raw value and must not crash the stats path. The test is
    ``not (equity > 0)``, which is true for NaN as well.

    Every returned point carries a ``float`` equity, whatever the artifact
    stored: readable text (``"101000"``) is coerced - it is the same number,
    and leaving the raw type in the curve moves the crash one operation down
    into ``str / float`` arithmetic - and an unreadable value is normalised to
    NaN so every downstream reader sees the non-finite point a NaN curve would
    give, instead of the raw value that broke the cast.
    """
    normalised = [_as_readable_equity_point(point) for point in equity_curve]
    ordered = _equity_curve_in_time_order(normalised)
    for index, point in enumerate(ordered):
        if not (math.isfinite(point.equity) and point.equity > 0):
            # Zero, negative, non-finite or unreadable (NaN above). Keep the
            # slice inclusive of this point: it is the ruin, so dropping it
            # would end the metrics on the last readable point.
            return ordered[: index + 1], True, point.time
    # Not ruined: hand back the curve in the order given (only the ruin search
    # needs time order, and a healthy run's metrics must not depend on the
    # sort), with each stored equity coerced to the float read above.
    return normalised, False, None


def _as_readable_equity_point(point: EquityPoint) -> EquityPoint:
    """``point`` with its equity read as a float, NaN when it cannot be read.

    ``EquityPoint.from_dict`` passes the stored value through uncoerced, so a
    legacy or corrupt artifact can carry ``None``, text, or a JSON integer too
    large for a float (``10**400``, which raises ``OverflowError``).
    """
    try:
        equity = float(point.equity)
    except (TypeError, ValueError, OverflowError):
        equity = math.nan
    return EquityPoint(time=point.time, equity=equity)


def _finite_or_undefined(value: float, metric: str, undefined_metrics: set[str]) -> float | None:
    """``value`` when it is a finite measurement, else ``None`` named undefined.

    Non-finite is absence, not a number: NaN/inf cannot be stored in the stats
    columns, cannot be rendered by the JSON response, and would read as a
    measurement to anything that only compares magnitudes.
    """
    numeric = float(value)
    if math.isfinite(numeric):
        return numeric
    undefined_metrics.add(metric)
    return None


def _equity_curve_in_time_order(equity_curve: list[EquityPoint]) -> list[EquityPoint]:
    """Sort the curve by timestamp so "first ruin" means first in time.

    Engines need not emit sorted points. The sort is stable, so points sharing
    a timestamp keep their given order. When any timestamp cannot be read the
    given order is kept: it is the best available reading of "first" and
    matches how the return-series helpers fall back.
    """
    if len(equity_curve) < 2:
        return list(equity_curve)
    try:
        timestamps = curve_times(
            [point.time for point in equity_curve],
            format="mixed",
            errors="coerce",
        )
    except (TypeError, ValueError):
        return list(equity_curve)
    if timestamps.isna().any() or timestamps.is_monotonic_increasing:
        # Unreadable, or already in time order: a stable sort changes nothing.
        return list(equity_curve)
    # One timestamp per equity point by construction (``timestamps`` is read off
    # ``equity_curve``), so ``strict=True`` turns them getting out of step into an
    # error instead of silently pairing points with the wrong timestamps.
    return [
        point
        for _timestamp, point in sorted(
            zip(timestamps, equity_curve, strict=True), key=lambda pair: pair[0]
        )
    ]


def _equity_to_returns_series(equity_curve: list[EquityPoint]) -> pd.Series | None:
    """Convert EquityPoint list to a pandas Series of returns with datetime index."""
    if len(equity_curve) < 2:
        return None

    equities = []
    dates = []
    for e in equity_curve:
        equities.append(e.equity)
        if hasattr(e, "time"):
            ts = e.time
        elif hasattr(e, "timestamp"):
            ts = e.timestamp
        else:
            ts = None
        dates.append(ts)

    if dates[0] is not None:
        try:
            dt_index = pd.to_datetime(dates, utc=True)
            eq_series = pd.Series(equities, index=dt_index, dtype=float).sort_index(kind="stable")
            previous = eq_series.shift(1)
            returns = eq_series.pct_change(fill_method=None)
            returns.loc[previous <= 0] = pd.NA
            return returns.replace([math.inf, -math.inf], pd.NA).dropna()
        except Exception:  # except-kind: best-effort - falls back to the plain returns series below
            logger.debug("Could not build datetime-indexed returns series", exc_info=True)

    eq_series = pd.Series(equities, dtype=float)
    previous = eq_series.shift(1)
    returns = eq_series.pct_change(fill_method=None)
    returns.loc[previous <= 0] = pd.NA
    return returns.replace([math.inf, -math.inf], pd.NA).dropna()


def daily_returns_from_equity_series(
    series: pd.Series, trading_dates: set[dt.date] | None
) -> pd.Series:
    """Daily returns of a time-sorted equity series on ``trading_dates``.

    The rules are those of ``_daily_returns_series_from_equity_curve``. Callers
    that evaluate many curves over the same timestamps (the portfolio weight
    search) use it directly instead of parsing the timestamps every time.
    """
    series = series.groupby(level=0).last()
    daily_equity = series.resample("D").last().ffill()
    if trading_dates is not None:
        last_observed_day = daily_equity.index[-1].date()
        keep = [
            day in trading_dates or day == last_observed_day
            for day in daily_equity.index.date
        ]
        daily_equity = daily_equity.loc[keep]
    previous = daily_equity.shift(1)
    # The curve's first observation is the OPENING equity of its first day,
    # and therefore the base of that day's return. Resampling to the last
    # observation of each day drops it whenever the same day also carries a
    # close (the daily build writes an inception point at 00:00 and a close
    # at 23:59:59.999999), which silently deleted the first day's return:
    # three trading days produced two returns, and the one that vanished was
    # the first — so a first-day loss never reached Sharpe or Sortino and
    # both came out too high. Only a day that actually has a later
    # observation gets this base; a day with a single point has no return to
    # measure and must not be given a synthetic flat one.
    first_day = series.index[0].normalize()
    observations_on_first_day = int((series.index.normalize() == first_day).sum())
    if daily_equity.index[0] == first_day:
        if observations_on_first_day >= 2:
            previous.iloc[0] = float(series.iloc[0])
    else:
        # The first kept day is not the curve's first day (leading
        # venue-closed days were filtered out): measure its return from
        # the curve's opening equity so P&L accrued before it is not lost.
        previous.iloc[0] = float(series.iloc[0])
    returns = (daily_equity - previous) / previous
    returns.loc[previous <= 0] = pd.NA
    return returns.replace([math.inf, -math.inf], pd.NA).dropna()


class DailyReturnRows(NamedTuple):
    """Rows of an equity curve that its daily returns are measured between."""

    close: np.ndarray
    base: np.ndarray

    def returns(self, equity: np.ndarray) -> np.ndarray:
        """The values of ``daily_returns_from_equity_series`` for ``equity``.

        Only for a curve that is finite and positive on every row: a gap would
        have to be filled from an earlier row.
        """
        base = equity[self.base]
        returns = (equity[self.close] - base) / base
        return returns[np.isfinite(returns)]


def daily_return_rows(
    index: pd.DatetimeIndex, trading_dates: set[dt.date] | None
) -> DailyReturnRows:
    """The rows ``daily_returns_from_equity_series`` reads for this index.

    They depend on the timestamps alone, so a caller that evaluates many curves
    over the same strictly increasing ``index`` finds them once.
    """
    rows = pd.Series(np.arange(len(index), dtype=float), index=index)
    daily = rows.resample("D").last().ffill()
    if trading_dates is not None:
        last_observed_day = daily.index[-1]
        daily = daily.loc[
            [
                timestamp.date() in trading_dates or timestamp == last_observed_day
                for timestamp in daily.index
            ]
        ]
    close = daily.to_numpy(dtype=np.intp)
    # The first day is measured from the opening equity, see
    # ``daily_returns_from_equity_series``; a single opening point has no return.
    base = np.concatenate(([0], close[:-1])).astype(np.intp)
    if daily.index[0] == index[0].normalize() and close[0] == 0:
        close, base = close[1:], base[1:]
    return DailyReturnRows(close=close, base=base)


def _daily_returns_series_from_equity_curve(
    equity_curve: list[EquityPoint],
    *,
    trading_dates: set[dt.date] | None = None,
) -> pd.Series | None:
    """Convert any equity curve cadence into daily close-to-close returns.

    Sharpe, Sortino, PSR and p-values are reported on daily observations.  For
    intraday curves this avoids treating every bar as a full annualization
    period and prevents dense bar spacing from changing the metric definition.

    ``trading_dates`` (#229) drops calendar-filled rows — weekend/holiday
    days the venue was closed, whose forward-filled equity can only produce
    a zero return — before the ratios are computed. ``None`` keeps every
    calendar day.

    The filter is applied to the equity LEVELS, not the returns: a real P&L
    print on a venue-closed UTC day (an FX book's Sunday-evening session, or
    weekend crypto inside a mixed book) must fold into the next trading
    day's return rather than be deleted, so the filtered series still
    compounds to the run's total return. The last observed day is always
    kept — a curve ending mid-session carries that day's P&L even though
    the venue's daily bar has not closed yet.
    """
    if len(equity_curve) < 2:
        return None

    equities = [point.equity for point in equity_curve]
    try:
        timestamps = curve_times(
            [point.time for point in equity_curve], format="ISO8601"
        )
        series = pd.Series(equities, index=timestamps, dtype=float).sort_index(kind="stable")
        returns = daily_returns_from_equity_series(series, trading_dates)
        return returns if not returns.empty else None
    except Exception:  # except-kind: best-effort - falls back to the raw equity returns below
        logger.debug("Could not build daily returns series from equity curve", exc_info=True)

    raw_returns = _equity_to_returns_series(equity_curve)
    if raw_returns is None or raw_returns.empty:
        return None
    return raw_returns


def _mean_calendar_days_per_year(first: pd.Timestamp, last: pd.Timestamp) -> float:
    """Mean Gregorian year length (365, or 366 across a leap day) over the
    calendar years ``[first, last]`` touches."""
    years = range(int(first.year), int(last.year) + 1)
    return sum(
        366.0 if pd.Timestamp(year, 1, 1).is_leap_year else 365.0 for year in years
    ) / len(years)


def return_periods_per_year(observations: pd.Series | pd.DatetimeIndex) -> float | None:
    """Measured observation density: observations per calendar year (#353).

    The annualisation factor for a return series is its interval count
    over its own span, with the span measured in *calendar* years — the
    mean Gregorian year length (365, or 366 across a leap day) of the
    calendar years the observations touch. Intervals, not a padded
    day-count, so the density is cadence-agnostic: a calendar-daily crypto
    curve measures ~365 in a common year and ~366 in a leap year, an
    hourly curve ~8760/8784, a weekly curve ~52, an observed-day equity
    curve its trading-day density, and a mixed book whatever its combined
    timestamps actually carry.

    Accepts a return series (its index dates the observations) or a bare
    ``DatetimeIndex`` of observation times. Returns ``None`` when the
    density cannot be measured — fewer than two observations, a
    non-datetime index, or an empty/zero-length span — so callers fall back
    to their documented default rather than invent a cadence.
    """
    index = observations.index if isinstance(observations, pd.Series) else observations
    if not isinstance(index, pd.DatetimeIndex) or len(index) < 2:
        return None
    first, last = index.min(), index.max()
    if pd.isna(first) or pd.isna(last):
        return None
    span_seconds = (last - first).total_seconds()
    if span_seconds <= 0:
        return None
    return (
        float(len(index) - 1)
        * _mean_calendar_days_per_year(first, last)
        * SECONDS_PER_DAY
        / span_seconds
    )


def _resolve_return_convention(
    *,
    equity_curve: list[EquityPoint],
    symbols: list[str] | tuple[str, ...] | None,
    data_source: str | None,
    asset_class: str | None,
    data_dir: str | Path | None,
    symbol_venues: Mapping[str, SymbolVenue] | None = None,
) -> tuple[float, set[dt.date] | None]:
    """Sharpe/Sortino annualisation convention for this equity curve (#229).

    Returns ``(periods_per_year, trading_dates)``: the calendar days that
    count as trading days — weekend/holiday rows in the calendar-filled
    daily series are dropped before the ratios are computed — and the
    annualisation factor applied to the surviving returns.

    Per the maintainer decision (2026-11-22): 365 for a 24/7 crypto book,
    252 for equities/FX/CFDs. Asset class comes from the existing
    classification — ``shared.venue_calendar.resolve_venue_calendar`` applied
    to the run's symbols, source and asset-class metadata. A book annualises
    at 365 only when EVERY symbol resolves to a continuous (24/7) calendar;
    a mixed book uses 252, the conservative choice.

    Trading dates are the union of each symbol's venue trading dates over
    the curve's span: a portfolio day is real when any venue was open, so
    only days every venue shares as closed (weekends for non-crypto books)
    are dropped. A symbol whose venue cannot be resolved falls back to the
    Monday–Friday grid — every non-crypto asset class is closed at least on
    weekends, and venue_calendar's contract is that an unknown venue is
    never treated as 24/7. A cached session calendar that does not cover
    the whole curve is likewise not authoritative and falls back the same
    way, so real trading days are never dropped on a partial calendar.

    ``trading_dates`` is ``None`` only when the curve's timestamps cannot be
    parsed — the return series is undefined then anyway.
    """
    normalized_symbols = [
        str(symbol).strip().upper()
        for symbol in (symbols or [])
        if str(symbol or "").strip()
    ]
    normalized_symbols = list(dict.fromkeys(normalized_symbols))

    calendars: list[venue_calendar.VenueCalendar | None] = []
    # The declared class decides, also against a broker schedule cached for the
    # symbol: otherwise the same dataset would annualise at 365 or 252 days
    # depending on whether someone fetched that schedule (#596).
    for symbol in normalized_symbols:
        symbol_source, symbol_class = (symbol_venues or {}).get(
            symbol, (data_source, asset_class)
        )
        if (
            str(symbol_class or "").strip().lower()
            in venue_calendar.CRYPTO_ASSET_CLASSES
        ):
            calendars.append(venue_calendar.ContinuousCalendar())
            continue
        try:
            calendars.append(
                venue_calendar.resolve_venue_calendar(
                    symbol=symbol,
                    asset_class=symbol_class,
                    source=symbol_source,
                    data_dir=str(data_dir) if data_dir else "",
                )
            )
        except Exception:  # except-kind: best-effort - counts as non-crypto daily
            logger.debug(
                "Venue calendar resolution failed for %s", symbol, exc_info=True
            )
            calendars.append(None)

    all_crypto = bool(normalized_symbols) and all(
        isinstance(calendar, venue_calendar.ContinuousCalendar)
        for calendar in calendars
    )
    periods = (
        CRYPTO_RETURN_PERIODS_PER_YEAR if all_crypto else DAILY_RETURN_PERIODS_PER_YEAR
    )

    try:
        stamps = curve_times(
            [point.time for point in equity_curve],
            errors="coerce",
            format="mixed",
        )
        first_ts = pd.Timestamp(stamps.min())
        last_ts = pd.Timestamp(stamps.max())
        start = first_ts.normalize()
        end = last_ts.normalize()
    except Exception:  # except-kind: best-effort - unparseable stamps yield no annualisation window
        logger.debug("Equity-curve timestamp parse failed", exc_info=True)
        return periods, None
    if pd.isna(first_ts) or pd.isna(last_ts):
        return periods, None

    # ``daily_bar_dates`` is close-aware for the session calendars (an FX or
    # broker daily bar only exists once its window has CLOSED), so it must
    # see the curve's real first/last instants — a normalized midnight end
    # would silently drop the final trading day's return.
    first_ts = first_ts.tz_localize("UTC") if first_ts.tzinfo is None else first_ts
    last_ts = last_ts.tz_localize("UTC") if last_ts.tzinfo is None else last_ts

    trading_dates: set[dt.date] = set()
    entries = normalized_symbols or [""]
    for _symbol, calendar in zip(
        entries,
        calendars + [None] * (len(entries) - len(calendars)),
        strict=True,
    ):
        if calendar is not None and calendar.covers_window(first_ts, last_ts):
            trading_dates.update(calendar.daily_bar_dates(first_ts, last_ts))
        else:
            # Unknown venue: never treated as 24/7 — keep the Monday–Friday
            # grid so weekends are still recognised as closed.
            day = start.date()
            last = end.date()
            while day <= last:
                if day.weekday() < 5:
                    trading_dates.add(day)
                day += dt.timedelta(days=1)
    return periods, trading_dates


def portfolio_return_convention(
    equity_curve: list[EquityPoint], venues: Sequence[Mapping[str, Any]]
) -> tuple[float, set[dt.date] | None]:
    """The convention of one backtest that trades the symbols of every component.

    ``venues`` holds one ``_result_venue_context`` per component. As for the
    symbols of a single book (``_resolve_return_convention``), a day counts when
    any component trades, and 365 applies only when all of them are 24/7 (#282).
    """
    conventions = [
        _resolve_return_convention(equity_curve=equity_curve, **venue) for venue in venues
    ]
    trading_dates: set[dt.date] = set()
    for _periods, dates in conventions:
        if dates is None:
            return DAILY_RETURN_PERIODS_PER_YEAR, None
        trading_dates |= dates
    return min(periods for periods, _dates in conventions), trading_dates


def net_trade_pnl(trade: Trade) -> float:
    """Net realized PnL for one trade (#84: never silently gross)."""
    if trade.net_pnl is not None:
        return float(trade.net_pnl)
    fees = float(trade.fees or 0.0)
    return float(trade.pnl) - fees


def _cagr_from_backtest_period(
    *,
    equity_curve: list[EquityPoint],
    trades: list[Trade],
    initial_capital: float = 0.0,
    backtest_start: str | None = None,
    backtest_end: str | None = None,
) -> float:
    if len(equity_curve) < 2:
        return 0.0

    equity_initial = (
        float(initial_capital)
        if math.isfinite(float(initial_capital)) and initial_capital > 0
        else float(equity_curve[0].equity)
    )
    equity_final = float(equity_curve[-1].equity)
    if equity_initial <= 0 or equity_final <= 0:
        return 0.0

    start_dt, end_dt = _resolve_backtest_period_bounds(
        equity_curve=equity_curve,
        trades=trades,
        backtest_start=backtest_start,
        backtest_end=backtest_end,
    )
    days = float((end_dt - start_dt).total_seconds()) / SECONDS_PER_DAY
    if days <= 0:
        return 0.0
    return (equity_final / equity_initial) ** (365.25 / days) - 1


def _resolve_backtest_period_bounds(
    *,
    equity_curve: list[EquityPoint],
    trades: list[Trade],
    backtest_start: str | None = None,
    backtest_end: str | None = None,
) -> tuple[pd.Timestamp, pd.Timestamp]:
    """Calendar-window bounds for CAGR annualization (#84).

    The old trade-span window (first entry -> last exit) exploded CAGR/Calmar
    for clustered trades. Annualize over the calendar backtest window, i.e.
    the equity-curve endpoints; trades are only a fallback when the curve
    carries no usable timestamps.
    """
    configured_start = (
        pd.to_datetime(backtest_start, utc=True, errors="coerce") if backtest_start else pd.NaT
    )
    configured_end = (
        pd.to_datetime(backtest_end, utc=True, errors="coerce") if backtest_end else pd.NaT
    )
    if (
        not pd.isna(configured_start)
        and not pd.isna(configured_end)
        and "T" not in str(backtest_end)
        and ":" not in str(backtest_end)
    ):
        configured_end = configured_end + pd.Timedelta(days=1) - pd.Timedelta(microseconds=1)
    if not pd.isna(configured_start) and not pd.isna(configured_end):
        if configured_end > configured_start:
            return pd.Timestamp(configured_start), pd.Timestamp(configured_end)

    try:
        equity_times = [
            pd.Timestamp(ts)
            for ts in curve_times(
                [point.time for point in equity_curve],
                errors="coerce",
                # Required: daily equity curves mix second-resolution inception
                # points with microsecond-resolution closes. Without "mixed",
                # pandas infers one format from the first element and silently
                # coerces every close to NaT, collapsing the annualization
                # window (and therefore CAGR/Calmar) to nothing.
                format="mixed",
            )
            if not pd.isna(ts)
        ]
    except Exception:  # except-kind: best-effort - falls back to the configured dates below
        logger.debug("Equity-curve timestamp parse failed", exc_info=True)
        equity_times = []

    if not pd.isna(configured_start) and pd.isna(configured_end):
        candidate_end = max(equity_times) if equity_times else configured_start
        if candidate_end > configured_start:
            return pd.Timestamp(configured_start), pd.Timestamp(candidate_end)
    if pd.isna(configured_start) and not pd.isna(configured_end):
        candidate_start = min(equity_times) if equity_times else configured_end
        if configured_end > candidate_start:
            return pd.Timestamp(candidate_start), pd.Timestamp(configured_end)

    if len(equity_times) >= 2:
        return min(equity_times), max(equity_times)

    trade_start_times: list[pd.Timestamp] = []
    trade_end_times: list[pd.Timestamp] = []

    for trade in trades:
        entry_ts = pd.to_datetime(str(trade.entry_time), utc=True, errors="coerce")
        if not pd.isna(entry_ts):
            trade_start_times.append(pd.Timestamp(entry_ts))

        # #123: a trade without exits has no end time (``last_exit_time``
        # raises instead of faking a zero-duration trade); it only contributes
        # its start to the window.
        if not trade.exits:
            continue
        exit_ts = pd.to_datetime(str(trade.last_exit_time), utc=True, errors="coerce")
        if not pd.isna(exit_ts):
            trade_end_times.append(pd.Timestamp(exit_ts))

    if trade_start_times and trade_end_times:
        return min(trade_start_times), max(trade_end_times)

    fallback_start = pd.Timestamp.now(tz="UTC")
    return fallback_start, fallback_start


def _safe_calmar_ratio(annualized_return: float, max_drawdown_pct: float) -> float:
    """Avoid exploding Calmar ratios when drawdown is effectively zero."""
    drawdown = abs(float(max_drawdown_pct))
    if not math.isfinite(float(annualized_return)) or not math.isfinite(drawdown):
        # A non-finite input is not a measurement: hand back NaN so the
        # finiteness loop in compute_stats names calmar_ratio undefined.
        # Returning 0.0 here would publish a fabricated ratio off the
        # tiny-drawdown shortcut below.
        return float("nan")
    if drawdown < MIN_CALMAR_DRAWDOWN:
        return 0.0
    return float(annualized_return) / drawdown


def _safe_qs(
    func,
    returns: pd.Series,
    *,
    undefined_metrics: set[str],
    metric_name: str,
    **kwargs,
) -> float | None:
    """Safely call a quantstats function; ``None`` means "unknown", not 0.

    ``undefined_metrics`` and ``metric_name`` are keyword-only without
    defaults on purpose: a call site that omits them fails loudly with a
    ``TypeError`` instead of silently skipping the undefined-metric naming.
    ``test_safe_qs_call_sites_pass_metric_naming_kwargs`` pins every call
    site in this module.

    Every ``None`` result — exception, null return, or non-finite number —
    names ``metric_name`` in ``undefined_metrics`` so a consumer can never
    read the missing value as a measured 0.
    """
    try:
        # Coerce before the finiteness check: quantstats returns numpy
        # scalars, and isinstance(result, float) misses np.float32 and kin.
        value = float(func(returns, **kwargs))
    except Exception as e:  # except-kind: best-effort - QuantStats failure is unknown, not 0.0
        logger.debug("QuantStats %s failed: %s", func.__name__, e, exc_info=True)
        undefined_metrics.add(metric_name)
        return None
    if not math.isfinite(value):
        undefined_metrics.add(metric_name)
        return None
    return value


# ─── Manual fallback helpers ─────────────────────────────────────────────────


def _describe_return_frequency(frequency: str, reason: str | None) -> str:
    """``<frequency>[:<reason>]`` for ``extras.equity_return_frequency``.

    A bare ``"unknown"`` told a consumer nothing beyond "something was off", so
    the reason is carried in the same field: ``"unknown:unparseable_equity_
    timestamps"`` says the equity curve had no readable clock, which is why
    Sharpe, Sortino and PSR are declared undefined. Known frequencies are reported
    unchanged so existing consumers keep matching on them.
    """
    if not reason:
        return frequency
    return f"{frequency}:{reason}"


def _duplicate_timestamp_count(equity_curve: list[EquityPoint]) -> int:
    if len(equity_curve) < 2:
        return 0
    try:
        timestamps = curve_times(
            [point.time for point in equity_curve],
            format="ISO8601",
            errors="coerce",
        )
    except (TypeError, ValueError):
        return 0
    valid = timestamps.dropna()
    return int(valid.duplicated(keep="first").sum())


def _empty_stats(risk_free_rate: float = DEFAULT_RISK_FREE_RATE) -> dict[str, Any]:
    return BacktestStats(
        extras={
            "risk_free_rate": float(risk_free_rate),
            "undefined_metrics": [
                "max_drawdown_pct",
                "max_drawdown_duration",
                "sharpe_ratio",
                "sortino_ratio",
                "calmar_ratio",
                "cagr",
                "total_return",
                "psr",
                "p_value",
            ],
            "equity_return_frequency": "none",
            "equity_return_periods_per_year": None,
            "duplicate_equity_timestamps": 0,
            "ruined": False,
            "ruin_time": None,
        }
    ).to_dict()


def _max_consecutive(pnls: list[float], positive: bool = False) -> int:
    """Compute max consecutive wins (positive=True) or losses (positive=False)."""
    max_streak = 0
    current = 0
    for p in pnls:
        if (positive and p > 0) or (not positive and p < 0):
            current += 1
            max_streak = max(max_streak, current)
        else:
            current = 0
    return max_streak


def _max_drawdown_pct_manual(equities: list[float]) -> float:
    """Compute max drawdown as a positive fraction (0.05 = 5%)."""
    if len(equities) < 2:
        return 0.0
    peak = equities[0]
    max_dd = 0.0
    for eq in equities:
        if eq > peak:
            peak = eq
        dd = (peak - eq) / peak if peak > 0 else 0
        if dd > max_dd:
            max_dd = dd
    return max_dd


def _realized_max_drawdown_pct(trades: list[Trade], initial_capital: float) -> float | None:
    """Balance (realized) max drawdown as a negative fraction, or None without trades.

    Replays net trade PnL in exit order starting from ``initial_capital`` — the
    account *balance*, blind to the paper PnL of open positions. The headline
    ``max_drawdown_pct`` uses the mark-to-market equity curve instead. With
    non-overlapping positions the realized figure is shallower than or equal
    to the headline; with concurrent positions it can be DEEPER (a realized
    loss offset by another open position's paper gain shows on the balance but
    not on the equity curve), so no ordering between the two may be assumed.
    """
    if not trades:
        return None
    if all(t.exits for t in trades) and text_order_is_time_order(
        [t.last_exit_time for t in trades]
    ):
        ordered = sorted(trades, key=lambda t: (t.last_exit_time, t.id))
    else:
        ordered = sorted(
            trades,
            key=lambda t: (
                # ``last_exit_time`` raises on an exit-less trade (#123); those
                # sort last, after every exited trade.
                pd.to_datetime(t.last_exit_time, utc=True, format="mixed", errors="coerce")
                if t.exits
                else pd.Timestamp.max.tz_localize("UTC"),
                t.id,
            ),
        )
    balance = float(initial_capital)
    balances = [balance]
    for trade in ordered:
        balance += net_trade_pnl(trade)
        balances.append(balance)
    return round(-_max_drawdown_pct_manual(balances), 6)


def _max_drawdown_duration(equities: list[float]) -> int:
    """Compute max drawdown duration in periods."""
    if len(equities) < 2:
        return 0
    peak = equities[0]
    max_dur = 0
    current_dur = 0
    for eq in equities:
        if eq >= peak:
            peak = eq
            current_dur = 0
        else:
            current_dur += 1
            max_dur = max(max_dur, current_dur)
    return max_dur


def _daily_returns(equities: list[float]) -> list[float]:
    """Compute period-over-period returns."""
    returns = []
    for i in range(1, len(equities)):
        if equities[i - 1] > 0:
            returns.append(equities[i] / equities[i - 1] - 1)
        else:
            returns.append(0.0)
    return returns


def _daily_returns_from_equity_curve(
    equity_curve: list[EquityPoint],
    *,
    trading_dates: set[dt.date] | None = None,
) -> list[float]:
    """Compute daily returns from an equity curve, falling back to raw period returns."""
    return _daily_return_values(
        _daily_returns_series_from_equity_curve(equity_curve, trading_dates=trading_dates),
        equity_curve,
    )


def _daily_return_values(
    daily_series: pd.Series | None, equity_curve: list[EquityPoint]
) -> list[float]:
    """The values of a curve's daily return series, or raw period returns without one."""
    if daily_series is not None and not daily_series.empty:
        return [float(value) for value in daily_series.tolist() if pd.notna(value)]

    if len(equity_curve) < 2:
        return []

    equities = [point.equity for point in equity_curve]
    return _daily_returns(equities)


def _one_sided_p_value(returns: list[float]) -> float:
    """One-sided p-value for mean returns > 0.

    1.0 on failure/empty input is intentional: it is the conservative
    "no evidence against the null" publication, never a fabricated significance.
    """
    try:
        clean_returns = [float(value) for value in returns if pd.notna(value)]
        if not clean_returns:
            return 1.0
        p_value_float = ratio_kernels.mean_above_zero_p_value(clean_returns)
        if math.isnan(p_value_float) or math.isinf(p_value_float):
            return 1.0
        return max(0.0, min(1.0, p_value_float))
    except Exception:  # except-kind: best-effort - failure degrades to the conservative p=1.0
        logger.debug("One-sided p-value computation failed", exc_info=True)
        return 1.0


def _period_risk_free_rate(
    risk_free_rate: float,
    periods: float = DAILY_RETURN_PERIODS_PER_YEAR,
) -> float:
    """Convert an annual risk-free rate to a per-period rate.

    The compound conversion ``(1 + rf) ** (1 / periods) - 1`` is what
    quantstats applies to the annual ``rf`` before differencing, so using it
    here is what keeps the manual fallback definitionally identical to the
    quantstats path (ADR D5, docs/cleanup-16d1-money-path-semantics.md).
    """
    return math.pow(1.0 + float(risk_free_rate), 1.0 / periods) - 1.0


def _sharpe_manual(
    returns: list[float],
    risk_free_rate: float,
    *,
    periods_per_year: float,
) -> float:
    """Annualized Sharpe ratio, definitionally identical to quantstats.

    Excess returns are ``r - rf_period``; the dispersion is the sample
    standard deviation (ddof=1, i.e. ``pandas.Series.std()``); the ratio is
    scaled by ``sqrt(periods_per_year)``.

    ``periods_per_year`` is the asset-class annualisation convention
    resolved by ``_resolve_return_convention`` (#229 maintainer decision
    2026-11-22): 252 for equities/FX/CFDs, 365 for an all-crypto (24/7)
    book. It is a required keyword — a silent fixed-252 default is exactly
    the convention that understated 24/7 Sharpes by sqrt(252/365), and a
    silent fixed-365 default would overstate business-day books by
    sqrt(365/252). ``DAILY_RETURN_PERIODS_PER_YEAR`` remains only as the
    named fallback for callers that cannot classify the book.
    """
    if len(returns) < 2:
        return 0.0
    period_rf = _period_risk_free_rate(risk_free_rate, periods=periods_per_year)
    excess = [float(value) - period_rf for value in returns]
    mean_excess = sum(excess) / len(excess)
    variance = sum((value - mean_excess) ** 2 for value in excess) / (len(excess) - 1)
    std = math.sqrt(variance) if variance > 0 else 0
    if std <= _CONSTANT_RETURNS_STD:
        return math.nan  # no dispersion: undefined, as on the quantstats path
    return (mean_excess / std) * math.sqrt(periods_per_year)


def _sortino_manual(
    returns: list[float],
    risk_free_rate: float,
    *,
    periods_per_year: float,
) -> float:
    """Annualized Sortino ratio, definitionally identical to quantstats.

    Numerator is the mean EXCESS return. Downside deviation is
    ``sqrt(sum(min(excess, 0) ** 2) / n)`` — every observation counts in the
    denominator, and only the negative excess returns contribute to the sum
    (the Red Rock Capital definition quantstats documents). Dividing by the
    count of losing periods instead, or deviating the raw returns rather than
    the excess returns, is a different ratio that does not match the
    quantstats path.

    Like :func:`_sharpe_manual` the annualisation is the asset-class
    ``periods_per_year`` convention (252 equities/FX/CFDs, 365 crypto),
    never a silent fixed value.
    """
    if len(returns) < 2:
        return 0.0
    period_rf = _period_risk_free_rate(risk_free_rate, periods=periods_per_year)
    excess = [float(value) - period_rf for value in returns]
    mean_excess = sum(excess) / len(excess)
    downside_variance = sum(min(value, 0.0) ** 2 for value in excess) / len(excess)
    downside_std = math.sqrt(downside_variance) if downside_variance > 0 else 0
    if downside_std == 0:
        return math.nan  # no losing day: undefined, as on the quantstats path
    return (mean_excess / downside_std) * math.sqrt(periods_per_year)


#: Standard deviation of daily returns at or below which the series counts as constant.
#: Float rounding leaves a constant series around 1e-16 instead of exactly 0; a series with
#: real dispersion is many orders of magnitude above this.
_CONSTANT_RETURNS_STD = 1e-12


def _probabilistic_sharpe(
    returns_series: pd.Series, sr_benchmark: float = 0.0
) -> float | None:
    """Probabilistic Sharpe Ratio of a returns series, with or without quantstats.
    PSR = Φ((SR - SR*) × √(n-1) / √(1 - skew×SR + ((kurt-1)/4)×SR²))
    Uses per-observation (non-annualized) SR for correct PSR calculation.
    """
    try:
        n = len(returns_series)
        if n < 10:
            return None
        mean_r = float(returns_series.mean())
        std_r = float(returns_series.std())
        if std_r <= _CONSTANT_RETURNS_STD:
            return None
        sr_obs = mean_r / std_r  # per-observation Sharpe (NOT annualized)
        skew = float(returns_series.skew())
        kurt = float(returns_series.kurtosis()) + 3  # pandas excess → raw kurtosis
        return psr_formula(sr_obs, sr_benchmark, n, skew, kurt)
    except Exception:  # except-kind: best-effort - PSR failure degrades to undefined (None)
        logger.debug("Probabilistic Sharpe computation failed", exc_info=True)
        return None


def psr_formula(sr: float, sr_bench: float, n: int, skew: float, kurt: float) -> float | None:
    """Core PSR formula: Φ((SR - SR*) × √(n-1) / √(1 - skew×SR + ((kurt-1)/4)×SR²))"""
    if not all(math.isfinite(v) for v in (sr, sr_bench, skew, kurt)):
        return None
    denom_inner = 1 - skew * sr + ((kurt - 1) / 4) * sr**2
    # NaN fails `<= 0`, so finiteness must be checked explicitly: a NaN
    # denominator would publish cdf(NaN) = NaN as a measured PSR.
    if not math.isfinite(denom_inner) or denom_inner <= 0:
        return None
    z = (sr - sr_bench) * math.sqrt(n - 1) / math.sqrt(denom_inner)
    if not math.isfinite(z):
        return None
    result = ratio_kernels.normal_cdf(z)
    return result if math.isfinite(result) else None


def daily_returns_moments(
    equity_curve: list[EquityPoint],
    *,
    trading_dates: set[dt.date] | None = None,
) -> dict[str, float] | None:
    """Moments of the daily returns, as the deflated Sharpe ratio needs them.

    Uses the same conventions as :func:`_probabilistic_sharpe` (sample
    standard deviation, pandas sample skewness, pandas excess kurtosis + 3),
    so a deflated Sharpe built from these moments with a single trial equals
    the PSR reported in the stats. ``trading_dates`` applies the same
    calendar-filled-row drop the canonical stats use (#229), keeping the
    DSR moments on the identical observation set.

    Returns ``None`` when the moments are undefined: fewer than four daily
    returns (sample kurtosis needs four), or a standard deviation that is
    undefined or zero up to float rounding. Keys:

    - ``count``: number of daily return observations
    - ``sharpe_per_obs``: per-observation Sharpe, NOT annualised
    - ``skew``: skewness (normal = 0)
    - ``kurtosis``: non-excess kurtosis (normal = 3)
    """
    returns = _daily_returns_series_from_equity_curve(
        equity_curve, trading_dates=trading_dates
    )
    if returns is None or len(returns) < 2:
        return None
    std_r = float(returns.std())
    if not math.isfinite(std_r) or std_r <= _CONSTANT_RETURNS_STD:
        return None
    skew = float(returns.skew())
    kurtosis = float(returns.kurtosis()) + 3.0
    if not (math.isfinite(skew) and math.isfinite(kurtosis)):
        return None
    return {
        "count": len(returns),
        "sharpe_per_obs": float(returns.mean()) / std_r,
        "skew": skew,
        "kurtosis": kurtosis,
    }


def daily_returns_moments_for_result(
    result: BacktestResult,
) -> dict[str, float] | None:
    """``daily_returns_moments`` on a result's own venue context (#229).

    Resolves the same trading-day grid ``compute_stats_for_result`` uses, so
    the deflated-Sharpe moments describe the identical observation set as the
    reported PSR.
    """
    equity_curve = result.equity_curve or []
    if not equity_curve:
        return None
    context = _result_venue_context(result)
    _periods, trading_dates = _resolve_return_convention(
        equity_curve=equity_curve, **context
    )
    return daily_returns_moments(equity_curve, trading_dates=trading_dates)
