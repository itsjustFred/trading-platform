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

