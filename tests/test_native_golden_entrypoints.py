"""Offline proof of the golden entry-point differential (#556).

``tests/strategies/test_native_golden_entrypoints.py`` runs the comparison on
the real golden slices and needs the R2-synced dataset. This module proves the
*logic* on a synthetic two-sided store (tmp store, no dataset): the legacy
entry points really do match ``run_job`` exactly, and a mutated legacy path
(a config knob patched in the shared request builder) is caught.
"""

from __future__ import annotations

import copy
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from runner import backtest_grid, cli
from runner.run_request import build_backtest_config
from shared import ohlcv_store
from tests.helpers import deterministic_ohlcv_frame, two_sided_ohlcv_frame
from tests.helpers import entrypoint_differential as diff

ROOT = Path(__file__).resolve().parents[1]
STRATEGIES_DIR = ROOT / "strategies"


def _golden() -> dict[str, Any]:
    return {
        "version": 1,
        "strategy": "example_sma",
        "job": {
            "version": 1,
            "engine": "platform",
            "strategy": "example_sma",
            "params": {"fast_length": 5, "slow_length": 20},
            "symbols": ["PARITY"],
            "timeframes": ["1h"],
            "range": {"from": "2024-01-01", "to": "2024-01-31"},
            "data": {"source": "testsrc"},
            "fills": "bid_ask",
            "fees": "zero",
            "slippage": "none",
            "initial_capital": 100000.0,
            "modeling_resolution": "main_timeframe",
            "risk_per_trade_pct": 0.01,
        },
        "slice": {},
        "expected": {},
    }


@pytest.fixture
def data_root(tmp_path: Path) -> Path:
    root = tmp_path / "data"
    ohlcv_store.write_frame(
        root,
        "testsrc",
        "PARITY",
        "1h",
        two_sided_ohlcv_frame(deterministic_ohlcv_frame(periods=700)),
        asset_class="equities",
    )
    return root


@pytest.mark.parametrize("entry_point", sorted(diff.ENTRY_POINTS))
def test_legacy_entry_point_matches_run_job_exactly(
    entry_point: str, data_root: Path, tmp_path: Path
) -> None:
    reference = diff.assert_entry_point_matches_run_job(
        entry_point, _golden(), data_root, STRATEGIES_DIR, tmp_path / "work"
    )
    # The comparison is only meaningful if the run actually traded.
    assert len(reference.trades) >= 2


def _bump_risk(request: Any, **kwargs: Any) -> Any:
    return build_backtest_config(
        replace(request, risk_per_trade_pct=0.02), **kwargs
    )


def _force_grid_legacy_path(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        backtest_grid,
        "probe_cell_job_spec",
        lambda **_kwargs: (None, "spec_invalid"),
    )


def test_the_grid_legacy_fallback_still_matches_run_job_exactly(
    data_root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # #589: expressible grid cells ARE ``run_job`` now, so the differential
    # above compares the routed path. The legacy fallback an inexpressible
    # cell takes must still produce the same backtest.
    _force_grid_legacy_path(monkeypatch)
    reference = diff.assert_entry_point_matches_run_job(
        "grid_cell", _golden(), data_root, STRATEGIES_DIR, tmp_path / "work"
    )
    assert len(reference.trades) >= 2


@pytest.mark.parametrize(
    ("entry_point", "module"),
    [("cli_run", cli), ("grid_cell", backtest_grid)],
)
def test_a_legacy_path_that_differs_fails_the_comparison(
    entry_point: str,
    module: Any,
    data_root: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Mutation: the legacy path sizes with 2% risk instead of the golden's 1%."""
    monkeypatch.setattr(module, "build_backtest_config", _bump_risk)
    if module is backtest_grid:
        # #589 routes an expressible grid cell through ``run_job`` itself,
        # so the mutated builder is only reachable on the legacy fallback
        # an inexpressible cell takes — force that path.
        _force_grid_legacy_path(monkeypatch)
    golden = _golden()
    with pytest.raises(
        AssertionError, match=f"{entry_point} diverges from run_job"
    ) as exc:
        # One invocation possibly throwing inside the raises block.
        diff.assert_entry_point_matches_run_job(
            entry_point, golden, data_root, STRATEGIES_DIR, tmp_path / "work"
        )
    # Sizing moved, so the size field must be named, not just a count.
    assert "quantity" in str(exc.value)


def test_trade_differences_names_the_field_and_ignores_unlisted_meta() -> None:
    base = {
        "id": 1, "symbol": "X", "direction": "LONG", "entry_time": "t0",
        "entry_price": 1.0, "quantity": 2.0, "pnl": 3.0, "net_pnl": 3.0,
        "fees": 0.0, "meta": {"a": 1},
        "exits": [
            {"time": "t1", "price": 2.0, "quantity": 2.0, "pnl": 3.0, "reason": "signal"}
        ],
    }
    same = copy.deepcopy(base)
    same["meta"] = {"a": 2}
    assert diff.trade_differences([base], [same]) == []

    moved = copy.deepcopy(base)
    moved["exits"][0]["price"] = 2.0000001
    problems = diff.trade_differences([moved], [base])
    assert len(problems) == 1
    assert "trade[0].exits" in problems[0]

    assert "trade count" in diff.trade_differences([base], [])[0]


def test_stats_differences_allows_only_the_run_job_price_basis_extra() -> None:
    legacy = {"total_trades": 3, "sharpe_ratio": float("nan")}
    reference = {**legacy, "price_basis": {"X": "bid_ask"}}
    assert diff.stats_differences(legacy, reference) == []

    reference["unexpected"] = 1
    assert "unexpected" in diff.stats_differences(legacy, reference)[0]

    drifted = {**legacy, "total_trades": 4}
    assert "total_trades" in diff.stats_differences(drifted, legacy)[0]


#: Inexpressible knobs per entry point: the grid cell forbids everything
#: ``runner.cli run`` does, plus ``signal_exit_fill``.
_INEXPRESSIBLE: dict[str, list[str]] = {
    "cli_run": ["rules", "warmup_start"],
    "grid_cell": ["rules", "warmup_start", "signal_exit_fill"],
}


@pytest.mark.parametrize(
    ("entry_point", "field"),
    [
        (entry_point, field)
        for entry_point, fields in _INEXPRESSIBLE.items()
        for field in fields
    ],
)
def test_golden_with_inexpressible_knob_fails_loudly(
    entry_point: str,
    field: str,
    data_root: Path,
    tmp_path: Path,
) -> None:
    golden = _golden()
    if field == "rules":
        golden["job"][field] = {"broker_volume": {"min_volume": 1.0, "volume_step": 1.0}}
    elif field == "signal_exit_fill":
        # A valid literal that the grid cell still cannot express.
        golden["job"][field] = "next_open"
    else:
        golden["job"][field] = "2023-12-01"
    runner = diff.ENTRY_POINTS[entry_point]
    with pytest.raises(diff.UnsupportedGoldenError, match=field):
        runner(golden, data_root, STRATEGIES_DIR, tmp_path / "work")
