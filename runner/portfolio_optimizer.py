"""
Portfolio Asset Allocation Optimizer with Bayesian Optimization.

Optimizes strategy weights for maximum Sharpe ratio with negative correlation (diversification).
Uses Optuna for Bayesian optimization with correlation penalty.
Supports Out-of-Sample (OOS) train/test split for walk-forward validation.
"""

from __future__ import annotations

import argparse
import json
import logging
import math
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import date, datetime, timezone
from functools import cache, cached_property
from pathlib import Path
from typing import Any, Callable
from uuid import uuid4

import numpy as np
import optuna
import pandas as pd

from runner.daily_equity import align_to_common_days
from runner.engines.contract import LOSS_BREAKER_PORTFOLIO_JOB_SET_MESSAGE
from runner.job import JobResult, JobSpec, expand_job_set, load_spec, run_jobs
from runner.stats import (
    DAILY_RETURN_PERIODS_PER_YEAR,
    DEFAULT_RISK_FREE_RATE,
    STAT_SAMPLE_VALIDITY,
    STATS_CONVENTION_VERSION,
    DailyReturnRows,
    StatSampleValidity,
    _result_venue_context,
    _sharpe_manual,
    daily_return_rows,
    daily_returns_from_equity_series,
    portfolio_return_convention,
)
from runner.window_workers import MAX_WORKERS_ARG_HELP, runs_at_once
from shared.atomic_io import write_text_atomically
from shared.constants import OPTIMIZATIONS_DIR
from shared.loss_breaker import run_used_loss_breaker
from shared.models import BacktestResult, EquityPoint
from shared.strategy_registry import DEFAULT_STRATEGIES_DIR

logger = logging.getLogger(__name__)


#: Minimum number of distinct DAILY out-of-sample observations before OOS
#: Sharpe/drawdown statistics are meaningful (#133). Counted as distinct UTC
#: dates of the aligned OOS timestamps — intraday bars on the same day are one
#: observation because risk-adjusted ratios need one sample per trading day,
#: not one per bar.
MIN_OOS_DAILY_OBSERVATIONS = 20

#: Other spellings of the withheld metrics. ``compute_stats`` emits none of
#: them; the comment names who does. No in-repo path hands these payloads to
#: ``withhold_oos_risk_metrics`` today, so they only guard an engine that
#: reports its own stats under such a name (#695).
OOS_RISK_METRIC_ALIASES = frozenset(
    {
        # ``_build_optimization_result`` below and
        # ``shared/models.py::PortfolioStats``.
        "sharpe",
        "max_drawdown",
        # ``shared/models.py::PortfolioStats``.
        "sortino",
        "calmar",
    }
)

#: Metrics that are meaningless on an undersized out-of-sample holdout (#133),
#: from the declaration of their owner, ``runner/stats.py::STAT_SAMPLE_VALIDITY``.
#: Factual fields (trade counts, PnL, returns) stay: they describe what
#: happened, not whether it is statistically meaningful.
OOS_RISK_METRIC_KEYS = OOS_RISK_METRIC_ALIASES | {
    key
    for key, validity in STAT_SAMPLE_VALIDITY.items()
    if validity is StatSampleValidity.SAMPLE_SIZE_DEPENDENT
}

#: Metrics an undersized holdout still publishes, but with a warning (#695).
OOS_FLAGGED_METRIC_KEYS = frozenset(
    key
    for key, validity in STAT_SAMPLE_VALIDITY.items()
    if validity is StatSampleValidity.SAMPLE_SIZE_DEPENDENT_FLAGGED
)


def withhold_oos_risk_metrics(stats: Mapping[str, Any]) -> dict[str, Any]:
    """Drop ``OOS_RISK_METRIC_KEYS`` from OOS stats below the daily minimum."""
    return {
        key: value
        for key, value in dict(stats).items()
        if key not in OOS_RISK_METRIC_KEYS
    }


def short_sample_metrics(stats: Mapping[str, Any], *, undersized: bool) -> list[str]:
    """Published keys of ``stats`` that too few OOS days make unreliable.

    Empty for a holdout that is long enough. The values themselves stay in the
    stats; this list is the warning next to them.
    """
    if not undersized:
        return []
    return sorted(OOS_FLAGGED_METRIC_KEYS & stats.keys())


def daily_observation_count(times: Any) -> int:
    """Distinct UTC calendar dates covered by equity-curve timestamps."""
    days: set[Any] = set()
    for value in times or []:
        ts = _parse_time_to_ts(value)
        if ts:
            days.add(datetime.fromtimestamp(ts, tz=timezone.utc).date())
    return len(days)


@dataclass
class StrategyEquityPoint:
    """Equity point from a single strategy backtest."""

    time: int  # Unix timestamp in seconds
    equity: float


class ComponentCurve(list[StrategyEquityPoint]):
    """Equity points of one backtest, with the venues its symbols trade on."""

    def __init__(self, points: Iterable[StrategyEquityPoint], venue: dict[str, Any]) -> None:
        super().__init__(points)
        #: ``runner.stats._result_venue_context`` of the backtest.
        self.venue = venue


#: Venue of a curve that came without one: Monday to Friday, 252 days.
_UNKNOWN_VENUE: dict[str, Any] = {
    "symbols": None,
    "data_source": None,
    "asset_class": None,
    "data_dir": None,
}


@dataclass(frozen=True)
class ReturnBasis:
    """How the rows of an equity matrix become the returns of the Sharpe."""

    index: pd.DatetimeIndex
    periods_per_year: float
    trading_dates: set[date] | None

    def daily_returns(self, equity: np.ndarray) -> pd.Series:
        return daily_returns_from_equity_series(
            pd.Series(equity, index=self.index, dtype=float), self.trading_dates
        )

    @cached_property
    def _daily_rows(self) -> DailyReturnRows:
        return daily_return_rows(self.index, self.trading_dates)

    def daily_return_values(self, equity: np.ndarray) -> list[float]:
        """``daily_returns(equity).tolist()`` for a finite, positive ``equity``."""
        return self._daily_rows.returns(equity).tolist()


def _return_basis(timestamps: list[int], venues: list[dict[str, Any]]) -> ReturnBasis:
    """The return convention of a single backtest over all components (#282)."""
    # The convention reads only the first and the last instant of the curve, and
    # reads them again for every component.
    span = [min(timestamps), max(timestamps)] if timestamps else []
    periods, trading_dates = portfolio_return_convention(
        [EquityPoint(time=_point_time_iso(time), equity=1.0) for time in span],
        [{**_UNKNOWN_VENUE, **venue} for venue in venues or [{}]],
    )
    return ReturnBasis(
        index=pd.DatetimeIndex(pd.to_datetime(timestamps, unit="s", utc=True)),
        periods_per_year=periods,
        trading_dates=trading_dates,
    )


def _try_parse_time_to_ts(time_str: str | int) -> float | None:
    """Parse time string (ISO or Unix timestamp) to Unix seconds, or None."""
    if type(time_str) is int:  # what every loaded curve holds
        return float(time_str)
    if time_str is None or time_str == "":
        return None
    try:
        if isinstance(time_str, str):
            dt = datetime.fromisoformat(time_str.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.timestamp()
    except (ValueError, AttributeError, TypeError):
        pass
    # Fall back to Unix timestamp as int or float
    try:
        return float(time_str)
    except (ValueError, TypeError):
        pass
    try:
        parsed_timestamp = pd.Timestamp(time_str)
        if not pd.isna(parsed_timestamp):
            if parsed_timestamp.tzinfo is None:
                parsed_timestamp = parsed_timestamp.tz_localize("UTC")
            return parsed_timestamp.timestamp()
    except (ValueError, TypeError, OverflowError):
        pass
    return None


def _parse_time_to_ts(time_str: str | int) -> float:
    """Parse time string (ISO or Unix timestamp) to Unix timestamp (seconds)."""
    parsed = _try_parse_time_to_ts(time_str)
    return 0.0 if parsed is None else parsed


def _point_time_iso(timestamp: Any) -> str:
    """ISO-8601 UTC rendering of an equity-point timestamp (epoch or ISO)."""
    parsed = _try_parse_time_to_ts(timestamp)
    if parsed is None or not math.isfinite(parsed):
        raise ValueError(f"unparseable equity timestamp: {timestamp!r}")
    return datetime.fromtimestamp(parsed, tz=timezone.utc).isoformat()


def _split_equity_curves_by_time(
    curves: list[list[StrategyEquityPoint]],
    train_months: int | None,
    test_months: int | None,
) -> tuple[list[list[StrategyEquityPoint]], list[list[StrategyEquityPoint]]]:
    """Split equity curves into train (IS) and test (OOS) by time.

    Args:
        curves: List of equity curves for each strategy
        train_months: Number of months for training period (from start). Only
            applied when test_months is set; if None, use all data before the
            test period.
        test_months: Number of months for testing period (from end). If None, no OOS split.

    Returns:
        Tuple of (train_curves, test_curves). test_curves may be empty if test_months is None.
    """
    if not curves or test_months is None or test_months <= 0:
        return curves, []

    # Find overall time range across all curves
    all_timestamps: list[float] = []
    for curve in curves:
        for pt in curve:
            ts = _parse_time_to_ts(pt.time)
            all_timestamps.append(ts)

    if not all_timestamps:
        return curves, []

    min_ts = min(all_timestamps)
    max_ts = max(all_timestamps)

    seconds_per_month = 30 * 24 * 60 * 60
    test_start_ts = max_ts - (test_months * seconds_per_month)

    # If train_months specified, limit training data to first N months
    if train_months is not None and train_months > 0:
        train_end_ts = min_ts + (train_months * seconds_per_month)
        # Ensure train period doesn't overlap with test period
        if train_end_ts >= test_start_ts:
            train_end_ts = test_start_ts
    else:
        train_end_ts = test_start_ts

    train_curves: list[list[StrategyEquityPoint]] = []
    test_curves: list[list[StrategyEquityPoint]] = []

    for curve in curves:
        train_curve = []
        test_curve = []
        for pt in curve:
            ts = _parse_time_to_ts(pt.time)
            if ts < train_end_ts:
                train_curve.append(pt)
            elif ts >= test_start_ts:
                test_curve.append(pt)
            # Points between train_end_ts and test_start_ts are excluded (gap)
        train_curves.append(train_curve)
        test_curves.append(test_curve)

    return train_curves, test_curves


def _equity_window_bounds(
    start_date: str | None, end_date: str | None
) -> tuple[float | None, float | None]:
    """Epoch-second bounds of an equity window; a date-only end is inclusive."""
    start_ts = _equity_window_boundary(start_date, "start_date")
    end_ts = _equity_window_boundary(end_date, "end_date")
    if end_ts is not None and _is_date_only_end(end_date):
        # A date-only end_date is inclusive: nudge to end-of-day minus 1µs
        # so timestamps on that day pass the <= check.
        end_ts += 86_400.0 - 1e-6
    return start_ts, end_ts


def _equity_points_from_result(
    result: BacktestResult,
    start_date: str | None = None,
    end_date: str | None = None,
) -> list[StrategyEquityPoint]:
    """Extract portfolio equity points from any persisted backtest result."""
    if not result.equity_curve:
        return []
    points = []
    start_ts, end_ts = _equity_window_bounds(start_date, end_date)
    for point in result.equity_curve:
        time_ts = _try_parse_time_to_ts(point.time)
        if time_ts is None or not math.isfinite(time_ts):
            raise ValueError(
                f"unparseable equity point time {point.time!r} in backtest "
                f"{result.meta.id!r}"
            )
        if start_ts is not None and time_ts < start_ts:
            continue
        if end_ts is not None and time_ts > end_ts:
            continue
        if math.isfinite(float(point.equity)):
            points.append(StrategyEquityPoint(time=int(time_ts), equity=float(point.equity)))
    return ComponentCurve(points, _result_venue_context(result))


def _load_strategy_equity(
    backtest_id: str,
    start_date: str | None = None,
    end_date: str | None = None,
) -> list[StrategyEquityPoint]:
    """Load an equity curve for a strategy backtest from SQLite (C3).

    Load errors surface with the backtest id attached instead of decaying
    into an empty curve and a late, misleading "need 2 curves" error.
    An id with genuinely no usable points still returns [] (caller decides).
    A run that used ``rules.loss_breaker``, or whose rules cannot be read, is
    refused.
    """
    try:
        from shared.backtest_store import load_backtest_result

        result = load_backtest_result(backtest_id)
    except Exception as exc:  # except-kind: propagate - wrapped in ValueError with backtest id
        raise ValueError(
            f"Could not load equity curve for backtest {backtest_id!r}: {exc}"
        ) from exc
    if result is None:
        raise ValueError(f"Unknown backtest id {backtest_id!r}: no stored result")
    try:
        used_loss_breaker = run_used_loss_breaker(result.meta.data)
    except ValueError as exc:
        raise ValueError(
            f"Cannot tell whether backtest {backtest_id!r} ran with "
            f"rules.loss_breaker: {exc}"
        ) from exc
    if used_loss_breaker:
        raise ValueError(
            f"Backtest {backtest_id!r} ran with rules.loss_breaker: it measured the "
            "breaker on its own curve against the full initial_capital, so losses "
            "spread over the portfolio never trip it for the account. Use a "
            "backtest without the rule (#658)"
        )
    return _equity_points_from_result(result, start_date=start_date, end_date=end_date)


def _load_job_result_equity(
    job: JobResult,
    start_date: str | None = None,
    end_date: str | None = None,
) -> list[StrategyEquityPoint]:
    """Load the equity curve a ``run_job`` artifact persisted."""
    label = job.directory.name
    try:
        result = BacktestResult.load(job.result_path)
    except Exception as exc:  # except-kind: propagate - wrapped in ValueError with job label
        raise ValueError(
            f"Could not load equity curve for job {label!r}: {exc}"
        ) from exc
    return _equity_points_from_result(result, start_date=start_date, end_date=end_date)


def _normalize_weights(weights: np.ndarray) -> np.ndarray:
    """Normalize weights to sum to one, pruning degenerate trials (#87).

    An all-zero / non-finite weight vector carries no allocation information;
    silently promoting it to equal-weight let a degenerate trial become the
    best trial. Raise so the Optuna objective fails (and is caught) instead.
    """
    weights = np.asarray(weights, dtype=float)
    if weights.size == 0:
        return weights

    total = weights.sum()
    if not np.isfinite(total) or total <= 0:
        raise ValueError(
            "Degenerate weight vector (zero or non-finite sum) — trial pruned "
            "instead of falling back to equal-weight."
        )
    normalized = weights / total
    if not bool(np.all(np.isfinite(normalized))):
        raise ValueError("Non-finite normalized weights — trial pruned.")
    return normalized


def _common_timestamps(
    curves: list[list[StrategyEquityPoint]],
    require_overlap: bool,
) -> list[int]:
    """Return timestamps that are valid for all strategy lifetimes."""
    if require_overlap:
        common_times = {point.time for point in curves[0]}
        for curve in curves[1:]:
            common_times &= {point.time for point in curve}
        return sorted(common_times)

    window_start = max(min(point.time for point in curve) for curve in curves)
    window_end = min(max(point.time for point in curve) for curve in curves)
    if window_start > window_end:
        return []
    return sorted(
        {
            point.time
            for curve in curves
            for point in curve
            if window_start <= point.time <= window_end
        }
    )


def _with_common_days(
    curves: list[list[StrategyEquityPoint]],
) -> list[list[StrategyEquityPoint]]:
    """Make curves saved at different resolutions or bar sizes share their times."""
    pairs = [[(point.time, point.equity) for point in curve] for curve in curves]
    return [
        [StrategyEquityPoint(time=time, equity=equity) for time, equity in curve]
        for curve in align_to_common_days(pairs)
    ]


def _aligned_curve_values(
    curve: list[StrategyEquityPoint],
    sorted_times: list[int],
    require_overlap: bool,
) -> list[float]:
    """Align one curve to prepared timestamps without crossing its lifetime."""
    equity_values = {point.time: point.equity for point in curve}
    if require_overlap:
        return [equity_values[timestamp] for timestamp in sorted_times]

    prior_times = [timestamp for timestamp in equity_values if timestamp <= sorted_times[0]]
    last_value = equity_values[max(prior_times)]
    aligned_values = []
    for timestamp in sorted_times:
        last_value = equity_values.get(timestamp, last_value)
        aligned_values.append(last_value)
    return aligned_values


def _align_equity_curves(
    curves: list[list[StrategyEquityPoint]],
    require_overlap: bool = False,
) -> np.ndarray:
    """Align equity curves to common timestamps, return as 2D array.

    Args:
        curves: List of equity curves for each strategy
        require_overlap: If True, only use timestamps present in ALL curves.
                         If False (default), use the union of timestamps within
                         the common covered time window, with forward-fill.
    """
    if not curves or any(not curve for curve in curves):
        return np.empty((0, 0))

    sorted_times = _common_timestamps(curves, require_overlap)
    if not sorted_times:
        return np.empty((0, len(curves)))

    aligned_columns = [
        _aligned_curve_values(curve, sorted_times, require_overlap) for curve in curves
    ]
    return np.array(aligned_columns, dtype=float).T


def _normalize_equity_matrix(equity_matrix: np.ndarray) -> np.ndarray:
    matrix = np.asarray(equity_matrix, dtype=float)
    if matrix.ndim != 2 or matrix.shape[0] == 0 or matrix.shape[1] == 0:
        return np.empty((0, 0))
    baseline = matrix[0]
    if (
        not np.all(np.isfinite(matrix))
        or not np.all(np.isfinite(baseline))
        or np.any(baseline <= 0)
    ):
        raise ValueError("equity matrix must be finite and have a positive first observation")
    normalized = matrix / baseline
    if not np.all(np.isfinite(normalized)) or np.any(normalized <= 0):
        raise ValueError("normalized equity matrix must be finite and positive")
    return normalized


def _period_percentage_returns(equity_matrix: np.ndarray) -> np.ndarray:
    matrix = np.asarray(equity_matrix, dtype=float)
    if matrix.ndim != 2 or matrix.shape[0] < 2:
        return np.empty((0, matrix.shape[1] if matrix.ndim == 2 else 0))
    previous = matrix[:-1]
    current = matrix[1:]
    valid = np.isfinite(previous) & np.isfinite(current) & (previous > 0)
    returns = np.full((previous.shape[0], matrix.shape[1]), np.nan, dtype=float)
    with np.errstate(divide="ignore", invalid="ignore"):
        np.divide(current - previous, previous, out=returns, where=valid)
    return returns[np.all(np.isfinite(returns), axis=1)]


def _compute_correlation_matrix(returns: np.ndarray) -> np.ndarray:
    """Compute correlation matrix of strategy returns.

    A component without variance (no trade in the window) correlates with
    nothing, but its diagonal stays 1: a 0 there would turn the diversification
    penalty into a bonus for holding it.
    """
    if returns.shape[0] < 2 or returns.shape[1] < 2:
        return np.eye(returns.shape[1])
    with np.errstate(divide="ignore", invalid="ignore"):
        corr = np.nan_to_num(np.corrcoef(returns.T), nan=0.0)
    np.fill_diagonal(corr, 1.0)
    return corr


def _portfolio_sharpe_from_weights(
    weights: np.ndarray,
    equity_matrix: np.ndarray,
    basis: ReturnBasis | None = None,
) -> tuple[float | None, float]:
    """Compute portfolio Sharpe and max drawdown from weights.

    The Sharpe is the one a single backtest with this equity curve reports
    (``runner/stats.py``, #282): daily returns, sample deviation, 365 periods a
    year for an all-24/7 book and 252 otherwise. It is ``None`` where that is
    undefined (constant returns, fewer than two days). The drawdown is measured
    on every row. Without ``basis`` each row counts as one day of a 252-day book.
    """
    if equity_matrix.size == 0 or equity_matrix.shape[0] < 2 or len(weights) == 0:
        return 0.0, 1.0

    return _measure_weights(weights, _normalize_equity_matrix(equity_matrix), basis)


def _measure_weights(
    weights: np.ndarray, normalized_matrix: np.ndarray, basis: ReturnBasis | None
) -> tuple[float | None, float]:
    """:func:`_portfolio_sharpe_from_weights` on an already normalized matrix."""
    portfolio_eq = normalized_matrix @ weights
    if not np.all(np.isfinite(portfolio_eq)) or np.any(portfolio_eq <= 0):
        raise ValueError("portfolio equity must be finite and positive")
    if basis is None:
        returns = (np.diff(portfolio_eq) / portfolio_eq[:-1]).tolist()
        periods_per_year = DAILY_RETURN_PERIODS_PER_YEAR
    else:
        returns = basis.daily_return_values(portfolio_eq)
        periods_per_year = basis.periods_per_year
    sharpe: float | None = None
    if len(returns) >= 2:
        measured = _sharpe_manual(
            returns, DEFAULT_RISK_FREE_RATE, periods_per_year=periods_per_year
        )
        sharpe = measured if math.isfinite(measured) else None

    peak = np.maximum.accumulate(portfolio_eq)
    drawdown = (peak - portfolio_eq) / peak
    max_dd = float(np.max(drawdown))

    return sharpe, max_dd


def _weighted_correlation_penalty(weights: np.ndarray, correlation_matrix: np.ndarray) -> float:
    """Per-trial diversification penalty (#87).

    The old constant (mean off-diagonal of the unweighted IS returns,
    subtracted from every trial) was invisible to the optimization. This is
    the weight-weighted off-diagonal mass ``w @ (C - I) @ w``: concentrated
    bets on correlated pairs pay more than diversified ones.
    """
    weights = np.asarray(weights, dtype=float)
    if weights.size == 0 or correlation_matrix.size == 0:
        return 0.0
    centered = np.asarray(correlation_matrix, dtype=float) - np.eye(weights.size)
    return float(weights @ centered @ weights)


def _build_objective(
    backtest_ids: list[str],
    equity_matrix: np.ndarray,
    returns: np.ndarray,
    target_sharpe: float = 0.0,
    basis: ReturnBasis | None = None,
) -> Callable[[optuna.Trial], float]:
    """Build the Optuna objective for the prepared in-sample data."""
    correlation_matrix = _compute_correlation_matrix(returns)

    @cache
    def normalized_matrix() -> np.ndarray:
        return _normalize_equity_matrix(equity_matrix)

    def objective(trial: optuna.Trial) -> float:
        weights_raw = [
            trial.suggest_float(f"weight_{index}", 0.0, 1.0) for index in range(len(backtest_ids))
        ]
        weights = _normalize_weights(np.array(weights_raw))
        if equity_matrix.size == 0 or equity_matrix.shape[0] < 2:
            measured, max_drawdown = _portfolio_sharpe_from_weights(weights, equity_matrix, basis)
        else:
            measured, max_drawdown = _measure_weights(weights, normalized_matrix(), basis)
        # The search needs a number: a book without a Sharpe ranks as one of 0.
        sharpe = 0.0 if measured is None else measured
        # #87: per-trial weighted penalty — weight-dependent, so the
        # optimizer can actually see diversification.
        penalty = _weighted_correlation_penalty(weights, correlation_matrix)
        score = sharpe - (5.0 * penalty) - (3.0 * max(0, max_drawdown - 0.3))
        score -= max(0.0, float(target_sharpe) - sharpe)

        trial.report(sharpe, trial.number)
        return -score

    return objective


def _run_optimization(
    objective: Callable[[optuna.Trial], float],
    n_trials: int,
    progress_callback: Callable[[float, str], None] | None,
) -> optuna.Study:
    """Run the requested trials and report progress in ten-trial increments."""
    if n_trials <= 0:
        raise ValueError("n_trials must be > 0")
    study = optuna.create_study(direction="minimize")
    for trial_index in range(n_trials):
        try:
            study.optimize(objective, n_trials=1, catch=())
        except ValueError as exc:
            logger.warning(
                "Portfolio optimization trial %d failed: %s",
                trial_index + 1,
                exc,
            )
        completed_trials = trial_index + 1
        if progress_callback and completed_trials % 10 == 0:
            progress_callback(
                completed_trials / n_trials * 100,
                f"Trial {completed_trials}/{n_trials}",
            )
    return study


def _build_oos_equity_curve(
    test_curves: list[list[StrategyEquityPoint]],
    best_weights: np.ndarray,
) -> list[dict[str, float | int]]:
    if not test_curves or len(test_curves) < 2:
        return []
    timestamps = _common_timestamps(test_curves, require_overlap=True)
    matrix = _align_equity_curves(test_curves, require_overlap=True)
    if matrix.size == 0 or matrix.shape[0] < 2 or matrix.shape[1] != len(best_weights):
        return []
    matrix = _normalize_equity_matrix(matrix)
    portfolio = matrix @ best_weights
    return [
        {"time": int(timestamp), "equity": float(equity)}
        for timestamp, equity in zip(timestamps, portfolio, strict=False)
        if math.isfinite(float(equity))
    ]


def _compute_oos_metrics(
    test_curves: list[list[StrategyEquityPoint]],
    best_weights: np.ndarray,
    *,
    min_daily_observations: int = MIN_OOS_DAILY_OBSERVATIONS,
    basis: ReturnBasis | None = None,
) -> tuple[float | None, float | None]:
    """Compute OOS metrics when enough daily observations are aligned.

    Below ``min_daily_observations`` distinct daily observations the OOS
    window is rejected: Sharpe/drawdown over a handful of bars is noise, not
    evidence (#133). A window whose returns are constant has a drawdown but no
    Sharpe.
    """
    if not test_curves:
        return None, None

    timestamps = _common_timestamps(test_curves, require_overlap=True)
    if daily_observation_count(timestamps) < min_daily_observations:
        return None, None

    oos_equity_matrix = _align_equity_curves(test_curves, require_overlap=True)
    if (
        oos_equity_matrix.size == 0
        or oos_equity_matrix.shape[0] < 2
        or oos_equity_matrix.shape[1] < 2
    ):
        return None, None
    # The trading days must come from the OOS timestamps, not the IS matrix.
    return _portfolio_sharpe_from_weights(
        best_weights, oos_equity_matrix, basis or _return_basis(timestamps, [])
    )


def _build_optimization_result(
    backtest_ids: list[str],
    best_weights: np.ndarray,
    sharpe: float | None,
    max_drawdown: float,
    correlation_matrix: np.ndarray,
    n_trials: int,
    train_months: int | None,
    test_months: int | None,
    oos_metrics: tuple[float | None, float | None],
    target_sharpe: float = 0.0,
    oos_equity_curve: list[dict[str, float | int]] | None = None,
    train_start: str | None = None,
    train_end: str | None = None,
    test_start: str | None = None,
    test_end: str | None = None,
    oos_daily_observations: int = 0,
    min_oos_daily_observations: int = MIN_OOS_DAILY_OBSERVATIONS,
    equity_window: dict[str, str] | None = None,
    oos_daily_returns: pd.Series | None = None,
    periods_per_year: float | None = None,
) -> tuple[dict[str, Any], Path]:
    """Build the persisted result and its output path."""
    now = datetime.now(timezone.utc)
    optimization_id = (
        f"portfolio_{len(backtest_ids)}strat_{now.strftime('%Y%m%d_%H%M%S')}_{uuid4().hex}"
    )
    output_path = OPTIMIZATIONS_DIR / f"{optimization_id}.json"
    result: dict[str, Any] = {
        "id": optimization_id,
        "file": output_path.name,
        "created_at": now.isoformat(),
        "backtest_ids": backtest_ids,
        # One weight per backtest id, by construction: `strict=True` makes a
        # backtest that has no weight fail here instead of silently inheriting
        # the weight of the next one.
        "weights": {
            backtest_id: float(weight)
            for backtest_id, weight in zip(backtest_ids, best_weights, strict=True)
        },
        "sharpe": sharpe,
        "max_drawdown": max_drawdown,
        "correlation_matrix": {
            backtest_ids[row]: {
                backtest_ids[column]: float(correlation_matrix[row, column])
                for column in range(len(backtest_ids))
            }
            for row in range(len(backtest_ids))
        },
        "n_trials": n_trials,
        "target_sharpe": float(target_sharpe),
        "target_met": sharpe is not None and bool(sharpe >= target_sharpe),
        "target_shortfall": max(0.0, float(target_sharpe) - float(sharpe or 0.0)),
        # An artifact without these two was annualised at the measured density of
        # its timestamps (#353); its Sharpe does not compare with this one (#282).
        "stats_convention_version": STATS_CONVENTION_VERSION,
        "equity_return_periods_per_year": periods_per_year,
    }
    if equity_window:
        result["equity_window"] = equity_window

    oos_sharpe, oos_max_drawdown = oos_metrics
    # #87: oos_status is always persisted — missing OOS must be
    # distinguishable from "not requested".
    oos_requested = test_months is not None or any(
        value is not None for value in (train_start, train_end, test_start, test_end)
    )
    # The drawdown says whether OOS was measured: a flat window has no Sharpe.
    if oos_max_drawdown is not None:
        oos_status = "available"
    elif oos_requested:
        if oos_daily_observations == 0:
            # No common timestamp at all: the curves never overlapped in the
            # test window, which is a different failure than too-few-days.
            oos_status = "insufficient_overlap"
        elif oos_daily_observations < min_oos_daily_observations:
            # Enough aligned rows may exist, but too few distinct DAYS: the
            # OOS statistics would be computed on noise (#133).
            oos_status = "insufficient_oos_bars"
        else:
            oos_status = "insufficient_overlap"
    else:
        oos_status = "no_oos_requested"
    result["oos_status"] = oos_status
    result["oos_daily_observations"] = int(oos_daily_observations)
    result["min_oos_daily_observations"] = int(min_oos_daily_observations)
    if oos_max_drawdown is not None:
        result["oos_sharpe"] = oos_sharpe
        result["oos_max_drawdown"] = oos_max_drawdown
        result["oos_split"] = {
            "train_months": train_months,
            "test_months": test_months,
            "train_start": train_start,
            "train_end": train_end,
            "test_start": test_start,
            "test_end": test_end,
        }
        if oos_equity_curve:
            result["oos_equity_curve"] = oos_equity_curve
        if oos_daily_returns is not None:
            result["oos_daily_returns"] = [
                {"time": day.date().isoformat(), "return": float(value)}
                for day, value in oos_daily_returns.items()
            ]
    return result, output_path


#: The compact ISO date the time parser reads as a date, not a Unix time.
_COMPACT_DATE_RE = re.compile(r"\d{8}")


def _equity_window_boundary(value: str | None, label: str) -> float | None:
    """Strict parse for equity-window bounds: an unparseable date must
    raise, not silently become epoch (0.0) and filter the wrong side of
    the curve."""
    if not value:
        return None
    parsed = _try_parse_time_to_ts(value)
    if parsed is None or not math.isfinite(parsed):
        raise ValueError(f"Invalid portfolio {label}: {value!r}")
    return parsed


def _is_date_only_end(value: Any) -> bool:
    """True when ``value`` spells a bare date, not a timestamp — only these
    get the inclusive end-of-day nudge. A compact ``YYYYMMDD`` counts too
    (#650): ``_try_parse_time_to_ts`` reads exactly that unpadded spelling
    as a date. A padded or fractional variant (``" 20240131 "``,
    ``"20240131.0"``) is read there as a Unix timestamp, so it is one here
    too. Any other numeric string is a Unix timestamp, including a negative
    (pre-1970) one: ``"-1704067200"`` must not be read as a date."""
    if isinstance(value, (int, float)):
        return False
    if isinstance(value, str) and _COMPACT_DATE_RE.fullmatch(value):
        try:
            date.fromisoformat(value)
        except ValueError:
            return False
        return True
    raw = str(value).strip()
    try:
        float(raw)
    except ValueError:
        pass
    else:
        return False
    return "T" not in raw and ":" not in raw


def _explicit_boundary(value: str, *, is_end: bool = False) -> float:
    timestamp = _parse_time_to_ts(value)
    if not math.isfinite(timestamp) or timestamp <= 0:
        raise ValueError(f"Invalid portfolio boundary: {value!r}")
    if is_end and _is_date_only_end(value):
        timestamp += 86_400.0 - 1e-6
    return timestamp


def _explicit_boundary_timestamps(
    train_start: str | None,
    train_end: str | None,
    test_start: str | None,
    test_end: str | None,
) -> tuple[float, float, float, float] | None:
    """The parsed, ordered explicit train/test boundaries, or ``None`` if unset.

    All four or none: a partial set, an unparseable or non-finite value, or
    an unordered set raises ``ValueError``.
    """
    boundaries = (train_start, train_end, test_start, test_end)
    if all(value is None for value in boundaries):
        return None
    if any(value is None for value in boundaries):
        raise ValueError("All explicit portfolio train/test boundaries are required")
    train_start_ts = _explicit_boundary(str(train_start))
    train_end_ts = _explicit_boundary(str(train_end), is_end=True)
    test_start_ts = _explicit_boundary(str(test_start))
    test_end_ts = _explicit_boundary(str(test_end), is_end=True)
    if not train_start_ts < train_end_ts < test_start_ts <= test_end_ts:
        raise ValueError(
            "Explicit portfolio boundaries must be ordered train_start < train_end "
            "< test_start <= test_end"
        )
    return train_start_ts, train_end_ts, test_start_ts, test_end_ts


def _split_equity_curves_by_boundaries(
    curves: list[list[StrategyEquityPoint]],
    *,
    train_start: str,
    train_end: str,
    test_start: str,
    test_end: str,
) -> tuple[list[list[StrategyEquityPoint]], list[list[StrategyEquityPoint]]]:
    bounds = _explicit_boundary_timestamps(train_start, train_end, test_start, test_end)
    assert bounds is not None  # all four are typed str here
    train_start_ts, train_end_ts, test_start_ts, test_end_ts = bounds

    train_curves: list[list[StrategyEquityPoint]] = []
    test_curves: list[list[StrategyEquityPoint]] = []
    for curve in curves:
        train_curve: list[StrategyEquityPoint] = []
        test_curve: list[StrategyEquityPoint] = []
        for point in curve:
            point_ts = _parse_time_to_ts(point.time)
            if train_start_ts <= point_ts <= train_end_ts:
                train_curve.append(point)
            if test_start_ts <= point_ts <= test_end_ts:
                test_curve.append(point)
        train_curves.append(train_curve)
        test_curves.append(test_curve)
    return train_curves, test_curves


def _persist_optimization_result(result: dict[str, Any], output_path: Path) -> None:
    """Persist a result only inside the configured optimization directory."""
    output_directory = OPTIMIZATIONS_DIR.resolve()
    validated_path = output_path.resolve()
    if validated_path.parent != output_directory:
        raise ValueError("Optimization output path must stay inside OPTIMIZATIONS_DIR")

    output_directory.mkdir(parents=True, exist_ok=True)
    output_path = output_directory / validated_path.name
    write_text_atomically(output_path, json.dumps(result, indent=2))


def _validate_portfolio_optimizer_arguments(
    target_sharpe: float,
    min_oos_daily_observations: int,
) -> float:
    if isinstance(target_sharpe, bool):
        raise ValueError("target_sharpe must be numeric")
    try:
        target = float(target_sharpe)
    except (TypeError, ValueError) as exc:
        raise ValueError("target_sharpe must be numeric") from exc
    if not math.isfinite(target) or target < 0:
        raise ValueError("target_sharpe must be finite and >= 0")
    if (
        isinstance(min_oos_daily_observations, bool)
        or not isinstance(min_oos_daily_observations, int)
        or min_oos_daily_observations < 1
    ):
        raise ValueError("min_oos_daily_observations must be an int >= 1")
    return target


def _optimize_portfolio_curves(
    component_ids: list[str],
    curve_loaders: list[Callable[[], list[StrategyEquityPoint]]],
    *,
    target_sharpe: float,
    n_trials: int,
    progress_callback: Callable[[float, str], None] | None,
    train_months: int | None,
    test_months: int | None,
    train_start: str | None,
    train_end: str | None,
    test_start: str | None,
    test_end: str | None,
    min_oos_daily_observations: int,
    result_extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Run the weight search over already-resolved equity-curve loaders."""
    target = _validate_portfolio_optimizer_arguments(
        target_sharpe, min_oos_daily_observations
    )

    curves = [loader() for loader in curve_loaders]
    # Read here: the train/test split returns plain lists.
    venues = [curve.venue if isinstance(curve, ComponentCurve) else {} for curve in curves]

    has_explicit_boundaries = (
        _explicit_boundary_timestamps(train_start, train_end, test_start, test_end)
        is not None
    )
    if has_explicit_boundaries:
        train_curves, test_curves = _split_equity_curves_by_boundaries(
            curves,
            train_start=train_start,
            train_end=train_end,
            test_start=test_start,
            test_end=test_end,
        )
    else:
        train_curves, test_curves = _split_equity_curves_by_time(curves, train_months, test_months)

    # After the split: a curve's day must not carry a value from the other side.
    curves_to_optimize = _with_common_days(
        train_curves if has_explicit_boundaries or train_curves else curves
    )
    test_curves = _with_common_days(test_curves)
    equity_matrix = _align_equity_curves(curves_to_optimize, require_overlap=True)

    # Weight sum guard: ensure we have valid, non-zero weight capacity
    if equity_matrix.size == 0 or equity_matrix.shape[1] < 2:
        return {
            "status": "error",
            "message": "Need at least 2 valid backtest equity curves with overlapping timestamps",
            "backtest_ids": component_ids,
        }

    equity_matrix = _normalize_equity_matrix(equity_matrix)

    # Overlap alignment validation: warn if insufficient common timestamps
    n_points = equity_matrix.shape[0]
    n_strategies = equity_matrix.shape[1]
    fit_timestamps = _common_timestamps(curves_to_optimize, require_overlap=True)
    if n_points < 10:
        return {
            "status": "error",
            "message": (
                f"Insufficient overlap: only {n_points} common timestamps across "
                f"{n_strategies} strategies (need >= 10)"
            ),
            "backtest_ids": component_ids,
            "overlap_points": n_points,
        }

    basis = _return_basis(fit_timestamps, venues)
    returns = _period_percentage_returns(equity_matrix)
    objective = _build_objective(
        component_ids,
        equity_matrix,
        returns,
        target_sharpe=target,
        basis=basis,
    )
    study = _run_optimization(objective, n_trials, progress_callback)
    completed_trials = study.get_trials(
        deepcopy=False,
        states=(optuna.trial.TrialState.COMPLETE,),
    )
    if not completed_trials:
        return {
            "status": "error",
            "message": "No optimization trial completed successfully",
            "backtest_ids": component_ids,
        }

    best_raw = [study.best_trial.params[f"weight_{index}"] for index in range(len(component_ids))]
    best_weights = _normalize_weights(np.array(best_raw))
    sharpe, max_drawdown = _portfolio_sharpe_from_weights(
        best_weights,
        equity_matrix,
        basis,
    )
    correlation_matrix = _compute_correlation_matrix(returns)
    oos_timestamps = (
        _common_timestamps(test_curves, require_overlap=True) if test_curves else []
    )
    oos_daily_observations = daily_observation_count(oos_timestamps)
    oos_basis = _return_basis(oos_timestamps, venues) if oos_timestamps else None
    oos_metrics = _compute_oos_metrics(
        test_curves,
        best_weights,
        min_daily_observations=min_oos_daily_observations,
        basis=oos_basis,
    )
    oos_equity_curve = _build_oos_equity_curve(test_curves, best_weights)
    # The returns ``oos_sharpe`` was measured on; the walk-forward aggregate pools them.
    oos_daily_returns = (
        oos_basis.daily_returns(np.array([point["equity"] for point in oos_equity_curve]))
        if oos_basis is not None and oos_equity_curve
        else None
    )
    # The months arguments split the combined span of ALL curves (global
    # first/last timestamp), not absolute dates, so the persisted artifact
    # records the window the search actually used.
    equity_window: dict[str, str] = {}
    if fit_timestamps:
        equity_window["fit_first"] = _point_time_iso(min(fit_timestamps))
        equity_window["fit_last"] = _point_time_iso(max(fit_timestamps))
    if oos_timestamps:
        equity_window["oos_first"] = _point_time_iso(min(oos_timestamps))
        equity_window["oos_last"] = _point_time_iso(max(oos_timestamps))
    result, output_path = _build_optimization_result(
        component_ids,
        best_weights,
        sharpe,
        max_drawdown,
        correlation_matrix,
        n_trials,
        train_months,
        test_months,
        oos_metrics,
        target_sharpe=target,
        oos_equity_curve=oos_equity_curve,
        train_start=train_start,
        train_end=train_end,
        test_start=test_start,
        test_end=test_end,
        oos_daily_observations=oos_daily_observations,
        min_oos_daily_observations=min_oos_daily_observations,
        equity_window=equity_window,
        oos_daily_returns=oos_daily_returns,
        periods_per_year=basis.periods_per_year,
    )
    if result_extra:
        result.update(result_extra)

    _persist_optimization_result(result, output_path)
    return result


def optimize_portfolio_allocation(
    backtest_ids: list[str],
    target_sharpe: float = 1.5,
    n_trials: int = 100,
    progress_callback: Callable[[float, str], None] | None = None,
    train_months: int | None = None,
    test_months: int | None = None,
    start_date: str | None = None,
    end_date: str | None = None,
    *,
    train_start: str | None = None,
    train_end: str | None = None,
    test_start: str | None = None,
    test_end: str | None = None,
    min_oos_daily_observations: int = MIN_OOS_DAILY_OBSERVATIONS,
) -> dict[str, Any]:
    """Optimize portfolio weights for maximum Sharpe with negative correlation.

    Args:
        backtest_ids: List of backtest IDs to combine
        target_sharpe: Target Sharpe ratio (for constraint)
        n_trials: Number of optimization trials
        progress_callback: Optional callback for progress updates
        train_months: Number of months for training period (from start). If None,
            use all data.
        test_months: Number of months for testing/OOS period (from end). If None,
            do not create an OOS split.

    Returns:
        Optimization result with best weights and stats. Includes both IS (in-sample)
        and OOS (out-of-sample) Sharpe when test_months is provided.
    """
    if start_date or end_date:
        curve_loaders = [
            lambda backtest_id=backtest_id, sd=start_date, ed=end_date: (
                _load_strategy_equity(
                    backtest_id, start_date=sd, end_date=ed
                )
            )
            for backtest_id in backtest_ids
        ]
    else:
        curve_loaders = [
            lambda backtest_id=backtest_id: _load_strategy_equity(backtest_id)
            for backtest_id in backtest_ids
        ]
    return _optimize_portfolio_curves(
        list(backtest_ids),
        curve_loaders,
        target_sharpe=target_sharpe,
        n_trials=n_trials,
        progress_callback=progress_callback,
        train_months=train_months,
        test_months=test_months,
        train_start=train_start,
        train_end=train_end,
        test_start=test_start,
        test_end=test_end,
        min_oos_daily_observations=min_oos_daily_observations,
    )


def optimize_portfolio_job_specs(
    specs: Iterable[JobSpec | str | Path],
    *,
    out_dir: str | Path,
    data_dir: str | Path = "",
    strategies_dir: str | Path = DEFAULT_STRATEGIES_DIR,
    target_sharpe: float = 1.5,
    n_trials: int = 100,
    progress_callback: Callable[[float, str], None] | None = None,
    train_months: int | None = None,
    test_months: int | None = None,
    start_date: str | None = None,
    end_date: str | None = None,
    train_start: str | None = None,
    train_end: str | None = None,
    test_start: str | None = None,
    test_end: str | None = None,
    min_oos_daily_observations: int = MIN_OOS_DAILY_OBSERVATIONS,
    max_workers: int = 1,
) -> dict[str, Any]:
    """Run a portfolio as a job set and optimize over the job equity curves.

    ``specs`` are ``runner.job`` specs (or YAML/JSON paths to them). They run
    through ``run_jobs`` into ``out_dir``; each expanded job's ``result.json``
    supplies the equity curve, and the persisted optimization keys weights by
    the deterministic job directory name so a weight can be traced back to
    the exact spec that produced it.

    A set of more than one job refuses ``rules.loss_breaker``.
    ``max_workers`` is handed to ``run_jobs``.
    """
    _validate_portfolio_optimizer_arguments(target_sharpe, min_oos_daily_observations)
    spec_list = [
        item if isinstance(item, JobSpec) else load_spec(item) for item in specs
    ]
    if not spec_list:
        raise ValueError("optimize_portfolio_job_specs requires at least one spec")
    # Each job gates only its own curve, never the combined account (#658).
    jobs = expand_job_set(spec_list)
    if len(jobs) > 1 and any(
        job.rules is not None and job.rules.loss_breaker is not None for job in jobs
    ):
        raise ValueError(LOSS_BREAKER_PORTFOLIO_JOB_SET_MESSAGE)
    # Refuse a bad date before the job set runs, not after every job (#650).
    _equity_window_bounds(start_date, end_date)
    _explicit_boundary_timestamps(train_start, train_end, test_start, test_end)

    job_results = list(
        run_jobs(
            spec_list,
            out_dir,
            data_dir=data_dir,
            strategies_dir=strategies_dir,
            max_workers=max_workers,
        )
    )
    component_ids = [job.directory.name for job in job_results]
    curve_loaders = [
        lambda job=job, sd=start_date, ed=end_date: _load_job_result_equity(
            job, start_date=sd, end_date=ed
        )
        for job in job_results
    ]
    return _optimize_portfolio_curves(
        component_ids,
        curve_loaders,
        target_sharpe=target_sharpe,
        n_trials=n_trials,
        progress_callback=progress_callback,
        train_months=train_months,
        test_months=test_months,
        train_start=train_start,
        train_end=train_end,
        test_start=test_start,
        test_end=test_end,
        min_oos_daily_observations=min_oos_daily_observations,
        result_extra={
            "job_out_dir": str(out_dir),
            "job_directories": [str(job.directory) for job in job_results],
        },
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--backtest-ids", nargs="+")
    parser.add_argument(
        "--spec",
        "-s",
        action="append",
        help="Job spec YAML/JSON path; repeat for a portfolio job set",
    )
    parser.add_argument(
        "--job-out",
        help="Output directory for --spec job runs (required with --spec)",
    )
    parser.add_argument("--data-dir", default="", help="OHLCV data root for --spec")
    parser.add_argument(
        "--strategies-dir",
        default=str(DEFAULT_STRATEGIES_DIR),
        help="Strategies root for --spec name resolution",
    )
    parser.add_argument(
        "--max-workers", type=int, default=None, help=f"For --spec. {MAX_WORKERS_ARG_HELP}"
    )
    parser.add_argument("--trials", type=int, default=100)
    parser.add_argument(
        "--train-months",
        type=int,
        default=None,
        help="Months of data for IS training",
    )
    parser.add_argument(
        "--test-months",
        type=int,
        default=None,
        help="Months of data for OOS testing",
    )
    args = parser.parse_args()

    if args.spec:
        if args.backtest_ids:
            parser.error("--spec and --backtest-ids are mutually exclusive")
        if not args.job_out:
            parser.error("--job-out is required with --spec")
        result = optimize_portfolio_job_specs(
            args.spec,
            out_dir=args.job_out,
            data_dir=args.data_dir,
            strategies_dir=args.strategies_dir,
            max_workers=runs_at_once(args.max_workers),
            n_trials=args.trials,
            train_months=args.train_months,
            test_months=args.test_months,
        )
    else:
        if not args.backtest_ids:
            parser.error("one of --backtest-ids or --spec is required")
        result = optimize_portfolio_allocation(
            args.backtest_ids,
            n_trials=args.trials,
            train_months=args.train_months,
            test_months=args.test_months,
        )
    print(json.dumps(result, indent=2))
