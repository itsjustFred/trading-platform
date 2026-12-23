"""Tests for the shared ``EngineRunRequest`` -> ``BacktestConfig`` builder (#556).

The builder is the single definition of "run request -> engine config" that
``run_job`` and every legacy call site (``runner.cli``, the grid/matrix/
walk-forward/optimizer cell runners) now share. These tests pin that the
builder reproduces each site's previous inline ``BacktestConfig`` kwargs
exactly — a drift here is a money-path change, not a refactor.
"""

from __future__ import annotations

from typing import Any

import pytest
from pydantic import ValidationError

from runner.engines.base import BacktestConfig
from runner.engines.rules import BacktestRuleSet, BrokerVolumeRule
from runner.run_request import (
    EngineRunRequest,
    build_backtest_config,
    build_engine_run,
)


def _minimal_request(**overrides: Any) -> EngineRunRequest:
    payload: dict[str, Any] = {
        "engine_name": "native",
        "strategy_name": "example_sma",
        "symbols": ("PARITY",),
        "timeframe": "1h",
        "start_date": "2024-01-01",
        "end_date": "2024-12-31",
    }
    payload.update(overrides)
    return EngineRunRequest(**payload)


def test_build_backtest_config_matches_legacy_cli_run_kwargs():
    """The ``runner.cli run`` field set, built the old inline way vs. through
    the shared request — must be the identical ``BacktestConfig``."""
    legacy = BacktestConfig(
        strategy_name="example_sma",
        symbols=["PARITY", "XAUUSD"],
        timeframe="1h",
        start_date="2024-01-01",
        end_date="2024-12-31",
        initial_capital=100_000.0,
        risk_per_trade_pct=0.01,
        max_position_exposure_pct=0.5,
        max_leverage=2.0,
        modeling_resolution="open_close",
        signal_exit_fill="next_open",
        data_dir="/tmp/data",
        parameters={"fast": 5, "fees": "zero"},
    )
    _, config = build_engine_run(
        _minimal_request(
            symbols=("PARITY", "XAUUSD"),
            initial_capital=100_000.0,
            risk_per_trade_pct=0.01,
            max_position_exposure_pct=0.5,
            max_leverage=2.0,
            modeling_resolution="open_close",
            signal_exit_fill="next_open",
            data_dir="/tmp/data",
            parameters={"fast": 5, "fees": "zero"},
        )
    )
    assert config.model_dump() == legacy.model_dump()


def test_minimal_request_matches_legacy_grid_cell_kwargs():
    """``runner.grid_tester``/``runner.backtest_matrix`` cells passed only the
    bare fields: no modeling_resolution (BacktestConfig default
    ``main_timeframe``), no parameters, engine-default signal_exit_fill."""
    legacy = BacktestConfig(
        strategy_name="example_sma",
        symbols=["PARITY"],
        timeframe="1h",
        start_date="2024-01-01",
        end_date="2024-12-31",
        initial_capital=100_000.0,
        risk_per_trade_pct=0.01,
        signal_exit_fill="next_open",
    )
    _, config = build_engine_run(
        _minimal_request(
            initial_capital=100_000.0,
            risk_per_trade_pct=0.01,
        )
    )
    assert config.model_dump() == legacy.model_dump()


def test_signal_exit_fill_defaults_to_next_open_and_explicit_wins():
    """``signal_exit_fill=None`` resolves to the engine's declared default —
    ``next_open`` on native, the only engine — and an explicit spelling
    always passes through."""
    _, native_config = build_engine_run(_minimal_request())
    assert native_config.signal_exit_fill == "next_open"

    # #318 pre-mortem: the declaration must live on NativeAdapter's OWN
    # class body — ``build_backtest_config`` reads ``__dict__`` directly,
    # so hoisting it to a mixin/base would silently break every native run.
    from runner.engines.native_adapter import NativeAdapter

    assert "default_signal_exit_fill" in NativeAdapter.__dict__
    assert NativeAdapter.__dict__["default_signal_exit_fill"] == "next_open"

    _, explicit = build_engine_run(_minimal_request(signal_exit_fill="close"))
    assert explicit.signal_exit_fill == "close"


def test_signal_exit_fill_default_is_native_only():
    """#318/pre-mortem: ``signal_exit_fill=None`` resolves from the
    adapter's ``default_signal_exit_fill`` declaration — the native engine
    declares ``next_open``. An adapter that declares no default is refused
    instead of silently inheriting ``next_open``, which would persist fill
    meta for fills the adapter never simulated."""
    class _NonNativeEngine:
        name = "mt5"

    request = _minimal_request()
    engine = _NonNativeEngine()
    with pytest.raises(ValueError, match="signal_exit_fill"):
        build_backtest_config(request, engine=engine)  # type: ignore[arg-type]


def test_native_adapter_subclass_must_redeclare_signal_exit_fill():
    """#318 pre-mortem: the fill default resolves from the adapter's own
    class body. A ``NativeAdapter`` subclass that never re-declares must be
    refused rather than silently inherit ``next_open`` for fills it never
    simulated — the declaration exists so each adapter states its own fill
    semantics."""
    from runner.engines.native_adapter import NativeAdapter

    class _SilentSubclass(NativeAdapter):
        pass

    request = _minimal_request()
    engine = _SilentSubclass()
    with pytest.raises(ValueError, match="signal_exit_fill"):
        build_backtest_config(request, engine=engine)


def test_native_adapter_subclass_redeclared_fill_wins():
    """A ``NativeAdapter`` subclass that DOES re-declare gets its own fill
    convention resolved — the class-body lookup must not refuse a declared
    subclass."""
    from runner.engines.native_adapter import NativeAdapter

    class _CloseFillSubclass(NativeAdapter):
        default_signal_exit_fill = "close"

    config = build_backtest_config(
        _minimal_request(), engine=_CloseFillSubclass()
    )
    assert config.signal_exit_fill == "close"


def test_optimizer_base_runtime_maps_onto_request():
    """``_runtime_config_from_base_result``'s kwargs block is the optimizer's
    runtime snapshot; every key must land on the shared request so the
    optimizer's ``BacktestConfig`` is built by the same definition."""
    base_runtime = {
        "risk_per_trade_pct": 0.01,
        "max_position_exposure_pct": None,
        "max_leverage": None,
        "modeling_resolution": "open_close",
        "signal_exit_fill": "close",
        "allow_fallback_stop": True,
        "reject_missing_stop": False,
        "require_explicit_column_roles": False,
    }
    config = build_backtest_config(
        _minimal_request(
            initial_capital=50_000.0,
            parameters={"p": 1},
            **base_runtime,
        )
    )
    legacy = BacktestConfig(
        strategy_name="example_sma",
        symbols=["PARITY"],
        timeframe="1h",
        start_date="2024-01-01",
        end_date="2024-12-31",
        initial_capital=50_000.0,
        parameters={"p": 1},
        **base_runtime,
    )
    assert config.model_dump() == legacy.model_dump()


def test_request_parameters_are_copied_not_aliased():
    """The builder must not let a caller mutate the config's parameter dict
    through the request's mapping afterwards."""
    params = {"fast": 5}
    _, config = build_engine_run(_minimal_request(parameters=params))
    params["fast"] = 99
    assert config.parameters["fast"] == 5


def test_rules_mapping_is_validated_into_the_config():
    """#431: a plain ``rules`` mapping reaches ``BacktestConfig.rules`` as a
    validated ``BacktestRuleSet`` — same coercion the spec path relies on."""
    _, config = build_engine_run(
        _minimal_request(
            rules={
                "broker_volume": {
                    "mode": "refuse",
                    "min_volume": 0.02,
                    "volume_step": 0.01,
                }
            }
        )
    )
    assert config.rules == BacktestRuleSet(
        broker_volume=BrokerVolumeRule(
            mode="refuse", min_volume=0.02, volume_step=0.01
        )
    )


def test_rules_model_instance_passes_through_unchanged():
    rules = BacktestRuleSet(broker_volume=BrokerVolumeRule(mode="round_up"))
    _, config = build_engine_run(_minimal_request(rules=rules))
    assert config.rules == rules


def test_no_rules_is_the_legacy_default():
    _, config = build_engine_run(_minimal_request())
    assert config.rules is None


def test_invalid_rules_mapping_is_rejected():
    """A raw mapping is validated into ``BacktestRuleSet`` — unknown modes
    and unknown rule names raise ``ValidationError``, never pass through."""
    for bad in (
        {"broker_volume": {"mode": "bogus"}},
        {"unknown_rule": {}},
        {"broker_volume": {"min_volume": -1}},
    ):
        request = _minimal_request(rules=bad)
        with pytest.raises(ValidationError):
            build_engine_run(request)


def test_ruled_request_is_refused_on_an_engine_without_rule_support():
    """#431 fail-closed: an engine that cannot apply ``rules`` (anything
    but native today) must not silently size without the declared broker
    grid — the shared builder raises instead."""
    class _RulelessEngine:
        name = "stub_engine"

    request = _minimal_request(rules={"broker_volume": {"mode": "refuse"}})
    with pytest.raises(ValueError, match="does not apply backtest rules"):
        build_backtest_config(request, engine=_RulelessEngine())  # type: ignore[arg-type]


def test_configured_rule_the_engine_does_not_implement_is_refused():
    """#431 fail-closed, per rule: ``supports_rules`` is coarse — an engine
    that implements only some ``BacktestRuleSet`` fields must still refuse
    a configured sibling it cannot apply, or the rule would be silently
    ignored into wrong results."""

    class _PartialEngine:
        name = "native-ish"
        supports_rules = True
        supported_rule_names: frozenset[str] = frozenset()

    request = _minimal_request(rules={"broker_volume": {"mode": "refuse"}})
    with pytest.raises(ValueError, match="does not implement backtest rule"):
        build_backtest_config(request, engine=_PartialEngine())  # type: ignore[arg-type]

    # An empty rule set configures nothing and stays accepted. The fill is
    # declared explicitly because ``signal_exit_fill=None`` resolves to the
    # native engine's default only (#318) — this double is not native.
    config = build_backtest_config(
        _minimal_request(rules={}, signal_exit_fill="close"),
        engine=_PartialEngine(),  # type: ignore[arg-type]
    )
    assert config.rules is not None
    assert config.rules.broker_volume is None


# ─── scripts/ call sites migrated onto the builder (#556 part 2) ─────────────
# The scripts cannot be imported under pytest (import-origin guard), so each
# test rebuilds the site's PRE-migration inline ``BacktestConfig`` kwargs and
# the POST-migration ``EngineRunRequest`` for the same inputs and pins that
# the two produce the identical config.


def test_regenerate_backtests_config_matches_legacy_kwargs():
    """``scripts/regenerate_backtests.py::_run_strategy`` leaves
    ``signal_exit_fill`` unset; the builder must resolve the engine's
    declared default (``next_open`` on native)."""
    parameters = {"fees": "zero", "fast": 5}
    for engine_name, expected_fill in (("native", "next_open"),):
        class _Engine:
            name = engine_name
            # #318: the fill default is adapter-declared; the double models
            # the native engine, which declares ``next_open``.
            default_signal_exit_fill = expected_fill

        config = build_backtest_config(
            EngineRunRequest(
                engine_name=engine_name,
                strategy_name="example_sma",
                symbols=("PARITY",),
                timeframe="1h",
                start_date="2024-01-01",
                end_date="2024-12-31",
                initial_capital=100_000.0,
                modeling_resolution="open_close",
                data_dir="/tmp/data",
                parameters=parameters,
            ),
            engine=_Engine(),  # type: ignore[arg-type]
        )
        legacy = BacktestConfig(
            strategy_name="example_sma",
            symbols=["PARITY"],
            timeframe="1h",
            start_date="2024-01-01",
            end_date="2024-12-31",
            initial_capital=100_000.0,
            modeling_resolution="open_close",
            data_dir="/tmp/data",
            parameters=parameters,
            signal_exit_fill=expected_fill,
        )
        assert config.model_dump() == legacy.model_dump()


def test_overnight_discovery_config_matches_legacy_kwargs():
    """``scripts/overnight_strategy_discovery.py`` built a bare validation
    config; the request must reproduce it field for field."""
    config = build_backtest_config(
        EngineRunRequest(
            strategy_name="sma_cross",
            symbols=("BTCUSDT",),
            timeframe="1h",
            start_date="2023-01-01",
            end_date="2024-12-31",
            initial_capital=100_000.0,
            risk_per_trade_pct=0.01,
        )
    )
    legacy = BacktestConfig(
        strategy_name="sma_cross",
        symbols=["BTCUSDT"],
        timeframe="1h",
        start_date="2023-01-01",
        end_date="2024-12-31",
        initial_capital=100_000.0,
        risk_per_trade_pct=0.01,
        signal_exit_fill="next_open",
    )
    assert config.model_dump() == legacy.model_dump()


def test_run_native_window_config_matches_legacy_kwargs():
    """``scripts/intraday_volatility_breakout_audit/run_native_window.py``
    passes every field explicitly, including ``signal_exit_fill`` and
    ``modeling_resolution="main_timeframe"`` (the request default)."""
    parameters = {
        "fees": "zero",
        "fixed_risk_amount": 500.0,
        "spread_price_col": "spread_price",
    }
    for fill in ("next_open", "close"):
        config = build_backtest_config(
            EngineRunRequest(
                strategy_name="ivb-audit-window",
                symbols=("T",),
                timeframe="1m",
                start_date="2026-01-01",
                end_date="2026-02-01",
                initial_capital=100_000.0,
                risk_per_trade_pct=0.01,
                max_leverage=100.0,
                modeling_resolution="main_timeframe",
                signal_exit_fill=fill,
                parameters=parameters,
            )
        )
        legacy = BacktestConfig(
            strategy_name="ivb-audit-window",
            symbols=["T"],
            timeframe="1m",
            start_date="2026-01-01",
            end_date="2026-02-01",
            initial_capital=100_000.0,
            risk_per_trade_pct=0.01,
            max_leverage=100.0,
            modeling_resolution="main_timeframe",
            signal_exit_fill=fill,
            parameters=parameters,
        )
        assert config.model_dump() == legacy.model_dump()


def test_engine_equivalence_config_matches_legacy_kwargs():
    """``scripts/engine_equivalence.py`` forwards ``BacktestConfig`` field
    names as ``**cfg_kwargs`` (e.g. ``signal_exit_fill="close"``); every one
    is an ``EngineRunRequest`` field, so the pass-through is exact."""
    cfg_kwargs = {"signal_exit_fill": "close"}
    config = build_backtest_config(
        EngineRunRequest(
            engine_name="native",
            strategy_name="trend_following",
            symbols=("BTCUSDT",),
            timeframe="1d",
            start_date="2023-01-01",
            end_date="2026-06-18",
            initial_capital=100_000.0,
            risk_per_trade_pct=0.01,
            data_dir="/tmp/data",
            parameters={"fees": "zero"},
            **cfg_kwargs,
        )
    )
    legacy = BacktestConfig(
        strategy_name="trend_following",
        symbols=["BTCUSDT"],
        timeframe="1d",
        start_date="2023-01-01",
        end_date="2026-06-18",
        initial_capital=100_000.0,
        risk_per_trade_pct=0.01,
        parameters={"fees": "zero"},
        data_dir="/tmp/data",
        **cfg_kwargs,
    )
    assert config.model_dump() == legacy.model_dump()


@pytest.mark.parametrize(
    "cap",
    [
        {"fixed_risk_max_total_exposure": 0.5},
        {"fixed_risk_max_positions": 2},
    ],
)
def test_multi_symbol_request_refuses_fixed_risk_caps(cap):
    """#556 maintainer decision: a multi-symbol run — ``runner.cli run
    --symbols A B`` or a ``symbols_mode: together`` job — gives every symbol
    its own engine and ``RiskEngine``, so a declared fixed-risk cap would
    bind per symbol, never to the basket. The shared builder refuses the
    combination fail-closed, naming the cap, before any engine work."""
    cap_name = next(iter(cap))
    request = _minimal_request(symbols=("PARITY", "XAUUSD"), **cap)
    with pytest.raises(ValueError, match=cap_name):
        build_engine_run(request)


def test_single_symbol_request_accepts_fixed_risk_caps():
    """The refusal is multi-symbol only: one symbol keeps both caps."""
    _, config = build_engine_run(
        _minimal_request(
            fixed_risk_max_total_exposure=0.5,
            fixed_risk_max_positions=2,
        )
    )
    assert config.fixed_risk_max_total_exposure == 0.5
    assert config.fixed_risk_max_positions == 2


def test_request_field_set_matches_backtest_config_fields():
    """Every ``BacktestConfig`` field must exist on ``EngineRunRequest``
    (minus ``engine_name``): a new config field the request lacks would be
    silently defaulted by the builder at every call site (#566)."""
    import dataclasses

    config_fields = set(BacktestConfig.model_fields)
    request_fields = {field.name for field in dataclasses.fields(EngineRunRequest)}
    assert request_fields - {"engine_name"} == config_fields


@pytest.mark.parametrize("blank", ["", "   ", 0, "invalid"])
def test_blank_signal_exit_fill_fails_loudly(blank):
    """Only ``None`` means "the engine's declared default": a blank or
    non-string fill must fail loudly like the optimizer's snapshot guard,
    not silently resolve to ``next_open`` (#566)."""
    with pytest.raises(ValueError, match="signal_exit_fill"):
        build_backtest_config(_minimal_request(signal_exit_fill=blank))


def test_build_backtest_config_normalizes_explicit_signal_exit_fill(monkeypatch):
    """The builder — not just ``BacktestConfig`` — must run the shared gate so
    an explicit fill is normalized before the config is built (#566)."""
    import runner.run_request as run_request

    calls = []
    real_normalize = run_request.normalize_signal_exit_fill

    def spy(value):
        calls.append(value)
        return real_normalize(value)

    monkeypatch.setattr(run_request, "normalize_signal_exit_fill", spy)
    config = build_backtest_config(_minimal_request(signal_exit_fill="Close"))
    assert calls == ["Close"]
    assert config.signal_exit_fill == "close"
