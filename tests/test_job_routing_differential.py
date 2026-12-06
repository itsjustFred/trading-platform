"""Optimizer / walk-forward runs vs the legacy engine-config path (#556).

The optimizer and the walk-forward runner build one engine ``BacktestConfig``
per train/validation/test window. These tests pin what those runs produce on
synthetic two-sided data — trades, equity curve and stats, exactly — so the
routing of those windows through the job spec (``runner.job_trials``) can be
shown byte-identical to the legacy construction.

The reference here is the legacy construction itself, written out in the test
(``EngineRunRequest`` -> ``build_backtest_config`` -> ``NativeAdapter.run`` ->
the stats pipeline each caller applied). It is deliberately NOT a call into
production code that the routing replaces, so the comparison keeps its meaning
after the routing lands.
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable

import optuna
import pytest

import runner.engines.native_adapter as native_adapter
import runner.job as rjob
import runner.optimizer as optimizer_module
import runner.walkforward as wf_module
from runner.daily_equity import attach_daily_equity
from runner.engines.base import BacktestConfig
from runner.engines.native_adapter import NativeAdapter
from runner.run_request import EngineRunRequest, build_backtest_config
from runner.stats import compute_stats_for_result, merge_canonical_stats
from shared import ohlcv_store
from shared.models import BacktestMeta, BacktestResult
from tests.test_job_spec import _deterministic_two_sided_ohlcv

SOURCE = "testsrc"
SYMBOL = "PARITY"
STRATEGY = "example_sma"
#: A base-window start/end with a time component, so every optimizer segment
#: boundary lands mid-day (the case ``JobSpec.range`` could not express before
#: #637).
SUBDAY_START = "2024-01-01T13:30:00+00:00"
SUBDAY_END = "2024-05-30T16:45:00+00:00"
BARS = 3500
#: The base artifact's recorded parameters (a declared no-cost model — the
#: engine refuses a run without a fee declaration).
BASE_PARAMETERS = {"slow_length": 20, "fees": "zero", "slippage": "none"}


@pytest.fixture
def store_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A two-sided hourly store under tmp_path, wired in as the DATA_DIR."""
    root = tmp_path / "data"
    ohlcv_store.write_frame(
        root,
        SOURCE,
        SYMBOL,
        "1h",
        _deterministic_two_sided_ohlcv(BARS),
        asset_class="equities",
    )
    # Trials carry no ``data_dir`` (the base snapshot does not hand one down),
    # so every engine run resolves the process DATA_DIR.
    monkeypatch.setattr(native_adapter, "DATA_DIR", root)
    monkeypatch.setattr(rjob, "DATA_DIR", root)
    monkeypatch.setattr(optimizer_module, "DATA_DIR", root)
    return root


def _write_base_backtest(backtests_dir: Path) -> None:
    result = BacktestResult(
        meta=BacktestMeta(
            id="base-diff",
            created_at="2026-03-11T09:00:00+00:00",
            engine="native",
            strategies=[STRATEGY],
            backtest_start=SUBDAY_START,
            backtest_end=SUBDAY_END,
            initial_capital=100000.0,
            risk_per_trade_pct=0.01,
            data={
                "symbols": [SYMBOL],
                "timeframes": ["1h"],
                "source": SOURCE,
            },
            parameters=dict(BASE_PARAMETERS),
        ),
        trades=[],
        equity_curve=[],
    )
    backtests_dir.mkdir(parents=True, exist_ok=True)
    result.save(backtests_dir / "base-diff.trades.json")


@pytest.fixture
def optimizer_env(
    store_root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Path:
    backtests_dir = tmp_path / "backtests"
    _write_base_backtest(backtests_dir)
    monkeypatch.setattr(optimizer_module, "BACKTESTS_DIR", backtests_dir)
    monkeypatch.setattr(optimizer_module, "OPTIMIZATIONS_DIR", tmp_path / "opt_out")
    # Data availability is not what is under test; the store above is complete.
    monkeypatch.setattr(optimizer_module, "ensure_backtest_data", lambda **kwargs: [])
    monkeypatch.setattr(
        optimizer_module, "has_sufficient_segment_coverage", lambda **kwargs: True
    )
    real_create_study = optuna.create_study
    monkeypatch.setattr(
        optimizer_module.optuna,
        "create_study",
        lambda **kwargs: real_create_study(
            **kwargs,
            sampler=optuna.samplers.GridSampler({"fast_length": [3, 5, 7, 9]}),
        ),
    )
    return store_root


def _optimization_config() -> optimizer_module.OptimizationConfig:
    return optimizer_module.OptimizationConfig(
        base_backtest_id="base-diff",
        target_metric="sharpe",
        n_trials=4,
        train_split_pct=0.5,
        validation_split_pct=0.25,
        test_split_pct=0.25,
        embargo_days=1,
        parameter_ranges={"fast_length": {"type": "int", "min": 3, "max": 9, "step": 2}},
    )


def _normalise(value: Any) -> Any:
    """JSON round-trip: exact float reprs, NaN spelled out, key order erased."""
    return json.loads(json.dumps(value, sort_keys=True, default=str))


def _result_fingerprint(result: BacktestResult) -> dict[str, Any]:
    return _normalise(
        {
            "trades": [trade.to_dict() for trade in result.trades],
            "equity": [point.to_dict() for point in result.equity_curve],
            "stats": result.stats,
        }
    )


class _RecordedRun(SimpleNamespace):
    config: BacktestConfig
    strategy_path: str
    fingerprint: dict[str, Any]


def _record_native_runs(
    monkeypatch: pytest.MonkeyPatch,
) -> list[_RecordedRun]:
    """Wrap ``optimizer._run_native_backtest``: log every engine run it makes."""
    runs: list[_RecordedRun] = []
    real = optimizer_module._run_native_backtest

    def recording(config: BacktestConfig, strategy_path: Path) -> BacktestResult:
        result = real(config, strategy_path)
        runs.append(
            _RecordedRun(
                config=config,
                strategy_path=str(strategy_path),
                fingerprint=_result_fingerprint(result),
            )
        )
        return result

    monkeypatch.setattr(optimizer_module, "_run_native_backtest", recording)
    return runs


def _legacy_optimizer_run(
    run: _RecordedRun, parameters: dict[str, Any]
) -> dict[str, Any]:
    """The pre-routing trial run: legacy request -> builder -> engine -> stats.

    ``parameters`` is what the optimizer hands the engine for this trial: the
    base artifact's recorded parameters overlaid with the trial's suggestion.
    """
    cfg = run.config
    legacy_config = build_backtest_config(
        EngineRunRequest(
            engine_name="native",
            strategy_name=cfg.strategy_name,
            symbols=tuple(cfg.symbols),
            timeframe=cfg.timeframe,
            start_date=cfg.start_date,
            end_date=cfg.end_date,
            initial_capital=cfg.initial_capital,
            risk_per_trade_pct=0.01,
            max_position_exposure_pct=None,
            max_leverage=None,
            modeling_resolution="open_close",
            signal_exit_fill=cfg.signal_exit_fill,
            parameters=dict(parameters),
        )
    )
    result = NativeAdapter().run(legacy_config, run.strategy_path)
    result.stats = {**result.stats, **compute_stats_for_result(result)}
    return _result_fingerprint(result)


def _strip_run_identity(payload: dict[str, Any]) -> dict[str, Any]:
    stripped = dict(payload)
    for key in ("id", "file", "created_at", "job_routing"):
        stripped.pop(key, None)
    return _normalise(stripped)


def test_optimizer_runs_match_the_legacy_trial_construction(
    optimizer_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runs = _record_native_runs(monkeypatch)

    payload = optimizer_module.run_optimization(_optimization_config())

    # 4 train + 4 validation + the winner's test run (top set of one or more).
    assert len(runs) >= 9
    segments = payload["three_way"]["segments"]
    windows = {
        (segments[name]["start"], segments[name]["end"])
        for name in ("train", "validation", "test")
    }
    # Sub-day boundaries: none of the segments is a whole-day window.
    assert all("T" in start and "T" in end for start, end in windows)
    assert {(run.config.start_date, run.config.end_date) for run in runs} == windows
    traded = 0
    for run in runs:
        trial_parameters = {
            **BASE_PARAMETERS,
            "fast_length": run.config.parameters["fast_length"],
        }
        assert run.fingerprint == _legacy_optimizer_run(run, trial_parameters)
        traded += bool(run.fingerprint["trades"])
    assert traded, "the synthetic path must produce trades or the pin is vacuous"


def test_optimizer_is_deterministic_on_synthetic_data(
    optimizer_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    first_runs = _record_native_runs(monkeypatch)
    first = optimizer_module.run_optimization(_optimization_config())
    first_fingerprints = [run.fingerprint for run in first_runs]
    first_runs.clear()

    second = optimizer_module.run_optimization(_optimization_config())

    assert [run.fingerprint for run in first_runs] == first_fingerprints
    assert _strip_run_identity(first) == _strip_run_identity(second)


# ─── Walk-forward ────────────────────────────────────────────────────────────

WF_START = "2024-01-01T13:30:00+00:00"
WF_END = "2024-05-31"


WF_PARAMETERS = {"fast_length": 5, "slow_length": 20, "fees": "zero", "slippage": "none"}


def _wf_kwargs(output_dir: Path) -> dict[str, Any]:
    return {
        "strategy": f"strategies/{STRATEGY}/{STRATEGY}.py",
        "engine": NativeAdapter(),
        "symbols": [SYMBOL],
        "timeframe": "1h",
        "start": WF_START,
        "end": WF_END,
        "train_months": 1,
        "test_months": 1,
        "step_months": 1,
        "risk_pct": 0.01,
        "params": dict(WF_PARAMETERS),
        "output_dir": output_dir,
    }


def _legacy_fold(
    *, start: str, end: str, parameters: dict[str, Any], strategy: str
) -> dict[str, Any]:
    """The pre-routing ``_run_fold_backtest``, written out."""
    engine = NativeAdapter()
    config = build_backtest_config(
        EngineRunRequest(
            engine_name="native",
            strategy_name=Path(strategy).stem,
            symbols=(SYMBOL,),
            timeframe="1h",
            start_date=start,
            end_date=end,
            initial_capital=100000.0,
            risk_per_trade_pct=0.01,
            modeling_resolution="open_close",
            data_dir="",
            parameters=parameters,
        ),
        engine=engine,
    )
    assert not engine.validate_config(config)
    result = engine.run(config, strategy)
    if not result.equity_curve:
        attach_daily_equity(result, start=start, end=end)
    merge_canonical_stats(result)
    stats = dict(result.stats)
    stats["_equity_curve"] = [point.to_dict() for point in result.equity_curve]
    return _normalise(
        {
            "stats": stats,
            "trades": [trade.to_dict() for trade in result.trades],
        }
    )


def _record_engine_runs(engine: NativeAdapter) -> list[dict[str, Any]]:
    """Wrap ``engine.run`` to capture each fold's trades (stats come from the payload)."""
    runs: list[dict[str, Any]] = []
    real_run = engine.run

    def recording(config: BacktestConfig, strategy_path: str, *args: Any, **kwargs: Any):
        result = real_run(config, strategy_path, *args, **kwargs)
        runs.append(
            {
                "start": config.start_date,
                "end": config.end_date,
                "trades": _normalise([trade.to_dict() for trade in result.trades]),
            }
        )
        return result

    engine.run = recording  # type: ignore[method-assign]
    return runs


def test_walkforward_folds_match_the_legacy_fold_construction(
    store_root: Path, tmp_path: Path
) -> None:
    kwargs = _wf_kwargs(tmp_path / "wf_out")
    runs = _record_engine_runs(kwargs["engine"])

    payload = wf_module.run_walkforward(**kwargs)

    assert len(payload["folds"]) >= 2
    # Mid-day window boundaries: the walk-forward cursor starts at 13:30.
    assert payload["folds"][0]["train_start"] == "2024-01-01T13:30:00+00:00"
    assert payload["folds"][0]["test_start"] == "2024-02-01T13:30:00+00:00"
    assert len(runs) == 2 * len(payload["folds"])
    parameters = dict(WF_PARAMETERS)
    traded = 0
    for index, fold in enumerate(payload["folds"]):
        for offset, (prefix, stats_key) in enumerate(
            (("train", "is_stats"), ("test", "oos_stats"))
        ):
            run = runs[2 * index + offset]
            assert (run["start"], run["end"]) == (
                fold[f"{prefix}_start"],
                fold[f"{prefix}_end"],
            )
            reference = _legacy_fold(
                start=fold[f"{prefix}_start"],
                end=fold[f"{prefix}_end"],
                parameters=dict(parameters),
                strategy=kwargs["strategy"],
            )
            assert run["trades"] == reference["trades"]
            produced = _normalise(fold[stats_key])
            if prefix == "test":
                produced["_equity_curve"] = _normalise(fold["oos_equity_curve"])
            else:
                produced.pop("_equity_curve", None)
                reference["stats"].pop("_equity_curve", None)
            if fold["oos_status"] != "available" and prefix == "test":
                # Undersized holdouts withhold risk metrics from the stored
                # stats; the equity curve and trades above still pin the run.
                continue
            assert produced == reference["stats"]
            traded += bool(run["trades"])
    assert traded, "the synthetic path must produce trades or the pin is vacuous"


def test_walkforward_is_deterministic_on_synthetic_data(
    store_root: Path, tmp_path: Path
) -> None:
    first = wf_module.run_walkforward(**_wf_kwargs(tmp_path / "wf_a"))
    second = wf_module.run_walkforward(**_wf_kwargs(tmp_path / "wf_b"))

    def strip(payload: dict[str, Any]) -> dict[str, Any]:
        return _normalise(
            {
                key: value
                for key, value in payload.items()
                if key not in {"created_at", "output_path", "job_routing"}
            }
        )

    assert strip(first) == strip(second)
