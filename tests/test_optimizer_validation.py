"""Optimizer/walk-forward validation regressions (Cleanup 16-D1).

Covers:

- F13/F31-adjacent AC — the optimizer must not select a no-trade trial:
  no-trade trials must score strictly below every trading trial (explicit
  validation marker instead of the previous ``0.0`` that beat honest
  negative-Sharpe trials under ``direction="maximize"``).
- F30 — risk-parity covariance must derive asset returns from MARKET DATA
  (asset co-movement), not from per-symbol trade-PnL pseudo-equity.
"""

from __future__ import annotations

from pathlib import Path

import optuna
import pandas as pd
import pytest

from runner import optimizer as optimizer_module
from runner.engines.base import BacktestConfig
from runner.optimizer import OptimizationConfig, run_optimization


def _fixed_three_way_split() -> optimizer_module.ThreeWaySplit:
    """Three-way split with every segment and gap on a fixed date, for tests
    that patch ``_split_backtest_period`` and need to know each window."""
    return optimizer_module.ThreeWaySplit(
        train={"start": "2024-01-01T00:00:00+00:00", "end": "2024-05-01T00:00:00+00:00"},
        validation={"start": "2024-06-01T00:00:00+00:00", "end": "2024-09-01T00:00:00+00:00"},
        test={"start": "2024-10-01T00:00:00+00:00", "end": "2024-12-31T00:00:00+00:00"},
        embargo_train_val={
            "start": "2024-05-01T00:00:00+00:00",
            "end": "2024-06-01T00:00:00+00:00",
        },
        embargo_val_test={
            "start": "2024-09-01T00:00:00+00:00",
            "end": "2024-10-01T00:00:00+00:00",
        },
    )

# ─── F30: covariance from market data, not trade-PnL pseudo-equity ──────────


class TestRiskParityCovarianceSource:
    def test_market_data_path_preferred_over_trade_pseudo_equity(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ):
        """Asset-price returns must win even when trade-based columns exist.

        Regression (F30): the trade-PnL pseudo-equity frame used to take
        precedence, so with >= 2 traded symbols the market-data path never
        ran — correlations measured strategy-trade overlap, not asset
        co-movement, and silently drove covariance weights + universe
        selection.
        """
        recorded: dict[str, pd.DataFrame] = {}

        def fake_selection(returns_frame, candidate_universes=None):
            recorded["returns"] = returns_frame
            return {
                "best_symbols": list(returns_frame.columns),
                "best_weights": {
                    name: 1.0 / len(returns_frame.columns)
                    for name in returns_frame.columns
                },
                "best_score": 1.0,
                "best_sharpe": 1.0,
                "best_volatility": 0.1,
                "best_diversification_ratio": 1.0,
                "best_avg_abs_correlation": 0.0,
            }

        monkeypatch.setattr(
            optimizer_module, "select_best_risk_parity_universe", fake_selection
        )
        monkeypatch.setattr(
            optimizer_module, "_asset_returns_frame_from_base_result",
            lambda result: pd.DataFrame({"PSEUDO": [0.01, -0.02], "PSEUDO2": [0.0, 0.03]}),
        )
        monkeypatch.setattr(
            optimizer_module,
            "_asset_returns_frame_from_market_data",
            lambda **kwargs: pd.DataFrame(
                {"GOLD1": [0.01, 0.02, -0.01], "GOLD2": [0.02, 0.01, 0.03]},
                index=pd.date_range("2024-01-01", periods=3, tz="UTC"),
            ),
        )
        monkeypatch.setattr(
            optimizer_module,
            "_run_native_backtest",
            lambda config, strategy_path: _empty_native_result(config),
        )

        base_result = _base_result(tmp_path)
        config = OptimizationConfig(
            base_backtest_id="bt_x",
            target_metric="sharpe_ratio",
            optimization_mode="risk_parity_covariance",
        )
        # The routing ledger is installed by ``run_optimization``'s wrapper, so
        # a direct inner-function call needs one: the risk-parity payload reads
        # ``job_routing`` back out of it.
        with optimizer_module.routing_ledger():
            optimizer_module._run_risk_parity_covariance_optimization(
                config=config,
                base_result=base_result,
                strategy_identifier="golden_sma",
                strategy_path=Path("/tmp/whatever.py"),
                strategy_slug="golden_sma",
                symbols=["GOLD1", "GOLD2"],
                candidate_universes=[],
                timeframe="1h",
                initial_capital=100_000.0,
                train_period={
                    "start": "2024-01-01T00:00:00+00:00",
                    "end": "2024-06-01T00:00:00+00:00",
                },
                test_period={
                    "start": "2024-06-01T00:00:00+00:00",
                    "end": "2024-12-31T00:00:00+00:00",
                },
                base_parameters={},
                progress_callback=None,
            )

        columns = set(recorded["returns"].columns)
        assert columns == {"GOLD1", "GOLD2"}, (
            "covariance must be computed from asset-price returns; got the "
            f"trade-PnL pseudo-equity columns {sorted(columns)}"
        )

    def test_risk_parity_payload_marks_how_its_window_run_was_built(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ):
        """The risk-parity payload carries the ``job_routing`` marker.

        Its OOS window run trades two symbols on one account, so no single-job
        spec can express it and the run must fall back MARKED
        (``symbols_not_single``): dropping the key from the payload leaves the
        audit trail with no record of how the run was built.
        Mutation-testing survivor (``runner/optimizer.py:2500``).
        """
        monkeypatch.setattr(
            optimizer_module,
            "select_best_risk_parity_universe",
            lambda returns_frame, candidate_universes=None: {
                "best_symbols": list(returns_frame.columns),
                "best_weights": {
                    name: 1.0 / len(returns_frame.columns)
                    for name in returns_frame.columns
                },
                "best_score": 1.0,
                "best_sharpe": 1.0,
                "best_volatility": 0.1,
                "best_diversification_ratio": 1.0,
                "best_avg_abs_correlation": 0.0,
            },
        )
        monkeypatch.setattr(
            optimizer_module,
            "_asset_returns_frame_from_market_data",
            lambda **kwargs: pd.DataFrame(),
        )
        monkeypatch.setattr(
            optimizer_module,
            "_asset_returns_frame_from_base_result",
            lambda result: pd.DataFrame(
                {"GOLD1": [0.01, -0.02], "GOLD2": [0.0, 0.03]}
            ),
        )
        monkeypatch.setattr(
            optimizer_module,
            "_run_native_backtest",
            lambda config, strategy_path: _empty_native_result(config),
        )
        monkeypatch.setattr(optimizer_module, "OPTIMIZATIONS_DIR", tmp_path)

        # The ledger is installed by ``run_optimization``'s wrapper, so an
        # inner-function call needs it: the payload marker is the study's
        # routing ledger, and a call without one records nothing.
        with optimizer_module.routing_ledger() as ledger:
            payload = optimizer_module._run_risk_parity_covariance_optimization(
                config=OptimizationConfig(
                    base_backtest_id="bt_x",
                    target_metric="sharpe_ratio",
                    optimization_mode="risk_parity_covariance",
                ),
                base_result=_base_result(tmp_path),
                strategy_identifier="golden_sma",
                strategy_path=Path("/tmp/whatever.py"),
                strategy_slug="golden_sma",
                symbols=["GOLD1", "GOLD2"],
                candidate_universes=[],
                timeframe="1h",
                initial_capital=100_000.0,
                train_period={
                    "start": "2024-01-01T00:00:00+00:00",
                    "end": "2024-06-01T00:00:00+00:00",
                },
                test_period={
                    "start": "2024-06-01T00:00:00+00:00",
                    "end": "2024-12-31T00:00:00+00:00",
                },
                base_parameters={},
                progress_callback=None,
            )

        assert payload["job_routing"] == ledger.as_payload()
        assert payload["job_routing"] == {
            "job_spec": 0,
            "legacy": 1,
            "fallback_reasons": {"symbols_not_single": 1},
        }


# ─── No-trade trials cannot win (AC 2) ──────────────────────────────────────


class TestNoTradeTrialsCannotWin:
    def test_no_trade_trial_scores_below_every_trading_trial(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ):
        """A trial that never trades must not beat honest negative Sharpe."""
        captured: dict[str, float] = {}

        def fake_run_native(config: BacktestConfig, strategy_path) -> object:
            return _empty_native_result(config)

        monkeypatch.setattr(optimizer_module, "_run_native_backtest", fake_run_native)
        monkeypatch.setattr(
            optimizer_module,
            "_load_base_backtest",
            lambda _id: _base_result(tmp_path),
        )
        monkeypatch.setattr(
            optimizer_module,
            "_asset_returns_frame_from_base_result",
            lambda result: pd.DataFrame(),
        )
        monkeypatch.setattr(
            optimizer_module,
            "_asset_returns_frame_from_market_data",
            lambda **kwargs: pd.DataFrame({"GOLD1": [0.01], "GOLD2": [0.02]}),
        )
        monkeypatch.setattr(
            optimizer_module, "_split_backtest_period",
            lambda *args, **kwargs: _fixed_three_way_split(),
        )
        monkeypatch.setattr(
            optimizer_module,
            "_resolve_strategy_reference",
            lambda r: ("s", Path("mock_strategy.py"), "s"),
        )
        monkeypatch.setattr(optimizer_module, "ensure_backtest_data", lambda **kwargs: None)
        monkeypatch.setattr(
            optimizer_module,
            "has_sufficient_segment_coverage",
            lambda **kwargs: True,
        )

        class FakeStudy:
            def __init__(self):
                self.trials: list = []

            def get_trials(self, deepcopy: bool = True, states=None):
                return list(self.trials)

            def optimize(self, objective, n_trials, callbacks=None, catch=None):
                class _Trial:
                    number = 0
                    state = optuna.trial.TrialState.COMPLETE
                    params = {"fast_length": 2}
                    value = None

                    def __init__(self):
                        self.user_attrs: dict = {}

                    def suggest_int(self, name, low, high, step=1):
                        return low

                    def suggest_float(self, name, low, high, **kwargs):
                        return low

                    def suggest_categorical(self, name, choices):
                        return choices[0]

                    def set_user_attr(self, key, value):
                        self.user_attrs[key] = value

                trial = _Trial()
                captured["no_trade_value"] = float(objective(trial))
                trial.value = captured["no_trade_value"]
                # Record the trial as COMPLETE (the real study would) so the
                # post-optimize completed-trials gate passes and the
                # no-trade exclusion in _best_trial_or_raise is what fires.
                self.trials.append(trial)

            @property
            def best_trial(self):
                raise AssertionError("study must never complete with only no-trade trials")

            @property
            def best_params(self):
                return {}

            @property
            def best_value(self):
                return None

        monkeypatch.setattr(optimizer_module.optuna, "create_study", lambda **kwargs: FakeStudy())

        config = OptimizationConfig(
            base_backtest_id="bt_x",
            target_metric="sharpe_ratio",
            n_trials=2,
            parameter_ranges={"fast_length": {"type": "int", "min": 2, "max": 10}},
        )
        with pytest.raises(RuntimeError, match=r"no-trade|no trades|no completed"):
            run_optimization(config, progress_callback=None)

        # Whatever the value is, it must carry the explicit no-trade penalty marker.
        assert captured["no_trade_value"] < 0, (
            "a no-trade trial must score strictly below 0 so it can never beat "
            "an honest trading trial with negative Sharpe"
        )


# ─── Shared fixture ──────────────────────────────────────────────────────────


def _empty_native_result(config: BacktestConfig):
    from shared.models import BacktestMeta, BacktestResult

    meta = BacktestMeta(
        id="trial",
        created_at="2024-01-01T00:00:00+00:00",
        engine="native",
        strategies=["s"],
        backtest_start=config.start_date,
        backtest_end=config.end_date,
        data={"symbols": list(config.symbols), "timeframes": [config.timeframe]},
        initial_capital=config.initial_capital,
    )
    return BacktestResult(meta=meta, trades=[], equity_curve=[])


def _base_result(tmp_path: Path):
    from shared.models import BacktestMeta, BacktestResult

    meta = BacktestMeta(
        id="bt_x",
        created_at="2024-01-01T00:00:00+00:00",
        engine="native",
        strategies=["golden_sma"],
        backtest_start="2024-01-01",
        backtest_end="2024-12-31",
        total_bars=100,
        data={"symbols": ["GOLD1", "GOLD2"], "timeframes": ["1h"], "data_dir": str(tmp_path)},
        initial_capital=100_000,
        risk_per_trade_pct=0.01,
        signal_exit_fill="next_open",
        parameters={"fast_length": 5, "slow_length": 20},
    )
    return BacktestResult(meta=meta, trades=[])


def _pnl_trade(trade_id: int, pnl: float):
    """One closed LONG trade whose realized pnl is ``pnl``."""
    from shared.models import Trade, TradeExit

    return Trade(
        id=trade_id,
        symbol="GOLD1",
        direction="LONG",
        entry_time="2024-02-01T00:00:00+00:00",
        entry_price=100.0,
        quantity=1.0,
        exits=[
            TradeExit(
                time="2024-02-02T00:00:00+00:00",
                price=100.0 + pnl,
                quantity=1.0,
                pnl=pnl,
            )
        ],
        pnl=pnl,
    )


def _two_point_curve(end_equity: float):
    """A readable two-point equity curve, so drawdown stays measurable."""
    from shared.models import EquityPoint

    return [
        EquityPoint(time="2024-02-01T00:00:00+00:00", equity=100_000.0),
        EquityPoint(time="2024-02-02T00:00:00+00:00", equity=end_equity),
    ]


def _native_result(config, trades, equity_curve):
    """A ``BacktestResult`` for one trial/period run."""
    from shared.models import BacktestMeta, BacktestResult

    meta = BacktestMeta(
        id="trial",
        created_at="2024-01-01T00:00:00+00:00",
        engine="native",
        strategies=["s"],
        backtest_start=config.start_date,
        backtest_end=config.end_date,
        initial_capital=config.initial_capital,
    )
    return BacktestResult(meta=meta, trades=trades, equity_curve=equity_curve)


def _install_fake_native(monkeypatch, tmp_path, run_fn, *, sampler=None) -> list:
    """Route ``run_optimization`` through ``run_fn``; returns created studies.

    Patches the engine, the base-backtest loader, the strategy reference and
    the coverage/data guards, and spies on ``optuna.create_study`` so tests
    can inspect the finished trials. ``sampler`` (e.g. a GridSampler over the
    trial parameters) is injected into the study when given.
    """
    studies: list = []
    real_create_study = optimizer_module.optuna.create_study

    def spy_create_study(**kwargs):
        if sampler is not None:
            kwargs["sampler"] = sampler
        study = real_create_study(**kwargs)
        studies.append(study)
        return study

    monkeypatch.setattr(optimizer_module.optuna, "create_study", spy_create_study)
    monkeypatch.setattr(optimizer_module, "_run_native_backtest", run_fn)
    monkeypatch.setattr(
        optimizer_module, "_load_base_backtest", lambda _id: _base_result(tmp_path)
    )
    monkeypatch.setattr(
        optimizer_module,
        "_resolve_strategy_reference",
        lambda r: ("s", Path("mock_strategy.py"), "s"),
    )
    monkeypatch.setattr(optimizer_module, "ensure_backtest_data", lambda **kwargs: None)
    monkeypatch.setattr(
        optimizer_module, "has_sufficient_segment_coverage", lambda **kwargs: True
    )
    return studies


def _run_two_window_study(
    monkeypatch,
    tmp_path,
    run_fn,
    *,
    risk_adjust_objective: bool = True,
    fixed_three_way: bool = False,
):
    """Run a 2-trial grid over ``window`` in {2, 3} through ``run_fn``.

    Returns ``(payload, trials_by_window)``. With ``fixed_three_way`` the
    split is pinned to ``_fixed_three_way_split`` so tests can target the
    validation segment by date.
    """
    if fixed_three_way:
        monkeypatch.setattr(
            optimizer_module,
            "_split_backtest_period",
            lambda *args, **kwargs: _fixed_three_way_split(),
        )
    studies = _install_fake_native(
        monkeypatch,
        tmp_path,
        run_fn,
        sampler=optuna.samplers.GridSampler({"window": [2, 3]}),
    )
    config = OptimizationConfig(
        base_backtest_id="bt_x",
        target_metric="total_pnl",
        n_trials=2,
        parameter_ranges={"window": {"type": "int", "min": 2, "max": 3, "step": 1}},
        risk_adjust_objective=risk_adjust_objective,
    )
    payload = run_optimization(config, progress_callback=None)
    (study,) = studies
    trials = {trial.params.get("window"): trial for trial in study.trials}
    return payload, trials


def test_runtime_config_accepts_zero_risk_sizing(tmp_path: Path):
    result = _base_result(tmp_path)
    result.meta.risk_per_trade_pct = 0.0

    runtime = optimizer_module._runtime_config_from_base_result(result)

    assert runtime["risk_per_trade_pct"] == 0.0


def test_runtime_config_rejects_risk_above_one(tmp_path: Path):
    result = _base_result(tmp_path)
    result.meta.risk_per_trade_pct = 1.5

    with pytest.raises(ValueError, match="between 0 and 1"):
        optimizer_module._runtime_config_from_base_result(result)


def test_runtime_config_round_trips_a_configured_rule(tmp_path: Path):
    # #431: the runtime snapshot is what every trial and the OOS holdout
    # are rebuilt from, so a base that ran under ``rules.loss_breaker``
    # must carry the rule into the trials. Without it the optimizer's
    # target metric and promotion decision are computed on a rule-FREE
    # run while the base artifact advertised the rule — the only trace
    # being that ``loss_breaker_trips`` never appears in the trial stats.
    # ``rules_config`` — the configured rule set published verbatim — is
    # the authoritative source.
    result = _base_result(tmp_path)
    result.meta.data["rules_config"] = {
        "loss_breaker": {
            "enabled": True,
            "daily_loss_fraction": 0.05,
            "max_drawdown_fraction": 0.2,
            "flatten_on_trip": False,
        }
    }

    runtime = optimizer_module._runtime_config_from_base_result(result)

    assert runtime["rules"] == {
        "loss_breaker": {
            "enabled": True,
            "daily_loss_fraction": 0.05,
            "max_drawdown_fraction": 0.2,
            "flatten_on_trip": False,
        }
    }


def test_runtime_config_round_trips_a_legacy_resolved_rules_meta(tmp_path: Path):
    # An artifact published BEFORE ``rules_config`` existed carries only the
    # resolved per-symbol grids, provenance keys included. Reading that back
    # is the legacy fallback, and it must keep each rule model's own fields
    # or ``build_backtest_config`` raises for every trial — the B2 crash
    # again, this time on an old base artifact rather than a fresh one.
    from runner.run_request import EngineRunRequest, build_backtest_config

    result = _base_result(tmp_path)
    result.meta.data["rules"] = {
        "broker_volume": {
            "GOLD1": {
                "mode": "refuse",
                "min_volume": 0.01,
                "volume_step": 0.01,
                "sources": {
                    "min_volume": "spec",
                    "volume_step": "param:min_lot",
                },
                "pct_min_volume": 0.001,
                "pct_volume_step": 0.0001,
                "unit_ambiguous": True,
            }
        },
        "loss_breaker": {
            "GOLD1": {
                "enabled": True,
                "daily_loss_fraction": 0.05,
                "max_drawdown_fraction": 0.2,
                "flatten_on_trip": False,
            }
        },
    }

    runtime = optimizer_module._runtime_config_from_base_result(result)

    assert runtime["rules"] == {
        "broker_volume": {
            "mode": "refuse",
            "min_volume": 0.01,
            "volume_step": 0.01,
        },
        "loss_breaker": {
            "enabled": True,
            "daily_loss_fraction": 0.05,
            "max_drawdown_fraction": 0.2,
            "flatten_on_trip": False,
        },
    }
    config = build_backtest_config(
        EngineRunRequest(
            engine_name="native",
            strategy_name="s",
            symbols=("GOLD1",),
            timeframe="1h",
            start_date="2024-01-01",
            end_date="2024-12-31",
            rules=runtime["rules"],
        )
    )
    assert config.rules is not None
    assert config.rules.broker_volume is not None
    assert config.rules.broker_volume.min_volume == pytest.approx(0.01)
    assert config.rules.loss_breaker is not None
    assert config.rules.loss_breaker.daily_loss_fraction == pytest.approx(0.05)
    # ``rules_config`` still wins over the legacy grids when both are present.
    result.meta.data["rules_config"] = {
        "broker_volume": {"mode": "round_up", "min_volume": 0.02}
    }
    assert optimizer_module._runtime_config_from_base_result(result)["rules"] == {
        "broker_volume": {"mode": "round_up", "min_volume": 0.02}
    }


def test_runtime_config_round_trips_a_broker_volume_rule(tmp_path: Path):
    # Regression: the resolved ``rules`` meta a ruled run publishes for
    # ``broker_volume`` carries provenance keys (``sources`` …) that
    # ``BrokerVolumeRule`` forbids — round-tripping THAT crashed every
    # trial in ``build_backtest_config``. ``rules_config`` carries the
    # configured rule verbatim, so the runtime validates.
    from runner.run_request import EngineRunRequest, build_backtest_config

    result = _base_result(tmp_path)
    result.meta.data["rules_config"] = {
        "broker_volume": {
            "mode": "refuse",
            "min_volume": 0.01,
            "volume_step": 0.01,
        }
    }
    # The resolved per-symbol grid a real ruled run also publishes —
    # with the provenance keys that must NOT leak into the runtime.
    result.meta.data["rules"] = {
        "broker_volume": {
            "GOLD1": {
                "mode": "refuse",
                "min_volume": 0.01,
                "volume_step": 0.01,
                "sources": {"min_volume": "param:min_lot"},
            }
        }
    }

    runtime = optimizer_module._runtime_config_from_base_result(result)

    assert runtime["rules"] == {
        "broker_volume": {
            "mode": "refuse",
            "min_volume": 0.01,
            "volume_step": 0.01,
        }
    }
    config = build_backtest_config(
        EngineRunRequest(
            engine_name="native",
            strategy_name="s",
            symbols=("GOLD1",),
            timeframe="1h",
            start_date="2024-01-01",
            end_date="2024-12-31",
            rules=runtime["rules"],
        )
    )
    assert config.rules is not None
    assert config.rules.broker_volume is not None
    assert config.rules.broker_volume.min_volume == pytest.approx(0.01)


def test_runtime_config_round_trips_combined_rules_into_a_trial_request(
    tmp_path: Path,
):
    # A base ruled with BOTH rules must round-trip both — and a trial
    # ``EngineRunRequest`` splatted with the whole runtime snapshot must
    # validate through ``build_backtest_config`` exactly like the
    # optimizer's cell runner builds it.
    from runner.run_request import EngineRunRequest, build_backtest_config

    result = _base_result(tmp_path)
    result.meta.data["rules_config"] = {
        "broker_volume": {"mode": "round_up", "min_volume": 0.01},
        "loss_breaker": {
            "daily_loss_fraction": 0.07,
            "flatten_on_trip": True,
        },
    }

    runtime = optimizer_module._runtime_config_from_base_result(result)

    assert runtime["rules"] == {
        "broker_volume": {"mode": "round_up", "min_volume": 0.01},
        "loss_breaker": {
            "daily_loss_fraction": 0.07,
            "flatten_on_trip": True,
        },
    }
    request = EngineRunRequest(
        engine_name="native",
        strategy_name="s",
        symbols=("GOLD1",),
        timeframe="1h",
        start_date="2024-01-01",
        end_date="2024-12-31",
        initial_capital=100_000.0,
        parameters={},
        **dict(runtime),
    )
    config = build_backtest_config(request)
    assert config.rules is not None
    assert config.rules.broker_volume is not None
    assert config.rules.broker_volume.mode == "round_up"
    assert config.rules.loss_breaker is not None
    assert config.rules.loss_breaker.daily_loss_fraction == pytest.approx(0.07)
    assert config.rules.loss_breaker.flatten_on_trip is True


def test_runtime_config_refuses_a_multi_symbol_legacy_rules_meta(tmp_path: Path):
    # Regression: the legacy fallback re-reads ONE symbol's resolved grid as
    # the configured rule. On a multi-symbol legacy artifact that is a guess
    # — each symbol's grid is resolved from its own instrument spec — so the
    # snapshot must refuse instead of sizing every symbol under whichever
    # entry the dict happened to yield first.
    result = _base_result(tmp_path)
    result.meta.data["rules"] = {
        "broker_volume": {
            "GOLD1": {"mode": "refuse", "min_volume": 0.01, "volume_step": 0.01},
            "GOLD2": {"mode": "refuse", "min_volume": 0.5, "volume_step": 0.1},
        }
    }
    with pytest.raises(ValueError, match="broker_volume"):
        optimizer_module._runtime_config_from_base_result(result)


def test_runtime_config_leaves_rules_unset_for_a_rule_free_base(tmp_path: Path):
    # The snapshot must stay byte-identical for a rule-free base: no
    # ``rules`` key at all — ``EngineRunRequest.rules`` defaults to
    # ``None``, so an explicit ``None`` would only add a key a rule-free
    # run never published.
    result = _base_result(tmp_path)

    runtime = optimizer_module._runtime_config_from_base_result(result)

    assert "rules" not in runtime


# ─── Mutation hardening: penalty margin + empty-study guard ─────────────────


class TestPenaltyMarginAndEmptyStudy:
    def test_penalty_is_strictly_below_worst_trading_trial(self):
        """The penalty must sit BELOW the worst trading value with margin.

        Kills the mutants that place the penalty above the worst trading
        trial (which would let a no-trade trial beat honest negative-Sharpe
        trials again) or that shrink the margin to zero.
        """
        values = [-3.0, -1.0, 0.5, 2.0]
        penalty = optimizer_module._no_trade_penalty_value(values)
        assert penalty < min(values), "penalty must be below the WORST trading value"
        assert penalty <= min(values) - 0.5, "penalty must keep a safety margin"

    def test_first_trial_penalty_is_a_large_negative_constant(self):
        assert optimizer_module._no_trade_penalty_value([]) == optimizer_module._NO_TRADE_PENALTY
        assert optimizer_module._NO_TRADE_PENALTY < -1e6, (
            "the seed penalty must be far below any plausible metric value"
        )

    def test_empty_study_raises_rather_than_selecting_failed_trials(self, tmp_path, monkeypatch):
        """A study with zero completed trials must fail loudly.

        Kills the mutant that bypasses the completed-trials guard and would
        select parameters from FAILED trials (whose params are meaningless).
        """
        import optuna

        study = optuna.create_study(direction="maximize")
        # One FAILED trial only (no completed trials).
        trial = study.ask()
        study.tell(trial, state=optuna.trial.TrialState.FAIL)

        with pytest.raises(RuntimeError, match="no completed trials"):
            optimizer_module._best_trial_or_raise(study)


class TestBestTrialExcludesNoTrade:
    """CodeRabbit round: best-trial selection must skip penalized trials."""

    def _study_with_trials(self, monkeypatch, completed_values_and_penalties):
        import optuna

        study = optuna.create_study(direction="maximize")
        for value, penalized in completed_values_and_penalties:
            trial = study.ask()
            trial.suggest_float("x", 0.0, 1.0)
            if penalized:
                trial.set_user_attr("penalty_applied", True)
            study.tell(trial, value)
        return study

    def test_all_no_trade_trials_raise_instead_of_returning_penalized_best(self):
        """A study of only no-trade trials must fail loudly, not select one.

        Kills the CodeRabbit major: previously the best-trial selection
        ignored the penalty marker, so a study that never traded handed its
        (penalized) parameter set back as the winner with a fabricated
        best_value of −1e9.
        """
        study = self._study_with_trials(
            None, [(-1e9, True), (-1e9, True)]
        )
        with pytest.raises(RuntimeError, match="no-trade"):
            optimizer_module._best_trial_or_raise(study)

    def test_best_trial_is_best_trading_trial_not_global_best(self):
        """With a penalized trial scoring highest, the best TRADING one wins.

        Only possible through a resumed/foreign study where a penalized trial
        holds a high value; the selection must still skip it.
        """
        study = self._study_with_trials(
            None, [(5.0, True), (0.5, False), (0.1, False)]
        )
        best = optimizer_module._best_trial_or_raise(study)
        assert best.value == pytest.approx(0.5)


# ─── #82: per-metric study direction (p_value minimizes) ─────────────────────


class TestMetricDirection:
    """The study direction must match metric semantics (#82).

    ``p_value`` is a significance p-value: smaller = more significant.
    Maximizing it selected the most INSIGNIFICANT trials; the frontend
    already treats it as lower-is-favorable.
    """

    def test_study_direction_matches_metric_semantics(self):
        assert optimizer_module._study_direction("p_value") == "minimize"
        assert optimizer_module._study_direction("sharpe_ratio") == "maximize"
        assert optimizer_module._study_direction("sharpe") == "maximize"
        assert optimizer_module._study_direction("total_pnl") == "maximize"
        assert optimizer_module._study_direction("net_profit") == "maximize"

    def test_unknown_metric_fails_loudly(self):
        with pytest.raises(ValueError, match="Unknown target metric"):
            optimizer_module._study_direction("not_a_metric")

    def test_run_optimization_creates_minimize_study_for_p_value(self, monkeypatch, tmp_path):
        """The created study's direction must follow the metric (#82)."""
        captured: dict[str, str] = {}

        real_create_study = optimizer_module.optuna.create_study

        def spy_create_study(**kwargs):
            captured["direction"] = kwargs.get("direction", "")
            return real_create_study(**kwargs)

        monkeypatch.setattr(optimizer_module.optuna, "create_study", spy_create_study)
        monkeypatch.setattr(
            optimizer_module, "_run_native_backtest", lambda *a, **k: _empty_native_result(a[0])
        )
        monkeypatch.setattr(
            optimizer_module,
            "_load_base_backtest",
            lambda _id: _base_result(tmp_path),
        )
        monkeypatch.setattr(
            optimizer_module,
            "_asset_returns_frame_from_base_result",
            lambda result: pd.DataFrame(),
        )
        monkeypatch.setattr(
            optimizer_module,
            "_asset_returns_frame_from_market_data",
            lambda **kwargs: pd.DataFrame({"GOLD1": [0.01], "GOLD2": [0.02]}),
        )
        monkeypatch.setattr(
            optimizer_module,
            "_split_backtest_period",
            lambda *args, **kwargs: _fixed_three_way_split(),
        )
        monkeypatch.setattr(
            optimizer_module,
            "_resolve_strategy_reference",
            lambda r: ("s", Path("mock_strategy.py"), "s"),
        )
        monkeypatch.setattr(optimizer_module, "ensure_backtest_data", lambda **kwargs: None)
        monkeypatch.setattr(
            optimizer_module,
            "has_sufficient_segment_coverage",
            lambda **kwargs: True,
        )

        config = OptimizationConfig(
            base_backtest_id="bt_x",
            target_metric="p_value",
            n_trials=1,
            parameter_ranges={"fast_length": {"type": "int", "min": 2, "max": 10}},
        )
        with pytest.raises(RuntimeError):
            run_optimization(config, progress_callback=None)

        assert captured["direction"] == "minimize"

    def test_minimize_direction_selects_lowest_trading_trial(self):
        """A minimize-study's best trading trial is the MINIMUM (#82)."""
        study = self._minimize_study_with_trials([(0.5, False), (0.01, False), (0.2, True)])
        best = optimizer_module._best_trial_or_raise(study, direction="minimize")
        assert best.value == pytest.approx(0.01)

    @staticmethod
    def _minimize_study_with_trials(completed_values_and_penalties):
        import optuna

        study = optuna.create_study(direction="minimize")
        for value, penalized in completed_values_and_penalties:
            trial = study.ask()
            trial.suggest_float("x", 0.0, 1.0)
            if penalized:
                trial.set_user_attr("penalty_applied", True)
            study.tell(trial, value)
        return study

    def test_no_trade_penalty_is_a_ceiling_for_minimize(self):
        """For minimize-metrics the no-trade penalty must sit ABOVE every
        plausible value (p-values live in [0, 1]), not below."""
        penalty = optimizer_module._no_trade_penalty_value([0.4, 0.6], direction="minimize")
        assert penalty == pytest.approx(1.6)
        assert optimizer_module._no_trade_penalty_value([], direction="minimize") == pytest.approx(
            optimizer_module._NO_TRADE_PENALTY_MAXIMIZE_METRICS
        )

    def test_top_trials_rank_lowest_first_for_minimize(self):
        """The top-trials payload lists a minimize-study's BEST (lowest) first."""
        import optuna

        study = optuna.create_study(direction="minimize")
        for value in (0.5, 0.01, 0.2):
            trial = study.ask()
            trial.suggest_float("x", 0.0, 1.0)
            study.tell(trial, value)
        payload = optimizer_module._top_trials_payload(study.trials, limit=10, direction="minimize")
        values = [trial["value"] for trial in payload]
        assert values == sorted(values)
        assert values[0] == pytest.approx(0.01)

    def test_top_trials_is_capped_at_the_limit(self):
        """The payload carries at most `limit` trials, the best of the study.

        The cap is `[:limit]`, not `[:limit + 1]`: an over-long payload published
        one trial more than the configured limit.
        """
        import optuna

        study = optuna.create_study(direction="minimize")
        for value in (0.5, 0.42, 0.01, 0.9, 0.13, 0.77, 0.05, 0.66, 0.31, 0.24, 0.88, 0.19):
            trial = study.ask()
            trial.suggest_float("x", 0.0, 1.0)
            study.tell(trial, value)
        payload = optimizer_module._top_trials_payload(study.trials, limit=10, direction="minimize")

        assert len(payload) == 10
        assert [trial["value"] for trial in payload] == sorted(
            [0.5, 0.42, 0.01, 0.9, 0.13, 0.77, 0.05, 0.66, 0.31, 0.24, 0.88, 0.19]
        )[:10]


class TestRiskAdjustedObjectiveWiring:
    """C3: the objective return carries the haircut, not the raw metric."""

    def test_sparse_trial_returns_adjusted_value(self, monkeypatch, tmp_path):
        def fake_run_native(config, strategy_path):
            return _native_result(
                config,
                [_pnl_trade(i, 100.0) for i in (1, 2, 3)],
                # A flat curve keeps max_drawdown_pct measurable (0.0) so the
                # sparsity haircut is the only factor under test (#286: an
                # absent curve leaves drawdown undefined and scores 0).
                _two_point_curve(100_000.0),
            )

        studies = _install_fake_native(monkeypatch, tmp_path, fake_run_native)

        config = OptimizationConfig(
            base_backtest_id="bt_x",
            target_metric="total_pnl",
            n_trials=1,
            parameter_ranges={"fast_length": {"type": "int", "min": 2, "max": 2}},
        )
        run_optimization(config, progress_callback=None)

        (study,) = studies
        (trial,) = study.trials
        # Raw total_pnl is 300 over 3 trades: the sparsity haircut (3/30)
        # must reach the returned value and the recorded attrs.
        assert trial.value == pytest.approx(30.0)
        assert trial.user_attrs["penalty_terms"]["sparsity_factor"] == pytest.approx(0.1)
        assert trial.user_attrs["metric_value"] == pytest.approx(30.0)

    def test_unmeasurable_drawdown_trial_loses_to_measured_loser(self, monkeypatch, tmp_path):
        """#320: an unmeasurable drawdown makes a trial unrankable.

        Regression: the worst-case drawdown haircut scored such a run 0.0,
        which outranked every measured losing trial in both the objective
        ranking and the validation selection. It must take the same penalty
        path as an undefined objective (#132).
        """

        def fake_run_native(config, strategy_path):
            if config.parameters.get("window") == 2:
                # Corrupt artifact: trades exist and total_pnl is positive,
                # but there is no equity curve, so max_drawdown_pct is
                # undefined while the target metric stays measurable.
                return _native_result(
                    config,
                    [_pnl_trade(i, 100.0) for i in (1, 2, 3)],
                    [],
                )
            # Measured loser: negative pnl on a readable two-point curve.
            return _native_result(
                config,
                [_pnl_trade(i, -10.0) for i in (1, 2, 3)],
                _two_point_curve(99_000.0),
            )

        payload, trials = _run_two_window_study(
            monkeypatch, tmp_path, fake_run_native
        )
        corrupt = trials[2]
        loser = trials[3]

        # Objective path: the corrupt run takes the penalty, not a 0.0 score
        # that would outrank the measured -30 total_pnl loser.
        assert corrupt.user_attrs["penalty_applied"] is True
        assert corrupt.value < loser.value

        # Validation path: only the measured loser is selectable, so it is
        # the fixed winner even though the corrupt run "won" on raw pnl.
        selection = payload["three_way"]["selection"]
        assert selection["winner_trial_number"] == loser.number
        unselectable = {
            row["trial_number"]: row["reason"] for row in selection["unselectable_trials"]
        }
        assert corrupt.number in unselectable
        assert "penalty" in unselectable[corrupt.number]

    def test_unmeasurable_validation_drawdown_is_unselectable(
        self, monkeypatch, tmp_path
    ):
        """#320: pin the validation-side guard on its own.

        Both trials measure drawdown on train; only ``window == 2`` loses
        its equity curve on validation, so ``max_drawdown_pct`` is undefined
        out of sample while ``total_pnl`` stays measurable. The trial must
        be unselectable with ``"validation: max_drawdown_pct undefined"``
        and lose to the measured validation loser. Counter-case:
        ``risk_adjust_objective=False`` leaves the same run selectable.
        """

        def fake_run_native(config, strategy_path):
            # _fixed_three_way_split windows: train 2024-01..05, validation
            # 2024-06..09, test 2024-10..12.
            on_validation = str(config.start_date).startswith("2024-06")
            if config.parameters.get("window") == 2:
                if on_validation:
                    # Measured on train, corrupt on validation: trades and
                    # a positive total_pnl, but no equity curve, so
                    # max_drawdown_pct is undefined while the target metric
                    # stays measurable.
                    return _native_result(
                        config,
                        [_pnl_trade(i, 100.0) for i in (1, 2, 3)],
                        [],
                    )
                return _native_result(
                    config,
                    [_pnl_trade(i, 100.0) for i in (1, 2, 3)],
                    _two_point_curve(100_000.0),
                )
            # window == 3: the measured loser on every segment.
            return _native_result(
                config,
                [_pnl_trade(i, -10.0) for i in (1, 2, 3)],
                _two_point_curve(99_000.0),
            )

        payload, trials = _run_two_window_study(
            monkeypatch, tmp_path, fake_run_native, fixed_three_way=True
        )
        corrupt = trials[2]
        loser = trials[3]

        # The train side stays clean: the corrupt-on-validation trial was
        # NOT penalized - its train stats are fully measured.
        assert not corrupt.user_attrs.get("penalty_applied")

        selection = payload["three_way"]["selection"]
        assert selection["winner_trial_number"] == loser.number
        unselectable = {
            row["trial_number"]: row["reason"] for row in selection["unselectable_trials"]
        }
        assert (
            unselectable[corrupt.number] == "validation: max_drawdown_pct undefined"
        )

        # Counter-case: with the risk-adjusted objective off, the same
        # validation run is selectable and wins on raw total_pnl.
        payload_off, trials_off = _run_two_window_study(
            monkeypatch,
            tmp_path,
            fake_run_native,
            risk_adjust_objective=False,
            fixed_three_way=True,
        )
        off_selection = payload_off["three_way"]["selection"]
        off_winner = next(
            t for t in trials_off.values() if t.number == off_selection["winner_trial_number"]
        )
        assert off_winner.params["window"] == 2


# ─── embargo is applied to the windows that actually run ────────────────────


def test_split_period_applies_an_embargo_gap_between_every_pair():
    """The embargo must move the real segment starts, not only be reported."""
    import pandas as pd

    import runner.optimizer as opt

    split = opt._split_backtest_period(
        "2024-01-01T00:00:00+00:00",
        "2024-01-21T00:00:00+00:00",
        0.6,
        validation_split_pct=0.2,
        test_split_pct=0.2,
        embargo_days=0,
        embargo_pct=0.05,
    )
    train_to_validation = pd.Timestamp(split.validation["start"]) - pd.Timestamp(
        split.train["end"]
    )
    validation_to_test = pd.Timestamp(split.test["start"]) - pd.Timestamp(
        split.validation["end"]
    )
    # 20-day window, 5% embargo => a day of dead time before each of the two
    # later segments. Asserted as an interval: the percentage is applied in
    # floating point, so the exact nanosecond is not a contract.
    for gap in (train_to_validation, validation_to_test):
        assert pd.Timedelta(hours=23) < gap <= pd.Timedelta(days=1, seconds=1)


def test_split_period_without_embargo_stays_contiguous():
    import pandas as pd

    import runner.optimizer as opt

    split = opt._split_backtest_period(
        "2024-01-01T00:00:00+00:00",
        "2024-01-11T00:00:00+00:00",
        0.6,
        validation_split_pct=0.2,
        test_split_pct=0.2,
        embargo_days=0,
    )
    # No embargo requested: segments still never touch. The date filter is
    # inclusive on both ends, so a shared boundary would trade one bar twice.
    gap = pd.Timedelta(microseconds=1)
    assert pd.Timestamp(split.validation["start"]) == pd.Timestamp(split.train["end"]) + gap
    assert pd.Timestamp(split.test["start"]) == pd.Timestamp(split.validation["end"]) + gap


def test_split_period_rejects_an_embargo_that_eats_a_segment():
    import runner.optimizer as opt

    with pytest.raises(ValueError, match="train segment would be empty"):
        opt._split_backtest_period(
            "2024-01-01T00:00:00+00:00",
            "2024-01-11T00:00:00+00:00",
            0.4,
            validation_split_pct=0.2,
            test_split_pct=0.4,
            embargo_days=0,
            embargo_pct=0.5,
        )


def test_split_period_rejects_a_negative_embargo():
    import runner.optimizer as opt

    with pytest.raises(ValueError, match="must not be negative"):
        opt._split_backtest_period(
            "2024-01-01T00:00:00+00:00",
            "2024-01-11T00:00:00+00:00",
            0.6,
            embargo_pct=-0.1,
        )


def test_reported_split_geometry_matches_the_applied_split():
    """The diagnostics must describe the windows that actually ran.

    Previously the embargo was applied only in the report, so the payload
    described a dead gap that the optimizer never used. Now the report carries
    all three segments and both gaps that ran (#164).
    """
    from types import SimpleNamespace

    import pandas as pd

    import runner.optimizer as opt

    config = opt.OptimizationConfig(
        base_backtest_id="bt_x",
        target_metric="sharpe_ratio",
        n_trials=2,
        train_split_pct=0.6,
        embargo_pct=0.1,
        walk_forward_splits=2,
        parameter_ranges={"window": {"type": "int", "min": 2, "max": 3}},
    )
    split = opt._split_backtest_period(
        "2024-01-01T00:00:00+00:00",
        "2024-07-01T00:00:00+00:00",
        train_split_pct=config.train_split_pct,
        validation_split_pct=config.validation_split_pct,
        test_split_pct=config.test_split_pct,
        embargo_pct=config.embargo_pct,
    )
    payload = opt._build_diagnostics_payload(
        trials=[SimpleNamespace(params={"window": 2}, value=1.0)],
        config=config,
        train_period=split.train,
        validation_period=split.validation,
        test_period=split.test,
        target_metric="sharpe_ratio",
    )
    for earlier_end, later_start in (
        (payload["split"]["train"]["end"], payload["split"]["validation"]["start"]),
        (payload["split"]["validation"]["end"], payload["split"]["test"]["start"]),
    ):
        assert pd.Timestamp(later_start) - pd.Timestamp(earlier_end) > pd.Timedelta(0), (
            "each reported embargo must be a real gap"
        )
    # The reported boundaries must match the applied ones.
    assert payload["split"]["train"]["start"] == split.train["start"]
    assert payload["split"]["validation"] == split.validation
    assert payload["split"]["test"]["end"] == split.test["end"]
    # The walk-forward folds must stop at the validation end, i.e. before the
    # test holdout and its embargo.
    folds = payload["walk_forward_folds"]
    assert folds
    last_fold_end = pd.Timestamp(folds[-1]["test"]["end"])
    assert last_fold_end <= pd.Timestamp(split.validation["end"])


def test_run_optimization_forwards_the_configured_embargo(monkeypatch, tmp_path: Path):
    """Wiring guard: `run_optimization` must forward `config.embargo_pct`.

    Testing `_split_backtest_period` alone does not cover this: the bug it
    guards against was that the function applied an embargo correctly while the
    caller never passed the configured value, so the optimizer ran contiguous
    windows and the diagnostics described a gap that did not exist.
    """
    from tests.test_optimizer_three_way import (
        _config as _three_way_config,
    )
    from tests.test_optimizer_three_way import (
        _patch_environment as _patch_three_way_environment,
    )

    config = _three_way_config(embargo_pct=0.05)
    environment = _patch_three_way_environment(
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

    run_optimization(config)

    # The patched runner only accepts the embargoed three-way windows, so a
    # dropped embargo_pct makes every backtest call raise before this point.
    assert calls, "no backtest ran"
    for earlier_end, later_start in (
        (split.train["end"], split.validation["start"]),
        (split.validation["end"], split.test["start"]),
    ):
        assert pd.Timestamp(later_start) - pd.Timestamp(earlier_end) > pd.Timedelta(0), (
            "the configured embargo must produce a real gap between segments"
        )

# ─── Legacy signal_exit_fill default (review of #208) ───────────────────────


class TestLegacySignalExitFill:
    """A base result without a recorded exit model is a legacy artifact.

    Before the 2026-11-13 next-open decision the default was ``"close"`` and
    the key was omitted when it held that default, so every reader must read
    a missing value as ``"close"`` - the optimizer too, or it would re-run a
    legacy base under a different exit model than its stored stats.
    """

    def test_missing_everywhere_reads_as_the_legacy_close(self, tmp_path: Path):
        result = _base_result(tmp_path)
        result.meta.signal_exit_fill = None

        runtime = optimizer_module._runtime_config_from_base_result(result)

        assert runtime["signal_exit_fill"] == "close"

    def test_stored_runtime_snapshot_wins_over_the_legacy_default(self, tmp_path: Path):
        result = _base_result(tmp_path)
        result.meta.signal_exit_fill = None
        result.meta.data["_backtest_config"] = {"signal_exit_fill": "next_open"}

        runtime = optimizer_module._runtime_config_from_base_result(result)

        assert runtime["signal_exit_fill"] == "next_open"

    def test_legacy_json_round_trip_reaches_the_optimizer_as_close(self, tmp_path: Path):
        from shared.models import BacktestMeta, BacktestResult

        payload = _base_result(tmp_path).meta.to_dict()
        payload.pop("signal_exit_fill")
        meta = BacktestMeta.from_dict(payload)

        runtime = optimizer_module._runtime_config_from_base_result(
            BacktestResult(meta=meta, trades=[])
        )

        assert runtime["signal_exit_fill"] == "close"

    def test_a_fresh_result_keeps_next_open(self, tmp_path: Path):
        runtime = optimizer_module._runtime_config_from_base_result(_base_result(tmp_path))

        assert runtime["signal_exit_fill"] == "next_open"

    def test_blank_stored_signal_exit_fill_fails_loudly(self, tmp_path: Path):
        """A recorded-but-empty exit model must not silently become the
        engine default (#563): before the shared builder, ``BacktestConfig``
        rejected "" via ``normalize_signal_exit_fill``; the builder would
        resolve it to ``next_open`` instead, so the snapshot reader refuses
        it up front."""
        result = _base_result(tmp_path)
        result.meta.signal_exit_fill = ""

        with pytest.raises(ValueError, match="signal_exit_fill"):
            optimizer_module._runtime_config_from_base_result(result)

    def test_non_string_stored_signal_exit_fill_fails_loudly(self, tmp_path: Path):
        """A corrupt non-string runtime value fails loudly too — and the
        message says the value is unusable rather than claiming it is
        "empty" (#566)."""
        result = _base_result(tmp_path)
        result.meta.signal_exit_fill = None
        result.meta.data = {
            **(result.meta.data or {}),
            "signal_exit_fill": 0,
        }

        with pytest.raises(ValueError, match="non-string"):
            optimizer_module._runtime_config_from_base_result(result)


# ─── Three-way split config validation (Issue #164) ─────────────────────────


def test_three_way_split_defaults_to_60_20_20():
    """Default train=0.6, validation and test derived as 0.2 each."""
    config = OptimizationConfig(
        base_backtest_id="bt_x",
        target_metric="sharpe_ratio",
        n_trials=10,
        parameter_ranges={"x": {"type": "float", "min": 0.0, "max": 1.0}},
    )
    assert config.train_split_pct == 0.6
    assert config.validation_split_pct == pytest.approx(0.2)
    assert config.test_split_pct == pytest.approx(0.2)
    # Sum must be 1.0 within tolerance
    total = config.train_split_pct + config.validation_split_pct + config.test_split_pct
    assert abs(total - 1.0) <= 1e-9


def test_three_way_split_explicit_fractions():
    """Explicit validation and test fractions are respected."""
    config = OptimizationConfig(
        base_backtest_id="bt_x",
        target_metric="sharpe_ratio",
        n_trials=10,
        train_split_pct=0.5,
        validation_split_pct=0.3,
        test_split_pct=0.2,
        parameter_ranges={"x": {"type": "float", "min": 0.0, "max": 1.0}},
    )
    assert config.train_split_pct == 0.5
    assert config.validation_split_pct == 0.3
    assert config.test_split_pct == 0.2


def test_three_way_split_old_config_maps_remainder_equally():
    """Old config with only train_split_pct splits remainder equally."""
    config = OptimizationConfig(
        base_backtest_id="bt_x",
        target_metric="sharpe_ratio",
        n_trials=10,
        train_split_pct=0.7,  # Old default
        parameter_ranges={"x": {"type": "float", "min": 0.0, "max": 1.0}},
    )
    # Remainder 0.3 split equally -> 0.15 each
    assert config.train_split_pct == 0.7
    assert config.validation_split_pct == pytest.approx(0.15)
    assert config.test_split_pct == pytest.approx(0.15)
    total = config.train_split_pct + config.validation_split_pct + config.test_split_pct
    assert abs(total - 1.0) <= 1e-9


def test_three_way_split_rejects_only_one_of_validation_test():
    """Providing only validation_split_pct or only test_split_pct fails."""
    with pytest.raises(ValueError, match="Both validation_split_pct and test_split_pct"):
        OptimizationConfig(
            base_backtest_id="bt_x",
            target_metric="sharpe_ratio",
            n_trials=10,
            train_split_pct=0.6,
            validation_split_pct=0.2,
            parameter_ranges={"x": {"type": "float", "min": 0.0, "max": 1.0}},
        )
    with pytest.raises(ValueError, match="Both validation_split_pct and test_split_pct"):
        OptimizationConfig(
            base_backtest_id="bt_x",
            target_metric="sharpe_ratio",
            n_trials=10,
            train_split_pct=0.6,
            test_split_pct=0.2,
            parameter_ranges={"x": {"type": "float", "min": 0.0, "max": 1.0}},
        )


def test_three_way_split_rejects_non_positive_fractions():
    """All three fractions must be > 0."""
    # train_split_pct keeps its own field bound (>= 0.1).
    with pytest.raises(ValueError, match="train_split_pct"):
        OptimizationConfig(
            base_backtest_id="bt_x",
            target_metric="sharpe_ratio",
            n_trials=10,
            train_split_pct=0.0,
            validation_split_pct=0.5,
            test_split_pct=0.5,
            parameter_ranges={"x": {"type": "float", "min": 0.0, "max": 1.0}},
        )
    with pytest.raises(ValueError, match="must all be > 0"):
        OptimizationConfig(
            base_backtest_id="bt_x",
            target_metric="sharpe_ratio",
            n_trials=10,
            train_split_pct=0.6,
            validation_split_pct=0.0,
            test_split_pct=0.4,
            parameter_ranges={"x": {"type": "float", "min": 0.0, "max": 1.0}},
        )
    with pytest.raises(ValueError, match="must all be > 0"):
        OptimizationConfig(
            base_backtest_id="bt_x",
            target_metric="sharpe_ratio",
            n_trials=10,
            train_split_pct=0.6,
            validation_split_pct=0.4,
            test_split_pct=0.0,
            parameter_ranges={"x": {"type": "float", "min": 0.0, "max": 1.0}},
        )


def test_three_way_split_rejects_sum_not_one():
    """Fractions must sum to 1.0 within 1e-9 tolerance."""
    with pytest.raises(ValueError, match=r"must sum to 1\.0"):
        OptimizationConfig(
            base_backtest_id="bt_x",
            target_metric="sharpe_ratio",
            n_trials=10,
            train_split_pct=0.5,
            validation_split_pct=0.3,
            test_split_pct=0.3,  # Sum = 1.1
            parameter_ranges={"x": {"type": "float", "min": 0.0, "max": 1.0}},
        )
    with pytest.raises(ValueError, match=r"must sum to 1\.0"):
        OptimizationConfig(
            base_backtest_id="bt_x",
            target_metric="sharpe_ratio",
            n_trials=10,
            train_split_pct=0.5,
            validation_split_pct=0.2,
            test_split_pct=0.2,  # Sum = 0.9
            parameter_ranges={"x": {"type": "float", "min": 0.0, "max": 1.0}},
        )


def test_three_way_split_rejects_train_ge_one():
    """train_split_pct must leave room for validation and test (field bound <= 0.95)."""
    with pytest.raises(ValueError, match="train_split_pct"):
        OptimizationConfig(
            base_backtest_id="bt_x",
            target_metric="sharpe_ratio",
            n_trials=10,
            train_split_pct=1.0,
            parameter_ranges={"x": {"type": "float", "min": 0.0, "max": 1.0}},
        )


def test_overfitting_thresholds_defaults():
    """Default overfitting threshold values."""
    config = OptimizationConfig(
        base_backtest_id="bt_x",
        target_metric="sharpe_ratio",
        n_trials=10,
        parameter_ranges={"x": {"type": "float", "min": 0.0, "max": 1.0}},
    )
    assert config.test_top_fraction == pytest.approx(0.10)
    assert config.max_train_validation_degradation == pytest.approx(0.5)
    assert config.min_deflated_sharpe == pytest.approx(0.90)


def test_deflated_sharpe_092_passes_default_and_fails_explicit_095():
    """The DSR check is an overfitting hint; the default threshold is 0.90.

    A winner with DSR 0.92 clears the default but would be flagged at the
    stricter explicit 0.95, so the default is the only thing that changed.
    """
    from runner.optimization_diagnostics import overfitting_verdict

    config = OptimizationConfig(
        base_backtest_id="bt_x",
        target_metric="sharpe_ratio",
        n_trials=10,
        parameter_ranges={"x": {"type": "float", "min": 0.0, "max": 1.0}},
    )
    default_verdict = overfitting_verdict(
        degradation=0.1,
        deflated_sharpe=0.92,
        max_degradation=config.max_train_validation_degradation,
        min_deflated_sharpe=config.min_deflated_sharpe,
    )
    assert default_verdict["passed"] is True
    assert default_verdict["checks"]["deflated_sharpe"]["threshold"] == pytest.approx(0.90)

    strict_verdict = overfitting_verdict(
        degradation=0.1,
        deflated_sharpe=0.92,
        max_degradation=config.max_train_validation_degradation,
        min_deflated_sharpe=0.95,
    )
    assert strict_verdict["passed"] is False
    assert strict_verdict["checks"]["deflated_sharpe"]["passed"] is False


def test_overfitting_thresholds_bounds():
    """Overfitting thresholds respect their bounds."""
    # test_top_fraction in (0, 1]
    with pytest.raises(ValueError):
        OptimizationConfig(
            base_backtest_id="bt_x",
            target_metric="sharpe_ratio",
            n_trials=10,
            test_top_fraction=0.0,
            parameter_ranges={"x": {"type": "float", "min": 0.0, "max": 1.0}},
        )
    with pytest.raises(ValueError):
        OptimizationConfig(
            base_backtest_id="bt_x",
            target_metric="sharpe_ratio",
            n_trials=10,
            test_top_fraction=1.5,
            parameter_ranges={"x": {"type": "float", "min": 0.0, "max": 1.0}},
        )
    # max_train_validation_degradation >= 0
    with pytest.raises(ValueError):
        OptimizationConfig(
            base_backtest_id="bt_x",
            target_metric="sharpe_ratio",
            n_trials=10,
            max_train_validation_degradation=-0.1,
            parameter_ranges={"x": {"type": "float", "min": 0.0, "max": 1.0}},
        )
    # min_deflated_sharpe in (0, 1]
    with pytest.raises(ValueError):
        OptimizationConfig(
            base_backtest_id="bt_x",
            target_metric="sharpe_ratio",
            n_trials=10,
            min_deflated_sharpe=0.0,
            parameter_ranges={"x": {"type": "float", "min": 0.0, "max": 1.0}},
        )
    with pytest.raises(ValueError):
        OptimizationConfig(
            base_backtest_id="bt_x",
            target_metric="sharpe_ratio",
            n_trials=10,
            min_deflated_sharpe=1.5,
            parameter_ranges={"x": {"type": "float", "min": 0.0, "max": 1.0}},
        )
