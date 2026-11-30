"""Contract tests for the 16-D2 engine_pkg/adapter split (pre-mortem hardening).

These pin the seams the split introduced:
- PM-3: trade/equity timestamps and indicator-point timestamps come from the
  same ISO-UTC formatter.
- PM-4: the `runner.engine` shim exposes the engine package's public surface.
"""

from __future__ import annotations

import importlib
import inspect
import pkgutil

import pandas as pd

import runner.engine as engine_shim
import runner.engine_pkg as engine_pkg
from runner.engines.vectorbt_adapter import _size_trade, _SizeRecord


def test_engine_timestamps_share_one_formatter():
    """PM-3: equity curve and indicator points must use the same ISO encoding."""
    from runner.engine_pkg import _time as engine_time
    from runner.engine_pkg.result import build_indicator_series

    series = pd.Series([1.0, 2.0], index=pd.RangeIndex(2))
    data = pd.DataFrame(
        {"timestamp": pd.to_datetime(["2024-01-01T00:00:00Z", "2024-01-01T01:00:00Z"], utc=True)}
    )
    points = build_indicator_series({"sma": series}, data)
    assert points, "indicator series unexpectedly empty"
    indicator_points = points[0].data
    for point, expected_raw in zip(indicator_points, data["timestamp"], strict=True):
        assert point["time"] == engine_time.to_iso_utc(expected_raw)


def test_engine_shim_exposes_package_public_surface():
    """PM-4: anything defined public in runner.engine_pkg must resolve through runner.engine.

    Only names *defined* in the module count (its own classes/functions/constants);
    imports and re-exports are intentionally not shimmed.
    """
    missing = []
    for module_info in pkgutil.iter_modules(engine_pkg.__path__):
        if module_info.name.startswith("_"):
            continue
        module = importlib.import_module(f"runner.engine_pkg.{module_info.name}")
        public = getattr(module, "__all__", None)
        if public is None:
            public = [
                name
                for name, obj in vars(module).items()
                if not name.startswith("_") and inspect.getmodule(obj) is module
            ]
        missing.extend(
            f"runner.engine_pkg.{module_info.name}.{name}"
            for name in public
            if not hasattr(engine_shim, name)
        )
    assert not missing, (
        "runner.engine shim is missing public names from the engine package "
        f"(add them to the shim's re-exports): {missing}"
    )


def test_size_trade_returns_typed_record():
    """_size_trade must keep returning the typed record (not a loose dict)."""
    from tests.builders import make_backtest_config

    config = make_backtest_config(parameters={"fees": "zero"},
        strategy_name="t",
        symbols=["X"],
        timeframe="1h",
        start_date="2024-01-01",
        end_date="2024-02-01",
        initial_capital=10_000.0,
        # C1: risk-off (0.0) is a hard error — the record type is pinned
        # on an explicitly sized config instead.
        risk_per_trade_pct=0.01,
    )
    record = _size_trade(
        config=config,
        equity=10_000.0,
        entry_price=100.0,
        asset_class="forex",
        stop_loss_series=None,
        atr_series=None,
        entry_idx=0,
        symbol="X",
        trade_counter=1,
    )
    assert set(record) == set(_SizeRecord.__annotations__)
    # C1: the full-equity mode is removed — the record is pinned on the
    # risk_pct path (budget 100 on a 2.0 fallback stop → 50; the N01
    # 100% position cap — 10_000/100 = 100 — does not bind).
    assert record["sizing_mode"] == "risk_pct"
    assert record["qty"] == 50.0
