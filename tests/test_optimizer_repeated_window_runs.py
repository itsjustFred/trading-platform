"""A study measures each distinct window run once, and publishes the same result.

A sampler proposes the same parameters again once a region looks good. These
tests run a real study (real store, engine and stats) in which every parameter
set comes up more than once, and compare it with a study that runs every trial.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import optuna
import pytest

import runner.engines.native_adapter as native_adapter
import runner.job as rjob
import runner.optimizer as optimizer_module
from runner.job_trials import replay_routing, routing_delta, routing_ledger
from shared import ohlcv_store
from shared.models import BacktestMeta, BacktestResult
from tests.test_job_spec import _deterministic_two_sided_ohlcv

SYMBOL = "TESTX"
FAST_LENGTHS = [3, 7, 3, 3, 7, 5]


class _FixedSequence(optuna.samplers.BaseSampler):
    """Proposes ``FAST_LENGTHS`` in order."""

    def infer_relative_search_space(self, study: Any, trial: Any) -> dict[str, Any]:
        return {}

    def sample_relative(self, study: Any, trial: Any, search_space: Any) -> dict[str, Any]:
        return {}

    def sample_independent(self, study: Any, trial: Any, name: str, distribution: Any) -> Any:
        return FAST_LENGTHS[trial.number % len(FAST_LENGTHS)]


@pytest.fixture
def study_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> list[optuna.Study]:
    root = tmp_path / "data"
    ohlcv_store.write_frame(
        root,
        "synthetic",
        SYMBOL,
        "1h",
        _deterministic_two_sided_ohlcv(1500),
        asset_class="equities",
    )
    for module in (native_adapter, rjob, optimizer_module):
        monkeypatch.setattr(module, "DATA_DIR", root)
    base = BacktestResult(
        meta=BacktestMeta(
            id="base-repeat",
            created_at="2026-03-11T09:00:00+00:00",
            engine="native",
            strategies=["example_sma"],
            backtest_start="2024-01-02",
            backtest_end="2024-02-28",
            initial_capital=100000.0,
            risk_per_trade_pct=0.01,
            data={"symbols": [SYMBOL], "timeframes": ["1h"], "source": "synthetic"},
            parameters={"slow_length": 20, "fees": "zero", "slippage": "none"},
        ),
        trades=[],
        equity_curve=[],
    )
    backtests = tmp_path / "backtests"
    backtests.mkdir()
    base.save(backtests / "base-repeat.trades.json")
    monkeypatch.setattr(optimizer_module, "BACKTESTS_DIR", backtests)
    monkeypatch.setattr(optimizer_module, "OPTIMIZATIONS_DIR", tmp_path / "out")
    # The synthetic store is complete; coverage is not what is under test.
    monkeypatch.setattr(optimizer_module, "ensure_backtest_data", lambda **kwargs: [])
    monkeypatch.setattr(
        optimizer_module, "has_sufficient_segment_coverage", lambda **kwargs: True
    )
    studies: list[optuna.Study] = []
    real_create_study = optuna.create_study

    def create_study(**kwargs: Any) -> optuna.Study:
        studies.append(real_create_study(**kwargs, sampler=_FixedSequence()))
        return studies[-1]

    monkeypatch.setattr(optimizer_module.optuna, "create_study", create_study)
    return studies


def _config() -> optimizer_module.OptimizationConfig:
    return optimizer_module.OptimizationConfig(
        base_backtest_id="base-repeat",
        target_metric="sharpe",
        n_trials=len(FAST_LENGTHS),
        test_top_fraction=1.0,
        parameter_ranges={"fast_length": {"type": "int", "min": 3, "max": 9}},
    )


def _count_engine_runs(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, int]]:
    runs: list[tuple[str, int]] = []
    real = optimizer_module._run_native_backtest

    def counting(config: Any, strategy_path: Path) -> BacktestResult:
        runs.append((config.start_date, config.parameters["fast_length"]))
        return real(config, strategy_path)

    monkeypatch.setattr(optimizer_module, "_run_native_backtest", counting)
    return runs


def _published(payload: dict[str, Any], study: optuna.Study) -> str:
    """Payload and every trial as exact JSON, without the run's own identity."""
    kept = {k: v for k, v in payload.items() if k not in {"id", "file", "created_at"}}
    trials = [
        (trial.number, trial.state.name, trial.params, trial.value, trial.user_attrs)
        for trial in study.trials
    ]
    return json.dumps([kept, trials], sort_keys=True, default=str)


def test_repeated_parameters_run_once_and_publish_the_same_result(
    study_env: list[optuna.Study], monkeypatch: pytest.MonkeyPatch
) -> None:
    runs = _count_engine_runs(monkeypatch)
    reused = optimizer_module.run_optimization(_config())
    reused_runs = list(runs)
    runs.clear()
    monkeypatch.setattr(
        optimizer_module._WindowRuns, "_key", staticmethod(lambda run: None)
    )
    every_trial = optimizer_module.run_optimization(_config())

    assert _published(reused, study_env[0]) == _published(every_trial, study_env[1])
    assert study_env[0].trials[0].user_attrs["trade_count"] > 0
    # Three segments of three distinct parameter sets, against six trials.
    assert len(runs) == 3 * len(FAST_LENGTHS)
    assert len(reused_runs) == 9
    assert len(set(reused_runs)) == 9


def test_a_study_does_not_reuse_the_runs_of_an_earlier_study(
    study_env: list[optuna.Study], monkeypatch: pytest.MonkeyPatch
) -> None:
    runs = _count_engine_runs(monkeypatch)
    optimizer_module.run_optimization(_config())
    first = len(runs)
    optimizer_module.run_optimization(_config())

    assert len(runs) == 2 * first


def _run(tmp_path: Path, **overrides: Any) -> Any:
    strategy = tmp_path / "strategy.py"
    if not strategy.exists():
        strategy.write_text("A = 1\n", encoding="utf-8")
    values: dict[str, Any] = {
        "strategy_slug": "s",
        "strategy_path": strategy,
        "symbols": ["AAA"],
        "timeframe": "1h",
        "period": {"start": "2024-01-01", "end": "2024-01-31"},
        "initial_capital": 100000.0,
        "parameters": {"window": 3},
        "base_runtime": {},
    }
    return optimizer_module._window_run(**{**values, **overrides})


@pytest.fixture
def measured(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> list[Any]:
    """Replace the engine run by a counter; the outcome is a mutable dict."""
    calls: list[Any] = []

    def measure(run: Any) -> Any:
        calls.append(run)
        return optimizer_module._WindowOutcome(
            stats={"sharpe_ratio": float(len(calls))},
            trade_count=1,
            subperiod_pnl={},
            moments=None,
            daily_observations=1,
        )

    monkeypatch.setattr(optimizer_module, "_measure_window_run", measure)
    monkeypatch.setattr(optimizer_module, "DATA_DIR", tmp_path / "data")
    return calls


@pytest.mark.parametrize(
    "change",
    [
        {"period": {"start": "2024-01-01", "end": "2024-02-01"}},
        {"period": {"start": "2024-01-02", "end": "2024-01-31"}},
        {"parameters": {"window": 3.0}},
        {"parameters": {"window": True}},
        {"parameters": {"window": 3, "extra": None}},
        {"symbols": ["BBB"]},
        {"symbols": ["AAA", "BBB"]},
        {"initial_capital": 50000.0},
        {"base_runtime": {"max_leverage": 2.0}},
        {"with_moments": True},
        {"subperiods": [{"label": "one"}]},
    ],
)
def test_a_run_that_differs_in_anything_is_measured(
    measured: list[Any], tmp_path: Path, change: dict[str, Any]
) -> None:
    runs = optimizer_module._WindowRuns()
    runs.measure(_run(tmp_path))
    runs.measure(_run(tmp_path))
    assert len(measured) == 1

    runs.measure(_run(tmp_path, **change))

    assert len(measured) == 2


def test_an_edited_strategy_or_store_is_measured_again(
    measured: list[Any], tmp_path: Path
) -> None:
    runs = optimizer_module._WindowRuns()
    runs.measure(_run(tmp_path))
    (tmp_path / "strategy.py").write_text("A = 22\n", encoding="utf-8")
    runs.measure(_run(tmp_path))
    assert len(measured) == 2

    ohlcv_store.write_frame(
        tmp_path / "data",
        "synthetic",
        "AAA",
        "1h",
        _deterministic_two_sided_ohlcv(30),
        asset_class="equities",
    )
    runs.measure(_run(tmp_path))
    assert len(measured) == 3


def test_a_changed_file_next_to_the_strategy_is_noticed(
    measured: list[Any], tmp_path: Path
) -> None:
    runs = optimizer_module._WindowRuns()
    runs.measure(_run(tmp_path))
    (tmp_path / "levels.csv").write_text("1\n", encoding="utf-8")
    runs.measure(_run(tmp_path))
    assert len(measured) == 2

    (tmp_path / "levels.csv").write_text("2,3\n", encoding="utf-8")
    runs.measure(_run(tmp_path))
    runs.measure(_run(tmp_path))
    assert len(measured) == 3


def test_a_price_file_replaced_without_its_manifest_is_noticed(
    measured: list[Any], tmp_path: Path
) -> None:
    root = tmp_path / "data"
    for symbol in ("AAA", "BBB"):
        ohlcv_store.write_frame(
            root,
            "synthetic",
            symbol,
            "1h",
            _deterministic_two_sided_ohlcv(30),
            asset_class="equities",
        )
    paths = {entry.symbol: entry.path for entry in ohlcv_store.list_datasets(root)}
    runs = optimizer_module._WindowRuns()
    runs.measure(_run(tmp_path))

    for symbol, expected in (("BBB", 1), ("AAA", 2)):
        copy = tmp_path / "copy.tmp"
        copy.write_bytes(paths[symbol].read_bytes())
        copy.replace(paths[symbol])
        runs.measure(_run(tmp_path))
        assert len(measured) == expected


def test_a_manifest_rewritten_without_its_price_files_is_noticed(
    measured: list[Any], tmp_path: Path
) -> None:
    root = tmp_path / "data"
    ohlcv_store.write_frame(
        root,
        "synthetic",
        "AAA",
        "1h",
        _deterministic_two_sided_ohlcv(30),
        asset_class="equities",
    )
    (entry,) = ohlcv_store.list_datasets(root)
    price_file = entry.path.stat()
    runs = optimizer_module._WindowRuns()
    runs.measure(_run(tmp_path))
    runs.measure(_run(tmp_path))
    assert len(measured) == 1

    manifest = ohlcv_store.manifest_path(root, "synthetic")
    text = manifest.read_text(encoding="utf-8")
    assert "equities" in text
    copy = tmp_path / "manifest.tmp"
    copy.write_text(text.replace("equities", "indices"), encoding="utf-8")
    copy.replace(manifest)
    assert entry.path.stat() == price_file
    runs.measure(_run(tmp_path))

    assert len(measured) == 2


def test_a_caller_cannot_change_what_the_next_one_gets(
    measured: list[Any], tmp_path: Path
) -> None:
    runs = optimizer_module._WindowRuns()
    first = runs.measure(_run(tmp_path))
    first.stats["sharpe_ratio"] = 99.0
    second = runs.measure(_run(tmp_path))
    second.stats.clear()

    assert runs.measure(_run(tmp_path)).stats == {"sharpe_ratio": 1.0}


@pytest.mark.parametrize("value", [object(), {1, 2}])
def test_parameters_without_an_exact_text_form_are_always_measured(
    measured: list[Any], tmp_path: Path, value: Any
) -> None:
    runs = optimizer_module._WindowRuns()
    runs.measure(_run(tmp_path, parameters={"window": value}))
    runs.measure(_run(tmp_path, parameters={"window": value}))

    assert len(measured) == 2


def test_a_failed_run_is_not_remembered(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    calls: list[Any] = []

    def fail(run: Any) -> Any:
        calls.append(run)
        raise ValueError(f"failure {len(calls)}")

    monkeypatch.setattr(optimizer_module, "_measure_window_run", fail)
    runs = optimizer_module._WindowRuns()
    for attempt in (1, 2):
        with pytest.raises(ValueError, match=f"failure {attempt}"):
            runs.measure(_run(tmp_path))


def test_replayed_routing_counts_like_the_original_run() -> None:
    with routing_ledger() as ledger:
        ledger.record_legacy("data_shape")
        with routing_delta() as delta:
            ledger.routed += 1
            ledger.record_legacy("data_shape")
            ledger.record_legacy("spec_invalid")
        replay_routing(delta)

        assert ledger.as_payload() == {
            "job_spec": 2,
            "legacy": 5,
            "fallback_reasons": {"data_shape": 3, "spec_invalid": 2},
        }


def test_routing_replay_without_a_ledger_does_nothing() -> None:
    with routing_delta() as delta:
        pass
    replay_routing(delta)

    assert delta == {}
