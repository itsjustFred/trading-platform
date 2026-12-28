"""Saved backtests keep one equity point per UTC day unless asked otherwise.

Stats are computed from the full curve before it is compacted, and nothing may
recompute them from the compacted one afterwards.
"""

from __future__ import annotations

import json
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pandas as pd
import pytest

import runner.backtest_grid as bg
import runner.cli as runner_cli
import runner.job_viewer as job_viewer
from runner import portfolio_optimizer
from runner.daily_equity import align_to_common_days, compact_equity_for_storage
from runner.stats import (
    compute_stats_for_result,
    daily_returns_for_result,
    merge_canonical_stats,
)
from scripts import recalculate_backtest_stats as recalc
from shared import backtest_store
from shared.models import BacktestMeta, BacktestResult, EquityPoint, IndicatorSeries
from viewer.routers import backtests as backtests_router

MARKER = "equity_storage"


def _result(equity_of_hour, *, hours: int = 96, run_id: str = "eq") -> BacktestResult:
    start = datetime(2024, 1, 1, tzinfo=timezone.utc)
    curve = [
        EquityPoint(time=(start + timedelta(hours=hour)).isoformat(), equity=equity_of_hour(hour))
        for hour in range(hours)
    ]
    return BacktestResult(
        meta=BacktestMeta(
            id=run_id,
            created_at="2024-01-05T00:00:00+00:00",
            engine="native",
            strategies=["demo"],
            backtest_start="2024-01-01",
            backtest_end="2024-01-04",
            initial_capital=10_000.0,
            data={"symbols": ["AAPL"], "timeframes": ["1h"]},
        ),
        trades=[],
        equity_curve=curve,
    )


def _intraday_dip(hour: int) -> float:
    """Day two falls to half the account at noon and recovers by the close."""
    return 5_000.0 if hour == 36 else 10_000.0 + hour


def _intraday_ruin(hour: int) -> float:
    return -10.0 if hour == 36 else 10_000.0 + hour


def _points(result: BacktestResult) -> list[tuple[str, float]]:
    return [(point.time, point.equity) for point in result.equity_curve]


def test_compaction_keeps_first_point_and_each_day_close():
    result = _result(_intraday_dip)
    full = _points(result)

    compact_equity_for_storage(result)

    assert _points(result) == [full[0], full[23], full[47], full[71], full[95]]
    assert result.meta.data[MARKER] == {"resolution": "daily", "original_points": 96}
    assert result.meta.data["equity_frequency"] == "daily"


def test_compaction_is_idempotent():
    result = _result(_intraday_ruin)
    compact_equity_for_storage(result)
    once = result.to_dict()
    compact_equity_for_storage(result)
    assert result.to_dict() == once


def test_compaction_keeps_the_first_non_positive_point():
    result = _result(lambda hour: -1.0 * hour if hour >= 30 else 10_000.0)
    full = _points(result)
    compact_equity_for_storage(result)
    assert full[30] in _points(result)
    assert full[31] not in _points(result)


def test_already_daily_curve_is_left_untouched():
    result = _result(_intraday_dip)
    result.equity_curve = result.equity_curve[23::24]
    before = result.to_dict()
    compact_equity_for_storage(result)
    assert result.to_dict() == before


def test_unparseable_timestamp_leaves_the_curve_untouched():
    result = _result(_intraday_dip)
    result.equity_curve[5] = EquityPoint(time="not-a-time", equity=10_000.0)
    before = result.to_dict()
    compact_equity_for_storage(result)
    assert result.to_dict() == before


def test_utc_day_decides_the_bucket():
    result = _result(_intraday_dip, hours=0)
    result.equity_curve = [
        EquityPoint(time="2024-01-01T00:00:00+00:00", equity=1.0),
        EquityPoint(time="2024-01-01T12:00:00+00:00", equity=2.0),
        # 2024-01-02 04:00 UTC.
        EquityPoint(time="2024-01-01T23:00:00-05:00", equity=3.0),
    ]
    compact_equity_for_storage(result)
    assert [point.equity for point in result.equity_curve] == [1.0, 2.0, 3.0]
    assert MARKER not in result.meta.data


def test_compacted_artifact_keeps_the_stored_stats():
    result = _result(_intraday_dip)
    merge_canonical_stats(result)
    full_stats = dict(result.stats)
    assert full_stats["max_drawdown_pct"] == pytest.approx(-0.5, abs=0.01)

    compact_equity_for_storage(result)

    assert compute_stats_for_result(result) == full_stats
    merge_canonical_stats(result)
    assert result.stats == full_stats


def test_ruin_inside_a_day_is_still_flagged_after_save_and_load(tmp_path):
    result = _result(_intraday_ruin, run_id="ruin_cell")
    merge_canonical_stats(result)
    assert result.stats["ruined"] is True
    compact_equity_for_storage(result)
    path = tmp_path / "ruin.trades.json"
    backtest_store.save(result, path=path)

    for loaded in (BacktestResult.load(path), backtest_store.load_backtest_result("ruin_cell")):
        merge_canonical_stats(loaded)
        assert loaded.stats["ruined"] is True
        assert min(point.equity for point in loaded.equity_curve) == -10.0


# ─── Grid ───────────────────────────────────────────────────────────────────


@pytest.fixture
def grid(tmp_path: Path, monkeypatch):
    """Run a one-cell grid against a canned intraday result."""
    strategy = tmp_path / "demo.py"
    strategy.write_text("STRATEGY_META = {'name': 'demo'}\n", encoding="utf-8")
    monkeypatch.setattr(bg, "require_generated_strategy_approval", lambda strategy: None)
    monkeypatch.setattr(bg, "detect_strategy_type", lambda path: bg.StrategyType.MARKET_DATA)
    monkeypatch.setattr(bg, "ensure_backtest_data", lambda **kwargs: [])
    monkeypatch.setattr(bg, "probe_cell_job_spec", lambda **kwargs: (None, "test_forced"))
    engine_runs: list[int] = []

    def fake_run(request, **kwargs):
        engine_runs.append(1)
        return _result(_intraday_dip)

    monkeypatch.setattr(bg, "_run_legacy_cell", fake_run)

    def run(**overrides):
        options = {
            "strategy": str(strategy),
            "symbols": ["AAPL"],
            "timeframes": ["1h"],
            "start": "2024-01-01",
            "end": "2024-01-04",
            "engine": "native",
            "capital": 10_000.0,
            "risk_pct": 0.01,
            "output_dir": tmp_path / "out",
            "data_dir": str(tmp_path),
            **overrides,
        }
        summary = bg.run_backtest_grid(**options)
        record = summary["runs"][0]
        assert record["status"] in {"ok", "skipped_existing"}, record.get("error")
        return record

    return SimpleNamespace(run=run, engine_runs=engine_runs, out=tmp_path / "out")


def _full_drawdown() -> float:
    result = _result(_intraday_dip)
    merge_canonical_stats(result)
    return result.stats["max_drawdown_pct"]


def _assert_daily_with_full_stats(record) -> None:
    artifact = BacktestResult.load(record["output"])
    row = backtest_store.load_backtest_result(record["run_id"])
    for stored in (artifact, row):
        assert stored is not None
        assert len(stored.equity_curve) == 5
        assert stored.meta.data[MARKER]["original_points"] == 96
        assert stored.stats["max_drawdown_pct"] == _full_drawdown()


def test_grid_stores_a_daily_curve_with_full_curve_stats(grid):
    record = grid.run()
    _assert_daily_with_full_stats(record)
    assert record["max_drawdown_pct"] == _full_drawdown()


def test_grid_resume_keeps_the_stored_stats(grid):
    grid.run()
    record = grid.run(skip_existing=True)
    assert record["status"] == "skipped_existing"
    assert record["max_drawdown_pct"] == _full_drawdown()
    _assert_daily_with_full_stats(record)


def test_recalculate_script_keeps_the_stored_stats(grid, capsys):
    record = grid.run()
    recalc._recalculate_json_backtests(grid.out, dry_run=False)
    recalc._recalculate_sqlite_backtests(dry_run=False)
    _assert_daily_with_full_stats(record)
    assert "saved with one point per day" in capsys.readouterr().out


def test_grid_full_resolution_keeps_every_point(grid):
    record = grid.run(equity_resolution="full")
    artifact = BacktestResult.load(record["output"])
    assert _points(artifact) == _points(_result(_intraday_dip))
    assert MARKER not in artifact.meta.data


def test_grid_resume_with_full_reruns_a_compacted_cell(grid):
    grid.run()
    record = grid.run(skip_existing=True, equity_resolution="full")
    assert record["status"] == "ok"
    assert len(grid.engine_runs) == 2
    assert len(BacktestResult.load(record["output"]).equity_curve) == 96


def test_grid_resume_keeps_every_point_of_a_reused_full_artifact(grid):
    """A plain ``--resume`` must not discard data an earlier run asked to keep."""
    grid.run(equity_resolution="full")
    record = grid.run(skip_existing=True)
    assert record["status"] == "skipped_existing"
    assert len(grid.engine_runs) == 1
    artifact = BacktestResult.load(record["output"])
    assert _points(artifact) == _points(_result(_intraday_dip))
    assert MARKER not in artifact.meta.data
    assert artifact.stats["max_drawdown_pct"] == _full_drawdown()
    assert record["max_drawdown_pct"] == _full_drawdown()


def test_grid_rejects_an_unknown_resolution(grid):
    with pytest.raises(ValueError, match="equity_resolution"):
        grid.run(equity_resolution="weekly")


@pytest.mark.parametrize("resolution, points", [("daily", 5), ("full", 96)])
def test_subprocess_cell_is_compacted_by_the_parent(tmp_path, resolution, points):
    """The child saves every bar so the parent recomputes stats from all of them."""
    command = bg.build_cli_command(
        strategy="demo",
        symbol="AAPL",
        timeframe="1h",
        start="2024-01-01",
        end="2024-01-04",
        engine="native",
        capital=10_000.0,
        risk_pct=None,
        output_path=tmp_path / "cell.trades.json",
    )
    assert command[command.index("--equity-resolution") + 1] == "full"

    path = tmp_path / "cell.trades.json"
    _result(_intraday_dip).save(path)
    identity = {"fingerprint": "x", "config": {"symbol": "AAPL", "timeframe": "1h"}}
    assert bg._stamp_cell_identity(
        path, identity, data_root=str(tmp_path), equity_resolution=resolution
    )
    stamped = BacktestResult.load(path)
    assert len(stamped.equity_curve) == points
    assert stamped.stats["max_drawdown_pct"] == _full_drawdown()


# ─── CLI and job_viewer ─────────────────────────────────────────────────────


@pytest.mark.parametrize("command", ["run", "grid", "matrix"])
def test_cli_defaults_to_daily_and_accepts_full(command):
    parser = runner_cli.build_parser()
    argv = [command]
    if command == "run":
        argv += ["--strategy", "demo"]
    elif command == "grid":
        argv += ["--strategy", "demo"]
    assert parser.parse_args(argv).equity_resolution == "daily"
    assert parser.parse_args([*argv, "--equity-resolution", "full"]).equity_resolution == "full"
    with pytest.raises(SystemExit):
        parser.parse_args([*argv, "--equity-resolution", "weekly"])


@pytest.mark.parametrize("command, target", [("grid", "run_backtest_grid"), ("matrix", "run_backtest_matrix")])
def test_cli_forwards_storage_options(monkeypatch, command, target):
    captured: dict = {}

    def fake(**kwargs):
        captured.update(kwargs)
        return {"runs": [], "failed": 0, "failed_cells": []}

    monkeypatch.setattr(runner_cli, target, fake)
    argv = [command, "--equity-resolution", "full", "--keep-indicators"]
    if command == "grid":
        argv += ["--strategy", "demo"]
    args = runner_cli.build_parser().parse_args(argv)
    args.func(args)
    assert captured["equity_resolution"] == "full"
    assert captured["keep_indicators"] is True


@pytest.mark.parametrize(
    "flags, points, indicators",
    [
        ([], 5, 0),
        (["--equity-resolution", "full"], 96, 0),
        (["--keep-indicators"], 5, 1),
    ],
)
def test_job_viewer_run_applies_storage_options(tmp_path, monkeypatch, flags, points, indicators):
    result = _result(_intraday_dip)
    merge_canonical_stats(result)
    result.indicators = [IndicatorSeries(name="sma", type="overlay", data=[])]
    result_path = tmp_path / "result.json"
    result.save(result_path)

    job = SimpleNamespace(
        modeling_resolution="open_close",
        timeframes=["1h"],
        symbols=["AAPL"],
        range=SimpleNamespace(
            start=date(2024, 1, 1), end=date(2024, 1, 4)
        ),
    )
    monkeypatch.setattr(job_viewer, "load_spec", lambda path: SimpleNamespace(is_single_job=True))
    monkeypatch.setattr(job_viewer, "expand_jobs", lambda spec: [job])
    monkeypatch.setattr(job_viewer, "check_backtest_data_gaps", lambda **kwargs: None)
    monkeypatch.setattr(
        job_viewer, "run_job", lambda *a, **k: SimpleNamespace(result_path=result_path)
    )
    out_dir = tmp_path / "backtests"

    argv = [
        "run", "--spec", str(tmp_path / "spec.json"), "--name", "demo",
        "--data-dir", str(tmp_path), "--backtests-dir", str(out_dir), *flags,
    ]
    assert job_viewer.main(argv) == 0

    [path] = out_dir.glob("*.trades.json")
    stored = json.loads(path.read_text(encoding="utf-8"))
    assert len(stored["equity_curve"]) == points
    assert len(stored.get("indicators") or []) == indicators
    assert stored["stats"]["max_drawdown_pct"] == _full_drawdown()


@pytest.mark.parametrize("stored", ["not-a-number", None, 10**400, float("inf"), "-5"])
def test_compaction_reads_stored_equity_like_the_stats_do(stored):
    """A legacy artifact can hold anything; what counts as ruin there is kept here."""
    result = _result(_intraday_dip)
    result.equity_curve[30] = EquityPoint(time=result.equity_curve[30].time, equity=stored)
    compact_equity_for_storage(result)
    assert stored in [point.equity for point in result.equity_curve]
    assert len(result.equity_curve) == 6


def test_out_of_order_curve_is_left_untouched():
    result = _result(_intraday_dip)
    result.equity_curve[3], result.equity_curve[60] = (
        result.equity_curve[60],
        result.equity_curve[3],
    )
    before = result.to_dict()
    compact_equity_for_storage(result)
    assert result.to_dict() == before


def test_unknown_resolution_is_refused_before_the_backtest_runs(tmp_path, monkeypatch):
    def not_reached(*args, **kwargs):
        raise AssertionError("the run started")

    monkeypatch.setattr(job_viewer, "load_spec", not_reached)
    with pytest.raises(ValueError, match="equity_resolution"):
        job_viewer.run_spec_backtest(
            tmp_path / "spec.json", name="demo", equity_resolution="weekly"
        )
    monkeypatch.setattr(runner_cli, "_resolve_strategy_type", not_reached)
    with pytest.raises(ValueError, match="equity_resolution"):
        runner_cli.cmd_run(SimpleNamespace(strategy="demo", equity_resolution="weekly"))


@pytest.mark.parametrize("curve", [_intraday_dip, _intraday_ruin])
def test_daily_returns_are_the_same_from_a_compacted_curve(curve):
    """They use each UTC day's last point up to a ruin, and compaction keeps both."""
    result = _result(curve)
    full = daily_returns_for_result(result)
    assert full is not None
    assert len(full) > 0
    compact_equity_for_storage(result)
    assert MARKER in result.meta.data
    pd.testing.assert_series_equal(daily_returns_for_result(result), full)


def test_compaction_keeps_a_point_at_exactly_zero():
    result = _result(lambda hour: 0.0 if hour == 36 else 10_000.0)
    full = _points(result)
    compact_equity_for_storage(result)
    assert full[36] in _points(result)


def test_two_points_at_the_same_time_are_not_out_of_order():
    result = _result(_intraday_dip)
    result.equity_curve.insert(10, result.equity_curve[10])
    compact_equity_for_storage(result)
    assert len(result.equity_curve) == 5


# --------------------------------------------------------------------------
# Combining saved curves: the last bar of a day has another time per timeframe
# --------------------------------------------------------------------------

DAY = 86_400
COMBINED_DAYS = 40


def _bar_curve(step: int, *, daily: bool, sign: float = 1.0) -> list[tuple[int, float]]:
    """Unix-second curve with bars every ``step`` seconds, as saved."""
    start = int(datetime(2024, 1, 1, tzinfo=timezone.utc).timestamp())
    result = _result(lambda _hour: 0.0, hours=0)
    result.equity_curve = [
        EquityPoint(
            time=datetime.fromtimestamp(start + offset, tz=timezone.utc).isoformat(),
            equity=10_000.0 + offset / DAY * 10 + sign * 50 * (offset // DAY % 3),
        )
        for offset in range(0, COMBINED_DAYS * DAY, step)
    ]
    if daily:
        compact_equity_for_storage(result)
    return [
        (int(datetime.fromisoformat(point.time).timestamp()), point.equity)
        for point in result.equity_curve
    ]


@pytest.mark.parametrize("other_step", [900, 4 * 3600, DAY])
@pytest.mark.parametrize("other_daily", [True, False])
def test_optimizer_combines_a_daily_curve_with_another_timeframe(
    monkeypatch, tmp_path, other_step, other_daily
):
    curves = {
        "a": _bar_curve(3600, daily=True),
        "b": _bar_curve(other_step, daily=other_daily, sign=-1.0),
    }
    monkeypatch.setattr(
        portfolio_optimizer,
        "_load_strategy_equity",
        lambda name: [
            portfolio_optimizer.StrategyEquityPoint(time=time, equity=equity)
            for time, equity in curves[name]
        ],
    )
    monkeypatch.setattr(portfolio_optimizer, "OPTIMIZATIONS_DIR", tmp_path)

    result = portfolio_optimizer.optimize_portfolio_allocation(["a", "b"], n_trials=2)

    assert result.get("status") != "error", result.get("message")
    assert result["equity_window"]["fit_first"].startswith("2024-01-01")
    assert result["equity_window"]["fit_last"].startswith("2024-02-09")


@pytest.mark.parametrize("other_step", [900, 4 * 3600, DAY])
def test_comparison_combines_daily_curves_of_different_timeframes(monkeypatch, other_step):
    """Through the endpoint's own payload: the viewer hands the times on as floats."""
    results = {}
    for name, step in (("a", 3600), ("b", other_step)):
        results[name] = _result(lambda _hour: 0.0, hours=0, run_id=name)
        results[name].equity_curve = [
            EquityPoint(
                time=datetime.fromtimestamp(time, tz=timezone.utc).isoformat(), equity=equity
            )
            for time, equity in _bar_curve(step, daily=True)
        ]
    monkeypatch.setattr(backtests_router._vh, "_load_result", results.get)

    combined = backtests_router._compare_backtests_payload("a,b")["combined_view"]

    assert combined["errors"] == []
    assert combined["combined_stats"]["overlapping_days"] == COMBINED_DAYS


def test_common_days_keep_each_close_and_a_ruin_within_the_day():
    first = [(0, 10.0), (DAY - 3600, 11.0), (DAY + 3600, -1.0), (2 * DAY - 3600, 12.0),
             (3 * DAY - 3600, 13.0)]
    second = [(hour * 3600, 100.0 + hour) for hour in range(0, 72, 4)]
    assert align_to_common_days([first, second]) == [
        [(0, 11.0), (DAY, -1.0), (2 * DAY, 13.0)],
        [(0, 120.0), (DAY, 144.0), (2 * DAY, 168.0)],
    ]


def test_common_days_keep_a_ruin_at_exactly_zero_and_sort_the_points():
    first = [(DAY + 7200, 9.0), (DAY + 3600, 0.0), (3600, 10.0), (2 * DAY + 3600, 11.0)]
    second = [(day * DAY, 100.0 + day) for day in range(3)]
    assert align_to_common_days([first, second])[0] == [(0, 10.0), (DAY, 0.0), (2 * DAY, 11.0)]


def test_curves_that_need_no_common_days_are_left_alone():
    hourly = _bar_curve(3600, daily=False)
    four_hourly = _bar_curve(4 * 3600, daily=False)
    assert align_to_common_days([hourly, four_hourly]) == [hourly, four_hourly]
    same_times = _bar_curve(3600, daily=True)
    assert align_to_common_days([same_times, same_times]) == [same_times, same_times]
