"""Issue #164 stage 2: the three-way split wired into the optimizer run.

The search runs on train, every completed trial is judged on validation, the
winner is fixed from validation rank, and only then is the test holdout read.
These tests exercise that wiring end to end with a fake backtest runner.
"""

from __future__ import annotations

import inspect
import json
from pathlib import Path
from types import SimpleNamespace

import optuna
import pytest

import runner.optimizer as optimizer_module
import viewer.routers.optimizations
from runner.optimizer import OptimizationConfig
from shared.models import BacktestMeta, BacktestResult, EquityPoint, Trade, TradeExit

TRAIN_START = "2024-01-01"
BACKTEST_END = "2024-12-31"


def _config(**overrides) -> OptimizationConfig:
    values = {
        "base_backtest_id": "base-demo",
        "target_metric": "sharpe",
        "n_trials": 2,
        "train_split_pct": 0.6,
        "validation_split_pct": 0.2,
        "test_split_pct": 0.2,
        "parameter_ranges": {"window": {"type": "int", "min": 1, "max": 2, "step": 1}},
    }
    values.update(overrides)
    return OptimizationConfig(**values)


def _write_base_backtest(backtests_dir: Path) -> None:
    result = BacktestResult(
        meta=BacktestMeta(
            id="base-demo",
            created_at="2026-03-11T09:00:00+00:00",
            engine="native",
            strategies=["example_sma"],
            backtest_start=TRAIN_START,
            backtest_end=BACKTEST_END,
            initial_capital=100000.0,
            risk_per_trade_pct=0.01,
            data={"symbols": ["AAPL"], "timeframes": ["1d"], "source": "test"},
            parameters={"fixed": 3},
        ),
        trades=[],
        equity_curve=[],
    )
    backtests_dir.mkdir(parents=True, exist_ok=True)
    result.save(backtests_dir / "base-demo.trades.json")


def _equity_curve(start: str) -> list[EquityPoint]:
    # #133: the OOS holdout needs >=20 distinct DAILY observations; the mock
    # curve carries 25 daily points regardless of the (short) test period.
    values = [100_000.0 + index for index in range(25)]
    return [
        EquityPoint(time=f"2024-02-{index + 1:02d}T00:00:00+00:00", equity=value)
        for index, value in enumerate(values)
    ]


def _trial_result(
    config,
    *,
    metric: float,
    trade_count: int = 1,
    with_equity: bool = True,
    stat_overrides: dict[str, object] | None = None,
) -> BacktestResult:
    trades = []
    if trade_count > 0:
        trades = [
            Trade(
                id=1,
                symbol=config.symbols[0],
                direction="LONG",
                entry_time=config.start_date,
                entry_price=100.0,
                quantity=1.0,
                exits=[
                    TradeExit(
                        time=config.end_date,
                        price=100.0 + metric,
                        quantity=1.0,
                        pnl=round(metric * 1000, 2),
                    )
                ],
                pnl=round(metric * 1000, 2),
            )
        ]
    stats = {
        "sharpe_ratio": metric,
        "sortino_ratio": metric,
        "calmar_ratio": metric,
        "total_pnl": round(metric * 1000, 2),
        "cagr": metric / 10.0,
        "win_rate": 1.0 if trade_count else 0.0,
        "profit_factor": 2.0 if trade_count else 0.0,
        "psr": 0.7 if trade_count else None,
        "p_value": metric,
        "total_return": metric / 100.0,
        "max_drawdown_pct": -0.1 if trade_count else 0.0,
    }
    stats.update(stat_overrides or {})
    return BacktestResult(
        meta=BacktestMeta(
            id="trial-demo",
            created_at="2026-03-11T09:00:00+00:00",
            engine="native",
            strategies=[config.strategy_name],
            backtest_start=config.start_date,
            backtest_end=config.end_date,
            initial_capital=config.initial_capital,
            data={"symbols": config.symbols, "timeframes": [config.timeframe], "source": "test"},
            parameters=config.parameters,
        ),
        trades=trades,
        equity_curve=_equity_curve(config.start_date) if with_equity else [],
        stats=stats,
    )


def _three_way_periods(config: OptimizationConfig):
    split = optimizer_module._split_backtest_period(
        TRAIN_START,
        BACKTEST_END,
        train_split_pct=config.train_split_pct,
        validation_split_pct=config.validation_split_pct,
        test_split_pct=config.test_split_pct,
        embargo_days=config.embargo_days,
        embargo_pct=config.embargo_pct,
    )
    return split, {
        "train": split.train,
        "validation": split.validation,
        "test": split.test,
    }


def _patch_environment(
    monkeypatch,
    tmp_path: Path,
    *,
    config: OptimizationConfig,
    metrics: dict[str, dict[int, float]],
    trade_counts: dict[tuple[str, int], int] | None = None,
    with_equity: bool = True,
    stat_overrides: dict[tuple[str, int], dict[str, object]] | None = None,
) -> dict[str, object]:
    """Fake backtest environment; returns the recorded runs and the split."""
    backtests_dir = tmp_path / "backtests"
    _write_base_backtest(backtests_dir)
    monkeypatch.setattr(optimizer_module, "BACKTESTS_DIR", backtests_dir)
    monkeypatch.setattr(optimizer_module, "OPTIMIZATIONS_DIR", tmp_path / "optimizations")
    monkeypatch.setattr(optimizer_module, "ensure_backtest_data", lambda **kwargs: [])
    monkeypatch.setattr(
        optimizer_module, "has_sufficient_segment_coverage", lambda **kwargs: True
    )
    monkeypatch.setattr(
        optimizer_module,
        "find_strategy_entry",
        lambda _: SimpleNamespace(
            file_path=tmp_path / "strategies" / "example_sma.py",
            slug="example_sma",
        ),
    )
    monkeypatch.setattr(
        optimizer_module,
        "compute_stats_for_result",
        lambda result: dict(result.stats),
    )
    real_create_study = optuna.create_study
    choices = sorted({window for segment in metrics.values() for window in segment})
    monkeypatch.setattr(
        optimizer_module.optuna,
        "create_study",
        lambda **kwargs: real_create_study(
            **kwargs, sampler=optuna.samplers.GridSampler({"window": choices})
        ),
    )

    split, periods = _three_way_periods(config)
    calls: list[dict[str, object]] = []

    def fake_run_backtest(backtest_config, strategy_path):
        segment = next(
            (
                name
                for name, period in periods.items()
                if period["start"] == backtest_config.start_date
                and period["end"] == backtest_config.end_date
            ),
            None,
        )
        if segment is None:
            raise AssertionError(
                "backtest ran on a period outside the three-way split: "
                f"{backtest_config.start_date} -> {backtest_config.end_date}"
            )
        window = int(backtest_config.parameters["window"])
        calls.append(
            {
                "segment": segment,
                "start": backtest_config.start_date,
                "end": backtest_config.end_date,
                "window": window,
            }
        )
        trade_count = (trade_counts or {}).get((segment, window), 1)
        return _trial_result(
            backtest_config,
            metric=metrics[segment][window],
            trade_count=trade_count,
            with_equity=with_equity,
            stat_overrides=(stat_overrides or {}).get((segment, window)),
        )

    monkeypatch.setattr(optimizer_module, "_run_native_backtest", fake_run_backtest)
    return {"calls": calls, "split": split}


def test_search_runs_only_train_and_test_is_read_after_selection(
    monkeypatch, tmp_path: Path
) -> None:
    config = _config(n_trials=2)
    environment = _patch_environment(
        monkeypatch,
        tmp_path,
        config=config,
        metrics={
            "train": {1: 2.0, 2: 1.0},
            "validation": {1: 1.0, 2: 2.0},
            "test": {1: 3.0, 2: 0.5},
        },
    )
    calls = environment["calls"]
    split = environment["split"]
    assert isinstance(calls, list)
    assert isinstance(split, optimizer_module.ThreeWaySplit)

    search_phase_runs: list[dict[str, object]] = []
    runs_when_search_ended: list[dict[str, object]] = []
    real_evaluate_on_test = optimizer_module._evaluate_top_set_on_test

    def spy_evaluate_on_test(**kwargs):
        # Snapshot what had run at the moment the test holdout is first opened.
        search_phase_runs.extend(dict(call) for call in calls)
        return real_evaluate_on_test(**kwargs)

    monkeypatch.setattr(optimizer_module, "_evaluate_top_set_on_test", spy_evaluate_on_test)

    real_create_study = optimizer_module.optuna.create_study

    def spy_create_study(**kwargs):
        study = real_create_study(**kwargs)
        real_optimize = study.optimize

        def spy_optimize(objective, **optimize_kwargs):
            result = real_optimize(objective, **optimize_kwargs)
            # The search is over here: nothing but train may have run.
            runs_when_search_ended.extend(dict(call) for call in calls)
            return result

        study.optimize = spy_optimize
        return study

    monkeypatch.setattr(optimizer_module.optuna, "create_study", spy_create_study)

    optimizer_module.run_optimization(config)

    # During the search only TRAIN runs happened.
    train_runs = [call for call in calls if call["segment"] == "train"]
    assert len(train_runs) == config.n_trials
    assert runs_when_search_ended, "the study never ran"
    assert {call["segment"] for call in runs_when_search_ended} == {"train"}
    # By the time the test holdout is opened, only train and validation ran.
    assert search_phase_runs, "test evaluation was never reached"
    assert {call["segment"] for call in search_phase_runs} == {"train", "validation"}
    assert all(call["segment"] != "test" for call in search_phase_runs)
    # The periods used are exactly the three-way split's segments.
    periods = {
        "train": (split.train["start"], split.train["end"]),
        "validation": (split.validation["start"], split.validation["end"]),
        "test": (split.test["start"], split.test["end"]),
    }
    assert {(call["start"], call["end"]) for call in calls} == set(periods.values())


def test_objective_cannot_see_the_validation_or_test_period(
    monkeypatch, tmp_path: Path
) -> None:
    config = _config(n_trials=2)
    environment = _patch_environment(
        monkeypatch,
        tmp_path,
        config=config,
        metrics={
            "train": {1: 2.0, 2: 1.0},
            "validation": {1: 1.0, 2: 2.0},
            "test": {1: 3.0, 2: 0.5},
        },
    )
    split = environment["split"]
    assert isinstance(split, optimizer_module.ThreeWaySplit)
    captured: dict[str, object] = {}

    real_create_study = optimizer_module.optuna.create_study

    def spy_create_study(**kwargs):
        study = real_create_study(**kwargs)
        real_optimize = study.optimize

        def spy_optimize(objective, **optimize_kwargs):
            captured["objective"] = objective
            return real_optimize(objective, **optimize_kwargs)

        study.optimize = spy_optimize
        return study

    monkeypatch.setattr(optimizer_module.optuna, "create_study", spy_create_study)
    optimizer_module.run_optimization(config)

    objective = captured["objective"]
    closure_values = inspect.getclosurevars(objective).nonlocals.values()
    held_out_periods = [split.validation, split.test]
    for value in closure_values:
        assert value not in held_out_periods, (
            "the Optuna objective closed over a period it must not see: "
            f"{value!r}"
        )
    # And it did run: the closure carries the train window, not only scalars.
    assert split.train in list(closure_values)


def test_winner_is_the_validation_best_trial_even_when_test_disagrees(
    monkeypatch, tmp_path: Path
) -> None:
    config = _config(n_trials=2)
    _patch_environment(
        monkeypatch,
        tmp_path,
        config=config,
        metrics={
            "train": {1: 3.0, 2: 2.0},
            "validation": {1: 0.5, 2: 2.5},
            "test": {1: 99.0, 2: 1.0},
        },
    )

    payload = optimizer_module.run_optimization(config)

    assert payload["best_params"] == {"window": 2}
    assert payload["three_way"]["selection"]["winner_trial_number"] == (
        payload["three_way"]["selection"]["ranked_top_set"][0]["trial_number"]
    )
    assert payload["three_way"]["winner"]["validation_metrics"]["sharpe_ratio"] == 2.5
    # The headline test number is the WINNER's, even though the other trial
    # was far better on the holdout.
    assert payload["final_test_stats"]["sharpe_ratio"] == 1.0
    distribution = payload["three_way"]["test_distribution"]
    assert distribution["count"] == 1
    assert distribution["ranked_by_test"][0]["test_metric_value"] == 1.0


def test_top_set_size_rounds_up_and_never_test_more_than_selected(
    monkeypatch, tmp_path: Path
) -> None:
    config = _config(
        n_trials=4,
        test_top_fraction=0.5,
        parameter_ranges={"window": {"type": "int", "min": 1, "max": 4}},
    )
    _patch_environment(
        monkeypatch,
        tmp_path,
        config=config,
        metrics={
            "train": {1: 1.0, 2: 2.0, 3: 3.0, 4: 4.0},
            "validation": {1: 1.0, 2: 2.0, 3: 3.0, 4: 4.0},
            "test": {1: 1.0, 2: 2.0, 3: 3.0, 4: 4.0},
        },
    )

    payload = optimizer_module.run_optimization(config)

    assert payload["three_way"]["selection"]["top_set_size"] == 2
    assert payload["three_way"]["test_distribution"]["count"] == 2
    # Two candidates are too few for a rank correlation.
    assert payload["three_way"]["test_distribution"]["spearman_validation_to_test"] is None


def test_single_trial_still_tests_one_candidate(
    monkeypatch, tmp_path: Path
) -> None:
    config = _config(
        n_trials=1,
        parameter_ranges={"window": {"type": "int", "min": 1, "max": 1}},
    )
    _patch_environment(
        monkeypatch,
        tmp_path,
        config=config,
        metrics={"train": {1: 1.0}, "validation": {1: 1.0}, "test": {1: 1.0}},
    )

    payload = optimizer_module.run_optimization(config)

    assert payload["three_way"]["selection"]["top_set_size"] == 1
    assert payload["three_way"]["test_distribution"]["count"] == 1
    assert payload["three_way"]["test_distribution"]["spearman_validation_to_test"] is None


def test_equal_validation_scores_break_by_lower_trial_number(
    monkeypatch, tmp_path: Path
) -> None:
    config = _config(n_trials=2, test_top_fraction=1.0)
    _patch_environment(
        monkeypatch,
        tmp_path,
        config=config,
        metrics={
            "train": {1: 1.0, 2: 2.0},
            "validation": {1: 1.5, 2: 1.5},
            "test": {1: 1.0, 2: 2.0},
        },
    )

    payload = optimizer_module.run_optimization(config)

    selection = payload["three_way"]["selection"]
    trial_numbers = [row["trial_number"] for row in selection["ranked_top_set"]]
    assert selection["winner_trial_number"] == min(trial_numbers)
    assert "lower trial number" in selection["tie_break"]


def test_minimize_study_selects_the_lowest_validation_p_value(
    monkeypatch, tmp_path: Path
) -> None:
    config = _config(target_metric="p_value", n_trials=2)
    _patch_environment(
        monkeypatch,
        tmp_path,
        config=config,
        metrics={
            "train": {1: 0.01, 2: 0.50},
            "validation": {1: 0.40, 2: 0.02},
            "test": {1: 0.30, 2: 0.90},
        },
    )

    payload = optimizer_module.run_optimization(config)

    assert payload["best_params"] == {"window": 2}
    assert payload["three_way"]["selection"]["study_direction"] == "minimize"
    assert payload["three_way"]["winner"]["validation_metrics"]["p_value"] == 0.02
    # The test holdout must not change that the lower validation p-value wins.
    assert payload["final_test_stats"]["p_value"] == 0.90


def test_no_trade_trial_is_not_selectable_even_with_the_best_validation(
    monkeypatch, tmp_path: Path
) -> None:
    config = _config(n_trials=2)
    _patch_environment(
        monkeypatch,
        tmp_path,
        config=config,
        metrics={
            "train": {1: 5.0, 2: 1.0},
            "validation": {1: 9.0, 2: 0.5},
            "test": {1: 9.0, 2: 0.5},
        },
        # Window 1 never trades on train: it is a penalty trial and must never
        # be selectable, regardless of what it does on validation.
        trade_counts={("train", 1): 0},
    )

    payload = optimizer_module.run_optimization(config)

    assert payload["best_params"] == {"window": 2}
    assert payload["three_way"]["selection"]["n_unselectable_trials"] == 1


def _losing_validation_metrics() -> dict[str, dict[int, float]]:
    # Window 1 is the honest trial: it trades and loses on validation.
    # Window 2 looks better on every placeholder / degenerate reading.
    return {
        "train": {1: 1.0, 2: 1.0},
        "validation": {1: -2.0, 2: 0.0},
        "test": {1: -2.0, 2: 5.0},
    }


def test_trial_without_validation_trades_never_wins(
    monkeypatch, tmp_path: Path
) -> None:
    config = _config(n_trials=2)
    _patch_environment(
        monkeypatch,
        tmp_path,
        config=config,
        metrics=_losing_validation_metrics(),
        # Window 2 trades on train but does nothing out of sample; its 0.0
        # Sharpe would otherwise beat the honest -2.0 of window 1.
        trade_counts={("validation", 2): 0},
    )

    payload = optimizer_module.run_optimization(config)

    assert payload["best_params"] == {"window": 1}
    selection = payload["three_way"]["selection"]
    assert selection["n_unselectable_trials"] == 1
    assert [r["reason"] for r in selection["unselectable_trials"]] == [
        "validation: no trades"
    ]


def test_trial_ruined_only_on_validation_never_wins(
    monkeypatch, tmp_path: Path
) -> None:
    config = _config(n_trials=2, target_metric="total_return")
    metrics = {
        "train": {1: 1.0, 2: 1.0},
        "validation": {1: -50.0, 2: 90.0},
        "test": {1: -50.0, 2: 90.0},
    }
    _patch_environment(
        monkeypatch,
        tmp_path,
        config=config,
        metrics=metrics,
        # total_return stays finite at ruin, so only the ruined flag excludes it.
        stat_overrides={("validation", 2): {"ruined": True}},
    )

    payload = optimizer_module.run_optimization(config)

    assert payload["best_params"] == {"window": 1}
    reasons = [r["reason"] for r in payload["three_way"]["selection"]["unselectable_trials"]]
    assert reasons == ["validation: ruined"]


def test_undefined_validation_metric_with_placeholder_never_wins(
    monkeypatch, tmp_path: Path
) -> None:
    config = _config(n_trials=2)
    _patch_environment(
        monkeypatch,
        tmp_path,
        config=config,
        metrics=_losing_validation_metrics(),
        # The producer names the metric undefined but still publishes 0.0.
        stat_overrides={
            ("validation", 2): {"undefined_metrics": ["sharpe_ratio"]}
        },
    )

    payload = optimizer_module.run_optimization(config)

    assert payload["best_params"] == {"window": 1}
    reasons = [r["reason"] for r in payload["three_way"]["selection"]["unselectable_trials"]]
    assert len(reasons) == 1 and "undefined" in reasons[0]


def test_all_trials_unselectable_on_validation_fails_loudly_with_reasons(
    monkeypatch, tmp_path: Path
) -> None:
    config = _config(n_trials=2)
    _patch_environment(
        monkeypatch,
        tmp_path,
        config=config,
        metrics=_losing_validation_metrics(),
        trade_counts={("validation", 1): 0},
        stat_overrides={("validation", 2): {"ruined": True}},
    )

    with pytest.raises(RuntimeError, match="selectable validation result") as excinfo:
        optimizer_module.run_optimization(config)

    message = str(excinfo.value)
    assert "validation: no trades" in message
    assert "validation: ruined" in message


def _fail_test_backtest_for_window(
    monkeypatch, config: OptimizationConfig, window: int, message: str
) -> None:
    """Make the holdout backtest of one parameter window raise, nothing else."""
    _, periods = _three_way_periods(config)
    test_start = periods["test"]["start"]
    inner = optimizer_module._run_native_backtest

    def failing_on_test(backtest_config, strategy_path):
        if backtest_config.start_date == test_start and int(
            backtest_config.parameters["window"]
        ) == window:
            raise RuntimeError(message)
        return inner(backtest_config, strategy_path)

    monkeypatch.setattr(optimizer_module, "_run_native_backtest", failing_on_test)


def test_failed_holdout_run_of_a_non_winner_is_recorded_not_fatal(
    monkeypatch, tmp_path: Path
) -> None:
    config = _config(n_trials=2, test_top_fraction=1.0)
    _patch_environment(
        monkeypatch,
        tmp_path,
        config=config,
        metrics={
            "train": {1: 1.0, 2: 2.0},
            "validation": {1: 1.0, 2: 2.0},
            "test": {1: 1.0, 2: 2.0},
        },
    )
    _fail_test_backtest_for_window(monkeypatch, config, window=1, message="holdout boom")

    payload = optimizer_module.run_optimization(config)

    # The search and the winner are unaffected: the result is still written.
    assert payload["best_params"] == {"window": 2}
    assert payload["final_test_stats"]["sharpe_ratio"] == 2.0
    distribution = payload["three_way"]["test_distribution"]
    # The failed member is reported, and it is not in the distribution stats.
    assert distribution["count"] == 1
    assert distribution["failures"] == [
        {"trial_number": 1, "reason": "RuntimeError: holdout boom"}
    ]


def test_failed_holdout_run_of_the_winner_fails_loudly_and_names_the_trial(
    monkeypatch, tmp_path: Path
) -> None:
    config = _config(n_trials=2, test_top_fraction=1.0)
    _patch_environment(
        monkeypatch,
        tmp_path,
        config=config,
        metrics={
            "train": {1: 1.0, 2: 2.0},
            "validation": {1: 1.0, 2: 2.0},
            "test": {1: 1.0, 2: 2.0},
        },
    )
    # Window 2 is the validation winner, so its holdout result is the headline.
    _fail_test_backtest_for_window(monkeypatch, config, window=2, message="holdout boom")

    # Optuna numbers trials from 0, so the message is matched on its shape, not
    # on a hard-coded number.
    with pytest.raises(RuntimeError, match=r"selected winner \(trial \d+\)") as excinfo:
        optimizer_module.run_optimization(config)
    assert "holdout boom" in str(excinfo.value)
    # Nothing is written for a result whose headline test value is missing.
    assert not list((tmp_path / "optimizations").glob("*.json"))


def test_share_profitable_counts_a_flat_holdout_arm_as_not_profitable() -> None:
    rows = [
        {"number": 1, "validation_rank": 1, "test_metric_value": 1.0,
         "test_stats": {"total_pnl": 5.0}},
        {"number": 2, "validation_rank": 2, "test_metric_value": 0.0,
         "test_stats": {"total_pnl": 0.0}},
        {"number": 3, "validation_rank": 3, "test_metric_value": -1.0,
         "test_stats": {"total_pnl": -2.0}},
    ]
    distribution = optimizer_module._test_distribution_payload(
        test_rows=rows,
        target_metric="sharpe",
    )
    # Only the strictly positive arm is profitable: 1 of 3, not 2 of 3.
    assert distribution["share_profitable"] == pytest.approx(1 / 3)


def test_deflated_sharpe_uses_the_number_of_selectable_trials() -> None:
    import statistics

    from runner.optimization_diagnostics import deflated_sharpe_ratio

    winner_moments = {"count": 120, "sharpe_per_obs": 0.08, "skew": -0.3, "kurtosis": 4.0}
    other_sharpes = [0.02, 0.05]
    selectable_rows = [{"validation_moments": winner_moments, "validation_metric_value": 2.0}]
    selectable_rows += [
        {
            "validation_moments": {
                "count": 120,
                "sharpe_per_obs": sharpe,
                "skew": 0.0,
                "kurtosis": 3.0,
            },
            "validation_metric_value": 1.0,
        }
        for sharpe in other_sharpes
    ]
    var_sr = statistics.variance([0.08, *other_sharpes])

    overfitting = optimizer_module._overfitting_payload(
        winner_row=selectable_rows[0],
        train_stats={"sharpe_ratio": 1.0},
        selectable_rows=selectable_rows,
        config=_config(n_trials=3),
    )

    assert overfitting["n_selectable_trials"] == 3
    expected = deflated_sharpe_ratio(
        sr=0.08, t=120, skew=-0.3, kurt=4.0, n=3, var_sr=var_sr
    )
    # The correction must use all three selectable trials, not a single one:
    # with n=1 the DSR is the plain PSR and is measurably larger here.
    plain = deflated_sharpe_ratio(sr=0.08, t=120, skew=-0.3, kurt=4.0, n=1, var_sr=var_sr)
    assert plain - expected > 1e-3
    # The payload stores the value rounded to 6 decimal places.
    assert overfitting["deflated_sharpe"] == pytest.approx(expected, abs=1e-6)


def test_walk_forward_folds_stop_before_the_test_holdout_embargo() -> None:
    import pandas as pd

    config = _config()
    split, _ = _three_way_periods(config)

    folds = optimizer_module.walk_forward_train_validation_folds(
        split.train["start"],
        split.test["end"],
        n_splits=config.walk_forward_splits,
        train_fraction=config.train_split_pct,
        embargo_pct=config.embargo_pct,
        test_fraction=config.test_split_pct,
        embargo_days=config.embargo_days,
    )

    assert folds
    last_fold_end = pd.Timestamp(folds[-1]["test"]["end"])
    assert last_fold_end <= pd.Timestamp(split.validation["end"])
    assert last_fold_end < pd.Timestamp(split.test["start"])


def test_payload_keeps_legacy_held_out_keys_on_validation(
    monkeypatch, tmp_path: Path
) -> None:
    config = _config(n_trials=2)
    environment = _patch_environment(
        monkeypatch,
        tmp_path,
        config=config,
        metrics={
            "train": {1: 1.0, 2: 2.0},
            "validation": {1: 3.0, 2: 4.0},
            "test": {1: 5.0, 2: 6.0},
        },
    )
    split = environment["split"]
    assert isinstance(split, optimizer_module.ThreeWaySplit)

    payload = optimizer_module.run_optimization(config)

    # Old "held-out result used to judge the trial" keys now carry validation.
    assert payload["test_period"] == split.validation
    assert payload["test_stats"]["sharpe_ratio"] == 4.0
    assert payload["validation_period"] == split.validation
    # The untouched test holdout has its own keys.
    assert payload["final_test_period"] == split.test
    assert payload["final_test_stats"]["sharpe_ratio"] == 6.0
    assert payload["three_way"]["segments"]["test"] == split.test
    # Existing keys the viewer reads stay populated.
    assert payload["train_split_pct"] == 0.6
    assert payload["train_period"] == split.train
    assert payload["oos_comparison"]["in_sample_value"] == 2.0
    assert payload["oos_status"] == "available"


def test_saved_optimization_round_trips_the_three_way_section(
    monkeypatch, tmp_path: Path
) -> None:
    config = _config(n_trials=2)
    _patch_environment(
        monkeypatch,
        tmp_path,
        config=config,
        metrics={
            "train": {1: 1.0, 2: 2.0},
            "validation": {1: 3.0, 2: 4.0},
            "test": {1: 5.0, 2: 6.0},
        },
    )

    payload = optimizer_module.run_optimization(config)

    (saved,) = (tmp_path / "optimizations").glob("opt_base-demo_*.json")
    saved_payload = json.loads(saved.read_text(encoding="utf-8"))
    assert saved_payload["three_way"]["selection"]["winner_trial_number"] == (
        payload["three_way"]["selection"]["winner_trial_number"]
    )
    assert saved_payload["three_way"]["segments"] == payload["three_way"]["segments"]


def test_verdict_reports_degradation_and_deflated_sharpe(
    monkeypatch, tmp_path: Path
) -> None:
    config = _config(n_trials=2)
    _patch_environment(
        monkeypatch,
        tmp_path,
        config=config,
        metrics={
            "train": {1: 4.0, 2: 2.0},
            "validation": {1: 1.0, 2: 3.0},
            "test": {1: 1.0, 2: 3.0},
        },
    )

    payload = optimizer_module.run_optimization(config)

    overfitting = payload["three_way"]["overfitting"]
    assert payload["best_params"] == {"window": 2}
    # Winner: train 2.0 -> validation 3.0 => (2 - 3) / |2| = -0.5.
    assert overfitting["degradation"] == pytest.approx(-0.5)
    assert overfitting["deflated_sharpe"] is not None
    assert 0.0 <= overfitting["deflated_sharpe"] <= 1.0
    assert overfitting["n_selectable_trials"] == 2
    assert overfitting["var_sharpe_per_obs"] is not None
    assert overfitting["thresholds"] == {
        "max_train_validation_degradation": 0.5,
        "min_deflated_sharpe": 0.90,
    }
    assert "checks" in overfitting
    assert "reasons" in overfitting


def test_failing_overfitting_verdict_still_returns_the_full_result(
    monkeypatch, tmp_path: Path
) -> None:
    config = _config(n_trials=2, max_train_validation_degradation=0.1)
    _patch_environment(
        monkeypatch,
        tmp_path,
        config=config,
        metrics={
            "train": {1: 4.0, 2: 2.0},
            "validation": {1: 1.0, 2: 1.5},
            "test": {1: 1.0, 2: 2.0},
        },
    )

    payload = optimizer_module.run_optimization(config)

    overfitting = payload["three_way"]["overfitting"]
    # 0.25 degradation against a 0.1 threshold: flagged, not blocked.
    assert overfitting["degradation"] == pytest.approx(0.25)
    assert overfitting["passed"] is False
    assert any("degradation" in reason for reason in overfitting["reasons"])
    # The result is complete: winner, per-segment metrics and test report.
    assert payload["best_params"] == {"window": 2}
    assert payload["three_way"]["winner"]["trial_number"] == (
        payload["three_way"]["selection"]["winner_trial_number"]
    )
    assert payload["final_test_stats"]["sharpe_ratio"] == 2.0
    assert payload["three_way"]["test_distribution"]["count"] == 1


def test_minimize_degradation_is_positive_when_validation_is_worse(
    monkeypatch, tmp_path: Path
) -> None:
    config = _config(target_metric="p_value", n_trials=2)
    _patch_environment(
        monkeypatch,
        tmp_path,
        config=config,
        metrics={
            "train": {1: 0.02, 2: 0.90},
            "validation": {1: 0.50, 2: 0.95},
            "test": {1: 0.50, 2: 0.95},
        },
    )

    payload = optimizer_module.run_optimization(config)

    overfitting = payload["three_way"]["overfitting"]
    assert payload["best_params"] == {"window": 1}
    # p_value rose from 0.02 to 0.50 on validation, which is worse; the sign
    # convention makes "worse on validation" positive: (-0.02 + 0.50)/0.02.
    assert overfitting["degradation"] == pytest.approx(24.0)


def test_uncomputable_deflated_sharpe_flags_but_keeps_the_result(
    monkeypatch, tmp_path: Path
) -> None:
    config = _config(n_trials=2)
    _patch_environment(
        monkeypatch,
        tmp_path,
        config=config,
        metrics={
            "train": {1: 2.0, 2: 1.0},
            "validation": {1: 1.0, 2: 2.0},
            "test": {1: 1.0, 2: 2.0},
        },
        with_equity=False,
    )

    payload = optimizer_module.run_optimization(config)

    overfitting = payload["three_way"]["overfitting"]
    assert overfitting["deflated_sharpe"] is None
    assert overfitting["passed"] is False
    assert any("deflated Sharpe" in reason for reason in overfitting["reasons"])
    # A verdict that cannot be computed does not withhold the result.
    assert payload["best_params"] == {"window": 2}
    assert payload["final_test_stats"]


def test_old_two_way_optimization_payload_still_loads(
    monkeypatch, tmp_path: Path
) -> None:
    """Stored pre-#164 results have no validation/test split or verdict.

    The migration decision is "none": old artifacts are left as they are and
    must keep loading and listing without error. Nothing may be invented into
    them (no ``three_way`` section on an old payload).
    """
    from viewer import core as viewer_core

    old_payload = {
        "id": "opt_old_two_way",
        "file": "opt_old_two_way.json",
        "created_at": "2026-01-01T00:00:00+00:00",
        "engine": "native",
        "base_backtest_id": "base-demo",
        "strategy": {"identifier": "s", "slug": "s", "path": "s.py"},
        "symbols": ["AAPL"],
        "best_symbols": ["AAPL"],
        "timeframe": "1d",
        "target_metric": "sharpe",
        "n_trials": 3,
        "train_split_pct": 0.7,
        "optimization_mode": "parameter",
        "parameter_ranges": {"window": {"type": "int", "min": 2, "max": 4}},
        "best_params": {"window": 3},
        "effective_best_parameters": {"fixed": 3, "window": 3},
        "best_value": 2.0,
        "best_metric_key": "sharpe_ratio",
        "best_raw_value": 2.0,
        "best_value_is_risk_adjusted": False,
        "oos_comparison": {
            "metric_key": "sharpe_ratio",
            "in_sample_value": 2.0,
            "compatible": True,
        },
        "train_period": {
            "start": "2024-01-01T00:00:00+00:00",
            "end": "2024-08-01T00:00:00+00:00",
        },
        "test_period": {
            "start": "2024-08-01T00:00:00+00:00",
            "end": "2024-12-31T00:00:00+00:00",
        },
        "train_stats": {"sharpe_ratio": 2.0},
        "test_stats": {"sharpe_ratio": 1.2},
        "oos_status": "available",
        "top_trials": [
            {"number": 0, "state": "COMPLETE", "value": 2.0, "params": {"window": 3}}
        ],
    }
    optimizations_dir = tmp_path / "optimizations"
    optimizations_dir.mkdir(parents=True)
    (optimizations_dir / "opt_old_two_way.json").write_text(
        json.dumps(old_payload), encoding="utf-8"
    )
    monkeypatch.setattr(viewer_core, "OPTIMIZATIONS_DIR", optimizations_dir)
    monkeypatch.setattr(
        viewer.routers.optimizations, "OPTIMIZATIONS_DIR", viewer_core.OPTIMIZATIONS_DIR
    )

    loaded = viewer_core._load_optimization_payload("opt_old_two_way")
    assert loaded == old_payload

    summary = viewer_core._optimization_summary_payload(
        loaded, optimizations_dir / "opt_old_two_way.json"
    )
    assert summary["train_split_pct"] == 0.7
    assert summary["train_period"] == old_payload["train_period"]
    assert summary["test_period"] == old_payload["test_period"]
    assert summary["test_stats"] == {"sharpe_ratio": 1.2}
    assert summary["oos_comparison"] == old_payload["oos_comparison"]
    assert "three_way" not in summary, "an old artifact must not gain a new section"


def test_insufficient_oos_daily_observations_fail_the_overfitting_verdict(
    monkeypatch, tmp_path: Path
) -> None:
    """#133: an undersized OOS holdout must fail the verdict, not just label."""
    config = _config(n_trials=2)
    _patch_environment(
        monkeypatch,
        tmp_path,
        config=config,
        metrics={
            "train": {1: 1.0, 2: 2.0},
            "validation": {1: 3.0, 2: 4.0},
            "test": {1: 5.0, 2: 6.0},
        },
    )
    monkeypatch.setattr(
        optimizer_module, "daily_observation_count", lambda *args, **kwargs: 5
    )

    payload = optimizer_module.run_optimization(config)

    assert payload["oos_status"] == "insufficient_oos_bars"
    assert payload["oos_daily_observations"] == 5
    overfitting = payload["three_way"]["overfitting"]
    assert overfitting["passed"] is False
    assert overfitting["checks"]["oos_daily_observations"] == {
        "value": 5,
        "threshold": 20,
        "passed": False,
        "computable": True,
    }
    assert any("daily observations" in reason for reason in overfitting["reasons"])
    # Risk-adjusted ratios are withheld from the headline holdout; the
    # factual fields stay for diagnostics.
    assert "sharpe_ratio" not in payload["final_test_stats"]
    assert payload["final_test_stats"]["total_pnl"] is not None
    assert "sharpe_ratio" not in payload["three_way"]["winner"]["test_metrics"]
    assert payload["three_way"]["oos_metrics_withheld"] is True


@pytest.mark.parametrize(
    "observations,expected_status",
    [(19, "insufficient_oos_bars"), (20, "available")],
)
def test_oos_daily_observation_boundary(
    monkeypatch, tmp_path: Path, observations: int, expected_status: str
) -> None:
    """The minimum is inclusive: exactly ``min_oos_daily_observations`` daily
    observations is available; one fewer is insufficient. Pins the ``>=`` at
    the boundary against ``>`` mutants."""
    config = _config(n_trials=2)
    _patch_environment(
        monkeypatch,
        tmp_path,
        config=config,
        metrics={
            "train": {1: 1.0, 2: 2.0},
            "validation": {1: 3.0, 2: 4.0},
            "test": {1: 5.0, 2: 6.0},
        },
    )
    monkeypatch.setattr(
        optimizer_module,
        "daily_observation_count",
        lambda *args, **kwargs: observations,
    )

    payload = optimizer_module.run_optimization(config)

    assert payload["oos_status"] == expected_status
    assert payload["oos_daily_observations"] == observations
    overfitting = payload["three_way"]["overfitting"]
    if expected_status == "available":
        assert "oos_daily_observations" not in overfitting["checks"]
        assert "sharpe_ratio" in payload["final_test_stats"]
        assert payload["oos_short_sample_metrics"] == []
    else:
        assert payload["oos_short_sample_metrics"] == ["cagr", "p_value"]
        assert payload["final_test_stats"].keys() >= {"cagr", "p_value"}
        assert overfitting["checks"]["oos_daily_observations"] == {
            "value": 19,
            "threshold": 20,
            "passed": False,
            "computable": True,
        }
        assert "sharpe_ratio" not in payload["final_test_stats"]


def test_configurable_oos_minimum_admits_a_smaller_holdout(
    monkeypatch, tmp_path: Path
) -> None:
    config = _config(n_trials=2, min_oos_daily_observations=3)
    _patch_environment(
        monkeypatch,
        tmp_path,
        config=config,
        metrics={
            "train": {1: 1.0, 2: 2.0},
            "validation": {1: 3.0, 2: 4.0},
            "test": {1: 5.0, 2: 6.0},
        },
    )
    monkeypatch.setattr(
        optimizer_module, "daily_observation_count", lambda *args, **kwargs: 5
    )

    payload = optimizer_module.run_optimization(config)

    assert payload["oos_status"] == "available"
    overfitting = payload["three_way"]["overfitting"]
    assert "oos_daily_observations" not in overfitting["checks"]
