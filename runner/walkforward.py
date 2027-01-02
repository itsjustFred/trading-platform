"""Walk-forward validation runner.

Runs rolling train/test windows and aggregates out-of-sample metrics.
"""
from __future__ import annotations

import argparse
import json
import math
from dataclasses import dataclass
from datetime import datetime, timezone
from numbers import Real
from pathlib import Path
from typing import Any
from uuid import uuid4

import pandas as pd

from data_tools.auto_download import is_us_equity_holiday
from runner.curve_times import curve_times, text_order_is_time_order
from runner.daily_equity import attach_daily_equity
from runner.engines.base import (
    EngineAdapter,
    resolve_legacy_max_position_kwarg,
    resolve_strategy_parameters,
)
from runner.engines.native_adapter import NativeAdapter
from runner.engines.rules import (
    BacktestRuleSet,
    RuleSetInput,
    canonical_rule_set,
    normalize_rule_set,
)
from runner.job_trials import (
    RoutingLedger,
    route_window_config,
    routing_ledger,
)
from runner.portfolio_optimizer import (
    MIN_OOS_DAILY_OBSERVATIONS,
    optimize_portfolio_allocation,
    short_sample_metrics,
    withhold_oos_risk_metrics,
)
from runner.run_request import EngineRunRequest, check_engine_applies_rules
from runner.slippage import assert_slippage_supported
from runner.stats import (
    DEFAULT_RISK_FREE_RATE,
    STATS_CONVENTION_VERSION,
    _sharpe_manual,
    daily_returns_for_result,
    merge_canonical_stats,
    record_data_dir,
)
from runner.window_workers import (
    MAX_WORKERS_ARG_HELP,
    check_runs_at_once,
    open_pool,
    workers_arg,
)
from shared import ohlcv_store
from shared.atomic_io import write_text_atomically
from shared.constants import DATA_DIR, normalize_timeframe

WALKFORWARD_OUTPUT_DIR = DATA_DIR / "walkforward_results"


def _parse_boundary(value: str, *, is_end: bool = False) -> pd.Timestamp:
    raw = str(value or "").strip()
    if not raw:
        raise ValueError("Walk-forward start/end must not be empty.")
    parsed = pd.to_datetime(raw, utc=True, errors="coerce")
    if pd.isna(parsed):
        raise ValueError(f"Invalid walk-forward boundary: {value!r}")
    timestamp = pd.Timestamp(parsed)
    if is_end and "T" not in raw and ":" not in raw:
        return timestamp + pd.Timedelta(days=1) - pd.Timedelta(microseconds=1)
    return timestamp


def _date_text(value: pd.Timestamp) -> str:
    return value.isoformat()


def _float_or_none(value: Any) -> float | None:
    try:
        numeric = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(numeric):
        return None
    return numeric


def _metric(stats: dict[str, Any], *keys: str) -> float | None:
    for key in keys:
        value = _float_or_none(stats.get(key))
        if value is not None:
            return value
    return None


def _build_windows(
    *,
    start: str,
    end: str,
    train_months: int,
    test_months: int,
    step_months: int,
    purge_days: int = 0,
    embargo_days: int = 0,
) -> list[dict[str, str]]:
    if train_months <= 0 or test_months <= 0 or step_months <= 0:
        raise ValueError("train_months, test_months and step_months must all be > 0.")
    if purge_days < 0 or embargo_days < 0:
        raise ValueError("purge_days and embargo_days must be >= 0.")

    cursor = _parse_boundary(start)
    final_end = _parse_boundary(end, is_end=True)
    if final_end <= cursor:
        raise ValueError("Walk-forward end must be after start.")
    windows: list[dict[str, str]] = []
    while True:
        train_start = cursor
        unpurged_train_end = (
            train_start
            + pd.DateOffset(months=train_months)
            - pd.Timedelta(microseconds=1)
        )
        train_end = unpurged_train_end - pd.Timedelta(days=purge_days)
        test_start = (
            unpurged_train_end
            + pd.Timedelta(microseconds=1)
            + pd.Timedelta(days=embargo_days)
        )
        test_end = test_start + pd.DateOffset(months=test_months) - pd.Timedelta(microseconds=1)
        if test_end > final_end or train_end <= train_start:
            break
        windows.append(
            {
                "train_start": _date_text(train_start),
                "train_end": _date_text(train_end),
                "test_start": _date_text(test_start),
                "test_end": _date_text(test_end),
            }
        )
        cursor = cursor + pd.DateOffset(months=step_months)
    if not windows:
        raise ValueError("No walk-forward folds fit inside the requested date range.")
    if step_months < test_months:
        raise ValueError("step_months must be >= test_months to avoid overlapping OOS folds.")
    return windows


def _run_fold_backtest(
    *,
    engine: EngineAdapter,
    strategy: str,
    strategy_name: str,
    symbols: list[str],
    timeframe: str,
    start: str,
    end: str,
    capital: float,
    risk_pct: float | None,
    max_position_exposure_pct: float | None,
    max_leverage: float | None,
    modeling_resolution: str,
    data_dir: str,
    parameters: dict[str, Any],
    ledger: RoutingLedger | None = None,
    rules: BacktestRuleSet | None = None,
) -> dict[str, Any]:
    # One definition of "spec -> engine config" (#556): a native fold is
    # expressed as a single-job spec (sub-day fold bounds use the datetime
    # range form) and built by ``runner.job.job_engine_request``; a fold the
    # spec cannot express keeps the legacy ``EngineRunRequest`` build and is
    # marked on ``ledger``. ``signal_exit_fill`` stays unset so the shared
    # builder declares the engine default (``next_open`` on native, the only
    # engine since #318).
    config = route_window_config(
        EngineRunRequest(
            engine_name=str(getattr(engine, "name", "") or "native"),
            strategy_name=strategy_name,
            symbols=tuple(symbols),
            timeframe=timeframe,
            start_date=start,
            end_date=end,
            initial_capital=capital,
            risk_per_trade_pct=risk_pct,
            max_position_exposure_pct=max_position_exposure_pct,
            max_leverage=max_leverage,
            modeling_resolution=modeling_resolution,
            data_dir=data_dir,
            parameters=parameters,
            rules=rules,
        ),
        strategy=strategy,
        engine=engine,
        ledger=ledger,
    ).config
    errors = engine.validate_config(config)
    if errors:
        raise ValueError("; ".join(errors))
    result = engine.run(config, strategy)
    record_data_dir(result, config.data_dir)
    if not result.equity_curve:
        attach_daily_equity(result, start=start, end=end)
    # Freshly computed canonical stats win over stale engine-provided stats.
    merge_canonical_stats(result)
    stats = dict(result.stats)
    stats["_equity_curve"] = [point.to_dict() for point in result.equity_curve]
    daily_returns = daily_returns_for_result(result)
    if daily_returns is not None:
        stats["_daily_returns"] = [
            {"time": day.date().isoformat(), "return": float(value)}
            for day, value in daily_returns.items()
        ]
    return stats


@dataclass(frozen=True)
class _FoldRun:
    """One backtest of a walk-forward run: the strategy over one window."""

    #: What :func:`_run_fold_backtest` is called with.
    arguments: dict[str, Any]
    #: Only the out-of-sample folds publish their curve and daily returns.
    keep_curve: bool

    def measure(self) -> dict[str, Any]:
        stats = _run_fold_backtest(**self.arguments)
        if not self.keep_curve:
            stats.pop("_equity_curve", None)
            stats.pop("_daily_returns", None)
        return stats


def _measure_runs(runs: list[_FoldRun], max_workers: int) -> list[dict[str, Any]]:
    """The stats of every run, in order; the first failing run raises."""
    with open_pool(max_workers, len(runs)) as pool:
        return [pending.outcome() for pending in pool.start(runs)]


def _summary_from_folds(folds: list[dict[str, Any]]) -> dict[str, Any]:
    oos_sharpes = [
        value
        for value in (_float_or_none(fold.get("oos_sharpe")) for fold in folds)
        if value is not None
    ]
    drawdowns = [
        abs(value)
        for value in (_float_or_none(fold.get("oos_max_drawdown")) for fold in folds)
        if value is not None
    ]
    profitable = [value for value in oos_sharpes if value > 0]
    aggregate_sharpe, aggregate_drawdown = _aggregate_oos_metrics(folds)
    # The mean of the folds stands in when there are too few returns to pool. It
    # skips a ruined fold, so it must not replace a Sharpe withheld for ruin.
    canonical_sharpe = (
        aggregate_sharpe
        if aggregate_sharpe is not None or _any_fold_ruined(folds)
        else (sum(oos_sharpes) / len(oos_sharpes) if oos_sharpes else None)
    )
    return {
        "fold_count": len(folds),
        "avg_oos_sharpe": (
            round(canonical_sharpe, 6) if canonical_sharpe is not None else None
        ),
        "mean_fold_oos_sharpe": (
            round(sum(oos_sharpes) / len(oos_sharpes), 6) if oos_sharpes else None
        ),
        "aggregate_oos_sharpe": (
            round(aggregate_sharpe, 6) if aggregate_sharpe is not None else None
        ),
        "aggregate_oos_max_drawdown": (
            round(aggregate_drawdown, 6) if aggregate_drawdown is not None else None
        ),
        "worst_oos_drawdown": round(max(drawdowns), 6) if drawdowns else None,
        "n_profitable_folds": len(profitable),
        "profitable_fold_pct": (
            round((len(profitable) / len(oos_sharpes)) * 100, 4) if oos_sharpes else 0.0
        ),
    }


def _parse_equity_timestamp(value: Any) -> pd.Timestamp | None:
    if isinstance(value, bool):
        return None
    try:
        if isinstance(value, Real):
            parsed = pd.to_datetime(value, unit="s", utc=True, errors="coerce")
        else:
            parsed = pd.to_datetime(value, utc=True, errors="coerce")
        return None if pd.isna(parsed) else pd.Timestamp(parsed)
    except (TypeError, ValueError, OverflowError):
        return None


def _parse_equity_timestamps(values: list[Any]) -> list[pd.Timestamp | None]:
    """:func:`_parse_equity_timestamp` of every value, at once in the engine's shape."""
    if text_order_is_time_order(values):
        return list(curve_times(values, format="ISO8601"))
    return [_parse_equity_timestamp(value) for value in values]


def _daily_close_series(curve: list[dict[str, Any]]) -> pd.Series:
    points: list[tuple[Any, float]] = []
    for point in curve or []:
        try:
            value, equity = point["time"], float(point["equity"])
        except (KeyError, TypeError, ValueError, OverflowError):
            continue
        if math.isfinite(equity):
            points.append((value, equity))
    timestamps = _parse_equity_timestamps([value for value, _ in points])
    observations = [
        (timestamp, equity)
        for timestamp, (_, equity) in zip(timestamps, points, strict=True)
        if timestamp is not None
    ]
    if not observations:
        return pd.Series(dtype=float)
    series = pd.Series(
        [equity for _, equity in observations],
        index=pd.DatetimeIndex([timestamp for timestamp, _ in observations]),
        dtype=float,
    ).sort_index(kind="stable")
    series = series[~series.index.duplicated(keep="last")]
    return series.resample("D").last().dropna()


def _gap_contains_only_weekend(start: pd.Timestamp, end: pd.Timestamp) -> bool:
    cursor = start.normalize() + pd.Timedelta(days=1)
    end_day = end.normalize()
    while cursor < end_day:
        if cursor.weekday() < 5 and not is_us_equity_holiday(cursor):
            return False
        cursor += pd.Timedelta(days=1)
    return True


def _returns_from_curve(curve: list[dict[str, Any]], periods: float | None) -> list[float]:
    """Daily returns of a fold that recorded none of its own.

    Its trading days are unknown, so a move across a missing weekday is left out.
    """
    daily_equity = _daily_close_series(curve)
    if periods is not None and periods >= 365.0 and not daily_equity.empty:
        # A book that counts every calendar day: a day without a bar is a
        # flat day, as in the fold's own stats, not a day to leave out.
        daily_equity = daily_equity.asfreq("D").ffill()
    returns: list[float] = []
    for previous_timestamp, timestamp in zip(
        daily_equity.index[:-1], daily_equity.index[1:], strict=False
    ):
        gap_days = (timestamp.normalize() - previous_timestamp.normalize()).days
        if gap_days > 1 and not _gap_contains_only_weekend(previous_timestamp, timestamp):
            continue
        start = float(daily_equity.loc[previous_timestamp])
        end = float(daily_equity.loc[timestamp])
        if start > 0 and math.isfinite(start) and math.isfinite(end):
            returns.append(float(end / start - 1.0))
    return returns


def _any_fold_ruined(folds: list[dict[str, Any]]) -> bool:
    """Whether an out-of-sample account hit zero, however few days it lasted."""
    return any((fold.get("oos_stats") or {}).get("ruined") is True for fold in folds)


def _aggregate_oos_metrics(folds: list[dict[str, Any]]) -> tuple[float | None, float | None]:
    """Sharpe and drawdown of the folds' daily returns, one after the other.

    A fold brings the returns its own Sharpe was measured on
    (``oos_daily_returns``), and the aggregate uses the same Sharpe definition,
    so the aggregate of a single fold is that fold's Sharpe (#282). As soon as
    one fold ended in ruin there is no Sharpe, only the drawdown.
    """
    return_values: list[float] = []
    fold_periods: set[float | None] = set()
    max_drawdown = 0.0
    for fold in folds:
        if fold.get("oos_status") == "insufficient_oos_bars":
            # Too few daily observations: the fold's OOS metrics are noise
            # and must not leak into the aggregate (#133).
            continue
        curve = fold.get("oos_equity_curve")
        if not curve:
            continue
        fold_stats = fold.get("oos_stats") or {}
        periods = _float_or_none(fold_stats.get("equity_return_periods_per_year"))
        recorded = fold.get("oos_daily_returns")
        fold_returns = (
            [float(point["return"]) for point in recorded]
            if recorded is not None
            else _returns_from_curve(curve, periods)
        )
        return_values.extend(fold_returns)
        if fold_returns:
            fold_periods.add(periods)
        running = 1.0
        peak = 1.0
        for value in fold_returns:
            running *= 1.0 + value
            peak = max(peak, running)
            max_drawdown = max(max_drawdown, (peak - running) / peak)
    if _any_fold_ruined(folds):
        return None, max_drawdown if return_values else None
    if len(return_values) < 2:
        return None, None
    # The factor the folds' own Sharpe used: 365 for a 24/7 book, otherwise 252.
    # Folds that disagree or carry no usable value get 252, the smaller of the two.
    shared_periods = fold_periods.pop() if len(fold_periods) == 1 else None
    periods_per_year = shared_periods if shared_periods and shared_periods > 0 else 252.0
    sharpe = _sharpe_manual(
        return_values, DEFAULT_RISK_FREE_RATE, periods_per_year=periods_per_year
    )
    # Constant returns have no Sharpe, in the aggregate as in a fold.
    return (sharpe if math.isfinite(sharpe) else None), max_drawdown


def _write_payload(payload: dict[str, Any], output_dir: str | Path | None = None) -> Path:
    target_dir = Path(output_dir) if output_dir else WALKFORWARD_OUTPUT_DIR
    target_dir.mkdir(parents=True, exist_ok=True)
    now = datetime.now(timezone.utc)
    out_path = target_dir / f"wf_{now.strftime('%Y%m%d_%H%M%S')}_{uuid4().hex}.json"
    payload["output_path"] = str(out_path)
    write_text_atomically(out_path, json.dumps(payload, indent=2, ensure_ascii=False))
    return out_path


def _walkforward_oos_status(folds: list[dict[str, Any]]) -> str:
    """Aggregate per-fold OOS statuses into the payload-level status (#133)."""
    statuses = [str(fold.get("oos_status") or "") for fold in folds]
    if not folds:
        return "no_oos_requested"
    if any(status == "insufficient_oos_bars" for status in statuses):
        return "insufficient_oos_bars"
    if any(status == "insufficient_overlap" for status in statuses):
        return "insufficient_overlap"
    if all(status == "available" for status in statuses):
        return "available"
    return "insufficient_overlap"


def _run_portfolio_walkforward(
    *,
    backtest_ids: list[str],
    train_months: int,
    test_months: int,
    step_months: int | None,
    n_trials: int,
    output_dir: str | Path | None,
    start: str = "",
    end: str = "",
    purge_days: int = 0,
    embargo_days: int = 0,
    min_oos_daily_observations: int = MIN_OOS_DAILY_OBSERVATIONS,
) -> dict[str, Any]:
    effective_step_months = test_months if step_months is None else step_months
    windows = None
    if (not start or not end) and (
        (step_months is not None and step_months != 1)
        or purge_days != 0
        or embargo_days != 0
    ):
        raise ValueError(
            "start and end are required when portfolio walk-forward shaping is configured"
        )
    if start and end:
        windows = _build_windows(
            start=start,
            end=end,
            train_months=train_months,
            test_months=test_months,
            step_months=effective_step_months,
            purge_days=purge_days,
            embargo_days=embargo_days,
        )
    if windows is None:
        windows = [None]

    folds: list[dict[str, Any]] = []
    for index, window in enumerate(windows, start=1):
        result = optimize_portfolio_allocation(
            backtest_ids=backtest_ids,
            n_trials=n_trials,
            train_months=train_months,
            test_months=test_months,
            start_date=window["train_start"] if window else None,
            end_date=window["test_end"] if window else None,
            train_start=window["train_start"] if window else None,
            train_end=window["train_end"] if window else None,
            test_start=window["test_start"] if window else None,
            test_end=window["test_end"] if window else None,
            min_oos_daily_observations=min_oos_daily_observations,
        )
        folds.append(
            {
                "fold": index,
                **(window or {}),
                "is_sharpe": _metric(result, "sharpe", "sharpe_ratio"),
                "oos_sharpe": result.get("oos_sharpe"),
                "oos_max_drawdown": result.get("oos_max_drawdown"),
                "oos_equity_curve": result.get("oos_equity_curve", []),
                "oos_daily_returns": result.get("oos_daily_returns"),
                "oos_stats": {
                    "equity_return_periods_per_year": result.get(
                        "equity_return_periods_per_year"
                    )
                },
                "oos_status": result.get("oos_status"),
                "oos_daily_observations": result.get("oos_daily_observations"),
            }
        )

    payload = {
        "mode": "portfolio",
        "stats_convention_version": STATS_CONVENTION_VERSION,
        "backtest_ids": backtest_ids,
        "config": {
            "start": start,
            "end": end,
            "train_months": train_months,
            "test_months": test_months,
            "step_months": effective_step_months,
            "purge_days": purge_days,
            "embargo_days": embargo_days,
            "n_trials": n_trials,
            "min_oos_daily_observations": min_oos_daily_observations,
        },
        "folds": folds,
        "summary": _summary_from_folds(folds),
        "oos_status": _walkforward_oos_status(folds),
        "created_at": datetime.now(timezone.utc).isoformat(),
    }
    _write_payload(payload, output_dir)
    return payload


@ohlcv_store.frames_kept()
def run_walkforward(
    *,
    strategy: str = "",
    engine: EngineAdapter | None = None,
    engine_name: str = "native",
    symbols: list[str] | None = None,
    timeframe: str = "1d",
    start: str = "",
    end: str = "",
    capital: float = 100000.0,
    train_months: int = 12,
    test_months: int = 3,
    step_months: int | None = None,
    risk_pct: float | None = None,
    max_position_exposure_pct: float | None = None,
    max_leverage: float | None = None,
    modeling_resolution: str = "open_close",
    params: dict[str, Any] | None = None,
    data_dir: str = "",
    output_dir: str | Path | None = None,
    backtest_ids: list[str] | None = None,
    n_trials: int = 100,
    max_position_pct: float | None = None,
    purge_days: int = 0,
    embargo_days: int = 0,
    min_oos_daily_observations: int = MIN_OOS_DAILY_OBSERVATIONS,
    rules: RuleSetInput = None,
    max_workers: int = 1,
) -> dict[str, Any]:
    """Run generic strategy walk-forward validation.

    ``backtest_ids`` keeps backward compatibility for portfolio-allocation walk-forward
    checks. New callers should pass ``strategy``, ``engine`` and market data settings.

    Sizing semantics (Cleanup 16-E): ``risk_pct`` is the maximum loss per trade;
    ``max_position_exposure_pct`` caps the notional of ONE position as a fraction
    of equity. ``max_position_pct`` is a deprecated alias of
    ``max_position_exposure_pct``.

    ``rules`` (#431) is the per-run rule set; every train and test fold
    applies it (through the shared window router, job-spec and legacy
    route alike). The portfolio-allocation mode re-weights stored backtests
    and runs no engine, so it refuses a non-empty rule set rather than
    report results the rules never touched.

    ``max_workers`` folds run at the same time, in worker processes
    (``runner.window_workers``). The report is the same for every value; 1 runs
    everything in this process, and so does an engine other than the native
    one. The portfolio-allocation mode runs no engine and ignores it.
    """
    check_runs_at_once(max_workers)
    rule_set = normalize_rule_set(rules)
    if (
        isinstance(min_oos_daily_observations, bool)
        or not isinstance(min_oos_daily_observations, int)
        or min_oos_daily_observations < 1
    ):
        raise ValueError("min_oos_daily_observations must be an int >= 1")
    if backtest_ids and not strategy:
        if rule_set is not None:
            raise ValueError(
                "portfolio walk-forward (backtest_ids) re-weights stored "
                "backtests and runs no engine, so it cannot apply backtest "
                "rules; run the rules on the underlying backtests instead "
                "(#431)"
            )
        return _run_portfolio_walkforward(
            backtest_ids=backtest_ids,
            train_months=train_months,
            test_months=test_months,
            step_months=step_months,
            n_trials=n_trials,
            output_dir=output_dir,
            start=start,
            end=end,
            purge_days=purge_days,
            embargo_days=embargo_days,
            min_oos_daily_observations=min_oos_daily_observations,
        )

    if not strategy:
        raise ValueError("strategy is required for generic walk-forward validation.")
    if not symbols:
        raise ValueError("symbols are required for generic walk-forward validation.")
    if not start or not end:
        raise ValueError("start and end are required for generic walk-forward validation.")

    if engine is None:
        from runner.cli import get_engine

        engine = get_engine(engine_name)
    # Refuse an engine that cannot apply the rules before any fold runs.
    check_engine_applies_rules(engine, rule_set, engine_label=engine_name)
    max_position_exposure_pct = resolve_legacy_max_position_kwarg(
        max_position_exposure_pct,
        max_position_pct,
        caller="run_walkforward",
    )
    normalized_timeframe = normalize_timeframe(timeframe)
    strategy_name = Path(strategy).stem
    parameters = resolve_strategy_parameters(strategy, params or {})
    # #130: an engine outside the slippage scope must refuse a declared
    # model rather than run every fold gross while the user believes it
    # applied.
    assert_slippage_supported(engine, parameters)
    effective_step_months = test_months if step_months is None else step_months
    windows = _build_windows(
        start=start,
        end=end,
        train_months=train_months,
        test_months=test_months,
        step_months=effective_step_months,
        purge_days=purge_days,
        embargo_days=embargo_days,
    )

    # One shared kwargs block for both folds of a window: train and test
    # folds must always receive IDENTICAL sizing/context parameters — a
    # parameter added here must not silently reach only one of the two
    # (otherwise OOS folds run with different sizing than IS).
    fold_kwargs = {
        "engine": engine,
        "strategy": strategy,
        "strategy_name": strategy_name,
        "symbols": symbols,
        "timeframe": normalized_timeframe,
        "capital": capital,
        "risk_pct": risk_pct,
        "max_position_exposure_pct": max_position_exposure_pct,
        "max_leverage": max_leverage,
        "modeling_resolution": modeling_resolution,
        "data_dir": data_dir,
        "parameters": parameters,
        "rules": rule_set,
    }
    runs = [
        _FoldRun(
            {"start": window[f"{part}_start"], "end": window[f"{part}_end"], **fold_kwargs},
            keep_curve=part == "test",
        )
        for window in windows
        for part in ("train", "test")
    ]

    folds: list[dict[str, Any]] = []
    with routing_ledger() as routing:
        # Only the platform's own adapter carries no state a second process lacks.
        native = type(engine) is NativeAdapter
        fold_stats = _measure_runs(runs, max_workers if native else 1)
    for index, window in enumerate(windows, start=1):
        train_stats = fold_stats[2 * index - 2]
        test_stats = fold_stats[2 * index - 1]
        oos_curve = test_stats.pop("_equity_curve", [])
        oos_daily_returns = test_stats.pop("_daily_returns", None)
        # #133: OOS statistics need a minimum number of DAILY observations —
        # raw intraday bars on the same day are one observation. Below the
        # minimum the fold is flagged and its derived metrics withheld.
        oos_daily_observations = len(_daily_close_series(oos_curve))
        oos_status = (
            "available"
            if oos_daily_observations >= min_oos_daily_observations
            else "insufficient_oos_bars"
        )
        fold_oos_sharpe = _metric(test_stats, "sharpe_ratio", "sharpe")
        fold_oos_drawdown = _metric(test_stats, "max_drawdown_pct")
        stored_oos_stats = test_stats
        if oos_status != "available":
            fold_oos_sharpe = None
            fold_oos_drawdown = None
            # The raw stats still carry the same risk-adjusted metrics; an
            # undersized holdout must not leak them through oos_stats either.
            stored_oos_stats = withhold_oos_risk_metrics(test_stats)
        folds.append(
            {
                "fold": index,
                **window,
                "is_sharpe": _metric(train_stats, "sharpe_ratio", "sharpe"),
                "oos_sharpe": fold_oos_sharpe,
                "oos_max_drawdown": fold_oos_drawdown,
                "is_stats": train_stats,
                "oos_stats": stored_oos_stats,
                "oos_short_sample_metrics": short_sample_metrics(
                    stored_oos_stats, undersized=oos_status != "available"
                ),
                "oos_equity_curve": oos_curve,
                # The returns ``oos_sharpe`` was measured on; the aggregate pools them.
                "oos_daily_returns": oos_daily_returns,
                "oos_status": oos_status,
                "oos_daily_observations": oos_daily_observations,
            }
        )

    payload = {
        "mode": "strategy",
        "stats_convention_version": STATS_CONVENTION_VERSION,
        "strategy": strategy,
        "engine": engine.name,
        "symbols": symbols,
        "timeframe": normalized_timeframe,
        "config": {
            "start": start,
            "end": end,
            "capital": capital,
            "train_months": train_months,
            "test_months": test_months,
            "step_months": effective_step_months,
            "purge_days": purge_days,
            "embargo_days": embargo_days,
            "risk_pct": risk_pct,
            "max_position_exposure_pct": max_position_exposure_pct,
            "max_leverage": max_leverage,
            "modeling_resolution": modeling_resolution,
            "parameters": parameters,
            "min_oos_daily_observations": min_oos_daily_observations,
            # Only a ruled run grows the key: a rule-free payload is unchanged.
            **(
                {"rules": canonical_rule_set(rule_set)}
                if rule_set is not None
                else {}
            ),
        },
        # How each fold built its engine config (job spec vs legacy fallback
        # + reasons) — see runner.job_trials.
        "job_routing": routing.as_payload(),
        "folds": folds,
        "summary": _summary_from_folds(folds),
        "oos_status": _walkforward_oos_status(folds),
        "created_at": datetime.now(timezone.utc).isoformat(),
    }
    _write_payload(payload, output_dir)
    return payload


def main() -> None:
    parser = argparse.ArgumentParser(description="Walk-Forward Strategy Validation")
    parser.add_argument("--strategy", default="")
    parser.add_argument("--backtest-ids", nargs="*", default=[])
    parser.add_argument("--symbols", default="")
    parser.add_argument("--timeframe", default="1d")
    parser.add_argument("--start", default="")
    parser.add_argument("--end", default="")
    parser.add_argument("--train-months", type=int, default=12)
    parser.add_argument("--test-months", type=int, default=3)
    parser.add_argument("--step-months", type=int, default=1)
    parser.add_argument("--trials", type=int, default=100)
    parser.add_argument("--max-workers", type=workers_arg, default=1, help=MAX_WORKERS_ARG_HELP)
    args = parser.parse_args()

    result = run_walkforward(
        strategy=args.strategy,
        backtest_ids=args.backtest_ids,
        symbols=[item.strip() for item in args.symbols.split(",") if item.strip()],
        timeframe=args.timeframe,
        start=args.start,
        end=args.end,
        train_months=args.train_months,
        test_months=args.test_months,
        step_months=args.step_months,
        n_trials=args.trials,
        max_workers=args.max_workers,
    )
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    # Not this copy of the module: a worker process loads the runs it is handed
    # by their module's name, which here would be ``__main__``.
    from runner.walkforward import main as run_main

    run_main()
