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
from typing import Any

import optuna
import pandas as pd
import pytest

import runner.engines.native_adapter as native_adapter
import runner.job as rjob
import runner.optimizer as optimizer_module
import runner.walkforward as wf_module
from runner.daily_equity import attach_daily_equity
from runner.engines.base import BacktestConfig, EngineAdapter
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


def test_walkforward_folds_declare_the_native_default_exit_fill(
    store_root: Path, tmp_path: Path
) -> None:
    """Every fold run is built with ``signal_exit_fill`` left for the shared
    builder to default to ``next_open`` on native (``runner/walkforward.py``
    leaves the field unset), and the differential tests cannot catch a forced
    fill mode because both paths build from the same request.
    Mutation-testing survivor: forcing ``"close"`` in the fold request would
    silently move every fold's exit prices."""
    kwargs = _wf_kwargs(tmp_path / "wf_fill")
    engine: NativeAdapter = kwargs["engine"]
    fills: list[Any] = []
    real_run = engine.run

    def capture(config, strategy_path, *args, **kwargs) -> Any:
        fills.append(config.signal_exit_fill)
        return real_run(config, strategy_path, *args, **kwargs)

    engine.run = capture  # type: ignore[method-assign]

    payload = wf_module.run_walkforward(**kwargs)

    assert len(payload["folds"]) >= 2
    assert len(fills) == 2 * len(payload["folds"])
    assert set(fills) == {"next_open"}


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


# ─── Routed path vs legacy path, same inputs ─────────────────────────────────

import runner.job_trials as job_trials  # noqa: E402  (grouped with the routing tests)
from runner.engines.base import resolve_strategy_parameters  # noqa: E402

#: ``BacktestConfig`` fields the spec path legitimately spells differently:
#: ``parameters`` carries the strategy's declared defaults under the explicit
#: overrides (the engine merges them itself, compared separately below);
#: ``data_dir``/``data_source`` carry the resolved root and the pinned source
#: where the legacy request left them blank.
_SPELLED_DIFFERENTLY = {"parameters", "data_dir", "data_source"}
STRATEGY_FILE = Path("strategies") / STRATEGY / f"{STRATEGY}.py"


def _config_fields(config: BacktestConfig) -> dict[str, Any]:
    return {
        name: getattr(config, name)
        for name in type(config).model_fields
        if name not in _SPELLED_DIFFERENTLY
    }


def _assert_same_engine_config(routed: BacktestConfig, legacy: BacktestConfig) -> None:
    assert _config_fields(routed) == _config_fields(legacy)
    assert resolve_strategy_parameters(
        STRATEGY_FILE, routed.parameters
    ) == resolve_strategy_parameters(STRATEGY_FILE, legacy.parameters)
    assert routed.data_source == SOURCE
    assert legacy.data_source == ""


def _run_optimizer_both_ways(
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[
    tuple[dict[str, Any], list[_RecordedRun]],
    tuple[dict[str, Any], list[_RecordedRun]],
]:
    """One optimizer study per path on identical inputs: (routed, legacy)."""
    outcomes = []
    for enabled in (True, False):
        monkeypatch.setattr(job_trials, "ROUTING_ENABLED", enabled)
        with monkeypatch.context() as scope:
            runs = _record_native_runs(scope)
            payload = optimizer_module.run_optimization(_optimization_config())
        outcomes.append((payload, list(runs)))
    return outcomes[0], outcomes[1]


def test_optimizer_routed_runs_are_byte_identical_to_the_legacy_path(
    optimizer_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (routed, routed_runs), (legacy, legacy_runs) = _run_optimizer_both_ways(monkeypatch)

    assert len(routed_runs) == len(legacy_runs) >= 9
    for routed_run, legacy_run in zip(routed_runs, legacy_runs, strict=True):
        # Trades, equity curve and stats, exactly.
        assert routed_run.fingerprint == legacy_run.fingerprint
        assert routed_run.fingerprint["trades"], "vacuous: this window never traded"
        _assert_same_engine_config(routed_run.config, legacy_run.config)
    # The whole persisted study — trial table, selection, holdout — matches.
    assert _strip_run_identity(routed) == _strip_run_identity(legacy)
    # And the marker says which path each run took.
    assert routed["job_routing"] == {
        "job_spec": len(routed_runs),
        "legacy": 0,
        "fallback_reasons": {},
    }
    assert legacy["job_routing"] == {
        "job_spec": 0,
        "legacy": len(legacy_runs),
        "fallback_reasons": {"routing_disabled": len(legacy_runs)},
    }


def _run_walkforward_both_ways(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> list[tuple[dict[str, Any], list[BacktestConfig], list[dict[str, Any]]]]:
    outcomes = []
    for enabled in (True, False):
        monkeypatch.setattr(job_trials, "ROUTING_ENABLED", enabled)
        kwargs = _wf_kwargs(tmp_path / f"wf_{enabled}")
        configs: list[BacktestConfig] = []
        engine: NativeAdapter = kwargs["engine"]
        real_run = engine.run

        def capture(config, strategy_path, *args, _real=real_run, _sink=configs, **kw):
            _sink.append(config)
            return _real(config, strategy_path, *args, **kw)

        engine.run = capture  # type: ignore[method-assign]
        runs = _record_engine_runs(engine)
        payload = wf_module.run_walkforward(**kwargs)
        outcomes.append((payload, configs, runs))
    return outcomes


def test_walkforward_routed_folds_are_byte_identical_to_the_legacy_path(
    store_root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (routed, routed_cfgs, routed_runs), (legacy, legacy_cfgs, legacy_runs) = (
        _run_walkforward_both_ways(tmp_path, monkeypatch)
    )

    assert len(routed["folds"]) >= 2
    # Mid-day fold boundaries are what the datetime range form carries.
    assert routed["folds"][0]["train_start"] == "2024-01-01T13:30:00+00:00"
    assert routed_runs == legacy_runs
    assert any(run["trades"] for run in routed_runs)
    for routed_cfg, legacy_cfg in zip(routed_cfgs, legacy_cfgs, strict=True):
        _assert_same_engine_config(routed_cfg, legacy_cfg)

    def strip(payload: dict[str, Any]) -> dict[str, Any]:
        return _normalise(
            {
                key: value
                for key, value in payload.items()
                if key not in {"created_at", "output_path", "job_routing"}
            }
        )

    # Folds hold stats AND the OOS equity curve, so this is the equity pin too.
    assert strip(routed) == strip(legacy)
    fold_runs = 2 * len(routed["folds"])
    assert routed["job_routing"] == {
        "job_spec": fold_runs,
        "legacy": 0,
        "fallback_reasons": {},
    }
    assert legacy["job_routing"]["fallback_reasons"] == {"routing_disabled": fold_runs}


# ─── Fallback markers: anything the spec cannot express stays legacy, marked ──


def _request(**overrides: Any) -> EngineRunRequest:
    fields: dict[str, Any] = {
        "engine_name": "native",
        "strategy_name": STRATEGY,
        "symbols": (SYMBOL,),
        "timeframe": "1h",
        "start_date": "2024-01-02T09:15:00+00:00",
        "end_date": "2024-01-20T16:45:00+00:00",
        "initial_capital": 100000.0,
        "risk_per_trade_pct": 0.01,
        "modeling_resolution": "open_close",
        "parameters": {**BASE_PARAMETERS, "fast_length": 5},
    }
    fields.update(overrides)
    return EngineRunRequest(**fields)


def test_expressible_window_is_built_from_a_job_spec(store_root: Path) -> None:
    route = job_trials.route_window_config(_request(), strategy=STRATEGY_FILE)

    assert route.route == job_trials.ROUTE_JOB_SPEC
    assert route.reason is None
    assert route.job is not None
    # Sub-day bounds travel as UTC datetimes in the spec.
    assert route.job.range.start.isoformat() == "2024-01-02T09:15:00+00:00"
    assert route.job.range.end.isoformat() == "2024-01-20T16:45:00+00:00"
    assert route.config.start_date == "2024-01-02T09:15:00+00:00"
    assert route.config.end_date == "2024-01-20T16:45:00+00:00"


def test_window_and_run_job_share_one_spec_to_request_definition(
    store_root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Both entry points build their engine config from ``job_engine_request``."""
    calls: list[str] = []
    real = rjob.job_engine_request

    def spy(job, **kwargs):
        calls.append(job.range.start.isoformat())
        return real(job, **kwargs)

    monkeypatch.setattr(rjob, "job_engine_request", spy)
    monkeypatch.setattr(job_trials, "job_engine_request", spy)

    route = job_trials.route_window_config(_request(), strategy=STRATEGY_FILE)
    assert route.job is not None
    rjob.run_job(route.job, tmp_path / "out", data_dir=store_root)

    assert calls == ["2024-01-02T09:15:00+00:00"] * 2


@pytest.mark.parametrize(
    ("overrides", "reason"),
    [
        ({"symbols": (SYMBOL, "OTHER")}, "symbols_not_single"),
        # The spec pins the source itself, so a caller-chosen one has no field.
        ({"data_source": "elsewhere"}, "engine_knob_not_in_spec"),
        # No UTC designator: the spec refuses naive datetimes rather than guess.
        ({"start_date": "2024-01-02T09:15:00"}, "spec_invalid"),
        # Valid timeframe, but the store holds no 5m dataset.
        ({"timeframe": "5m"}, "data_shape"),
    ],
)
def test_inexpressible_window_falls_back_to_legacy_with_a_reason(
    store_root: Path, overrides: dict[str, Any], reason: str
) -> None:
    ledger = job_trials.RoutingLedger()
    route = job_trials.route_window_config(
        _request(**overrides), strategy=STRATEGY_FILE, ledger=ledger
    )

    assert route.route == job_trials.ROUTE_LEGACY
    assert route.reason == reason
    assert route.job is None
    assert ledger.as_payload() == {
        "job_spec": 0,
        "legacy": 1,
        "fallback_reasons": {reason: 1},
    }


@pytest.mark.parametrize(
    "overrides",
    [{"signal_exit_fill": "open"}, {"engine_name": "no_such_engine"}],
)
def test_malformed_request_still_fails_loudly_through_the_legacy_builder(
    store_root: Path, overrides: dict[str, Any]
) -> None:
    """A request the legacy builder refuses is refused, not rescued, by routing."""
    request = _request(**overrides)
    with pytest.raises(ValueError):
        job_trials.route_window_config(request, strategy=STRATEGY_FILE)


def test_a_refused_legacy_build_is_still_counted_as_a_fallback(
    store_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A window that fell back and was then refused still shows in the marker.

    The optimizer records the refused trial and runs the next one, so a study
    can publish a ``job_routing`` payload after some windows fell back. The
    fallback must be counted before the builder's error propagates, or the
    published counts under-report how many windows left the spec path.
    """

    def refusing_builder(
        request: EngineRunRequest, *, engine: EngineAdapter | None = None
    ) -> BacktestConfig:
        raise ValueError("legacy builder refused the window")

    monkeypatch.setattr(job_trials, "build_backtest_config", refusing_builder)
    ledger = job_trials.RoutingLedger()
    request = _request(symbols=(SYMBOL, "OTHER"))

    with pytest.raises(ValueError, match="legacy builder refused the window"):
        job_trials.route_window_config(request, strategy=STRATEGY_FILE, ledger=ledger)

    assert ledger.as_payload() == {
        "job_spec": 0,
        "legacy": 1,
        "fallback_reasons": {"symbols_not_single": 1},
    }


def test_signal_exit_fill_outside_the_spec_falls_back_for_the_knob_reason(
    store_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A fill mode outside the two values the spec's field takes is a KNOB gap.

    The recorded reason must be ``engine_knob_not_in_spec`` — the run's own
    audit marker — and not ``spec_invalid``: dropping the knob clause (or
    widening ``_SPEC_SIGNAL_EXIT_FILLS``) lets the assembled spec be
    validated and fail, which reports a different, wrong reason to the
    ``job_routing`` payload. The legacy builder then refuses the value on
    its own terms (pinned by
    ``test_malformed_request_still_fails_loudly...``), so the tag it hands
    the reason through is recorded instead.
    """
    reasons: list[str] = []
    real_legacy = job_trials._legacy

    def recording_legacy(
        request: EngineRunRequest, engine: EngineAdapter | None, reason: str
    ) -> job_trials.WindowRoute:
        reasons.append(reason)
        return real_legacy(request, engine, reason)

    monkeypatch.setattr(job_trials, "_legacy", recording_legacy)
    request = _request(signal_exit_fill="open")

    with pytest.raises(ValueError):
        job_trials.route_window_config(request, strategy=STRATEGY_FILE)

    assert reasons == [job_trials.REASON_KNOB]


def test_unregistered_strategy_path_falls_back(
    store_root: Path, tmp_path: Path
) -> None:
    copy = tmp_path / "copy_of_strategy.py"
    copy.write_text(STRATEGY_FILE.read_text(encoding="utf-8"), encoding="utf-8")

    route = job_trials.route_window_config(_request(), strategy=copy)

    assert (route.route, route.reason) == ("legacy", "strategy_unresolvable")
    assert route.config.parameters["fast_length"] == 5


class _NativeNamedDouble:
    """Not the registry's NativeAdapter, so routing must keep it legacy.

    The shared builder reads ``default_signal_exit_fill`` from the class body,
    so the double declares it there (like every other engine double).
    """

    name = "native"
    default_signal_exit_fill = "next_open"


def test_non_native_engine_instance_falls_back(store_root: Path) -> None:
    route = job_trials.route_window_config(
        _request(), strategy=STRATEGY_FILE, engine=_NativeNamedDouble()  # type: ignore[arg-type]
    )
    assert (route.route, route.reason) == ("legacy", "engine_not_expressible")


def test_single_price_store_falls_back_instead_of_failing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tests.test_job_spec import _deterministic_ohlcv

    root = tmp_path / "single"
    ohlcv_store.write_frame(
        root, SOURCE, SYMBOL, "1h", _deterministic_ohlcv(BARS), asset_class="equities"
    )
    monkeypatch.setattr(rjob, "DATA_DIR", root)

    route = job_trials.route_window_config(_request(), strategy=STRATEGY_FILE)

    assert (route.route, route.reason) == ("legacy", "data_shape")


def test_two_sided_verdict_is_per_window_not_per_dataset(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``fills: bid_ask`` is a property of the WINDOW's slice, not of a dataset.

    A source that added ask quotes mid-history leaves an early window
    single-price and a late window two-sided under one manifest. Probing the
    two-sided half first must not pin that verdict for the single-price half:
    the routed spec carries ``fills: bid_ask``, so routing the early window
    would publish bid_ask-labelled fills where the legacy path (the engine's
    own per-window probe) reports ``single_price``.

    This is the divergence the differential tests cannot catch — they run on
    uniformly two-sided data — so the cache key must carry the window bounds.
    """
    frame = _deterministic_two_sided_ohlcv(BARS)
    # Ask quotes only exist for the later half of the dataset's history.
    for column in ("ask_open", "ask_high", "ask_low", "ask_close"):
        frame.loc[frame.index[: BARS // 2], column] = float("nan")
    root = tmp_path / "data"
    ohlcv_store.write_frame(
        root, SOURCE, SYMBOL, "1h", frame, asset_class="equities"
    )
    monkeypatch.setattr(rjob, "DATA_DIR", root)

    # The two-sided half is probed FIRST, so a per-dataset cache pins True.
    late = _request(
        start_date="2024-03-01T09:15:00+00:00", end_date="2024-03-20T16:45:00+00:00"
    )
    early = _request(
        start_date="2024-01-05T09:15:00+00:00", end_date="2024-01-25T16:45:00+00:00"
    )

    assert job_trials.route_window_config(late, strategy=STRATEGY_FILE).route == (
        job_trials.ROUTE_JOB_SPEC
    )

    early_route = job_trials.route_window_config(early, strategy=STRATEGY_FILE)
    assert (early_route.route, early_route.reason) == (
        job_trials.ROUTE_LEGACY,
        "data_shape",
    )


def test_two_sided_verdict_follows_a_rewritten_dataset(store_root: Path) -> None:
    """A dataset rewritten single-price-with-same-shape is re-probed.

    ``write_frame`` records the dataset's columns in the manifest (the #507
    two-sided marker), so a rewrite that gains or loses the ask side moves
    the manifest WITHOUT necessarily moving the declared ``rows``/``last``.
    A verdict cached before the rewrite must not survive it: reusing it would
    route the window through the spec under ``fills: bid_ask`` on data that no
    longer has an ask side — the same divergence from the legacy path (whose
    engine re-reads the frame every run) the differential tests pin on the
    other side.
    """
    request = _request(
        start_date="2024-01-05T09:15:00+00:00", end_date="2024-01-25T16:45:00+00:00"
    )
    assert job_trials.route_window_config(request, strategy=STRATEGY_FILE).route == (
        job_trials.ROUTE_JOB_SPEC
    )

    # Single-price rewrite: identical row count and bar range, different
    # columns (no ``ask_*`` quotes at all).
    from tests.test_job_spec import _deterministic_ohlcv

    ohlcv_store.write_frame(
        store_root,
        SOURCE,
        SYMBOL,
        "1h",
        _deterministic_ohlcv(BARS),
        asset_class="equities",
    )

    route = job_trials.route_window_config(request, strategy=STRATEGY_FILE)
    assert (route.route, route.reason) == (job_trials.ROUTE_LEGACY, "data_shape")


def test_missing_dataset_falls_back(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(rjob, "DATA_DIR", tmp_path / "empty")

    route = job_trials.route_window_config(_request(), strategy=STRATEGY_FILE)

    assert (route.route, route.reason) == ("legacy", "data_shape")


def test_a_timeframe_outside_the_store_set_falls_back_as_data_shape(
    store_root: Path,
) -> None:
    """``2h`` is not a store timeframe: the run is marked ``data_shape``.

    Without the ``STORE_TIMEFRAMES`` guard in ``_data_pin`` the dataset lookup
    itself raises for ``2h`` and the window would be marked ``store_fault`` —
    a misleading reason for a request that simply names no store timeframe.
    The legacy builder then refuses ``2h`` on its own terms, so the marker is
    read off the ledger the refused build is still counted in.
    """
    ledger = job_trials.RoutingLedger()

    with pytest.raises(ValueError, match="timeframe"):
        job_trials.route_window_config(
            _request(timeframe="2h"), strategy=STRATEGY_FILE, ledger=ledger
        )

    assert ledger.as_payload() == {
        "job_spec": 0,
        "legacy": 1,
        "fallback_reasons": {"data_shape": 1},
    }


def test_pinned_source_must_select_the_dataset_the_legacy_run_loads(
    store_root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An intrabar frame stored under another source cannot be dropped silently."""
    intrabar = _deterministic_two_sided_ohlcv(100)
    intrabar["timestamp"] = pd.date_range("2024-01-01", periods=100, freq="1min", tz="UTC")
    ohlcv_store.write_frame(
        store_root, "othersrc", SYMBOL, "1m", intrabar, asset_class="equities"
    )

    route = job_trials.route_window_config(
        _request(modeling_resolution="1m"), strategy=STRATEGY_FILE
    )

    assert (route.route, route.reason) == ("legacy", "data_shape")


def test_manifest_hash_cache_follows_the_manifest_file(
    store_root: Path,
) -> None:
    first = job_trials._manifest_sha(store_root, SOURCE)
    assert first == rjob.manifest_sha256(store_root, SOURCE)

    ohlcv_store.write_frame(
        store_root,
        SOURCE,
        "SECOND",
        "1h",
        _deterministic_two_sided_ohlcv(200),
        asset_class="equities",
    )

    second = job_trials._manifest_sha(store_root, SOURCE)
    assert second == rjob.manifest_sha256(store_root, SOURCE)
    assert second != first


def test_ledger_logs_each_fallback_reason_once(
    store_root: Path, caplog: pytest.LogCaptureFixture
) -> None:
    ledger = job_trials.RoutingLedger()
    with caplog.at_level("WARNING", logger="runner.job_trials"):
        for _ in range(3):
            job_trials.route_window_config(
                _request(data_source="elsewhere"), strategy=STRATEGY_FILE, ledger=ledger
            )

    assert ledger.as_payload()["fallback_reasons"] == {"engine_knob_not_in_spec": 3}
    assert sum("legacy engine-config path" in r.getMessage() for r in caplog.records) == 1


# ─── Field coverage: every EngineRunRequest field is carried or forces a fallback ──
#
# ``route_window_config`` rebuilds the engine config from a hand-written spec,
# so a request field the spec payload forgets is silently dropped on the routed
# path while the legacy path keeps it. Both tests below fail on such a drop;
# the inventory additionally fails when a NEW ``EngineRunRequest`` field has no
# entry here, so whoever adds a knob must decide how a window run carries it.

#: field -> overrides that set it to a NON-default value, for fields the spec
#: carries: the routed config must equal the legacy config built from the
#: same request.
_CARRIED_FIELDS: dict[str, dict[str, Any]] = {
    # The only name the legacy builder resolves for the native engine; the
    # routing engine gate (``engine_not_expressible``) is pinned separately.
    "engine_name": {"engine_name": "native"},
    "symbols": {"symbols": (SYMBOL,)},  # the store holds one symbol; every case uses it
    "timeframe": {"timeframe": "1h"},  # likewise one timeframe in the store
    "start_date": {"start_date": "2024-01-02"},
    "end_date": {"end_date": "2024-02-20"},
    "initial_capital": {"initial_capital": 50_000.0},
    "risk_per_trade_pct": {"risk_per_trade_pct": 0.02},
    "max_position_exposure_pct": {"max_position_exposure_pct": 0.5},
    "max_leverage": {"max_leverage": 2.0},
    "modeling_resolution": {"modeling_resolution": "main_timeframe"},
    "signal_exit_fill": {"signal_exit_fill": "close"},
    "warmup_start": {"warmup_start": "2023-12-15"},
    "data_dir": {"data_dir": "<store_root>"},
    "parameters": {"parameters": {**BASE_PARAMETERS, "fast_length": 7}},
    "rules": {"rules": {"loss_breaker": {"daily_loss_fraction": 0.05}}},
    # The risk/exit guards ``JobSpec`` carries: ``_route`` puts them in the
    # window spec payload (#556), so each reaches the routed config.
    "allow_fallback_stop": {"allow_fallback_stop": False},
    "reject_missing_stop": {"reject_missing_stop": True},
    "require_explicit_column_roles": {"require_explicit_column_roles": True},
    "fixed_risk_max_total_exposure": {"fixed_risk_max_total_exposure": 0.5},
    "fixed_risk_max_positions": {"fixed_risk_max_positions": 2},
    "keep_indicators": {"keep_indicators": True},
}
#: field -> (overrides, reason) for fields the spec cannot carry: the window
#: run must stay on the legacy path, marked with ``reason``.
_FALLBACK_FIELDS: dict[str, tuple[dict[str, Any], str]] = {
    "strategy_name": ({"strategy_name": "renamed"}, "request_not_canonical"),
    "data_source": ({"data_source": "elsewhere"}, "engine_knob_not_in_spec"),
}


def _resolved(overrides: dict[str, Any], store_root: Path) -> dict[str, Any]:
    return {k: (str(store_root) if v == "<store_root>" else v) for k, v in overrides.items()}


def test_every_engine_run_request_field_is_carried_or_falls_back() -> None:
    import dataclasses

    declared = {f.name for f in dataclasses.fields(EngineRunRequest)}
    classified = set(_CARRIED_FIELDS) | set(_FALLBACK_FIELDS)
    assert declared == classified, (
        "EngineRunRequest changed: decide how a window run carries "
        f"{sorted(declared - classified)} (carry it in runner.job_trials._route's "
        f"spec payload or gate it with a fallback reason); stale entries: "
        f"{sorted(classified - declared)}"
    )
    assert not set(_CARRIED_FIELDS) & set(_FALLBACK_FIELDS)


@pytest.mark.parametrize("field_name", sorted(_CARRIED_FIELDS))
def test_each_carried_request_field_reaches_the_routed_config(
    store_root: Path, field_name: str
) -> None:
    request = _request(**_resolved(_CARRIED_FIELDS[field_name], store_root))

    route = job_trials.route_window_config(request, strategy=STRATEGY_FILE)

    assert (route.route, route.reason) == (job_trials.ROUTE_JOB_SPEC, None)
    _assert_same_engine_config(route.config, build_backtest_config(request))


@pytest.mark.parametrize("field_name", sorted(_FALLBACK_FIELDS))
def test_each_uncarried_request_field_forces_a_marked_fallback(
    store_root: Path, field_name: str
) -> None:
    overrides, reason = _FALLBACK_FIELDS[field_name]
    request = _request(**overrides)

    route = job_trials.route_window_config(request, strategy=STRATEGY_FILE)

    assert (route.route, route.reason) == (job_trials.ROUTE_LEGACY, reason)
    assert _config_fields(route.config) == _config_fields(build_backtest_config(request))


def test_routed_config_equals_legacy_with_every_knob_non_default(store_root: Path) -> None:
    """All spec-carried knobs off their defaults at once, compared field by field."""
    overrides: dict[str, Any] = {}
    for name in (
        "initial_capital",
        "risk_per_trade_pct",
        "max_position_exposure_pct",
        "max_leverage",
        "signal_exit_fill",
        "warmup_start",
        "rules",
        "parameters",
        "start_date",
        "end_date",
        "allow_fallback_stop",
        "reject_missing_stop",
        "require_explicit_column_roles",
        "fixed_risk_max_total_exposure",
        "fixed_risk_max_positions",
    ):
        overrides.update(_CARRIED_FIELDS[name])
    request = _request(**overrides)

    route = job_trials.route_window_config(request, strategy=STRATEGY_FILE)
    legacy = build_backtest_config(request)

    assert (route.route, route.reason) == (job_trials.ROUTE_JOB_SPEC, None)
    routed_fields, legacy_fields = _config_fields(route.config), _config_fields(legacy)
    for name, expected in legacy_fields.items():
        assert routed_fields[name] == expected, name
    # The non-default values actually reached the engine config (a request that
    # silently normalised back to defaults would make the comparison vacuous).
    assert route.config.initial_capital == 50_000.0
    assert route.config.max_leverage == 2.0
    assert route.config.max_position_exposure_pct == 0.5
    assert route.config.warmup_start == "2023-12-15"
    assert route.config.rules is not None
    assert route.config.rules.loss_breaker is not None
    _assert_same_engine_config(route.config, legacy)


#: The risk/exit guards moved from fallback to carried (#556): one override
#: each, chosen so the guard is actually exercised by the synthetic run.
_NEWLY_CARRIED_KNOBS: dict[str, dict[str, Any]] = {
    "allow_fallback_stop": {"allow_fallback_stop": False},
    "reject_missing_stop": {"reject_missing_stop": True},
    "require_explicit_column_roles": {"require_explicit_column_roles": True},
    "fixed_risk_max_total_exposure": {"fixed_risk_max_total_exposure": 0.05},
    "fixed_risk_max_positions": {"fixed_risk_max_positions": 1},
}


#: The knobs that change this synthetic run's trades (the stop guards drop the
#: stop-less entries); the other three leave a one-symbol, in-cap run as it is,
#: so for them the differential pins "carrying the knob alters nothing".
_KNOBS_THAT_CHANGE_THE_RUN = frozenset({"allow_fallback_stop", "reject_missing_stop"})


def _engine_outcome(config: BacktestConfig) -> dict[str, Any]:
    """Run ``config`` on the native engine: its result, or the refusal it raised."""
    try:
        result = NativeAdapter().run(config, str(STRATEGY_FILE))
    except Exception as exc:  # noqa: BLE001  # except-kind: test - a refusal is part of the outcome being compared
        return {"refused": [type(exc).__name__, str(exc)]}
    result.stats = {**result.stats, **compute_stats_for_result(result)}
    return _result_fingerprint(result)


def test_the_newly_carried_knobs_cover_every_field_moved_from_fallback() -> None:
    assert set(_NEWLY_CARRIED_KNOBS) <= set(_CARRIED_FIELDS)
    assert {
        "allow_fallback_stop",
        "reject_missing_stop",
        "require_explicit_column_roles",
        "fixed_risk_max_total_exposure",
        "fixed_risk_max_positions",
    } == set(_NEWLY_CARRIED_KNOBS)


@pytest.mark.parametrize("knob", sorted(_NEWLY_CARRIED_KNOBS))
def test_a_newly_carried_knob_gives_identical_results_routed_and_legacy(
    store_root: Path, knob: str
) -> None:
    """Routing the guard through the spec changes the path, not the result.

    The same window is run twice on the native engine: from the config the
    routed (job spec) path builds and from the config the legacy builder
    builds off the same request. Trades, equity curve and stats must be equal
    — or, where the guard makes the engine refuse the run, the refusal must
    be the same one on both paths.
    """
    request = _request(**_NEWLY_CARRIED_KNOBS[knob])

    route = job_trials.route_window_config(request, strategy=STRATEGY_FILE)
    legacy = build_backtest_config(request)

    assert (route.route, route.reason) == (job_trials.ROUTE_JOB_SPEC, None)
    assert getattr(route.config, knob) == getattr(legacy, knob)
    assert getattr(route.config, knob) == _NEWLY_CARRIED_KNOBS[knob][knob]
    routed_outcome = _engine_outcome(route.config)
    assert routed_outcome == _engine_outcome(legacy)
    if knob in _KNOBS_THAT_CHANGE_THE_RUN:
        # The guard really bites on this window, so the equality above is not
        # two runs that never touched the knob.
        assert routed_outcome != _engine_outcome(build_backtest_config(_request()))


def test_the_baseline_window_trades_so_the_differential_is_not_vacuous(
    store_root: Path,
) -> None:
    outcome = _engine_outcome(build_backtest_config(_request()))

    assert "refused" not in outcome
    assert outcome["trades"]


@pytest.mark.parametrize(
    "overrides",
    [
        {"symbols": ("parity",)},
        {"start_date": "2024-01-02T09:15:00Z"},
    ],
)
def test_non_canonical_spelling_keeps_the_legacy_config(
    store_root: Path, overrides: dict[str, Any]
) -> None:
    """The spec canonicalises symbol/timeframe/bound spellings, which would make
    the routed payload differ from the legacy one; such a request stays legacy
    (marked), so routed and legacy payloads never differ by spelling."""
    request = _request(**overrides)

    route = job_trials.route_window_config(request, strategy=STRATEGY_FILE)

    assert route.reason == "request_not_canonical"
    assert _config_fields(route.config) == _config_fields(build_backtest_config(request))


def test_alias_timeframe_is_refused_by_the_legacy_builder_not_rescued(
    store_root: Path,
) -> None:
    """``BacktestConfig`` refuses ``H1``; the spec would have rewritten it to
    ``1h`` and run. Routing must not accept what the legacy path refuses."""
    request = _request(timeframe="H1")
    with pytest.raises(ValueError, match="timeframe"):
        job_trials.route_window_config(request, strategy=STRATEGY_FILE)


# ─── Fault visibility: a code bug is never relabelled silently ───────────────


def test_unexpected_store_error_is_logged_with_its_traceback(
    store_root: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def boom(*args: Any, **kwargs: Any) -> bool:
        raise TypeError("pin logic bug")

    monkeypatch.setattr(job_trials, "_pinned_matches_legacy", boom)
    ledger = job_trials.RoutingLedger()
    with caplog.at_level("WARNING", logger="runner.job_trials"):
        route = job_trials.route_window_config(
            _request(), strategy=STRATEGY_FILE, ledger=ledger
        )

    assert (route.route, route.reason) == ("legacy", "store_fault")
    errors = [r for r in caplog.records if r.levelname == "ERROR"]
    assert len(errors) == 1
    assert errors[0].exc_info is not None
    assert errors[0].exc_info[0] is TypeError


def test_a_code_bug_after_an_expected_fault_of_the_same_reason_is_still_logged(
    store_root: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The once-per-reason de-duplication must not swallow a later bug."""
    faults = iter([OSError("store locked"), TypeError("pin logic bug")])

    def flaky(*args: Any, **kwargs: Any) -> bool:
        raise next(faults)

    monkeypatch.setattr(job_trials, "_pinned_matches_legacy", flaky)
    ledger = job_trials.RoutingLedger()
    with caplog.at_level("WARNING", logger="runner.job_trials"):
        for _ in range(2):
            job_trials.route_window_config(
                _request(), strategy=STRATEGY_FILE, ledger=ledger
            )

    assert ledger.as_payload()["fallback_reasons"] == {"store_fault": 2}
    errors = [r for r in caplog.records if r.levelname == "ERROR"]
    assert len(errors) == 1
    assert errors[0].exc_info is not None
    assert errors[0].exc_info[0] is TypeError


def test_expected_store_fault_is_marked_without_an_error_log(
    store_root: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A manifest the spec cannot read is a data fault, not a code bug."""
    monkeypatch.setattr(
        job_trials,
        "_manifest_sha",
        lambda *a, **k: (_ for _ in ()).throw(rjob.JobSpecError("manifest unreadable")),
    )
    with caplog.at_level("WARNING", logger="runner.job_trials"):
        route = job_trials.route_window_config(_request(), strategy=STRATEGY_FILE)

    assert (route.route, route.reason) == ("legacy", "store_fault")
    assert not [r for r in caplog.records if r.levelname == "ERROR"]


def test_builder_error_is_logged_and_marked_spec_invalid(
    store_root: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def boom(*args: Any, **kwargs: Any) -> EngineRunRequest:
        raise ValueError("builder regression")

    monkeypatch.setattr(job_trials, "job_engine_request", boom)
    with caplog.at_level("WARNING", logger="runner.job_trials"):
        route = job_trials.route_window_config(
            _request(), strategy=STRATEGY_FILE, ledger=job_trials.RoutingLedger()
        )

    assert (route.route, route.reason) == ("legacy", "spec_invalid")
    errors = [r for r in caplog.records if r.levelname == "ERROR"]
    assert len(errors) == 1
    assert errors[0].exc_info is not None
    assert errors[0].exc_info[0] is ValueError


def test_invalid_spec_is_marked_without_an_error_log(
    store_root: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """A spec the contract refuses (naive bound) is the expected spec_invalid."""
    with caplog.at_level("WARNING", logger="runner.job_trials"):
        route = job_trials.route_window_config(
            _request(start_date="2024-01-02T09:15:00"), strategy=STRATEGY_FILE
        )

    assert route.reason == "spec_invalid"
    assert not [r for r in caplog.records if r.levelname == "ERROR"]


def test_a_resolver_value_error_is_a_config_problem_not_a_store_fault(
    store_root: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """``resolve_intrabar_timeframe`` refusing ``modeling_resolution`` is spec/config.

    ``_data_pin`` catches ``ValueError`` as a store fault because
    ``JobSpecError`` is one. The resolver reads no store, so a ``ValueError``
    from it must not be filed under ``store_fault`` in the ``job_routing``
    audit: it is the request's own ``modeling_resolution`` the spec contract
    cannot hold (``spec_invalid``), and it is an expected refusal, not a code
    bug, so nothing is logged at ERROR.
    """

    def refusing(base_timeframe: str, intrabar_resolution: str | None) -> str | None:
        raise ValueError(f"unusable modeling_resolution {intrabar_resolution!r}")

    monkeypatch.setattr(job_trials, "resolve_intrabar_timeframe", refusing)
    with caplog.at_level("WARNING", logger="runner.job_trials"):
        route = job_trials.route_window_config(_request(), strategy=STRATEGY_FILE)

    assert (route.route, route.reason) == (job_trials.ROUTE_LEGACY, "spec_invalid")
    assert not [r for r in caplog.records if r.levelname == "ERROR"]


def test_an_invalid_modeling_resolution_is_marked_spec_invalid_then_refused(
    store_root: Path,
) -> None:
    """An unknown ``modeling_resolution`` is the spec's refusal, never a store fault."""
    ledger = job_trials.RoutingLedger()

    with pytest.raises(ValueError, match="modeling_resolution"):
        job_trials.route_window_config(
            _request(modeling_resolution="bogus"),
            strategy=STRATEGY_FILE,
            ledger=ledger,
        )

    assert ledger.as_payload()["fallback_reasons"] == {"spec_invalid": 1}


def test_a_refused_legacy_build_keeps_the_routing_error_and_the_builders_cause(
    store_root: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The refusal reaches the caller with its cause, and the log keeps both errors.

    Two things used to be lost on the way out of ``route_window_config``:
    the routing error that sent the window to the legacy builder (the
    traceback of a builder regression), and the builder's own ``__cause__``
    (``raise ... from None`` cleared it).
    """
    root_cause = KeyError("registry")

    def routing_bug(*args: Any, **kwargs: Any) -> EngineRunRequest:
        raise ValueError("builder regression")

    def refusing_builder(
        request: EngineRunRequest, *, engine: EngineAdapter | None = None
    ) -> BacktestConfig:
        raise ValueError("legacy builder refused the window") from root_cause

    monkeypatch.setattr(job_trials, "job_engine_request", routing_bug)
    monkeypatch.setattr(job_trials, "build_backtest_config", refusing_builder)
    ledger = job_trials.RoutingLedger()

    with caplog.at_level("WARNING", logger="runner.job_trials"):
        with pytest.raises(ValueError, match="legacy builder refused") as caught:
            job_trials.route_window_config(
                _request(), strategy=STRATEGY_FILE, ledger=ledger
            )

    assert caught.value.__cause__ is root_cause
    assert ledger.as_payload()["fallback_reasons"] == {"spec_invalid": 1}
    logged = [
        (record.levelname, record.exc_info[1])
        for record in caplog.records
        if record.exc_info is not None
    ]
    routing_errors = [exc for level, exc in logged if level == "ERROR"]
    assert [str(exc) for exc in routing_errors] == ["builder regression"]
    refusals = [r for r in caplog.records if "legacy builder refused" in r.getMessage()]
    assert len(refusals) == 1
    assert refusals[0].exc_info is not None
    assert refusals[0].exc_info[1].__cause__ is root_cause


def test_a_refused_routed_build_is_counted_and_never_rescued(
    store_root: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The builder refusing the SPEC's request (not the legacy one) is counted.

    Both builds take the same engine and carry the same fields, so a request
    the legacy builder accepts and the spec's request refuses is a routing
    bug. The window then keeps the legacy build (``spec_invalid``, the error
    logged with its traceback) instead of leaving the study's ``job_routing``
    marker without it. If the legacy builder refuses it too, the refusal
    still propagates after being counted.
    """
    real = job_trials.build_backtest_config

    def refuses_the_spec_request(
        request: EngineRunRequest, *, engine: EngineAdapter | None = None
    ) -> BacktestConfig:
        if request.data_source:  # only the spec's request pins the source
            raise ValueError("routed build refused")
        return real(request, engine=engine)

    monkeypatch.setattr(job_trials, "build_backtest_config", refuses_the_spec_request)
    ledger = job_trials.RoutingLedger()
    with caplog.at_level("WARNING", logger="runner.job_trials"):
        route = job_trials.route_window_config(
            _request(), strategy=STRATEGY_FILE, ledger=ledger
        )

    assert (route.route, route.reason) == (job_trials.ROUTE_LEGACY, "spec_invalid")
    assert ledger.as_payload() == {
        "job_spec": 0,
        "legacy": 1,
        "fallback_reasons": {"spec_invalid": 1},
    }
    errors = [r for r in caplog.records if r.levelname == "ERROR"]
    assert len(errors) == 1
    assert errors[0].exc_info is not None
    assert str(errors[0].exc_info[1]) == "routed build refused"


# ─── The ledger is required to publish a routing payload ─────────────────────


def test_active_routing_payload_outside_a_ledger_block_fails_loudly() -> None:
    with pytest.raises(RuntimeError, match="routing_ledger"):
        job_trials.active_routing_payload()


def test_active_routing_payload_inside_a_ledger_block_reports_its_counts(
    store_root: Path,
) -> None:
    with job_trials.routing_ledger():
        job_trials.route_window_config(_request(), strategy=STRATEGY_FILE)
        job_trials.route_window_config(_request(data_source="elsewhere"), strategy=STRATEGY_FILE)
        payload = job_trials.active_routing_payload()

    assert payload == {
        "job_spec": 1,
        "legacy": 1,
        "fallback_reasons": {"engine_knob_not_in_spec": 1},
    }


# ─── _slug_for_file: the slug must resolve back to the SAME file ─────────────


def _write_strategy(root: Path, folder: str, name: str) -> Path:
    path = root / folder / f"{folder}.py"
    path.parent.mkdir(parents=True)
    path.write_text(
        f"STRATEGY_META = {{'name': {name!r}, 'version': '1.0', 'parameters': {{}}}}\n"
        "def generate_signals(df, params):\n    return df\n",
        encoding="utf-8",
    )
    return path


def test_slug_that_resolves_to_another_file_is_not_expressible(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``zzz``'s slug is also the display name of the earlier-sorting ``aaa``, so
    ``find_strategy_entry("zzz")`` returns ``aaa`` — a spec carrying that slug
    would run a different file."""
    root = tmp_path / "strategies"
    collider = _write_strategy(root, "aaa", "zzz")
    target = _write_strategy(root, "zzz", "zzz")
    monkeypatch.setattr(job_trials, "DEFAULT_STRATEGIES_DIR", root)
    job_trials._SLUG_CACHE.clear()

    assert job_trials._slug_for_file(str(target.resolve()), 1) is None
    # The colliding file is itself the first match for its own slug and the
    # display-name alias is not its slug, so it round-trips.
    assert job_trials._slug_for_file(str(collider.resolve()), 2) == "aaa"
