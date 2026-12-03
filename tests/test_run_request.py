"""Tests for the shared ``EngineRunRequest`` -> ``BacktestConfig`` builder (#556).

The builder is the single definition of "run request -> engine config" that
``run_job`` and every legacy call site (``runner.cli``, the grid/matrix/
walk-forward/optimizer cell runners) now share. These tests pin that the
builder reproduces each site's previous inline ``BacktestConfig`` kwargs
exactly — a drift here is a money-path change, not a refactor.
"""

from __future__ import annotations

from typing import Any

from runner.engines.base import BacktestConfig
from runner.run_request import (
    EngineRunRequest,
    build_backtest_config,
    build_engine_run,
)


def _minimal_request(**overrides: Any) -> EngineRunRequest:
    payload: dict[str, Any] = {
        "engine_name": "native",
        "strategy_path": "strategies/example_sma/example_sma.py",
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


def test_signal_exit_fill_defaults_per_engine_and_explicit_wins():
    """``signal_exit_fill=None`` resolves to the engine's declared default —
    ``next_open`` on native, the legacy ``close`` on the frozen engines —
    and an explicit spelling always passes through."""
    _, native_config = build_engine_run(_minimal_request())
    assert native_config.signal_exit_fill == "next_open"

    class _FrozenEngine:
        name = "pynecore"

    frozen_config = build_backtest_config(_minimal_request(), engine=_FrozenEngine())  # type: ignore[arg-type]
    assert frozen_config.signal_exit_fill == "close"

    _, explicit = build_engine_run(_minimal_request(signal_exit_fill="close"))
    assert explicit.signal_exit_fill == "close"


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
