from __future__ import annotations

import copy
import json
import logging
import math
import pickle
import statistics
from collections.abc import Iterable, Mapping, Sequence
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timezone
from itertools import combinations, islice
from pathlib import Path
from typing import Any, Callable, NoReturn, get_args
from uuid import uuid4

import optuna
import pandas as pd
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from data_tools.auto_download import ensure_backtest_data, has_sufficient_segment_coverage
from runner.cli import _detect_date_range
from runner.engines.base import BacktestConfig
from runner.engines.native_adapter import NativeAdapter
from runner.engines.rules import BacktestRuleSet
from runner.job_trials import (
    active_routing_payload,
    replay_routing,
    route_window_config,
    routing_delta,
    routing_ledger,
)
from runner.optimization_diagnostics import (
    ThreeWaySplit,
    deflated_sharpe_ratio,
    overfitting_verdict,
    select_by_validation,
    three_way_split,
    train_validation_degradation,
    walk_forward_train_validation_folds,
)
from runner.portfolio_optimizer import (
    MIN_OOS_DAILY_OBSERVATIONS,
    daily_observation_count,
    short_sample_metrics,
    withhold_oos_risk_metrics,
)
from runner.risk_parity_optimizer import select_best_risk_parity_universe
from runner.run_request import EngineRunRequest
from runner.stats import (
    compute_stats_for_result,
    daily_returns_moments_for_result,
    record_data_dir,
)
from runner.universe_provenance import (
    UNIVERSE_PROVENANCE_KEY,
    observe_symbol_coverage,
    read_universe_provenance,
    survivorship_bias_diagnostic,
    unknown_universe_provenance,
)
from runner.window_workers import WindowWorkers, open_workers, runs_at_once
from shared import backtest_store, ohlcv_store
from shared.atomic_io import write_text_atomically
from shared.backtest_store import BACKTESTS_DIR
from shared.constants import DATA_DIR, OPTIMIZATIONS_DIR, normalize_timeframe
from shared.models import LEGACY_SIGNAL_EXIT_FILL, BacktestResult, resolve_defined_stat
from shared.paths import safe_path_segment
from shared.strategy_registry import find_strategy_entry

logger = logging.getLogger(__name__)

ProgressCallback = Callable[[float, str], None]

# Optuna param name for the internal symbol-universe selection. Namespaced so it
# can never collide with (and be filtered away alongside) a real strategy
# parameter that happens to be called "symbol_universe".
_INTERNAL_SYMBOL_UNIVERSE_PARAM = "__internal_symbol_universe"

#: Prefix that marks an Optuna param as optimizer bookkeeping rather than a
#: strategy parameter. Params under it are stripped before the trial rows reach
#: the plateau / multiple-testing statistics, so an internal param can never be
#: picked as the axis a "plateau" is reported along, nor counted as a distinct
#: strategy configuration.
_INTERNAL_PARAM_PREFIX = "__internal_"

# Upper bound on the number of symbol-subset universes we enumerate. Without a
# cap the candidate set grows as 2**n and both memory and the Optuna categorical
# search space explode for large symbol lists.
MAX_CANDIDATE_SYMBOL_UNIVERSES = 256

# The base id becomes part of the optimization output filename
# ("{prefix}_{id}_{ts}_{uuid}.json"); NAME_MAX is 255 bytes, so a longer id
# would let the study run for hours and then fail at the final write. Refuse
# it at config validation instead — every optimization entry point goes
# through OptimizationConfig.
# tests/test_optimizer.py::test_max_base_backtest_id_length_fits_the_filename_budget
# is the authoritative budget check. That arithmetic (255 - 21 staged suffix
# - 5 ".json" - 15 timestamp - 32 uuid - 7 for the longest "rp_cov_" prefix)
# allows 175; 128 is a deliberately rounder, stricter cap so a study never
# fails at its only persistence step.
MAX_BASE_BACKTEST_ID_LENGTH = 128

# One filename component's limit and the worst-case suffix
# ``shared.atomic_io.write_text_atomically`` stages next to it
# (".tmp-<pid up to 7 digits>-<8 hex>"). ``_output_run_id`` guards its stem
# against both, so a config that bypassed ``OptimizationConfig`` still cannot
# build a name the write cannot stage.
_FILENAME_COMPONENT_MAX = 255
_STAGED_TEMP_SUFFIX_MAX = len(".tmp-1234567-12345678")

# No-trade trials must rank below every honest trial (including losing ones),
# otherwise Optuna is steered toward parameter regions that avoid trading.
# A finite, very negative floor keeps maximize-studies steerable while making
# the trial strictly worse than any real metric value; minimize-studies
# (p_value) use the mirrored ceiling NO_TRADE_PENALTY_MINIMIZE.
NO_TRADE_PENALTY = -1_000_000.0
NO_TRADE_PENALTY_MINIMIZE = 1_000_000.0

TARGET_METRIC_ALIASES = {
    "sharpe": "sharpe_ratio",
    "sharpe_ratio": "sharpe_ratio",
    "sortino": "sortino_ratio",
    "sortino_ratio": "sortino_ratio",
    "calmar": "calmar_ratio",
    "calmar_ratio": "calmar_ratio",
    "net_profit": "total_pnl",
    "total_pnl": "total_pnl",
    "cagr": "cagr",
    "win_rate": "win_rate",
    "profit_factor": "profit_factor",
    "psr": "psr",
    "p_value": "p_value",
    "total_return": "total_return",
}

#: Per-metric study direction. Everything ranks higher-is-better EXCEPT
#: ``p_value`` (a statistical significance p-value: smaller = more
#: significant). Maximizing it would select the most INSIGNIFICANT trials
#: (#82); the frontend already treats it as lower-is-favorable.
METRIC_DIRECTIONS: dict[str, str] = {
    metric: ("minimize" if metric == "p_value" else "maximize")
    for metric in set(TARGET_METRIC_ALIASES.values())
}

#: Raw (non-risk-adjusted) maximize metrics (C3). Targeting these without
#: trade-count/drawdown penalties systematically selects overfit lucky runs,
#: so the objective haircuts them by default (opt-out via config).
RAW_MAXIMIZE_METRICS = frozenset(
    {"total_pnl", "total_return", "profit_factor", "win_rate"}
)


def _resolved_max_drawdown(stats: Mapping[str, Any]) -> float | None:
    """``max_drawdown_pct`` resolved to a finite fraction, or None.

    ``None`` covers every unmeasurable case the drawdown consumers share:
    an absent key, an explicit ``None``, a name in ``undefined_metrics``
    (#250), a value that does not parse as a float, and a non-finite one
    (#320). Percent-scale values (> 1.0) still resolve - the scale guard in
    ``_risk_adjusted_metric_value`` fails loud on them instead of letting
    the penalty path absorb them.
    """
    resolved = stats if isinstance(stats, dict) else dict(stats)
    raw = resolve_defined_stat(resolved, "max_drawdown_pct", None)
    if raw is None:
        return None
    try:
        value = abs(float(raw))
    except (TypeError, ValueError):
        return None
    return value if math.isfinite(value) else None


def _risk_adjusted_metric_value(
    value: float,
    stats: dict[str, Any],
    *,
    metric_key: str,
    direction: str,
    min_trades_for_full_credit: int = 30,
    drawdown_penalty_weight: float = 1.0,
) -> tuple[float, dict[str, float]]:
    """Apply mandatory risk penalties to raw maximize targets (C3).

    Returns (adjusted_value, terms) with terms for transparency. Sparsity
    haircut scales credit by trades/``min_trades`` below the threshold; the
    drawdown haircut scales by ``1 - |max_drawdown_pct| * weight`` (floored
    at 0). Both haircuts multiply non-negative values, so the score keeps
    the metric's unit; LOSING values pass through raw (a multiplicative
    haircut would compress them toward zero and let losers outrank small
    winners). Non-raw metrics (sharpe/sortino/calmar/psr/cagr) and minimize
    studies pass through untouched.

    ``max_drawdown_pct`` is resolved through ``resolve_defined_stat``: a run
    whose equity is unreadable stores it as ``None`` and names it in
    ``undefined_metrics`` (#250). An unmeasurable drawdown takes the
    worst-case haircut (``drawdown_factor`` 0) - reading it as 0.0 would
    hand such a run full drawdown credit (#286). "Unmeasurable" is broader
    than corrupt artifacts: it also covers a stats dict with no
    ``max_drawdown_pct`` key at all and any run whose equity curve has fewer
    than two points (``runner/stats.py`` declares the metric undefined then).
    Under ``risk_adjust_objective`` the objective goes further and treats
    such a trial as unrankable (#320): the 0.0 this function would return
    still outranks every measured losing trial, so the trial is penalized
    instead, and validation marks it unselectable.
    """
    terms = {"sparsity_factor": 1.0, "drawdown_factor": 1.0}
    if direction != "maximize" or metric_key not in RAW_MAXIMIZE_METRICS:
        return value, terms
    if value < 0:
        return value, terms
    try:
        trade_count = int(stats.get("total_trades", 0) or 0)
    except (TypeError, ValueError):
        trade_count = 0
    max_dd = _resolved_max_drawdown(stats)
    # Pre-mortem T3: stats publish drawdown as a FRACTION (e.g. 0.05, not
    # 5.0). Percent-scale input would silently zero every trial via the
    # min(max_dd, 1.0) clamp — fail loud instead.
    if max_dd is not None and max_dd > 1.0:
        raise ValueError(
            f"max_drawdown_pct {max_dd} looks percent-scaled; expected a fraction <= 1.0."
        )
    sparsity = max(
        0.0,
        min(1.0, trade_count / max(int(min_trades_for_full_credit), 1)),
    )
    drawdown_factor = (
        0.0
        if max_dd is None
        else max(0.0, 1.0 - min(max_dd, 1.0) * max(drawdown_penalty_weight, 0.0))
    )
    terms = {"sparsity_factor": sparsity, "drawdown_factor": drawdown_factor}
    return value * sparsity * drawdown_factor, terms


def _drawdown_unmeasurable(stats: Mapping[str, Any]) -> bool:
    """True when ``max_drawdown_pct`` cannot be resolved to a finite number.

    Covers every case ``_risk_adjusted_metric_value`` would haircut with
    ``drawdown_factor`` 0: an absent key, an explicit ``None``, a name in
    ``undefined_metrics`` (#250), a value that does not parse as a float,
    and a non-finite one (#320). A percent-scaled value (> 1.0) counts as
    measurable here so the scale guard in ``_risk_adjusted_metric_value``
    still fails loud instead of being absorbed into the penalty path.
    """
    return _resolved_max_drawdown(stats) is None


#: Marker value recorded on no-trade trials. Purely informational (the trial
#: objective returns the dynamic penalty from :func:`_no_trade_penalty_value`);
#: kept for the ``metric_value`` user attr so downstream consumers see an
#: explicitly non-competitive value instead of a plausible-looking 0.0.
_NO_TRADE_PENALTY = -1e9

#: For minimize-direction metrics the penalty must sit strictly ABOVE every
#: plausible metric value, not below (p-values are in [0, 1]).
_NO_TRADE_PENALTY_MAXIMIZE_METRICS = 1e9


def _study_direction(target_metric: str) -> str:
    """Return the Optuna study direction for ``target_metric`` (#82).

    ``p_value`` is minimized (smaller = more significant); every other
    registered target metric is maximized. Unknown metrics fail loudly
    instead of silently defaulting to maximize.
    """
    canonical = TARGET_METRIC_ALIASES.get(target_metric, target_metric)
    direction = METRIC_DIRECTIONS.get(canonical)
    if direction is None:
        raise ValueError(
            f"Unknown target metric {target_metric!r}: no study direction is "
            "defined. Extend TARGET_METRIC_ALIASES/METRIC_DIRECTIONS explicitly."
        )
    return direction


def _penalize_trial(
    trial: Any,
    metric_name: str,
    completed_trading_values: list[float],
    target_metric: str,
) -> float:
    """Mark ``trial`` as penalised and return a value that can never win.

    Shared by the no-trade and undefined-metric branches so both always set the
    ``penalty_applied`` marker and the recorded value together.
    """
    trial.set_user_attr("penalty_applied", True)
    trial.set_user_attr("metric_name", metric_name)
    penalty = _no_trade_penalty_value(
        completed_trading_values,
        direction=_study_direction(target_metric),
    )
    trial.set_user_attr("metric_value", float(penalty))
    return penalty


def _no_trade_penalty_value(
    completed_trading_values: list[float],
    *,
    direction: str = "maximize",
) -> float:
    """Return a no-trade trial value that can never win the study.

    The penalty sits strictly beyond the worst value of the trading trials
    completed so far (with a safety margin). For the very first trial there
    is nothing to undercut yet, so a large finite constant is used — it is
    still strictly beyond any plausible metric value (Sharpe, Sortino,
    Calmar, profit factor and total return are all above −1e6 for real
    backtests; p-values are in [0, 1]), so an honest trial can never lose
    against it.
    """
    if direction == "minimize":
        if not completed_trading_values:
            return _NO_TRADE_PENALTY_MAXIMIZE_METRICS
        return max(float(value) for value in completed_trading_values) + 1.0
    if not completed_trading_values:
        return _NO_TRADE_PENALTY
    return min(float(value) for value in completed_trading_values) - 1.0


def _best_trial_or_raise(
    study: optuna.Study,
    *,
    direction: str = "maximize",
) -> optuna.trial.FrozenTrial:
    """Return the best completed TRADING trial, raising when none exist.

    ``study.best_trial`` raises an opaque Optuna ValueError when every trial
    failed (e.g. bad parameter ranges) — surfacing that as a plain message
    keeps the failure distinguishable from "no valid parameter region".

    No-trade (penalized) trials are excluded from selection (Cleanup 16-D1,
    AC 2): a study whose completed trials are ALL no-trade trials must not
    hand back a no-trade parameter set as "best". The same marker covers a
    trial whose target metric was never measured (#132, e.g. a ruined run), so
    a sentinel value can never win the study.

    ``direction`` must match the study's direction (#82): minimize-studies
    (p_value) rank lower-is-better, so the best trading trial is the MINIMUM.
    """
    completed = study.get_trials(
        deepcopy=False, states=(optuna.trial.TrialState.COMPLETE,)
    )
    if not completed:
        raise RuntimeError(
            "Optimization produced no completed trials — every trial failed. "
            "Check parameter_ranges/target_metric before retrying."
        )
    trading_trials = [
        trial
        for trial in completed
        if not bool(trial.user_attrs.get("penalty_applied", False))
    ]
    if not trading_trials:
        raise RuntimeError(
            "Every completed optimization trial was a no-trade trial or had an "
            "undefined target metric — no parameter region produced a rankable "
            "result. Widen parameter_ranges or relax position-sizing "
            "constraints before retrying."
        )
    if direction == "minimize":
        return min(trading_trials, key=lambda trial: float(trial.value or 0.0))
    return max(trading_trials, key=lambda trial: float(trial.value or 0.0))


class OptimizationConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    base_backtest_id: str
    target_metric: str
    n_trials: int = Field(default=100, gt=0)
    # Backtests at the same time, in processes (runner.window_workers). The
    # result is the same for every value; 1 runs everything in this process.
    max_workers: int = Field(default=1, ge=1, le=64)
    # Three-way split: train / validation / test. Defaults give 60/20/20.
    # If validation_split_pct and test_split_pct are not provided, the remainder
    # 1 - train_split_pct is split equally between validation and test.
    # The bounds on train_split_pct are unchanged; the three fractions together
    # are validated in _validate_three_way_split.
    train_split_pct: float = Field(default=0.6, ge=0.1, le=0.95)
    validation_split_pct: float | None = Field(default=None, ge=0.0, le=1.0)
    test_split_pct: float | None = Field(default=None, ge=0.0, le=1.0)
    parameter_ranges: dict[str, dict[str, Any]] = Field(default_factory=dict)
    optimization_mode: str = "parameter"
    symbol_universes: list[list[str]] = Field(default_factory=list)
    # C3: risk-adjusted objective for raw targets (default on) + embargo
    # gap between train and test (default 1 day, no shared-boundary bars).
    risk_adjust_objective: bool = True
    min_trades_for_full_credit: int = Field(default=30, ge=1)
    drawdown_penalty_weight: float = Field(default=1.0, ge=0.0)
    embargo_days: int = Field(default=1, ge=0)
    # Fraction of the window dropped between train and test, on top of
    # `embargo_days`, so a trade open across the split cannot leak test
    # information into training. Default 0 keeps `embargo_days` authoritative.
    embargo_pct: float = Field(default=0.0, ge=0.0, le=0.4)
    # Number of sequential walk-forward folds reported as a robustness check.
    walk_forward_splits: int = Field(default=3, ge=1, le=20)
    # Share of trials, ranked by validation score, that get evaluated on test.
    # Default 0.10 means the top 10% of trials by validation metric.
    test_top_fraction: float = Field(default=0.10, gt=0.0, le=1.0)
    # Overfitting thresholds. A failed check flags the result; it does not
    # block the run (blocking happens at the promotion gate, #165).
    # max_train_validation_degradation: validation metric may be at most this
    # fraction worse than train (relative drop). Default 0.5 = 50% degradation.
    max_train_validation_degradation: float = Field(default=0.5, ge=0.0)
    # min_deflated_sharpe: probability that the selected trial's Sharpe is not
    # due to selection bias (Bailey & Lopez de Prado 2014). Default 0.90.
    # This is an overfitting / selection-luck hint, not a judgement of
    # strategy quality: a low Sharpe can still be a useful portfolio component.
    min_deflated_sharpe: float = Field(default=0.90, gt=0.0, le=1.0)
    # Minimum distinct DAILY observations in the OOS holdout before its
    # statistics are trusted (#133). Intraday bars on the same day count once.
    min_oos_daily_observations: int = Field(
        default=MIN_OOS_DAILY_OBSERVATIONS, ge=1
    )

    @field_validator("base_backtest_id", "target_metric")
    @classmethod
    def _strip_required_text(cls, value: str) -> str:
        cleaned = str(value or "").strip()
        if not cleaned:
            raise ValueError("Value must not be empty")
        return cleaned

    @field_validator("base_backtest_id")
    @classmethod
    def _require_safe_backtest_id_segment(cls, value: str) -> str:
        # The id is interpolated into the optimization output filename, so it
        # must be a single safe path segment — the same check
        # ``_load_base_backtest`` applies for non-API callers. Validating and
        # RETURNING the normalized segment means the config, the DB lookup,
        # the artifact lookup, the payload and the output stem all carry one
        # spelling, and the length budget is measured on the form that is
        # actually written.
        segment = safe_path_segment(value)
        if not segment:
            raise ValueError(
                "base_backtest_id must be a single path segment of "
                "[A-Za-z0-9._-] (no separators or traversal)"
            )
        if len(segment) > MAX_BASE_BACKTEST_ID_LENGTH:
            raise ValueError(
                "base_backtest_id must be at most "
                f"{MAX_BASE_BACKTEST_ID_LENGTH} characters (it becomes part "
                "of the optimization output filename)"
            )
        return segment

    @field_validator("target_metric")
    @classmethod
    def _normalize_target_metric(cls, value: str) -> str:
        return value.strip().lower()

    @field_validator("optimization_mode")
    @classmethod
    def _normalize_optimization_mode(cls, value: str) -> str:
        normalized = str(value or "parameter").strip().lower()
        if normalized not in {"parameter", "risk_parity_universe", "risk_parity_covariance"}:
            raise ValueError(
                "optimization_mode must be 'parameter', 'risk_parity_universe', "
                "or 'risk_parity_covariance'"
            )
        return normalized

    @field_validator("symbol_universes")
    @classmethod
    def _normalize_symbol_universes(cls, value: list[list[str]]) -> list[list[str]]:
        normalized: list[list[str]] = []
        seen: set[tuple[str, ...]] = set()
        for raw_universe in value or []:
            if not isinstance(raw_universe, list):
                raise ValueError("symbol_universes must be a list of symbol lists")
            universe = []
            for raw_symbol in raw_universe:
                symbol = str(raw_symbol or "").strip().upper()
                if symbol and symbol not in universe:
                    universe.append(symbol)
            if len(universe) < 2:
                raise ValueError("Each symbol universe must contain at least two symbols")
            key = tuple(universe)
            if key in seen:
                continue
            seen.add(key)
            normalized.append(universe)
        return normalized

    @field_validator("parameter_ranges")
    @classmethod
    def _validate_parameter_ranges(
        cls, value: dict[str, dict[str, Any]]
    ) -> dict[str, dict[str, Any]]:
        normalized: dict[str, dict[str, Any]] = {}
        for name, spec in value.items():
            if not isinstance(spec, dict):
                raise ValueError(f"Parameter range for {name!r} must be an object")
            param_name = str(name or "").strip()
            if not param_name:
                raise ValueError("Parameter names must not be empty")
            normalized[param_name] = dict(spec)
            kind = str(spec.get("type", "")).strip().lower()
            if kind not in {"int", "float", "categorical"}:
                raise ValueError(
                    f"Parameter {param_name!r} has unsupported type {spec.get('type')!r}"
                )
            if kind in {"int", "float"}:
                if "min" not in spec or "max" not in spec:
                    raise ValueError(
                        f"Parameter {param_name!r} requires 'min' and 'max' boundaries"
                    )
            if kind == "categorical":
                choices = spec.get("choices")
                if not isinstance(choices, list) or not choices:
                    raise ValueError(
                        f"Parameter {param_name!r} requires a non-empty 'choices' list"
                    )
        return normalized

    @model_validator(mode="after")
    def _validate_optimization_surface(self) -> "OptimizationConfig":
        if (
            not self.parameter_ranges
            and not self.symbol_universes
            and self.optimization_mode not in {"risk_parity_universe", "risk_parity_covariance"}
        ):
            raise ValueError(
                "Configure at least one parameter range or symbol universe for optimization"
            )
        return self

    @model_validator(mode="after")
    def _validate_three_way_split(self) -> "OptimizationConfig":
        """Validate train/validation/test split fractions.

        If validation_split_pct and test_split_pct are not provided, the remainder
        1 - train_split_pct is split equally between validation and test.
        All three fractions must be > 0 and sum to 1 (tolerance 1e-9).
        """
        train = self.train_split_pct
        validation = self.validation_split_pct
        test = self.test_split_pct

        if validation is None and test is None:
            # Old config: split remainder equally between validation and test
            remainder = 1.0 - train
            if remainder <= 0:
                raise ValueError(
                    "train_split_pct must be < 1.0 to leave room for validation and test"
                )
            validation = remainder / 2.0
            test = remainder / 2.0
            # Store the derived values back for downstream use
            object.__setattr__(self, "validation_split_pct", validation)
            object.__setattr__(self, "test_split_pct", test)
        elif validation is None or test is None:
            raise ValueError(
                "Both validation_split_pct and test_split_pct must be provided together, "
                "or neither (to use the equal-split default)"
            )

        if not (validation > 0 and test > 0 and train > 0):
            raise ValueError(
                "train_split_pct, validation_split_pct, and test_split_pct must all be > 0"
            )

        total = train + validation + test
        if abs(total - 1.0) > 1e-9:
            raise ValueError(
                f"train_split_pct + validation_split_pct + test_split_pct must sum to 1.0, "
                f"got {total:.10f}"
            )
        return self


def _coverage_session_from_result(result: BacktestResult) -> Mapping[str, object] | None:
    data = result.meta.data if isinstance(result.meta.data, dict) else {}
    for key in ("session", "trading_session"):
        value = data.get(key)
        if isinstance(value, Mapping):
            return value
    start = data.get("session_start")
    end = data.get("session_end")
    if start is not None and end is not None:
        return {"start": start, "end": end}
    return None


def with_room_on_this_machine(config: OptimizationConfig) -> OptimizationConfig:
    """``config`` with as many runs at the same time as this machine has room for.

    A smaller number the config asks for stands.
    """
    room = runs_at_once(None)
    if "max_workers" in config.model_fields_set:
        room = min(room, config.max_workers)
    return config.model_copy(update={"max_workers": room})


def _output_run_id(prefix: str, base_backtest_id: str, now: datetime) -> str:
    """A new optimization's id and file stem: ``{prefix}_{base}_{ts}_{uuid}``.

    The base id is re-normalized through :func:`safe_path_segment` here rather
    than only validated on the config: for a validated config it is the id
    unchanged, and it keeps a validator-bypassing config (``model_construct``
    / ``model_copy``) — or a future call path that reaches the filename before
    ``_load_base_backtest``'s refusal — from carrying separators into
    ``OPTIMIZATIONS_DIR``. A refused segment becomes the literal ``invalid``
    so the stem visibly marks the problem instead of collapsing to ``opt__…``.
    """
    segment = safe_path_segment(base_backtest_id) or "invalid"
    stem = f"{prefix}_{segment}_{now.strftime('%Y%m%d_%H%M%S')}_{uuid4().hex}"
    # The length half has the same bypass path as the charset half: enforce
    # the filename budget AT the interpolation site too, so a config that
    # never met ``OptimizationConfig`` fails here with a message naming the
    # limit instead of as an opaque ENAMETOOLONG from the write. Both callers
    # build the id after their search (the Optuna study, or the risk-parity
    # covariance selection and OOS run), just before the payload is
    # persisted, so that work is still lost - only ``OptimizationConfig``
    # refuses such an id before anything runs. Keep the arithmetic in
    # sync with tests/test_optimizer.py::test_max_base_backtest_id_length_fits_the_filename_budget.
    if len(f"{stem}.json") + _STAGED_TEMP_SUFFIX_MAX > _FILENAME_COMPONENT_MAX:
        raise ValueError(
            "Base backtest id is too long for the optimization output "
            f"filename (at most {MAX_BASE_BACKTEST_ID_LENGTH} characters)"
        )
    return stem


@ohlcv_store.frames_kept()
def run_optimization(
    config: OptimizationConfig,
    progress_callback: ProgressCallback | None = None,
) -> dict[str, Any]:
    """Run one optimization study and return (and persist) its payload.

    Every window run the study makes is routed through the job spec where it
    is expressible (``runner.job_trials``); the payload's ``job_routing``
    block records how many runs were routed and, for the rest, why they kept
    the legacy engine-config construction.
    """
    _CHECKED_WINDOWS.clear()
    with routing_ledger(), closing(_WindowRuns()) as window_runs:
        return _run_optimization(config, window_runs, progress_callback)


def _run_optimization(
    config: OptimizationConfig,
    window_runs: _WindowRuns,
    progress_callback: ProgressCallback | None = None,
) -> dict[str, Any]:
    base_result = _load_base_backtest(config.base_backtest_id)
    if base_result.meta.engine != "native":
        raise ValueError(
            "Optimization currently supports native base backtests only, "
            f"got {base_result.meta.engine!r}; re-run the base backtest with "
            "engine='native' (the vectorbt engine was removed)"
        )
    base_runtime = _runtime_config_from_base_result(base_result)
    coverage_session = _coverage_session_from_result(base_result)

    symbols = list(base_result.meta.data.get("symbols") or [])
    if not symbols:
        raise ValueError("Base backtest metadata does not contain any symbols")

    timeframes = list(base_result.meta.data.get("timeframes") or [])
    timeframe = str(timeframes[0] if timeframes else "1h")
    backtest_start = str(base_result.meta.backtest_start or "").strip()
    backtest_end = str(base_result.meta.backtest_end or "").strip()
    if not backtest_start or not backtest_end:
        detected_start, detected_end = _detect_date_range(symbols, timeframe)
        backtest_start = backtest_start or detected_start
        backtest_end = backtest_end or detected_end

    split = _split_backtest_period(
        backtest_start,
        backtest_end,
        train_split_pct=config.train_split_pct,
        validation_split_pct=config.validation_split_pct,
        test_split_pct=config.test_split_pct,
        embargo_days=config.embargo_days,
        embargo_pct=float(config.embargo_pct or 0.0),
    )
    train_period = split.train
    validation_period = split.validation
    test_period = split.test
    strategy_identifier, strategy_path, strategy_slug = _resolve_strategy_reference(base_result)

    base_parameters = dict(base_result.meta.parameters or {})
    # Universe provenance: how this run's symbol list was determined, and when.
    # A base artifact that predates the recording is reported as unknown rather
    # than assumed point-in-time — the whole point of the field is that a reader
    # can tell "we know" from "nobody said".
    universe_provenance = read_universe_provenance(
        base_result.meta
    ) or unknown_universe_provenance(
        f"base backtest {config.base_backtest_id!r} carries no "
        f"{UNIVERSE_PROVENANCE_KEY!r} record"
    )
    initial_capital = float(base_result.meta.initial_capital or 100_000.0)
    candidate_universes = _candidate_symbol_universes(
        configured_universes=config.symbol_universes,
        base_symbols=symbols,
        strategy_slug=strategy_slug,
        optimization_mode=config.optimization_mode,
    )

    if config.optimization_mode == "risk_parity_covariance":
        # This mode has no Optuna trial search: covariance is fitted on train
        # and the selected universe is reported on the test holdout. The
        # validation segment exists in `split` but plays no role here because
        # there is no trial selection to make.
        return _run_risk_parity_covariance_optimization(
            config=config,
            base_result=base_result,
            strategy_identifier=strategy_identifier,
            strategy_path=strategy_path,
            strategy_slug=strategy_slug,
            symbols=symbols,
            candidate_universes=candidate_universes,
            timeframe=timeframe,
            initial_capital=initial_capital,
            train_period=train_period,
            test_period=test_period,
            base_parameters=base_parameters,
            base_runtime=base_runtime,
            progress_callback=progress_callback,
        )

    required_symbols = list(
        dict.fromkeys(
            symbol
            for universe in [symbols, *candidate_universes]
            for symbol in universe
        )
    )
    data_dir = str(base_result.meta.data.get("data_dir") or "")
    ensure_backtest_data(
        symbols=required_symbols,
        timeframe=timeframe,
        start=backtest_start,
        end=backtest_end,
        data_dir=data_dir,
    )
    for segment_name, period in (
        ("train", train_period),
        ("validation", validation_period),
        ("test", test_period),
    ):
        for symbol in required_symbols:
            coverage_kwargs: dict[str, Any] = {
                "symbol": symbol,
                "timeframe": timeframe,
                "start": period["start"],
                "end": period["end"],
                "data_dir": data_dir,
            }
            if coverage_session is not None:
                coverage_kwargs["session"] = coverage_session
            if not has_sufficient_segment_coverage(**coverage_kwargs):
                raise ValueError(
                    f"Optimization {segment_name} segment has insufficient OHLCV "
                    f"coverage for {symbol} {timeframe} ({period['start']} -> "
                    f"{period['end']}: need >=95% of expected bars, no gap >3x "
                    "timeframe)"
                )

    _emit_progress(progress_callback, 0.0, "Starting Optuna optimization.")

    # Sub-periods of the train window, for the per-period stability view, and
    # the per-symbol data coverage the survivorship diagnostic reports on. Both
    # are read AFTER the data has been ensured, so what they see is the data
    # this study actually trades.
    stability_subperiods = _stability_subperiods(train_period, config, timeframe)
    stored_context = base_result.meta.data.get("execution_context")
    data_source = (
        str(stored_context.get("data_source") or "")
        if isinstance(stored_context, dict)
        else ""
    )
    universe_coverage = observe_symbol_coverage(
        required_symbols,
        timeframe=timeframe,
        data_dir=data_dir,
        data_source=data_source,
    )

    last_trial_exception: BaseException | None = None

    def _record_failure(trial: optuna.Trial, exc: BaseException) -> NoReturn:
        nonlocal last_trial_exception
        last_trial_exception = exc
        trial.set_user_attr("failure_reason", f"{type(exc).__name__}: {exc}")
        raise exc

    study = optuna.create_study(direction=_study_direction(config.target_metric))
    window_runs.start_workers(config.max_workers)

    def suggest_run(trial: optuna.Trial, period: Mapping[str, str]) -> _WindowRun:
        """Draw a trial's symbols and parameters; the run that scores them."""
        trial_symbols = _trial_symbols(trial, symbols, candidate_universes)
        combined_params = dict(base_parameters)
        for param_name, spec in config.parameter_ranges.items():
            combined_params[param_name] = _suggest_parameter(trial, param_name, spec)
        return _window_run(
            strategy_slug=strategy_slug,
            strategy_path=strategy_path,
            symbols=trial_symbols,
            timeframe=timeframe,
            period=period,
            initial_capital=initial_capital,
            parameters=combined_params,
            base_runtime=base_runtime,
            subperiods=stability_subperiods,
        )

    def objective(trial: optuna.Trial) -> float:
        completed_trading_values = [
            float(t.value)
            for t in study.get_trials(deepcopy=False, states=(optuna.trial.TrialState.COMPLETE,))
            if t.value is not None and not bool(t.user_attrs.get("penalty_applied", False))
        ]
        train_run = suggest_run(trial, train_period)
        trial_symbols = list(train_run.request.symbols)
        combined_params = dict(train_run.request.parameters)
        window_runs.plan_search(
            study, lambda ahead: suggest_run(ahead, train_period), config.n_trials
        )

        try:
            train = window_runs.measure(train_run)
        except (ValueError, RuntimeError, KeyError) as exc:
            return _record_failure(trial, exc)
        train_stats = train.stats
        trial.set_user_attr("train_stats", _json_safe(train_stats))
        trial.set_user_attr("effective_parameters", _json_safe(combined_params))
        trial.set_user_attr("symbols", _json_safe(trial_symbols))
        trial.set_user_attr("trade_count", train.trade_count)
        trial.set_user_attr(SUBPERIOD_PNL_ATTR, _json_safe(train.subperiod_pnl))

        if not train.trade_count:
            # No-trade trials (Cleanup 16-D1, AC 2): a trial that never trades
            # must never win the study. Under direction="maximize" the previous
            # penalty value 0.0 BEAT every honest trial with negative Sharpe,
            # steering the search toward parameter regions that avoid trading.
            # The explicit penalty is strictly below the value of the worst
            # trading trial observed so far, and the marker stays on the trial
            # for downstream validation.
            return _penalize_trial(
                trial,
                _metric_key(config.target_metric, train_stats),
                completed_trading_values,
                config.target_metric,
            )

        metric_key = _metric_key(config.target_metric, train_stats)
        if train_stats.get("ruined") is True or (
            resolve_defined_stat(train_stats, metric_key, None) is None
        ):
            # #132: a ruined run publishes its return metrics as None, and an
            # undefined objective is unrankable - it is not a score of 0.0,
            # which would beat every honest losing trial. A metric the producer
            # names in `undefined_metrics` is unrankable even when a placeholder
            # 0.0 is published (degenerate curves). A ruined run never ranks
            # whatever the target: its drawdown can exceed 1.0 (negative equity),
            # which would otherwise trip the percent-scale guard. It gets the same
            # worst-trial penalty as a no-trade trial so it can never be
            # selected as the best parameter set, and the study keeps going
            # instead of aborting on the whole run.
            return _penalize_trial(
                trial, metric_key, completed_trading_values, config.target_metric
            )

        raw_metric_value = _metric_value(train_stats, config.target_metric)
        metric_value = raw_metric_value
        # C3: raw maximize targets (total_pnl/profit_factor/win_rate/...)
        # carry mandatory trade-count/drawdown haircuts so lucky sparse
        # runs cannot beat robust ones. Terms are recorded for transparency.
        metric_direction = _study_direction(config.target_metric)
        if config.risk_adjust_objective:
            if (
                metric_direction == "maximize"
                and metric_key in RAW_MAXIMIZE_METRICS
                and _drawdown_unmeasurable(train_stats)
            ):
                # #320: a raw maximize target is risk-adjusted by the
                # drawdown haircut, so an unmeasurable drawdown makes the
                # trial unrankable - the same #132 rule as an undefined
                # objective. The worst-case haircut alone would score the
                # run 0.0, which beats every measured losing trial.
                return _penalize_trial(
                    trial, metric_key, completed_trading_values, config.target_metric
                )
            metric_value, penalty_terms = _risk_adjusted_metric_value(
                metric_value,
                train_stats,
                metric_key=metric_key,
                direction=metric_direction,
                min_trades_for_full_credit=config.min_trades_for_full_credit,
                drawdown_penalty_weight=config.drawdown_penalty_weight,
            )
            trial.set_user_attr("penalty_terms", penalty_terms)
        # The NO_TRADE_PENALTY floor only steers Optuna correctly while every
        # honest metric value ranks above it. A metric that reaches the floor
        # (e.g. a raw-PnL target on a large account) would silently invert the
        # no-trade steering, so record the failure loudly instead.
        if _study_direction(config.target_metric) == "minimize":
            # p_value and friends: the penalty is a CEILING above every
            # plausible metric value, so a metric at/above it would invert
            # the steering the same way the floor would for maximize.
            if metric_value >= NO_TRADE_PENALTY_MINIMIZE:
                _record_failure(
                    trial,
                    ValueError(
                        f"{config.target_metric}={metric_value} is at or above the "
                        f"no-trade penalty ceiling ({NO_TRADE_PENALTY_MINIMIZE}); the "
                        "ceiling only holds for metrics bounded below it. Choose a "
                        "different target_metric or raise the ceiling's magnitude."
                    ),
                )
        elif metric_value <= NO_TRADE_PENALTY:
            _record_failure(
                trial,
                ValueError(
                    f"{config.target_metric}={metric_value} is at or below the "
                    f"no-trade penalty floor ({NO_TRADE_PENALTY}); the floor only "
                    "holds for metrics bounded above it. Choose a different "
                    "target_metric or raise NO_TRADE_PENALTY's magnitude."
                ),
            )
        trial.set_user_attr("penalty_applied", False)
        trial.set_user_attr("metric_name", metric_key)
        trial.set_user_attr("raw_metric_value", raw_metric_value)
        trial.set_user_attr("metric_value", metric_value)
        return metric_value

    def on_trial_complete(study: optuna.Study, trial: optuna.trial.FrozenTrial) -> None:
        # Not ``study.trials``: that copies every earlier trial after each trial.
        completed_trials = len(study.get_trials(deepcopy=False))
        percent = completed_trials / max(config.n_trials, 1) * 100.0
        has_numeric_value = trial.value is not None and math.isfinite(float(trial.value))
        metric_display = f"{trial.value:.6f}" if has_numeric_value else "n/a"
        prefix = "✅" if trial.state == optuna.trial.TrialState.COMPLETE else "❌"
        message = (
            f"{prefix} Trial {completed_trials}/{config.n_trials} "
            f"({config.target_metric}={metric_display}) params={trial.params}"
        )
        _emit_progress(progress_callback, percent, message)

    study.optimize(
        objective,
        n_trials=config.n_trials,
        callbacks=[on_trial_complete],
        catch=(ValueError, RuntimeError, KeyError),
    )

    completed_trials = study.get_trials(
        deepcopy=False,
        states=(optuna.trial.TrialState.COMPLETE,),
    )
    if not completed_trials:
        failure_summary = "; ".join(
            f"trial {trial.number}: {trial.state.name}"
            + (
                f" ({trial.user_attrs.get('failure_reason')})"
                if trial.user_attrs.get("failure_reason")
                else ""
            )
            for trial in study.get_trials(deepcopy=False)[-5:]
        )
        raise RuntimeError(
            f"No optimization trial completed successfully "
            f"({config.n_trials} trials attempted); refusing to report a best "
            f"parameter set from failed backtests. Last trials: {failure_summary}"
        ) from last_trial_exception

    # Guard only: fails loudly when the study completed no trials or every
    # completed trial was a no-trade trial. The winner itself is chosen on
    # validation below, not by this train ranking.
    _best_trial_or_raise(study, direction=_study_direction(config.target_metric))
    # Every completed trial is evaluated on the VALIDATION segment, after the
    # search is over and before the winner is fixed. Nothing in the objective
    # or the search can see this window.
    validation_rows = _evaluate_trials_on_validation(
        trials=completed_trials,
        validation_period=validation_period,
        config=config,
        base_parameters=base_parameters,
        symbols=symbols,
        timeframe=timeframe,
        initial_capital=initial_capital,
        base_runtime=base_runtime,
        strategy_slug=strategy_slug,
        strategy_path=strategy_path,
        window_runs=window_runs,
        progress_callback=progress_callback,
    )
    selectable_rows = [
        row
        for row in validation_rows
        if row["selectable"]
        and row["validation_score"] is not None
        and math.isfinite(float(row["validation_score"]))
    ]
    if not selectable_rows:
        reasons = "; ".join(
            f"trial {row['number']}: "
            f"{row.get('unselectable_reason') or 'non-finite validation score'}"
            for row in validation_rows
        )
        raise RuntimeError(
            "No completed optimization trial produced a selectable validation "
            "result; every trial either never traded, was ruined, had an "
            "undefined target metric, failed on validation, or had a "
            "non-finite validation score. Widen parameter_ranges or relax "
            f"position-sizing constraints before retrying. Reasons: {reasons}"
        )
    # The winner is fixed HERE, on validation only. From this point the
    # selection is immutable: the test evaluation below reads it and cannot
    # change it. The score is oriented higher-is-better inside
    # `_trial_selection_score`, which negates a minimize target.
    selection = select_by_validation(
        selectable_rows,
        top_fraction=config.test_top_fraction,
    )
    winner_row = selection["winner"]
    if winner_row is None:
        raise RuntimeError(
            "Validation selection produced no winner despite "
            f"{len(selectable_rows)} selectable trials."
        )
    best_trial = winner_row["trial"]

    best_params = {
        key: value
        for key, value in dict(best_trial.params).items()
        if key != _INTERNAL_SYMBOL_UNIVERSE_PARAM
    }
    best_symbols = list(best_trial.user_attrs.get("symbols") or symbols)
    effective_best_params = dict(base_parameters)
    effective_best_params.update(best_params)
    best_train_stats = dict(best_trial.user_attrs.get("train_stats") or {})
    best_value = best_trial.value
    best_metric_key = _metric_key(config.target_metric, best_train_stats)
    best_raw_value = _metric_value(best_train_stats, config.target_metric)
    best_value_is_risk_adjusted = bool(
        config.risk_adjust_objective
        and best_metric_key in RAW_MAXIMIZE_METRICS
        and best_raw_value >= 0
    )

    # Only now, with the winner fixed, is the TEST holdout read. The top set
    # is evaluated for the reported distribution; the winner's test result is
    # the headline.
    test_rows = _evaluate_top_set_on_test(
        selection=selection,
        test_period=test_period,
        config=config,
        base_parameters=base_parameters,
        symbols=symbols,
        timeframe=timeframe,
        initial_capital=initial_capital,
        base_runtime=base_runtime,
        strategy_slug=strategy_slug,
        strategy_path=strategy_path,
        window_runs=window_runs,
    )
    winner_test_row = next(
        row for row in test_rows if row["number"] == int(best_trial.number)
    )
    if winner_test_row["test_failure_reason"]:
        # The headline holdout result is the winner's own. Without it there is
        # no honest result to write, so fail loudly and name the trial.
        raise RuntimeError(
            f"Holdout test evaluation failed for the selected winner (trial "
            f"{int(best_trial.number)}); no optimization result was written. "
            f"{winner_test_row['test_failure_reason']}"
        )
    final_test_stats = dict(winner_test_row["test_stats"])
    validation_stats = dict(winner_row["validation_stats"])
    oos_daily_observations = int(winner_test_row.get("test_daily_observations") or 0)
    oos_status = (
        "available"
        if oos_daily_observations >= config.min_oos_daily_observations
        else "insufficient_oos_bars"
    )
    if oos_status != "available":
        # #133: risk-adjusted ratios computed on too few daily observations are
        # noise, not evidence — withhold them from the headline holdout while
        # keeping factual fields (trade counts, pnl) for diagnostics.
        final_test_stats = withhold_oos_risk_metrics(final_test_stats)
    # Flags the winner's overfitting risk; it never changes the selection or
    # drops the result. An OOS holdout below the daily-observation minimum is
    # itself an overfitting/insufficient-evidence failure.
    overfitting = _overfitting_payload(
        winner_row=winner_row,
        train_stats=best_train_stats,
        selectable_rows=selectable_rows,
        config=config,
        oos_daily_observations=oos_daily_observations,
        min_oos_daily_observations=config.min_oos_daily_observations,
    )

    now = datetime.now(timezone.utc)
    optimization_id = _output_run_id("opt", config.base_backtest_id, now)
    output_path = OPTIMIZATIONS_DIR / f"{optimization_id}.json"
    payload = {
        "id": optimization_id,
        "file": output_path.name,
        "created_at": now.isoformat(),
        "engine": "native",
        # How each window run built its engine config (job spec vs legacy
        # fallback + reasons) — see runner.job_trials.
        "job_routing": active_routing_payload(),
        "base_backtest_id": config.base_backtest_id,
        "strategy": {
            "identifier": strategy_identifier,
            "slug": strategy_slug,
            "path": str(strategy_path),
        },
        "symbols": symbols,
        "best_symbols": best_symbols,
        "timeframe": timeframe,
        "target_metric": config.target_metric,
        "n_trials": config.n_trials,
        "train_split_pct": config.train_split_pct,
        "validation_split_pct": float(config.validation_split_pct or 0.0),
        "test_split_pct": float(config.test_split_pct or 0.0),
        "optimization_mode": config.optimization_mode,
        "parameter_ranges": _json_safe(config.parameter_ranges),
        "symbol_universes": _json_safe(candidate_universes),
        "base_parameters": _json_safe(base_parameters),
        "universe_provenance": _json_safe(universe_provenance),
        "best_params": _json_safe(best_params),
        "effective_best_parameters": _json_safe(effective_best_params),
        "best_value": _safe_float_or_none(best_value),
        "best_metric_key": best_metric_key,
        "best_raw_value": _safe_float_or_none(best_raw_value),
        "best_value_is_risk_adjusted": best_value_is_risk_adjusted,
        "oos_comparison": {
            "metric_key": best_metric_key,
            "in_sample_value": _safe_float_or_none(best_raw_value),
            "compatible": True,
        },
        "train_period": train_period,
        "train_stats": _json_safe(best_train_stats),
        # Legacy payload keys (#164). Before the three-way split these were
        # "the held-out result used to judge the trial": the run searched on
        # train and judged on test. That job now belongs to VALIDATION, so
        # `test_period`/`test_stats` carry the VALIDATION window and result and
        # the viewer keeps comparing the train score against the window the
        # winner was actually selected on. The untouched test holdout is in
        # `final_test_period`/`final_test_stats` and `three_way.segments.test`.
        "test_period": validation_period,
        "test_stats": _json_safe(validation_stats),
        "validation_period": validation_period,
        "validation_stats": _json_safe(validation_stats),
        "final_test_period": test_period,
        "final_test_stats": _json_safe(final_test_stats),
        "oos_status": oos_status,
        "oos_short_sample_metrics": short_sample_metrics(
            final_test_stats, undersized=oos_status != "available"
        ),
        "oos_daily_observations": oos_daily_observations,
        "min_oos_daily_observations": config.min_oos_daily_observations,
        "three_way": {
            "segments": split.as_dict(),
            "winner": {
                "trial_number": int(best_trial.number),
                "train_metrics": _json_safe(best_train_stats),
                "validation_metrics": _json_safe(validation_stats),
                "test_metrics": _json_safe(final_test_stats),
            },
            "oos_metrics_withheld": oos_status != "available",
            "selection": _selection_payload(
                selection=selection,
                validation_rows=validation_rows,
                config=config,
            ),
            "test_distribution": _test_distribution_payload(
                test_rows=test_rows,
                target_metric=config.target_metric,
            ),
            "overfitting": _json_safe(overfitting),
        },
        "top_trials": _top_trials_payload(
            study.trials,
            limit=10,
            direction=_study_direction(config.target_metric),
        ),
        "diagnostics": _json_safe(
            _build_diagnostics_payload(
                trials=study.trials,
                config=config,
                train_period=train_period,
                validation_period=validation_period,
                test_period=test_period,
                target_metric=config.target_metric,
                timeframe=timeframe,
                symbols=required_symbols,
                universe_provenance=universe_provenance,
                universe_coverage=universe_coverage,
                subperiods=stability_subperiods,
                selected_parameters=best_params,
                backtest_start=backtest_start,
                backtest_end=backtest_end,
            )
        ),
    }

    OPTIMIZATIONS_DIR.mkdir(parents=True, exist_ok=True)
    write_text_atomically(output_path, json.dumps(_json_safe(payload), indent=2))
    _emit_progress(progress_callback, 100.0, f"Optimization finished: {output_path.name}")
    return payload


# Canonical platform timeframe labels (as returned by normalize_timeframe) ->
# bar duration in seconds. Expressed directly rather than via pandas offsets
# because pd.Timedelta rejects non-fixed frequencies such as "D" and "W".
#
# normalize_timeframe passes through both the "5m" and the "m5" spellings, so
# both families are listed.
_TIMEFRAME_BAR_SECONDS: dict[str, float] = {
    "1s": 1.0,
    "5s": 5.0,
    "10s": 10.0,
    "15s": 15.0,
    "30s": 30.0,
    "1m": 60.0,
    "3m": 180.0,
    "5m": 300.0,
    "15m": 900.0,
    "30m": 1800.0,
    "1h": 3600.0,
    "2h": 7200.0,
    "3h": 10800.0,
    "4h": 14400.0,
    "6h": 21600.0,
    "8h": 28800.0,
    "12h": 43200.0,
    "1d": 86400.0,
    "1w": 604800.0,
    # "<unit><n>" spellings that normalize_timeframe leaves untouched.
    "s1": 1.0,
    "s5": 5.0,
    "s10": 10.0,
    "s15": 15.0,
    "s30": 30.0,
    "m1": 60.0,
    "m3": 180.0,
    "m5": 300.0,
    "m15": 900.0,
    "m30": 1800.0,
    "h1": 3600.0,
    "h2": 7200.0,
    "h3": 10800.0,
    "h4": 14400.0,
    "h6": 21600.0,
    "h8": 28800.0,
    "h12": 43200.0,
    "d1": 86400.0,
    "w1": 604800.0,
}


def _timeframe_bar_duration(timeframe: str | None) -> pd.Timedelta | None:
    """Bar duration for a timeframe label, used to express the embargo in bars."""
    seconds = _TIMEFRAME_BAR_SECONDS.get(normalize_timeframe(timeframe))
    if seconds is None:
        return None
    return pd.Timedelta(seconds=seconds)


#: Optuna user attr holding each trial's realized result per stability
#: sub-period. A dedicated attr (rather than a derived field of train_stats)
#: because the sub-period split is a reporting decision: it must not change what
#: the study optimises, only what can be said about the choice afterwards.
SUBPERIOD_PNL_ATTR = "subperiod_pnl"

#: Optuna user attrs recording a trial's VALIDATION result (#164). Written
#: once, after the search, for every completed trial; selection reads them and
#: the test holdout is never stored here.
VALIDATION_STATS_ATTR = "validation_stats"
VALIDATION_MOMENTS_ATTR = "validation_moments"
VALIDATION_SCORE_ATTR = "validation_score"
VALIDATION_METRIC_ATTR = "validation_metric_value"
VALIDATION_FAILURE_ATTR = "validation_failure_reason"


def _stability_subperiods(
    train_period: Mapping[str, str],
    config: OptimizationConfig,
    timeframe: str | None,
) -> list[dict[str, Any]]:
    """The sub-periods a parameter's stability is measured over.

    Taken from the walk-forward folds of the TRAIN window — the window the
    trials were actually scored on — so the comparison is like-for-like. The
    reported walk-forward folds cover train+validation (never the test
    holdout), so the sub-periods here are deliberately a different, narrower
    set; both are reported, and each carries its own bounds.

    Returns [] when the window is too short for a fold. That is a reportable
    absence, not a failure: the stability view then says "unknown".
    """
    from runner.optimization_diagnostics import (
        subperiods_from_walk_forward,
        walk_forward_splits,
    )

    try:
        folds = walk_forward_splits(
            train_period["start"],
            train_period["end"],
            n_splits=int(getattr(config, "walk_forward_splits", 3) or 3),
            train_fraction=config.train_split_pct,
            embargo_pct=float(getattr(config, "embargo_pct", 0.0) or 0.0),
            bar_duration=_timeframe_bar_duration(timeframe),
        )
        return subperiods_from_walk_forward(folds)
    except (ValueError, KeyError, TypeError) as exc:
        logger.info("No stability sub-periods available: %s", exc)
        return []


def _trade_realization_time(trade: Any) -> str:
    """When a trade's result was realized: its last exit, else its entry.

    Attribution follows the exit, not the entry: a sub-period must be charged
    with the result it actually produced, and a trade opened in one sub-period
    and closed in the next belongs to the second.
    """
    exits = list(getattr(trade, "exits", None) or [])
    for exit_ in reversed(exits):
        stamp = str(getattr(exit_, "time", "") or "").strip()
        if stamp:
            return stamp
    return str(getattr(trade, "entry_time", "") or "").strip()


def _trade_net_pnl(trade: Any) -> float:
    """Net PnL of a trade, using the same gross-minus-fees convention as the CLI.

    An unreadable PnL becomes NaN rather than 0.0: 0.0 would be charged to a
    sub-period as a real result, while NaN is dropped by the attribution, so an
    unreadable number cannot quietly become a flat performance.
    """
    net_pnl = getattr(trade, "net_pnl", None)
    try:
        if net_pnl is not None:
            return float(net_pnl)
        pnl = float(getattr(trade, "pnl", 0.0) or 0.0)
        fees = getattr(trade, "fees", None)
        return pnl - (float(fees) if fees is not None else 0.0)
    except (TypeError, ValueError):
        return float("nan")


def _trial_subperiod_pnl(
    result: BacktestResult, subperiods: list[dict[str, Any]]
) -> dict[str, float]:
    """Realized net PnL of one trial, per stability sub-period."""
    if not subperiods:
        return {}
    from runner.optimization_diagnostics import realized_pnl_by_subperiod

    return realized_pnl_by_subperiod(
        ((_trade_realization_time(trade), _trade_net_pnl(trade)) for trade in result.trades),
        subperiods,
    )


@dataclass(frozen=True)
class _WindowRun:
    """One backtest a study needs: a parameter set over one segment."""

    request: EngineRunRequest
    strategy_path: Path
    #: Stability sub-periods the realized PnL is attributed to (train only).
    subperiods: Sequence[Mapping[str, Any]] = ()
    #: Daily-return moments, which only the validation segment reports.
    with_moments: bool = False

    def measure(self) -> _WindowOutcome:
        return _measure_window_run(self)


@dataclass
class _WindowOutcome:
    """What a study keeps of one window run; the full result is not retained."""

    stats: dict[str, Any]
    trade_count: int
    subperiod_pnl: dict[str, float]
    moments: dict[str, float] | None
    daily_observations: int


def _window_run(
    *,
    strategy_slug: str,
    strategy_path: Path,
    symbols: Sequence[str],
    timeframe: str,
    period: Mapping[str, str],
    initial_capital: float,
    parameters: Mapping[str, Any],
    base_runtime: Mapping[str, Any],
    subperiods: Sequence[Mapping[str, Any]] = (),
    with_moments: bool = False,
) -> _WindowRun:
    """Describe one trial's parameter set over one segment."""
    return _WindowRun(
        request=EngineRunRequest(
            engine_name="native",
            strategy_name=strategy_slug,
            symbols=tuple(symbols),
            timeframe=timeframe,
            start_date=period["start"],
            end_date=period["end"],
            initial_capital=initial_capital,
            parameters=dict(parameters),
            **dict(base_runtime),
        ),
        strategy_path=strategy_path,
        subperiods=subperiods,
        with_moments=with_moments,
    )


def _measure_window_run(run: _WindowRun) -> _WindowOutcome:
    """Run the engine over one window and reduce the result to its outcome."""
    result = _run_native_backtest(
        _window_config(run.request, run.strategy_path), run.strategy_path
    )
    return _WindowOutcome(
        stats=_canonical_stats(result),
        trade_count=len(result.trades),
        subperiod_pnl=_trial_subperiod_pnl(result, list(run.subperiods)),
        moments=daily_returns_moments_for_result(result) if run.with_moments else None,
        daily_observations=daily_observation_count(
            point.time for point in result.equity_curve
        ),
    )


def _files_state(paths: Sequence[Path]) -> list[tuple[str, int, int, int, int]]:
    """What changes when one of ``paths`` is edited or replaced."""
    return [
        (str(path), state.st_mtime_ns, state.st_ctime_ns, state.st_size, state.st_ino)
        for path in sorted(set(paths))
        for state in [path.stat()]
    ]


def _price_files(root: Path, symbol: str) -> list[Path]:
    """The stored files of ``symbol``, in every source and timeframe."""
    return [
        path
        for entry in ohlcv_store.list_datasets(root, symbol=symbol)
        for path in (entry.path, *entry.segments)
    ]


#: How far ahead of the running trial the search is continued. Repeated
#: parameter sets need no run, so this is more than the number of workers.
_MAX_PREDICTED_TRIALS = 64
#: How far ahead a fixed list of runs is handed to the workers.
_MAX_PLANNED_RUNS = 256

_SHADOW_STUDY_NAME = "shadow of a running search"
#: Optuna logs every new study; a copy per trial would flood the task log.
logging.getLogger("optuna.storages._in_memory").addFilter(
    lambda record: _SHADOW_STUDY_NAME not in record.getMessage()
)


def _shadow_study(study: optuna.Study) -> optuna.Study:
    """A copy of the search that can be continued without touching ``study``.

    Its sampler carries on from the same random state. The unfinished trial
    counts as finished with the worst score so far.
    """
    trials = study.get_trials(deepcopy=False)
    finished = optuna.trial.TrialState.COMPLETE
    scores = [
        trial.value
        for trial in trials
        if trial.state == finished and trial.value is not None
    ]
    maximize = study.direction == optuna.study.StudyDirection.MAXIMIZE
    worst = (min if maximize else max)(scores, default=0.0)
    storage = optuna.storages.InMemoryStorage()
    storage.create_new_study([study.direction], _SHADOW_STUDY_NAME)
    shadow = optuna.Study(
        _SHADOW_STUDY_NAME, storage, sampler=copy.deepcopy(study.sampler)
    )
    shadow.add_trials(
        [
            optuna.trial.create_trial(
                state=finished if trial.state == optuna.trial.TrialState.RUNNING else trial.state,
                value=worst if trial.state == optuna.trial.TrialState.RUNNING else trial.value,
                params=trial.params,
                distributions=trial.distributions,
            )
            for trial in trials
        ]
    )
    return shadow


class _WindowRuns:
    """The window runs of ONE study; a repeated run is measured once.

    A sampler proposes the same parameter set again and again once a region
    looks good. The engine is deterministic, so the repeat has the outcome of
    the first run.

    The key is the complete engine request (the segment's bounds included, so
    a train outcome can never answer for validation or test) and the state of
    the files a run reads: the strategy's folder, the store's manifests and the
    price files of its symbols. A file that changes during the study is read
    again, as without this class. Not in the key, because every run of a study
    shares them: imported platform code and the environment of this process. A
    failed run is not kept: it runs, fails and is logged again. Nothing
    outlives the study.
    """

    def __init__(self) -> None:
        self._outcomes: dict[str, tuple[bytes, dict[str, Any]]] = {}
        self._workers: WindowWorkers | None = None
        self._predict = True

    def start_workers(self, count: int) -> None:
        """Measure up to ``count`` runs at the same time, one of them here."""
        self._workers = open_workers(count - 1)

    def close(self) -> None:
        if self._workers is not None:
            self._workers.close()

    def measure(self, run: _WindowRun) -> _WindowOutcome:
        key = self._key(run)
        kept = self._outcomes.get(key) if key is not None else None
        if kept is None and key is not None:
            kept = self._take_from_worker(key)
        if kept is not None:
            blob, routing = kept
            # The payload's routing block counts a study's window runs.
            replay_routing(routing)
            outcome: _WindowOutcome = pickle.loads(blob)  # noqa: S301 - from this study or its workers
            return outcome
        with routing_delta() as routing:
            outcome = run.measure()
        if key is not None:
            # Pickled, so no caller can change what the next one gets.
            self._outcomes[key] = (pickle.dumps(outcome), routing)
        return outcome

    def _take_from_worker(self, key: str) -> tuple[bytes, dict[str, Any]] | None:
        if self._workers is None or not self._workers.knows(key):
            return None
        # A run no worker has begun is faster done here, at once.
        measured = None if self._workers.withdraw(key) else self._workers.take(key)
        if measured is None:
            return None
        measured.relay_logs()
        self._outcomes[key] = (measured.outcome, measured.routing)
        return self._outcomes[key]

    def _submit(self, run: _WindowRun) -> bool:
        """Hand a run to a worker unless its outcome is known or on its way."""
        key = self._key(run)
        if (
            self._workers is None
            or key is None
            or key in self._outcomes
            or self._workers.knows(key)
        ):
            return False
        self._workers.submit(key, run)
        return True

    def plan(self, runs: Iterable[_WindowRun]) -> None:
        """Have the workers measure ``runs``, the next ones of a fixed list."""
        if self._workers is None:
            return
        for run in runs:
            if self._workers.free(queued=1) <= 0:
                return
            self._submit(run)

    def plan_search(
        self,
        study: optuna.Study,
        suggest: Callable[[optuna.Trial], _WindowRun],
        n_trials: int,
    ) -> None:
        """Have idle workers measure the trials the search will likely ask for.

        Called while a trial is running, right after its parameters were drawn.
        The search is continued on a copy that takes every unknown score for a
        bad one. Optuna's TPE sampler looks only at which trials are among the
        best tenth, so this is right most of the time. A wrong guess costs
        idle time and nothing else: the study itself draws from its own sampler
        and its own scores.
        """
        if self._workers is None or not self._predict or self._workers.free() <= 0:
            return
        try:
            shadow = _shadow_study(study)
            known = [trial.value for trial in shadow.trials if trial.value is not None]
            maximize = study.direction == optuna.study.StudyDirection.MAXIMIZE
            bad = min(known) if maximize else max(known)
            for _ in range(min(n_trials - len(shadow.trials), _MAX_PREDICTED_TRIALS)):
                if self._workers.free() <= 0:
                    return
                trial = shadow.ask()
                self._submit(suggest(trial))
                shadow.tell(trial, bad)
        except Exception as exc:  # noqa: BLE001  # except-kind: best-effort - the study draws its trials itself
            self._predict = False
            logger.info("Trials are not predicted: %s: %s", type(exc).__name__, exc)

    @staticmethod
    def _key(run: _WindowRun) -> str | None:
        """Everything a run's result depends on, or ``None`` to run it anyway."""
        root = Path(run.request.data_dir) if run.request.data_dir else DATA_DIR
        try:
            # Refuse parameters whose ``repr`` could hide a difference (a long
            # array's is shortened): for JSON types it is exact.
            json.dumps(dict(run.request.parameters))
            files = _files_state(
                [
                    *(path for path in Path(run.strategy_path).parent.iterdir() if path.is_file()),
                    *(
                        path
                        for symbol in run.request.symbols
                        for path in _price_files(root, symbol)
                    ),
                ]
            )
            store = ohlcv_store.store_signature(root)
        except (OSError, TypeError, ValueError):
            return None
        return repr(
            (
                run.request,
                str(run.strategy_path),
                files,
                store,
                list(run.subperiods),
                run.with_moments,
            )
        )


def _trial_effective_parameters(
    trial: Any,
    base_parameters: Mapping[str, Any],
) -> dict[str, Any]:
    """The full parameter set a trial ran with.

    Read from the attr the objective recorded, so a validation re-run uses
    exactly the configuration the study scored (including the derived symbol
    universe). Falls back to base + suggested params for a study that did not
    record it.
    """
    stored = getattr(trial, "user_attrs", {}).get("effective_parameters")
    if isinstance(stored, Mapping) and stored:
        return dict(stored)
    combined = dict(base_parameters)
    for key, value in dict(getattr(trial, "params", {}) or {}).items():
        if str(key).startswith(_INTERNAL_PARAM_PREFIX):
            continue
        combined[key] = value
    return combined


def _trial_selection_score(
    stats: Mapping[str, Any],
    config: OptimizationConfig,
) -> tuple[float, float]:
    """Validation score of a trial, oriented so higher is always better.

    Returns ``(score, raw_metric)``. Raw maximize targets get the same
    trade-count/drawdown haircut the objective applies, so a lucky sparse
    validation run cannot outrank a robust one; for a ``minimize`` study
    (p_value) the score is negated, so the pure selection function's
    higher-is-better contract still holds.
    """
    raw_metric = _metric_value(dict(stats), config.target_metric)
    score = raw_metric
    if config.risk_adjust_objective:
        metric_key = _metric_key(config.target_metric, dict(stats))
        score, _terms = _risk_adjusted_metric_value(
            raw_metric,
            dict(stats),
            metric_key=metric_key,
            direction=_study_direction(config.target_metric),
            min_trades_for_full_credit=config.min_trades_for_full_credit,
            drawdown_penalty_weight=config.drawdown_penalty_weight,
        )
    if _study_direction(config.target_metric) == "minimize":
        # p_value: smaller is better, so negate it to keep "higher is better".
        score = -score
    return score, raw_metric


def _validation_unselectable_reason(
    trade_count: int,
    stats: Mapping[str, Any],
    metric_key: str,
    *,
    require_measurable_drawdown: bool = False,
) -> str | None:
    """Why a validation result cannot be selected, or None when it can."""
    if not trade_count:
        return "validation: no trades"
    if stats.get("ruined") is True:
        return "validation: ruined"
    if resolve_defined_stat(dict(stats), metric_key, None) is None:
        return f"validation: target metric {metric_key!r} is undefined"
    if require_measurable_drawdown and _drawdown_unmeasurable(stats):
        # #320: mirrors the train-side penalty - a raw maximize target whose
        # drawdown cannot be measured is unrankable, not a 0.0-score trial.
        return "validation: max_drawdown_pct undefined"
    return None


def _evaluate_trials_on_validation(
    *,
    trials: Sequence[Any],
    validation_period: Mapping[str, str],
    config: OptimizationConfig,
    base_parameters: Mapping[str, Any],
    symbols: Sequence[str],
    timeframe: str,
    initial_capital: float,
    base_runtime: Mapping[str, Any],
    strategy_slug: str,
    strategy_path: Path,
    window_runs: _WindowRuns,
    progress_callback: ProgressCallback | None = None,
) -> list[dict[str, Any]]:
    """Evaluate every completed trial on the VALIDATION segment (#164).

    The search never sees this window. Each trial's train result is already
    stored by the objective; this adds its validation result, validation score
    and daily-return moments (the deflated Sharpe needs them per trial).

    A trial whose validation run fails, or whose target metric cannot be
    computed, is recorded as unselectable rather than aborting the study: one
    bad parameter region must not hide the rest. Returns one row per completed
    trial; ``selectable`` is False for penalty (no-trade) trials and for
    validation failures.
    """
    rows: list[dict[str, Any]] = []
    total = max(len(trials), 1)
    runs = [
        _window_run(
            strategy_slug=strategy_slug,
            strategy_path=strategy_path,
            symbols=trial.user_attrs.get("symbols") or symbols,
            timeframe=timeframe,
            period=validation_period,
            initial_capital=initial_capital,
            parameters=_trial_effective_parameters(trial, base_parameters),
            base_runtime=base_runtime,
            with_moments=True,
        )
        for trial in trials
    ]
    for index, trial in enumerate(trials, start=1):
        window_runs.plan(islice(runs, index - 1, index - 1 + _MAX_PLANNED_RUNS))
        _emit_progress(
            progress_callback,
            100.0,
            f"Evaluating trial {index}/{total} on validation.",
        )
        user_attrs = getattr(trial, "user_attrs", {})
        penalty_applied = bool(user_attrs.get("penalty_applied", False))
        row: dict[str, Any] = {
            "number": int(trial.number),
            "trial": trial,
            "selectable": False,
            "validation_score": None,
            "validation_metric_value": None,
            "validation_stats": {},
            "validation_moments": None,
            "unselectable_reason": None,
        }
        if penalty_applied:
            row["unselectable_reason"] = (
                "train: no trades or unrankable result (penalty trial)"
            )
        try:
            outcome = window_runs.measure(runs[index - 1])
            stats = outcome.stats
            score, raw_metric = _trial_selection_score(stats, config)
            moments = outcome.moments
        except (ValueError, RuntimeError, KeyError) as exc:
            reason = f"validation run failed: {type(exc).__name__}: {exc}"
            trial.set_user_attr(VALIDATION_FAILURE_ATTR, reason)
            row["unselectable_reason"] = reason
            logger.info("Trial %s unselectable: %s", trial.number, reason)
            rows.append(row)
            continue

        # A trial that did nothing, was liquidated, or has no defined target
        # metric out of sample must never win on validation, mirroring the
        # train-side guard in the objective (#132, 16-D1). The metric may even
        # carry a 0.0 placeholder, which `resolve_defined_stat` rejects.
        validation_metric_key = _metric_key(config.target_metric, stats)
        validation_reason = _validation_unselectable_reason(
            outcome.trade_count,
            stats,
            validation_metric_key,
            require_measurable_drawdown=(
                config.risk_adjust_objective
                and _study_direction(config.target_metric) == "maximize"
                and validation_metric_key in RAW_MAXIMIZE_METRICS
            ),
        )
        if validation_reason is not None:
            trial.set_user_attr(VALIDATION_FAILURE_ATTR, validation_reason)
            logger.info(
                "Trial %s unselectable on validation: %s",
                trial.number,
                validation_reason,
            )
            if row["unselectable_reason"] is None:
                row["unselectable_reason"] = validation_reason
        trial.set_user_attr(VALIDATION_STATS_ATTR, _json_safe(stats))
        trial.set_user_attr(VALIDATION_MOMENTS_ATTR, _json_safe(moments))
        trial.set_user_attr(VALIDATION_SCORE_ATTR, float(score))
        trial.set_user_attr(VALIDATION_METRIC_ATTR, float(raw_metric))
        row.update(
            {
                # A no-trade trial stays unselectable even if it happens to
                # trade on validation: the penalty marks a parameter region the
                # study must not hand back as its answer.
                "selectable": not penalty_applied and validation_reason is None,
                "validation_score": float(score),
                "validation_metric_value": float(raw_metric),
                "validation_stats": stats,
                "validation_moments": moments,
            }
        )
        rows.append(row)
    return rows


def _evaluate_top_set_on_test(
    *,
    selection: Mapping[str, Any],
    test_period: Mapping[str, str],
    config: OptimizationConfig,
    base_parameters: Mapping[str, Any],
    symbols: Sequence[str],
    timeframe: str,
    initial_capital: float,
    base_runtime: Mapping[str, Any],
    strategy_slug: str,
    strategy_path: Path,
    window_runs: _WindowRuns,
) -> list[dict[str, Any]]:
    """Evaluate the already-fixed top set on the TEST holdout (#164).

    Takes the selection as read-only input and returns test results only: it
    never re-ranks, never writes trial attrs and never changes the winner. The
    test holdout is read for the first time here, after the selection is fixed.
    """
    ranked = list(selection["ranked"])
    validation_rank = {
        int(row["number"]): rank for rank, row in enumerate(ranked, start=1)
    }
    rows: list[dict[str, Any]] = []
    runs = [
        _window_run(
            strategy_slug=strategy_slug,
            strategy_path=strategy_path,
            symbols=selected["trial"].user_attrs.get("symbols") or symbols,
            timeframe=timeframe,
            period=test_period,
            initial_capital=initial_capital,
            parameters=_trial_effective_parameters(selected["trial"], base_parameters),
            base_runtime=base_runtime,
        )
        for selected in selection["top_set"]
    ]
    for index, selected in enumerate(selection["top_set"]):
        window_runs.plan(islice(runs, index, index + _MAX_PLANNED_RUNS))
        trial = selected["trial"]
        number = int(trial.number)
        row: dict[str, Any] = {
            "number": number,
            "validation_rank": validation_rank[number],
            "validation_score": float(selected["validation_score"]),
            "validation_metric_value": _safe_float_or_none(
                selected.get("validation_metric_value")
            ),
            "test_metric_value": None,
            "test_stats": {},
            "test_failure_reason": None,
            "test_daily_observations": 0,
        }
        # Same isolation as the validation pass: one candidate whose holdout
        # run fails is recorded, and the rest of the top set still reports.
        try:
            outcome = window_runs.measure(runs[index])
            stats = outcome.stats
            metric_value = _metric_value(stats, config.target_metric)
            row["test_daily_observations"] = outcome.daily_observations
        except (ValueError, RuntimeError, KeyError) as exc:
            row["test_failure_reason"] = f"{type(exc).__name__}: {exc}"
            rows.append(row)
            continue
        row.update({"test_metric_value": metric_value, "test_stats": _json_safe(stats)})
        rows.append(row)
    return rows


def _test_distribution_payload(
    *,
    test_rows: Sequence[Mapping[str, Any]],
    target_metric: str,
) -> dict[str, Any]:
    """Summarise the top set's TEST results without touching the selection.

    Reports whether the validation ranking survived on the holdout: the share
    that stayed profitable, the median target metric, and the Spearman rank
    correlation between validation rank and test rank (None when fewer than
    three candidates were tested, where a correlation says nothing).
    """
    from scipy.stats import spearmanr

    # A candidate whose holdout run failed has no result to summarise; it is
    # reported under `failures` instead of silently shrinking the sample.
    failures = [
        {"trial_number": int(row["number"]), "reason": str(row["test_failure_reason"])}
        for row in test_rows
        if row.get("test_failure_reason")
    ]
    rows = [row for row in test_rows if not row.get("test_failure_reason")]
    direction = _study_direction(target_metric)
    sign = -1.0 if direction == "minimize" else 1.0
    metric_values = [
        float(row["test_metric_value"])
        for row in rows
        if row.get("test_metric_value") is not None
        and math.isfinite(float(row["test_metric_value"]))
    ]
    profitable = 0
    for row in rows:
        stats = row.get("test_stats") or {}
        try:
            pnl = float(stats.get("total_pnl", stats.get("total_return", 0.0)) or 0.0)
        except (TypeError, ValueError):
            pnl = 0.0
        if pnl > 0:
            profitable += 1

    test_order = sorted(
        rows,
        key=lambda row: (
            -sign * float(row["test_metric_value"]),
            int(row["number"]),
        ),
    )
    test_rank = {
        int(row["number"]): rank for rank, row in enumerate(test_order, start=1)
    }
    spearman: float | None = None
    if len(rows) >= 3:
        correlation = spearmanr(
            [int(row["validation_rank"]) for row in rows],
            [test_rank[int(row["number"])] for row in rows],
        ).statistic
        if correlation is not None and math.isfinite(float(correlation)):
            spearman = round(float(correlation), 6)

    return {
        "count": len(rows),
        "failures": failures,
        "share_profitable": (
            round(profitable / len(rows), 6) if rows else None
        ),
        "median_target_metric": (
            round(float(statistics.median(metric_values)), 6) if metric_values else None
        ),
        "target_metric": TARGET_METRIC_ALIASES.get(target_metric, target_metric),
        "spearman_validation_to_test": spearman,
        "ranked_by_test": [
            {
                "number": int(row["number"]),
                "validation_rank": int(row["validation_rank"]),
                "test_rank": test_rank[int(row["number"])],
                "test_metric_value": _safe_float_or_none(row["test_metric_value"]),
            }
            for row in test_order
        ],
        "note": (
            "Test results are reported as a distribution of the top set; they "
            "never change the winner, which was fixed on validation."
        ),
    }


def _selection_payload(
    *,
    selection: Mapping[str, Any],
    validation_rows: Sequence[Mapping[str, Any]],
    config: OptimizationConfig,
) -> dict[str, Any]:
    """The fixed selection: winner, ranked top set and the tie-break rule."""
    ranked = list(selection["ranked"])
    winner = selection["winner"]
    ranked_numbers = {int(row["number"]) for row in ranked}
    return {
        "winner_trial_number": (
            int(winner["trial"].number) if winner is not None else None
        ),
        "score_source": "validation",
        "target_metric": config.target_metric,
        "study_direction": _study_direction(config.target_metric),
        "top_fraction": float(config.test_top_fraction),
        "top_set_size": len(selection["top_set"]),
        "n_selectable_trials": len(ranked),
        "n_unselectable_trials": max(len(validation_rows) - len(ranked), 0),
        "unselectable_trials": [
            {
                "trial_number": int(row["number"]),
                "reason": row.get("unselectable_reason")
                or "non-finite validation score",
            }
            for row in validation_rows
            if int(row["number"]) not in ranked_numbers
        ],
        "tie_break": (
            "higher validation score first; equal scores by lower trial number"
        ),
        "ranked_top_set": [
            {
                "rank": rank,
                "trial_number": int(row["trial"].number),
                "validation_score": _safe_float_or_none(row["validation_score"]),
                "validation_metric_value": _safe_float_or_none(
                    row.get("validation_metric_value")
                ),
                "params": _json_safe(
                    {
                        key: value
                        for key, value in dict(row["trial"].params).items()
                        if not str(key).startswith(_INTERNAL_PARAM_PREFIX)
                    }
                ),
                "is_winner": row is winner,
            }
            for rank, row in enumerate(selection["top_set"], start=1)
        ],
    }


def _overfitting_payload(
    *,
    winner_row: Mapping[str, Any],
    train_stats: Mapping[str, Any],
    selectable_rows: Sequence[Mapping[str, Any]],
    config: OptimizationConfig,
    oos_daily_observations: int | None = None,
    min_oos_daily_observations: int = MIN_OOS_DAILY_OBSERVATIONS,
) -> dict[str, Any]:
    """The winner's train->validation degradation and deflated Sharpe (#164).

    Degradation sign: for a maximize target ``(train - validation) / |train|``
    is positive when validation is worse. A minimize target (p_value) is worse
    when LARGER, so both metrics are negated before the same calculation, which
    keeps "worse on validation" positive in both directions.

    The deflated Sharpe uses the winner's VALIDATION daily-return moments,
    ``n`` = the number of completed selectable trials the winner was picked
    from, and ``var_sr`` = variance of those trials' per-observation validation
    Sharpes. A verdict of False only flags the result; nothing is dropped.
    """
    direction = _study_direction(config.target_metric)
    train_metric = _metric_value(dict(train_stats), config.target_metric)
    validation_metric = float(winner_row["validation_metric_value"])
    if direction == "minimize":
        # p_value: worse on validation means larger, so negate both inputs.
        degradation = train_validation_degradation(-train_metric, -validation_metric)
    else:
        degradation = train_validation_degradation(train_metric, validation_metric)

    moments = winner_row.get("validation_moments")
    trial_sharpes = [
        float(row["validation_moments"]["sharpe_per_obs"])
        for row in selectable_rows
        if isinstance(row.get("validation_moments"), Mapping)
        and row["validation_moments"].get("sharpe_per_obs") is not None
    ]
    n_selectable = len(selectable_rows)
    var_sr = statistics.variance(trial_sharpes) if len(trial_sharpes) >= 2 else 0.0

    deflated: float | None = None
    if isinstance(moments, Mapping):
        deflated = deflated_sharpe_ratio(
            sr=float(moments["sharpe_per_obs"]),
            t=int(moments["count"]),
            skew=float(moments["skew"]),
            kurt=float(moments["kurtosis"]),
            n=n_selectable,
            var_sr=float(var_sr),
        )

    verdict = overfitting_verdict(
        degradation=degradation,
        deflated_sharpe=deflated,
        max_degradation=config.max_train_validation_degradation,
        min_deflated_sharpe=config.min_deflated_sharpe,
    )
    checks = dict(verdict.get("checks") or {})
    reasons = list(verdict.get("reasons") or [])
    passed = bool(verdict.get("passed"))
    if (
        oos_daily_observations is not None
        and oos_daily_observations < min_oos_daily_observations
    ):
        # #133: too few distinct daily OOS observations means the holdout
        # cannot support a promotion decision; the verdict must say so rather
        # than leaving oos_status as a label the gate never reads.
        checks["oos_daily_observations"] = {
            "value": int(oos_daily_observations),
            "threshold": int(min_oos_daily_observations),
            "passed": False,
            "computable": True,
        }
        reasons.append(
            f"out-of-sample holdout has {int(oos_daily_observations)} daily "
            f"observations, below the required {int(min_oos_daily_observations)}"
        )
        passed = False
    return {
        **verdict,
        "passed": passed,
        "checks": checks,
        "reasons": reasons,
        "degradation": _safe_float_or_none(degradation),
        "deflated_sharpe": _safe_float_or_none(deflated),
        "metric": TARGET_METRIC_ALIASES.get(config.target_metric, config.target_metric),
        "train_metric_value": _safe_float_or_none(train_metric),
        "validation_metric_value": _safe_float_or_none(validation_metric),
        "n_selectable_trials": n_selectable,
        "var_sharpe_per_obs": _safe_float_or_none(var_sr),
        "note": (
            "A failed verdict only flags this result: the winner and its "
            "metrics are reported unchanged. The deflated Sharpe check is an "
            "overfitting / selection-luck hint (many trials were tried), not a "
            "judgement of strategy quality. Promotion decisions belong to the "
            "promotion gate."
        ),
    }


def _build_diagnostics_payload(
    *,
    trials: Sequence[Any],
    config: OptimizationConfig,
    train_period: Mapping[str, str],
    validation_period: Mapping[str, str],
    test_period: Mapping[str, str],
    target_metric: str,
    timeframe: str | None = None,
    symbols: Sequence[str] | None = None,
    universe_provenance: Mapping[str, Any] | None = None,
    universe_coverage: Mapping[str, Any] | None = None,
    subperiods: Sequence[Mapping[str, Any]] | None = None,
    selected_parameters: Mapping[str, Any] | None = None,
    backtest_start: str = "",
    backtest_end: str = "",
) -> dict[str, Any]:
    """Attach honesty checks to the optimization result.

    Reports how much the selected parameter should be trusted: whether the
    optimum sits on a stable plateau, how much of the score is explained by
    picking the best of many trials, what the split/embargo actually was, and —
    because a universe that is not point-in-time makes all of the above read
    better than it should — what the symbol universe was and how far its
    membership can be trusted. Never changes the selection; only annotates it.

    The universe arguments are optional so a caller with no coverage
    information still gets a payload that says so (the survivorship view
    reports "unknown" rather than silently disappearing).
    """
    from runner.optimization_diagnostics import (
        multiple_testing_correction,
        plateau_analysis,
        subperiod_parameter_stability,
    )

    payload: dict[str, Any] = {}
    bar_duration = _timeframe_bar_duration(timeframe)

    # 1. Split geometry, including both embargo gaps (#164).
    #    The three segments and their gaps are the windows that RAN, not a
    #    recomputation: a re-derived split has drifted from the applied one
    #    before (see the removed `embargo_split` call), and a reader cannot
    #    tell which of two answers in the same artifact to trust.
    try:
        embargo_train_val = {
            "start": train_period["end"],
            "end": validation_period["start"],
        }
        embargo_val_test = {
            "start": validation_period["end"],
            "end": test_period["start"],
        }
        train_validation_gap = pd.Timedelta(
            pd.Timestamp(validation_period["start"]) - pd.Timestamp(train_period["end"])
        )
        reported: dict[str, Any] = {
            "train": dict(train_period),
            "validation": dict(validation_period),
            "test": dict(test_period),
            "embargo_train_val": embargo_train_val,
            "embargo_val_test": embargo_val_test,
            # Legacy key: before #164 the split had one gap, into the segment
            # trial results were judged on. That segment is now validation.
            "embargo": dict(embargo_train_val),
            "embargo_bars_equivalent": (
                float(train_validation_gap / bar_duration) if bar_duration else 0.0
            ),
        }
        payload["split"] = reported
    except (ValueError, KeyError) as exc:
        payload["split"] = {"error": str(exc)}

    # 2. Walk-forward fold BOUNDARIES inside the range before the test holdout
    #    and its embargo. This is the geometry used to cut the sub-periods for
    #    the stability view below; no parameter is re-fitted per fold and no
    #    per-fold performance is computed, so it is not walk-forward evidence.
    #    The key says so (it was ``walk_forward``, which read like a result).
    payload["walk_forward_note"] = (
        "Fold boundaries only, inside the range before the test holdout and its "
        "embargo: no per-fold performance was computed, so this is not "
        "walk-forward evidence."
    )
    try:
        payload["walk_forward_folds"] = walk_forward_train_validation_folds(
            train_period["start"],
            test_period["end"],
            n_splits=int(getattr(config, "walk_forward_splits", 3) or 3),
            train_fraction=config.train_split_pct,
            embargo_pct=float(getattr(config, "embargo_pct", 0.0) or 0.0),
            bar_duration=bar_duration,
            test_fraction=float(config.test_split_pct or 0.0),
            embargo_days=int(getattr(config, "embargo_days", 0) or 0),
        )
    except (ValueError, KeyError) as exc:
        payload["walk_forward_folds"] = {"error": str(exc)}

    # 3. Plateau stability and selection bias over the evaluated trials.
    # Two classes of row are NOT strategy performances and must not reach
    # either statistic:
    #  - no-trade ("penalty") trials, which carry a sentinel value. The
    #    sentinel is *dynamic* (`_no_trade_penalty_value`), so the value-level
    #    `penalty_floor` filter below catches only the very first trial's
    #    -1e9 and lets every later `min(values) - 1.0` through — which put a
    #    sentinel in the sample mean/spread and in the plateau's neighbour
    #    list, where it made `sensitivity` a ratio against a penalty rather
    #    than against the nearest real parameter value. The `penalty_applied`
    #    user attr is the definitive marker, so filter on that.
    #  - internal bookkeeping params (`__internal_symbol_universe`), which are
    #    optimizer plumbing, not strategy parameters: they must not be chosen
    #    as the plateau axis, and a row carrying nothing but internal params is
    #    not a trial at all.
    trial_rows: list[dict[str, Any]] = []
    stability_rows: list[dict[str, Any]] = []
    excluded_no_trade_trials = 0
    for trial in trials or []:
        if bool(getattr(trial, "user_attrs", {}).get("penalty_applied", False)):
            excluded_no_trade_trials += 1
            continue
        params = getattr(trial, "params", None)
        value = getattr(trial, "value", None)
        if not isinstance(params, dict) or not isinstance(value, (int, float)):
            continue
        row = {
            key: item
            for key, item in params.items()
            if not str(key).startswith(_INTERNAL_PARAM_PREFIX)
        }
        if not row:
            continue
        row["metric"] = value
        trial_rows.append(row)
        # Same row filter for the stability view: a no-trade trial's realized
        # PnL is a flat 0.0 in every sub-period, and including it would let a
        # parameter value that never traded "win" a sub-period.
        subperiod_pnl = getattr(trial, "user_attrs", {}).get(SUBPERIOD_PNL_ATTR)
        if isinstance(subperiod_pnl, dict) and subperiod_pnl:
            stability_rows.append({"params": row, "subperiod_pnl": subperiod_pnl})

    # A plateau is only meaningful along a parameter that actually varied.
    varied: dict[str, set[Any]] = {}
    for row in trial_rows:
        for key, value in row.items():
            if key == "metric":
                continue
            varied.setdefault(key, set()).add(value)
    candidates = [name for name, values in varied.items() if len(values) > 1]
    # Pick the parameter explored most broadly: that is where a plateau (or its
    # absence) says the most about robustness — and the same axis the sub-period
    # stability view ranks on, so the two views cannot disagree about which
    # parameter they are talking about.
    parameter = max(candidates, key=lambda name: len(varied[name])) if candidates else None
    if parameter is not None:
        plateau = plateau_analysis(
            trial_rows,
            parameter=parameter,
            metric="metric",
            # The plateau must centre on the trial the study selects, i.e. the
            # same direction the multiple-testing correction below uses.
            direction=METRIC_DIRECTIONS.get(str(target_metric or ""), "maximize"),
        )
        payload["plateau"] = (
            {"parameter": parameter, **plateau.as_dict()} if plateau else None
        )
    else:
        payload["plateau"] = None

    # penalty_floor is the second line of defence for a sentinel that reached
    # the metrics list without the marker (a caller that synthesised trials).
    # The direction has to travel with the numbers: `p_value` is a minimize
    # target, and correcting a minimize study against the maximum end of the
    # sample reports the search bias of its *worst* trial, which inverts the
    # verdict rather than merely mis-scaling it.
    multiple_testing = multiple_testing_correction(
        [float(row["metric"]) for row in trial_rows],
        penalty_floor=_NO_TRADE_PENALTY,
        direction=METRIC_DIRECTIONS.get(str(target_metric or ""), "maximize"),
    )
    # The rows were already filtered above, so the function's own count is zero
    # here; the honest number is how many were kept out.
    multiple_testing["n_penalty_trials_excluded"] = int(
        multiple_testing.get("n_penalty_trials_excluded") or 0
    ) + excluded_no_trade_trials
    payload["multiple_testing"] = multiple_testing
    # Never let the sample shrink silently: a reader has to be able to see that
    # the reported statistics describe fewer rows than the study ran.
    payload["n_no_trade_trials_excluded"] = excluded_no_trade_trials

    # 4. Survivorship bias: what the stored data says about a universe that
    #    may not be point-in-time, and the direction/magnitude of the bias.
    payload["survivorship"] = survivorship_bias_diagnostic(
        symbols=list(symbols or []),
        coverage=universe_coverage,
        window_start=backtest_start or train_period.get("start", ""),
        window_end=backtest_end or test_period.get("end", ""),
        provenance=universe_provenance,
    )

    # 5. Per-sub-period parameter stability: does the value that won the study
    #    also win in each sub-period of the window it was scored on? Reported
    #    against the same axis as the plateau, and "unknown" (never a guess)
    #    when no trial carries sub-period results.
    if parameter is not None and stability_rows:
        observations = [
            {"period": period, "params": row["params"], "metric": period_pnl}
            for row in stability_rows
            for period, period_pnl in row["subperiod_pnl"].items()
        ]
        payload["subperiod_stability"] = subperiod_parameter_stability(
            observations,
            parameter=parameter,
            metric_name="realized_net_pnl_per_subperiod",
            selected_parameters=selected_parameters,
            subperiods=list(subperiods or []),
        )
    else:
        payload["subperiod_stability"] = subperiod_parameter_stability(
            [],
            parameter=parameter or "",
            metric_name="realized_net_pnl_per_subperiod",
            subperiods=list(subperiods or []),
        )
    payload["target_metric"] = target_metric
    return payload


def _load_base_backtest(backtest_id: str) -> BacktestResult:
    # The id is interpolated into the optimization output filename, so refuse
    # anything that is not a single safe path segment BEFORE any lookup — the
    # DB row is a primary-key lookup with no charset check of its own, and the
    # store's artifact_path applies this same check. safe_path_segment also
    # strips, and normalizing ONCE here keeps the DB lookup and the artifact
    # branch below on the same spelling of the id: the artifact branch
    # resolves ids through safe_path_segment either way, so a raw id that
    # only differs by surrounding whitespace would otherwise miss a row the
    # store of record holds.
    safe_id = safe_path_segment(backtest_id)
    if not safe_id:
        raise FileNotFoundError(
            f"Base backtest id {backtest_id!r} is not a valid artifact id "
            "(expected a single segment of [A-Za-z0-9._-])"
        )
    # DB first (#655): CLI/viewer-named artifacts ({strategy}_{ts}.trades.json)
    # are not reachable by meta.id through artifact_path, but their SQLite row
    # is keyed on meta.id. A row that exists but fails to load raises — the
    # artifact is never substituted for a corrupt row. Exceptions from the DB
    # lookup propagate on purpose (fail closed): do not catch them into a
    # silent artifact fallback.
    loaded = backtest_store.load_backtest_result(safe_id)
    if loaded is not None:
        logger.info("Optimization base backtest %s loaded from its SQLite row", safe_id)
        return loaded
    # The id goes through the store's contained id branch — a traversal-shaped
    # id resolves to None instead of joining a path outside BACKTESTS_DIR.
    loaded = backtest_store.load(safe_id, backtests_dir=BACKTESTS_DIR)
    if loaded is None:
        resolved = backtest_store.artifact_path(safe_id, backtests_dir=BACKTESTS_DIR)
        if resolved is not None:
            looked = f" at {resolved}"
        else:
            # artifact_path also returns None when the candidate would be a
            # symlink or leave the tree (#230). Name the intended path so the
            # message covers the refused-candidate case too.
            looked = (
                f" at {BACKTESTS_DIR / f'{safe_id}{backtest_store.BACKTEST_TRADES_SUFFIX}'}"
                " (candidate missing, symlinked or uncontained)"
            )
        raise FileNotFoundError(
            f"Base backtest {safe_id!r} not found: no SQLite row for this "
            f"id and no artifact{looked}. A CLI-named "
            "{strategy}_{ts}.trades.json artifact without a row is only "
            "found after the startup migrate_json_to_sqlite back-fill (#665)."
        )
    logger.info("Optimization base backtest %s loaded from its artifact", safe_id)
    return loaded


def _resolve_strategy_reference(result: BacktestResult) -> tuple[str, Path, str]:
    strategy_identifier = str((result.meta.strategies or [""])[0]).strip()
    if not strategy_identifier:
        raise ValueError("Base backtest metadata does not contain a strategy identifier")

    entry = find_strategy_entry(strategy_identifier)
    if entry is None:
        raise FileNotFoundError(
            f"Could not resolve strategy file for base backtest strategy {strategy_identifier!r}"
        )
    return strategy_identifier, entry.file_path, entry.slug


def _split_backtest_period(
    start_value: str,
    end_value: str,
    train_split_pct: float = 0.6,
    validation_split_pct: float | None = None,
    test_split_pct: float | None = None,
    embargo_days: int = 1,
    embargo_pct: float = 0.0,
) -> ThreeWaySplit:
    """Split the base range into train / validation / test windows (#164).

    The split itself is :func:`runner.optimization_diagnostics.three_way_split`:
    train, embargo, validation, embargo, test, with test as the final holdout.
    Callers must not derive a two-way split from the result: the search runs on
    ``train`` only, selection on ``validation``, and ``test`` is read once the
    winner is fixed.

    ``embargo_pct`` drops a gap between each pair of segments, on top of the
    fixed ``embargo_days``. A trade opened just before a split can still be open
    in the next segment, so its label contains that segment's information;
    without the gap that leaks backwards. The gap is applied here, to the
    windows that actually run, rather than only being reported by the
    diagnostics.

    ``validation_split_pct``/``test_split_pct`` default to the remainder
    ``1 - train_split_pct`` split equally, matching ``OptimizationConfig``.
    """
    if embargo_pct < 0.0:
        raise ValueError("embargo_pct must not be negative")

    start_ts = _parse_period_boundary(start_value, is_end=False)
    end_ts = _parse_period_boundary(end_value, is_end=True)
    if end_ts <= start_ts:
        raise ValueError(
            f"Base backtest period is invalid: start={start_value!r}, end={end_value!r}"
        )

    if validation_split_pct is None and test_split_pct is None:
        remainder = 1.0 - train_split_pct
        validation_split_pct = remainder / 2.0
        test_split_pct = remainder / 2.0
    elif validation_split_pct is None or test_split_pct is None:
        raise ValueError(
            "Both validation_split_pct and test_split_pct must be provided together, "
            "or neither (to use the equal-split default)"
        )

    return three_way_split(
        start_ts,
        end_ts,
        train_fraction=train_split_pct,
        validation_fraction=validation_split_pct,
        test_fraction=test_split_pct,
        embargo_days=embargo_days,
        embargo_pct=embargo_pct,
    )


def _parse_period_boundary(value: str, *, is_end: bool) -> pd.Timestamp:
    raw = str(value or "").strip()
    if not raw:
        raise ValueError("Backtest period values must not be empty")

    parsed = pd.to_datetime(raw, utc=True, errors="coerce")
    if pd.isna(parsed):
        raise ValueError(f"Invalid backtest period value: {value!r}")

    timestamp = pd.Timestamp(parsed)
    if is_end and "T" not in raw and ":" not in raw:
        return timestamp + pd.Timedelta(days=1) - pd.Timedelta(microseconds=1)
    return timestamp


def _suggest_parameter(trial: optuna.Trial, name: str, spec: dict[str, Any]) -> Any:
    kind = str(spec.get("type", "")).strip().lower()
    if kind == "int":
        return trial.suggest_int(
            name,
            int(spec["min"]),
            int(spec["max"]),
            step=int(spec.get("step", 1)),
        )
    if kind == "float":
        kwargs: dict[str, Any] = {
            "low": float(spec["min"]),
            "high": float(spec["max"]),
        }
        if "step" in spec and spec.get("step") is not None:
            kwargs["step"] = float(spec["step"])
        if "log" in spec and spec.get("log") is not None:
            kwargs["log"] = bool(spec["log"])
        return trial.suggest_float(name, **kwargs)
    if kind == "categorical":
        return trial.suggest_categorical(name, list(spec["choices"]))
    raise ValueError(f"Unsupported parameter type for {name!r}: {spec.get('type')!r}")


def _runtime_config_from_base_result(result: BacktestResult) -> dict[str, Any]:
    data = result.meta.data if isinstance(result.meta.data, dict) else {}
    parameters = result.meta.parameters if isinstance(result.meta.parameters, dict) else {}
    stored_runtime = data.get("_backtest_config", {}) if isinstance(data, dict) else {}

    def value(name: str, default: Any = None) -> Any:
        meta_value = getattr(result.meta, name, None)
        if meta_value is not None:
            return meta_value
        if name in data and data[name] is not None:
            return data[name]
        if name in stored_runtime and stored_runtime[name] is not None:
            return stored_runtime[name]
        return parameters.get(name, default)

    risk_per_trade_pct = getattr(result.meta, "risk_per_trade_pct", None)
    if risk_per_trade_pct is None:
        risk_per_trade_pct = data.get("risk_per_trade_pct")
    if risk_per_trade_pct is None:
        risk_per_trade_pct = stored_runtime.get("risk_per_trade_pct")
    if risk_per_trade_pct is None:
        raise ValueError(
            "Base backtest is a legacy artifact without an explicit "
            "risk_per_trade_pct runtime snapshot. Optimization cannot safely "
            "reuse it; rerun the base backtest with risk_per_trade_pct configured "
            "or provide a complete explicit runtime snapshot. No default risk "
            "was applied."
        )
    try:
        numeric_risk = float(risk_per_trade_pct)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError(
            "Base backtest risk_per_trade_pct must be a finite fraction between "
            f"0 and 1, got {risk_per_trade_pct!r}."
        ) from exc
    if not math.isfinite(numeric_risk) or not 0.0 <= numeric_risk <= 1.0:
        raise ValueError(
            "Base backtest risk_per_trade_pct must be a finite fraction between "
            f"0 and 1, got {risk_per_trade_pct!r}."
        )

    # A base result that records no exit model is a legacy artifact made
    # under the old same-bar close fill; re-optimising it under next_open
    # would compare trials against base stats from a different model. A
    # recorded-but-BLANK value is corrupt for the same reason: the shared
    # builder would silently resolve it to the engine default, so refuse
    # here exactly like the pre-builder ``BacktestConfig`` validator did.
    signal_exit_fill = value("signal_exit_fill", LEGACY_SIGNAL_EXIT_FILL)
    if not isinstance(signal_exit_fill, str) or not signal_exit_fill.strip():
        raise ValueError(
            "Base backtest records an empty or non-string signal_exit_fill "
            "runtime value; its exit-fill model cannot be determined, so "
            "optimization cannot safely reuse it. Rerun the base backtest."
        )

    return {
        "risk_per_trade_pct": numeric_risk,
        "max_position_exposure_pct": value("max_position_exposure_pct"),
        "max_leverage": value("max_leverage"),
        "modeling_resolution": value("modeling_resolution", "open_close"),
        "signal_exit_fill": signal_exit_fill,
        "allow_fallback_stop": value("allow_fallback_stop", True),
        "reject_missing_stop": value("reject_missing_stop", False),
        "require_explicit_column_roles": value("require_explicit_column_roles", False),
        # #431: the configured rule set must reach every trial and the OOS
        # holdout — a snapshot without it would optimise (and promote on) a
        # rule-FREE run while the base artifact advertised the rule, and the
        # only trace would be a ``loss_breaker_trips`` key that never
        # appears. Read back from ``meta.data["rules_config"]``, the
        # configured ``BacktestRuleSet`` the engine publishes verbatim —
        # NOT the resolved per-symbol limits under ``meta.data["rules"]``,
        # whose provenance keys (``sources`` …) ``BacktestRuleSet``
        # forbids and whose resolved ``None`` overrides would pin a grid
        # the configuration never chose.
        **_rules_runtime_entry(result),
    }


def _rules_runtime_entry(result: BacktestResult) -> dict[str, Any]:
    """The ``rules`` runtime-snapshot entry, omitted entirely when unset.

    ``EngineRunRequest.rules`` defaults to ``None``, so a rule-free base
    must not grow a ``"rules": None`` key — the snapshot stays
    byte-identical to what a rule-free run published.
    """
    rules = _configured_rules_from_base_result(result)
    return {"rules": rules} if rules is not None else {}


def _configured_rules_from_base_result(
    result: BacktestResult,
) -> dict[str, Any] | None:
    """The rule set a base backtest ran under, re-read from its meta.

    ``meta.data["rules_config"]`` — the configured ``BacktestRuleSet``
    dumped verbatim — is the authoritative source. ``None`` for a
    rule-free base.

    Legacy artifacts predating ``rules_config`` only carry the resolved
    per-symbol grids under ``meta.data["rules"]``; those are re-read as
    a fallback, filtered to each rule model's own fields so provenance
    keys the models forbid cannot fail ``BacktestRuleSet`` validation.

    A LEGACY block covering more than one symbol is refused, not guessed
    at: each symbol's grid is RESOLVED from its own instrument spec
    (``min_volume``/``volume_step`` differ per symbol), so re-reading one
    of them as the configured rule would size every symbol under the
    other's grid — a trial configuration no spec ever chose. Refusing
    names the artifact's age instead.
    """
    data = result.meta.data if isinstance(result.meta.data, dict) else {}
    configured = data.get("rules_config")
    if isinstance(configured, dict) and configured:
        return dict(configured)
    return _configured_rules_from_legacy_meta(data.get("rules"))


def configured_rules_from_base_result(result: BacktestResult) -> dict[str, Any] | None:
    """Public entry for :func:`_configured_rules_from_base_result`.

    The viewer's "Re-run" prefill rebuilds a run's rule set the same way the
    optimizer does for its base run, so both read rules identically.
    """
    return _configured_rules_from_base_result(result)


def _configured_rules_from_legacy_meta(published: object) -> dict[str, Any] | None:
    """Re-read a pre-``rules_config`` artifact's resolved ``meta.data["rules"]``.

    The per-symbol grids are RESOLVED values (``min_volume``/``volume_step``
    already resolved from the instrument spec, provenance keys attached),
    so a re-read can only approximate the configuration: it keeps each rule
    model's own fields and refuses a block covering more than one symbol.
    """
    if not isinstance(published, dict) or not published:
        return None
    rules: dict[str, Any] = {}
    for rule_name, per_symbol in published.items():
        if not isinstance(per_symbol, dict) or not per_symbol:
            continue
        if len(per_symbol) > 1:
            raise ValueError(
                f"cannot rebuild the configured {rule_name!r} rule from a "
                f"legacy artifact: meta.data['rules'][{rule_name!r}] carries "
                f"{len(per_symbol)} resolved per-symbol grids "
                f"({', '.join(sorted(per_symbol))}), each resolved from its "
                "own instrument spec, and choosing one would size every "
                "symbol under the other's grid. Re-run the base with this "
                "version so it publishes meta.data['rules_config']."
            )
        resolved = next(iter(per_symbol.values()))
        if not isinstance(resolved, dict):
            continue
        model_fields = _backtest_rule_model_fields(rule_name)
        kept = {k: v for k, v in resolved.items() if k in model_fields}
        if kept:
            rules[rule_name] = kept
    return rules or None


def _backtest_rule_model_fields(rule_name: str) -> set[str]:
    """The pydantic field names of one ``BacktestRuleSet`` member rule.

    ``model_fields[rule_name].annotation`` is ``<Rule> | None`` — unwrap
    the union to the model so its ``extra="forbid"`` field set is what
    the resolved-meta fallback filters against. An unknown rule name
    yields an empty set (nothing kept).
    """
    field = BacktestRuleSet.model_fields.get(rule_name)
    annotation = getattr(field, "annotation", None)
    for arg in get_args(annotation) or (annotation,):
        if isinstance(arg, type) and issubclass(arg, BaseModel):
            return set(arg.model_fields)
    return set()


def _window_config(request: EngineRunRequest, strategy_path: Path) -> BacktestConfig:
    """The engine config for one window run — through the job spec when expressible.

    One definition of "spec -> engine config" (#556): the window is expressed
    as a single-job spec (sub-day train/validation/test bounds use the
    datetime range form) and built by ``runner.job.job_engine_request``, the
    function ``run_job`` builds from. A window the spec cannot express keeps
    the legacy ``EngineRunRequest`` build and is marked in the payload's
    ``job_routing`` block. The engine run and the optimizer's stats pipeline
    (``_run_native_backtest``) are unchanged.
    """
    return route_window_config(request, strategy=strategy_path).config


class _MeasuredStats(dict[str, Any]):
    """Stats that already hold the canonical values of their result."""


#: Windows whose stored data passed the check, with the files it was read from.
#: Emptied when a study starts; within one, only a handful of windows exist.
_CHECKED_WINDOWS: set[str] = set()


def _ensure_window_data(config: BacktestConfig) -> None:
    """Check (and complete) the stored data of a run's window.

    Every trial runs over the same few windows, and the check reads each file's
    whole time column. A window that passed is checked again only when one of
    its files or the store changed. A check that downloaded something, failed or
    saw no stored file is not remembered.
    """
    key = _window_data_state(config)
    if key is not None and key in _CHECKED_WINDOWS:
        return
    downloaded = ensure_backtest_data(
        symbols=config.symbols,
        timeframe=config.timeframe,
        start=config.start_date,
        end=config.end_date,
        data_dir=config.data_dir,
        modeling_resolution=config.modeling_resolution,
        log_callback=lambda message: None,
    )
    if key is not None and not downloaded:
        _CHECKED_WINDOWS.add(key)


def _window_data_state(config: BacktestConfig) -> str | None:
    """Everything the data check of a window depends on, or ``None``."""
    root = Path(config.data_dir) if config.data_dir else DATA_DIR
    try:
        files = [_price_files(root, symbol) for symbol in config.symbols]
        if not all(files):
            return None
        return repr(
            (
                list(config.symbols),
                config.timeframe,
                config.start_date,
                config.end_date,
                config.modeling_resolution,
                str(root),
                [_files_state(paths) for paths in files],
                ohlcv_store.store_signature(root),
                # What a window may still lack depends on the current day.
                datetime.now(timezone.utc).date().isoformat(),
            )
        )
    except (OSError, ValueError):
        return None


def _run_native_backtest(config: BacktestConfig, strategy_path: Path) -> BacktestResult:
    _ensure_window_data(config)
    result = NativeAdapter().run(config, str(strategy_path))
    record_data_dir(result, config.data_dir)
    result.stats = _MeasuredStats({**result.stats, **compute_stats_for_result(result)})
    return result


def _candidate_symbol_universes(
    *,
    configured_universes: list[list[str]],
    base_symbols: list[str],
    strategy_slug: str,
    optimization_mode: str,
) -> list[list[str]]:
    if configured_universes:
        return [list(universe) for universe in configured_universes]
    if (
        optimization_mode not in {"risk_parity_universe", "risk_parity_covariance"}
        and strategy_slug != "risk_parity"
    ):
        return []

    symbols = []
    for raw_symbol in base_symbols:
        symbol = str(raw_symbol or "").strip().upper()
        if symbol and symbol not in symbols:
            symbols.append(symbol)
    if len(symbols) < 2:
        return []

    universes: list[list[str]] = []
    for size in range(2, len(symbols) + 1):
        for combo in combinations(symbols, size):
            universes.append(list(combo))
            if len(universes) >= MAX_CANDIDATE_SYMBOL_UNIVERSES:
                logger.warning(
                    "Symbol-universe combinations capped at %d (from %d base "
                    "symbols); not all subsets will be explored.",
                    MAX_CANDIDATE_SYMBOL_UNIVERSES,
                    len(symbols),
                )
                return universes
    return universes


def _trial_symbols(
    trial: optuna.Trial,
    base_symbols: list[str],
    candidate_universes: list[list[str]],
) -> list[str]:
    if not candidate_universes:
        return list(base_symbols)
    universe_index = trial.suggest_categorical(
        _INTERNAL_SYMBOL_UNIVERSE_PARAM, list(range(len(candidate_universes)))
    )
    return list(candidate_universes[int(universe_index)])


def _run_risk_parity_covariance_optimization(
    *,
    config: OptimizationConfig,
    base_result: BacktestResult,
    strategy_identifier: str,
    strategy_path: Path,
    strategy_slug: str,
    symbols: list[str],
    candidate_universes: list[list[str]],
    timeframe: str,
    initial_capital: float,
    train_period: dict[str, str],
    test_period: dict[str, str],
    base_parameters: dict[str, Any],
    base_runtime: dict[str, Any] | None = None,
    progress_callback: ProgressCallback | None = None,
) -> dict[str, Any]:
    base_runtime = base_runtime or _runtime_config_from_base_result(base_result)
    _emit_progress(progress_callback, 5.0, "Loading asset return history for risk parity.")
    # Covariance input precedence (Cleanup 16-D1, F30): risk-parity weights
    # express ASSET co-movement, so the returns frame must come from market
    # data (asset prices). The trade-PnL pseudo-equity frame measures
    # strategy-trade overlap, not asset correlation, and is only a
    # last-resort fallback — the previous order of preference let two
    # traded symbols permanently block the market-data path.
    returns_frame = _asset_returns_frame_from_market_data(
        symbols=symbols,
        timeframe=timeframe,
        start=train_period["start"],
        end=train_period["end"],
        data_dir=str(base_result.meta.data.get("data_dir") or ""),
    )
    if returns_frame.empty or len(returns_frame.columns) < 2:
        returns_frame = _asset_returns_frame_from_base_result(base_result)
    if returns_frame.empty or len(returns_frame.columns) < 2:
        raise ValueError(
            "Risk parity covariance optimization requires at least two asset return series"
        )

    _emit_progress(progress_callback, 35.0, "Solving covariance risk parity weights.")
    selection = select_best_risk_parity_universe(
        returns_frame,
        candidate_universes or None,
    )
    best_symbols = list(selection["best_symbols"])
    effective_best_params = dict(base_parameters)
    effective_best_params["asset_weights"] = dict(selection["best_weights"])
    effective_best_params["risk_parity_weights"] = dict(selection["best_weights"])

    _emit_progress(
        progress_callback, 70.0, "Running OOS backtest for selected risk parity universe."
    )
    test_result = _run_native_backtest(
        _window_config(
            EngineRunRequest(
                engine_name="native",
                strategy_name=strategy_slug,
                symbols=tuple(best_symbols),
                timeframe=timeframe,
                start_date=test_period["start"],
                end_date=test_period["end"],
                initial_capital=initial_capital,
                parameters=dict(effective_best_params),
                **dict(base_runtime),
            ),
            strategy_path,
        ),
        strategy_path,
    )
    test_stats = _canonical_stats(test_result)
    test_daily_observations = daily_observation_count(
        point.time for point in test_result.equity_curve
    )
    oos_status = (
        "available"
        if test_daily_observations >= config.min_oos_daily_observations
        else "insufficient_oos_bars"
    )

    now = datetime.now(timezone.utc)
    optimization_id = _output_run_id("rp_cov", config.base_backtest_id, now)
    output_path = OPTIMIZATIONS_DIR / f"{optimization_id}.json"
    payload = {
        "id": optimization_id,
        "file": output_path.name,
        "created_at": now.isoformat(),
        "engine": "native",
        # How each window run built its engine config (job spec vs legacy
        # fallback + reasons) — see runner.job_trials.
        "job_routing": active_routing_payload(),
        "base_backtest_id": config.base_backtest_id,
        "strategy": {
            "identifier": strategy_identifier,
            "slug": strategy_slug,
            "path": str(strategy_path),
        },
        "symbols": symbols,
        "best_symbols": best_symbols,
        "timeframe": timeframe,
        "target_metric": "risk_parity_score",
        "n_trials": 0,
        "train_split_pct": config.train_split_pct,
        "optimization_mode": config.optimization_mode,
        "parameter_ranges": _json_safe(config.parameter_ranges),
        "symbol_universes": _json_safe(candidate_universes),
        "base_parameters": _json_safe(base_parameters),
        "best_params": {},
        "effective_best_parameters": _json_safe(effective_best_params),
        "best_value": _safe_float_or_none(selection["best_score"]),
        "train_period": train_period,
        "test_period": test_period,
        "train_stats": {
            "risk_parity_score": selection["best_score"],
            # "structure_only" => Sharpe undefined (no datetime index) and
            # excluded from the score; see runner/risk_parity_optimizer.py.
            "risk_parity_score_basis": selection.get("score_basis"),
            "risk_parity_sharpe": selection["best_sharpe"],
            "risk_parity_volatility": selection["best_volatility"],
            "diversification_ratio": selection["best_diversification_ratio"],
            "avg_abs_correlation": selection["best_avg_abs_correlation"],
        },
        # This path has no overfitting verdict to carry the failure, so an
        # undersized OOS holdout withholds its risk-adjusted ratios rather
        # than leaving them readable as if they were evidence.
        "test_stats": _json_safe(
            test_stats
            if oos_status == "available"
            else withhold_oos_risk_metrics(test_stats)
        ),
        "oos_status": oos_status,
        "oos_short_sample_metrics": short_sample_metrics(
            test_stats, undersized=oos_status != "available"
        ),
        "oos_daily_observations": test_daily_observations,
        "min_oos_daily_observations": config.min_oos_daily_observations,
        "risk_parity": _json_safe(selection),
        "top_trials": [],
    }

    OPTIMIZATIONS_DIR.mkdir(parents=True, exist_ok=True)
    write_text_atomically(output_path, json.dumps(_json_safe(payload), indent=2))
    _emit_progress(
        progress_callback, 100.0, f"Risk parity optimization finished: {output_path.name}"
    )
    return payload


def _asset_returns_frame_from_base_result(result: BacktestResult) -> pd.DataFrame:
    by_symbol: dict[str, list[tuple[pd.Timestamp, float]]] = {}
    for trade in result.trades:
        symbol = str(trade.symbol or "").strip().upper()
        if not symbol:
            continue
        timestamp = pd.to_datetime(trade.entry_time, utc=True, errors="coerce")
        if pd.isna(timestamp):
            continue
        by_symbol.setdefault(symbol, []).append((pd.Timestamp(timestamp), float(trade.pnl or 0.0)))
    series: dict[str, pd.Series] = {}
    for symbol, rows in by_symbol.items():
        if len(rows) < 2:
            continue
        frame = pd.DataFrame(rows, columns=["time", "pnl"]).sort_values("time")
        equity = float(result.meta.initial_capital or 100_000.0) + frame["pnl"].cumsum()
        returns = equity.pct_change().fillna(0.0)
        series[symbol] = pd.Series(returns.to_numpy(), index=frame["time"])
    if len(series) < 2:
        return pd.DataFrame()
    # NOTE (C3): the 0.0 here fills STRATEGY-equity days (a day without a
    # trade leaves equity flat, so 0% is exact — not fabricated market data).
    # Market-data bars use intersection instead (see above).
    frame = pd.DataFrame(series).sort_index().fillna(0.0)
    # #129 H8: these rows are per-TRADE equity changes, not a fixed-frequency
    # time series, so no annualisation (sqrt(252)) is valid for them. Drop the
    # timestamps so the risk-parity scorer sees an unknown observation
    # frequency and reports Sharpe as undefined instead of inventing one.
    # Weights/correlations do not need the index.
    return frame.reset_index(drop=True)


def _asset_returns_frame_from_market_data(
    *,
    symbols: list[str],
    timeframe: str,
    start: str,
    end: str,
    data_dir: str,
) -> pd.DataFrame:
    ensure_backtest_data(
        symbols=symbols,
        timeframe=timeframe,
        start=start,
        end=end,
        data_dir=data_dir,
        modeling_resolution="open_close",
        log_callback=lambda message: None,
    )
    data_root = Path(data_dir) if data_dir else DATA_DIR
    series: dict[str, pd.Series] = {}
    start_ts = pd.to_datetime(start, utc=True, errors="coerce")
    end_ts = pd.to_datetime(end, utc=True, errors="coerce")
    for symbol in symbols:
        entry, frame = ohlcv_store.load_dataset(data_root, symbol, timeframe)
        if entry is None or frame.empty:
            continue
        if "timestamp" not in frame.columns or "close" not in frame.columns:
            continue
        timestamps = pd.to_datetime(frame["timestamp"], utc=True, errors="coerce")
        close = pd.to_numeric(frame["close"], errors="coerce")
        asset = pd.DataFrame({"time": timestamps, "close": close}).dropna()
        if not pd.isna(start_ts):
            asset = asset[asset["time"] >= start_ts]
        if not pd.isna(end_ts):
            asset = asset[asset["time"] <= end_ts]
        if len(asset) < 3:
            continue
        asset = asset.sort_values("time").drop_duplicates("time", keep="last")
        series[str(symbol).upper()] = asset.set_index("time")["close"].pct_change()
    if len(series) < 2:
        return pd.DataFrame()
    # C3: no zero-fill across symbols — a missing bar is missing data, not a
    # 0% return. Rows without full overlap are dropped (intersection); the
    # caller falls back to the trade-PnL frame when nothing overlaps.
    # (The leading NaN of each pct_change row is dropped with them.)
    return pd.DataFrame(series).sort_index().dropna()


def _canonical_stats(result: BacktestResult) -> dict[str, Any]:
    if isinstance(result.stats, _MeasuredStats):
        return dict(result.stats)
    return {**result.stats, **compute_stats_for_result(result)}


def _metric_key(target_metric: str, stats: dict[str, Any]) -> str:
    canonical = TARGET_METRIC_ALIASES.get(target_metric, target_metric)
    if canonical not in stats:
        raise ValueError(
            f"Target metric {target_metric!r} is not available. "
            f"Known metrics: {sorted(stats.keys())}"
        )
    return canonical


def _metric_value(stats: dict[str, Any], target_metric: str) -> float:
    metric_key = _metric_key(target_metric, stats)
    value = stats.get(metric_key)
    if value is None:
        raise ValueError(f"Target metric {target_metric!r} resolved to None")
    numeric_value = float(value)
    if not math.isfinite(numeric_value):
        raise ValueError(f"Target metric {target_metric!r} is not finite: {value!r}")
    return numeric_value


def _top_trials_payload(
    trials: list[optuna.trial.FrozenTrial],
    *,
    limit: int,
    direction: str = "maximize",
) -> list[dict[str, Any]]:
    completed_trials = [
        trial
        for trial in trials
        if trial.state == optuna.trial.TrialState.COMPLETE and trial.value is not None
    ]
    # Rank in the study's direction (#82): minimize-metrics (p_value) list
    # their BEST (lowest) trials first.
    ordered_trials = sorted(
        completed_trials,
        key=lambda trial: float(trial.value),
        reverse=(direction != "minimize"),
    )
    payload: list[dict[str, Any]] = []
    payload.extend(
        {
            "number": trial.number,
            "state": trial.state.name,
            "value": _safe_float_or_none(trial.value),
            "params": _json_safe(dict(trial.params)),
            "effective_parameters": _json_safe(
                dict(trial.user_attrs.get("effective_parameters") or {})
            ),
            "symbols": _json_safe(list(trial.user_attrs.get("symbols") or [])),
            "trade_count": int(trial.user_attrs.get("trade_count", 0) or 0),
            "penalty_applied": bool(trial.user_attrs.get("penalty_applied", False)),
            "raw_metric_value": _safe_float_or_none(
                trial.user_attrs.get("raw_metric_value")
            ),
            "train_stats": _json_safe(dict(trial.user_attrs.get("train_stats") or {})),
            # #164: the trial's out-of-search result, recorded when it was
            # validated. None for trials the validation pass could not score.
            "validation_score": _safe_float_or_none(
                trial.user_attrs.get(VALIDATION_SCORE_ATTR)
            ),
            "validation_metric_value": _safe_float_or_none(
                trial.user_attrs.get(VALIDATION_METRIC_ATTR)
            ),
            "validation_stats": _json_safe(
                dict(trial.user_attrs.get(VALIDATION_STATS_ATTR) or {})
            ),
        }
        for trial in ordered_trials[:limit]
    )
    return payload


def _emit_progress(
    callback: ProgressCallback | None,
    percent: float,
    message: str,
) -> None:
    if callback is None:
        return
    callback(round(max(0.0, min(100.0, percent)), 2), message)


def _safe_float_or_none(value: Any) -> float | None:
    try:
        numeric = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(numeric):
        return None
    return round(numeric, 6)


def _json_safe(value: Any) -> Any:
    if isinstance(value, dict):
        return {str(key): _json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(item) for item in value]
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, pd.Timestamp):
        return value.isoformat()
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, float):
        if not math.isfinite(value):
            return None
        return value
    if isinstance(value, (int, str, bool)) or value is None:
        return value
    item_method = getattr(value, "item", None)
    if callable(item_method):
        return _json_safe(item_method())
    return str(value)
