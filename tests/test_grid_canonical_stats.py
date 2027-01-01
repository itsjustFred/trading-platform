"""One stats convention for every grid/matrix cell (#596).

Every cell — routed through ``run_job`` or on the legacy direct path —
annualises with the manifest asset class and reports the full canonical
stats. The store symbols below are deliberately not crypto-shaped, so a
365-day annualisation can only come from the manifest.
"""

from __future__ import annotations

import json
import shutil
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

import runner.backtest_grid as backtest_grid
import runner.backtest_matrix as backtest_matrix
import runner.grid_tester as grid_tester
import runner.job as rjob
from runner import cli, grid_identity, optimizer, walkforward
from runner.engine_pkg import trading_engine
from runner.engines.registry import get_engine
from runner.fees import ZeroFeeModel
from runner.run_request import EngineRunRequest
from runner.stats import (
    STATS_CONVENTION_VERSION,
    compute_stats_for_result,
    record_data_dir,
)
from scripts import regenerate_backtests
from shared import ohlcv_store
from shared.constants import DATA_DIR
from shared.models import BacktestResult
from shared.venue_calendar import load_cached_calendar, save_cached_calendar
from tests.helpers import deterministic_ohlcv_frame, two_sided_ohlcv_frame

# Inside the store's 1500 hourly bars, so no runner tries to download.
WINDOW = {"start": "2024-01-01", "end": "2024-02-15"}
CANONICAL_KEYS = frozenset(
    {
        "total_trades", "win_rate", "profit_factor", "total_pnl", "total_return",
        "sharpe_ratio", "sortino_ratio", "calmar_ratio", "cagr",
        "max_drawdown_pct", "psr", "p_value", "equity_return_periods_per_year",
    }
)

#: A broker schedule that is open Monday to Friday only, like a crypto CFD's can be.
CTRADER_WEEKDAY_SCHEDULE = {
    "kind": "broker_schedule",
    "name": "ctrader-CVSCHED",
    "source": "ctrader",
    "symbol": "CVSCHED",
    "schedule_timezone": "UTC",
    "fetched_at": "2026-01-01T00:00:00+00:00",
    "schedule": [{"start_second": 86_400, "end_second": 6 * 86_400}],
    "holidays": [],
}


@pytest.fixture(autouse=True)
def _zero_fees(monkeypatch):
    monkeypatch.setattr(trading_engine, "resolve_fee_model", lambda params: ZeroFeeModel())


def _write_store(
    symbol: str, *, asset_class: str = "crypto", source: str = "gridstats"
) -> None:
    ohlcv_store.write_frame(
        DATA_DIR,
        source,
        symbol,
        "1h",
        two_sided_ohlcv_frame(deterministic_ohlcv_frame(periods=1500)),
        asset_class=asset_class,
    )


def _force_legacy(monkeypatch, module) -> None:
    monkeypatch.setattr(module, "probe_cell_job_spec", lambda **kw: (None, "test_forced"))


def _grid_tester_cell(symbol: str) -> dict:
    return grid_tester._run_grid_cell(
        get_engine("native"),
        str(rjob.resolve_strategy_path("example_sma")),
        strategy_slug="example_sma",
        symbol=symbol,
        timeframe="1h",
        capital=100_000.0,
        risk_per_trade_pct=0.01,
        **WINDOW,
    )


def _matrix_cell(symbol: str, monkeypatch, tmp_path: Path) -> dict:
    monkeypatch.setattr(backtest_matrix, "GRID_RESULTS_DIR", tmp_path / "grid_results")
    monkeypatch.setattr(backtest_matrix, "save_grid_result", lambda **kw: None)
    payload = backtest_matrix.run_strategy_grid(
        "example_sma", [symbol], ["1h"], **WINDOW
    )
    return payload["results"][symbol]["1h"]


def _backtest_grid_artifact(symbol: str, output_dir: Path, **overrides) -> tuple[dict, BacktestResult]:
    summary = backtest_grid.run_backtest_grid(
        strategy=str(rjob.resolve_strategy_path("example_sma")),
        symbols=[symbol],
        timeframes=["1h"],
        output_dir=output_dir,
        **{"save_sqlite": False, **WINDOW, **overrides},
    )
    row = summary["runs"][0]
    assert row["status"] in {"ok", "skipped_existing"}, row
    return row, BacktestResult.load(Path(row["output"]))


@pytest.mark.parametrize("runner_name", ["grid_tester", "backtest_matrix"])
def test_cell_reports_full_canonical_stats_under_manifest_asset_class(
    runner_name, monkeypatch, tmp_path
):
    symbol = f"CVA{runner_name[:2].upper()}"
    _write_store(symbol)
    module = {"grid_tester": grid_tester, "backtest_matrix": backtest_matrix}[runner_name]

    def run() -> dict:
        if module is grid_tester:
            return _grid_tester_cell(symbol)
        return _matrix_cell(symbol, monkeypatch, tmp_path)

    routed = run()
    _force_legacy(monkeypatch, module)
    legacy = run()

    for cell in (routed, legacy):
        assert cell["status"] == "success", cell
        assert CANONICAL_KEYS <= set(cell["stats"])
        assert cell["stats"]["equity_return_periods_per_year"] == 365.0
    assert legacy["stats"] == routed["stats"]
    sharpe_key = "sharpe_ratio" if module is grid_tester else "sharpe"
    for cell in (routed, legacy):
        assert cell[sharpe_key] == cell["stats"]["sharpe_ratio"]
        assert cell["total_trades"] == cell["stats"]["total_trades"]
        assert cell["cagr"] == cell["stats"]["cagr"]
        assert cell["max_drawdown_pct"] == cell["stats"]["max_drawdown_pct"]


def test_single_price_cell_has_metrics_under_manifest_asset_class():
    """A genuinely inexpressible cell (no ask side) is not a metric-less cell."""
    frame = two_sided_ohlcv_frame(deterministic_ohlcv_frame(periods=1500))
    single = frame[["timestamp"]].copy()
    for column in frame.columns:
        if column.startswith("bid_"):
            single[column.removeprefix("bid_")] = frame[column]
    ohlcv_store.write_frame(
        DATA_DIR, "gridstats", "CVSINGLE", "1h", single, asset_class="crypto"
    )

    cell = _grid_tester_cell("CVSINGLE")

    assert cell["spec_inexpressible"] is True
    assert cell["sharpe_ratio"] is not None
    assert cell["stats"]["equity_return_periods_per_year"] == 365.0


def test_backtest_grid_artifacts_agree_across_paths(monkeypatch, tmp_path):
    _write_store("CVGRID")
    routed_row, routed = _backtest_grid_artifact("CVGRID", tmp_path / "routed")
    _force_legacy(monkeypatch, backtest_grid)
    legacy_row, legacy = _backtest_grid_artifact("CVGRID", tmp_path / "legacy")

    assert routed.trades
    assert [t.to_dict() for t in legacy.trades] == [t.to_dict() for t in routed.trades]
    assert [p.to_dict() for p in legacy.equity_curve] == [
        p.to_dict() for p in routed.equity_curve
    ]
    assert legacy_row["sharpe_ratio"] == routed_row["sharpe_ratio"]
    for artifact in (routed, legacy):
        assert artifact.stats["equity_return_periods_per_year"] == 365.0
        # The persisted artifact carries the inputs its stats were computed
        # from, so a later recompute (resume, viewer) reproduces them.
        recomputed = compute_stats_for_result(artifact)
        assert recomputed["sharpe_ratio"] == artifact.stats["sharpe_ratio"]


def _cli_artifact(symbol: str, output: Path, monkeypatch) -> BacktestResult:
    argv = [
        "runner.cli", "run", "--engine", "native",
        "--strategy", str(rjob.resolve_strategy_path("example_sma")),
        "--symbols", symbol, "--timeframe", "1h",
        "--start", WINDOW["start"], "--end", WINDOW["end"],
        "--risk-pct", "0.01", "--output", str(output), "--skip-sqlite",
    ]
    monkeypatch.setattr(sys, "argv", argv)
    cli.main()
    return BacktestResult.load(output)


@pytest.mark.parametrize(
    ("symbol", "source", "asset_class", "periods"),
    [
        ("CVCLI", "gridstats", "crypto", 365.0),
        # Sessions of a US equity source: exchange holidays are not trading days.
        ("CVEQ", "yfinance", "equity", 252.0),
    ],
)
def test_a_single_cli_run_reports_the_stats_of_the_grid_cell(
    symbol, source, asset_class, periods, monkeypatch, tmp_path
):
    """``runner.cli run`` names no source, so the engine has to record what it read."""
    _write_store(symbol, asset_class=asset_class, source=source)

    row, cell = _backtest_grid_artifact(symbol, tmp_path / "grid")
    single = _cli_artifact(symbol, tmp_path / "single.trades.json", monkeypatch)

    assert row["total_trades"] > 0
    assert [t.pnl for t in single.trades] == [t.pnl for t in cell.trades]
    assert single.stats["equity_return_periods_per_year"] == periods
    assert {k: single.stats[k] for k in CANONICAL_KEYS} == {
        k: cell.stats[k] for k in CANONICAL_KEYS
    }


def test_backtest_grid_symbol_shape_is_only_the_fallback(tmp_path):
    """A manifest that says equities wins over anything the name suggests."""
    _write_store("BTCUSD", asset_class="equities")
    _row, artifact = _backtest_grid_artifact("BTCUSD", tmp_path / "out")
    assert artifact.stats["equity_return_periods_per_year"] == 252.0


def test_subprocess_cell_matches_the_in_process_cell(monkeypatch, tmp_path):
    """``runner.cli`` records no data source; the parent restamps the cell."""
    _write_store("CVSUB")
    # The stand-in child's output: the real child is told to save every bar.
    _row, in_process = _backtest_grid_artifact(
        "CVSUB", tmp_path / "in", equity_resolution="full"
    )

    def fake_cli(cmd, **kwargs):
        child = BacktestResult.from_dict(in_process.to_dict())
        child.meta.data.pop("execution_context")
        child.stats = {}
        child.save(Path(cmd[cmd.index("--output") + 1]))
        return SimpleNamespace(returncode=0, stdout="")

    monkeypatch.setattr(backtest_grid.subprocess, "run", fake_cli)
    row, artifact = _backtest_grid_artifact(
        "CVSUB", tmp_path / "sub", use_subprocess=True
    )

    assert artifact.meta.data["execution_context"]["data_source"] == "gridstats"
    assert artifact.stats["equity_return_periods_per_year"] == 365.0
    assert row["sharpe_ratio"] == in_process.stats["sharpe_ratio"]


def test_subprocess_cell_reports_a_missing_sqlite_row_without_failing(monkeypatch, tmp_path):
    """The artifact is stamped and resumable, so the cell is ok, as in-process."""
    _write_store("CVLOCK")
    _row, in_process = _backtest_grid_artifact("CVLOCK", tmp_path / "in")

    def fake_cli(cmd, **kwargs):
        in_process.save(Path(cmd[cmd.index("--output") + 1]))
        return SimpleNamespace(returncode=0, stdout="")

    def locked(_result):
        raise RuntimeError("database is locked")

    monkeypatch.setattr(backtest_grid.subprocess, "run", fake_cli)
    monkeypatch.setattr(backtest_grid.backtest_store, "save_result_to_sqlite", locked)
    output_dir = tmp_path / "sub"
    row, _artifact = _backtest_grid_artifact(
        "CVLOCK", output_dir, use_subprocess=True, save_sqlite=True
    )

    assert row["status"] == "ok"
    assert row["sqlite_persisted"] is False
    row, _artifact = _backtest_grid_artifact("CVLOCK", output_dir, skip_existing=True)
    assert row["status"] == "skipped_existing"


def test_resume_reuses_a_cell_whose_strategy_has_a_display_name(tmp_path):
    """The result names the strategy as its META does, not by its folder."""
    symbol = "CVNAMED"
    _write_store(symbol)
    strategy = str(rjob.resolve_strategy_path("channel_breakout"))

    def run_cell() -> tuple[dict, BacktestResult]:
        row = backtest_grid.run_backtest_grid(
            strategy=strategy,
            symbols=[symbol],
            timeframes=["1h"],
            output_dir=tmp_path,
            save_sqlite=False,
            skip_existing=True,
            **WINDOW,
        )["runs"][0]
        return row, BacktestResult.load(Path(row["output"]))

    first, artifact = run_cell()
    second, resumed = run_cell()

    assert artifact.meta.strategies == ["Intraday Channel Breakout"]
    assert (first["status"], second["status"]) == ("ok", "skipped_existing")
    assert resumed.meta.created_at == artifact.meta.created_at


def test_a_subprocess_cell_that_cannot_be_stamped_fails(monkeypatch, tmp_path):
    """``--resume`` has to refuse such an artifact, so the cell is not ok."""

    def fake_cli(cmd, **kwargs):
        Path(cmd[cmd.index("--output") + 1]).write_text("not an artifact", encoding="utf-8")
        return SimpleNamespace(returncode=0, stdout="")

    monkeypatch.setattr(backtest_grid.subprocess, "run", fake_cli)

    summary = backtest_grid.run_backtest_grid(
        strategy=str(rjob.resolve_strategy_path("example_sma")),
        symbols=["CVLOCK"],
        timeframes=["1h"],
        output_dir=tmp_path,
        save_sqlite=False,
        use_subprocess=True,
        **WINDOW,
    )
    row = summary["runs"][0]

    assert row["status"] == "failed"
    assert "could not be stamped" in row["error"]


def test_a_cached_broker_schedule_does_not_change_the_crypto_convention(tmp_path):
    """A cTrader crypto dataset stays at 365 days, whether or not a schedule is cached."""
    ohlcv_store.write_frame(
        DATA_DIR,
        "ctrader",
        "CVSCHED",
        "1h",
        two_sided_ohlcv_frame(deterministic_ohlcv_frame(periods=1500)),
        asset_class="crypto",
    )
    _row, before = _backtest_grid_artifact("CVSCHED", tmp_path / "before")
    save_cached_calendar(
        data_dir=DATA_DIR,
        source="ctrader",
        symbol="CVSCHED",
        payload=CTRADER_WEEKDAY_SCHEDULE,
    )
    _row, after = _backtest_grid_artifact("CVSCHED", tmp_path / "after")

    assert load_cached_calendar(data_dir=DATA_DIR, source="ctrader", symbol="CVSCHED")
    assert after.stats["equity_return_periods_per_year"] == 365.0
    assert after.stats["sharpe_ratio"] == before.stats["sharpe_ratio"]
    assert after.stats["p_value"] == before.stats["p_value"]


def _optimizer_trial_stats(symbol: str, data_dir: str = "") -> dict:
    strategy = rjob.resolve_strategy_path("example_sma")
    config = optimizer._window_config(
        EngineRunRequest(
            engine_name="native",
            strategy_name="example_sma",
            symbols=(symbol,),
            timeframe="1h",
            start_date=WINDOW["start"],
            end_date=WINDOW["end"],
            initial_capital=100_000.0,
            risk_per_trade_pct=0.01,
            modeling_resolution="open_close",
            parameters={},
        ),
        strategy,
    )
    config.data_dir = data_dir
    result = optimizer._run_native_backtest(config, strategy)
    stats = optimizer._canonical_stats(result)
    assert result.stats["sharpe_ratio"] == stats["sharpe_ratio"]
    return stats


def _walkforward_fold_stats(symbol: str, data_dir: str = "") -> dict:
    return walkforward._run_fold_backtest(
        engine=get_engine("native"),
        strategy=str(rjob.resolve_strategy_path("example_sma")),
        strategy_name="example_sma",
        symbols=[symbol],
        timeframe="1h",
        start=WINDOW["start"],
        end=WINDOW["end"],
        capital=100_000.0,
        risk_pct=0.01,
        max_position_exposure_pct=None,
        max_leverage=None,
        modeling_resolution="open_close",
        data_dir=data_dir,
        parameters={},
    )


def _regenerated_stats(symbol: str, data_dir: str = "") -> dict:
    saved: list[BacktestResult] = []
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(
            regenerate_backtests.backtest_store,
            "save",
            lambda result, *, path: saved.append(result),
        )
        regenerate_backtests._run_strategy(
            {
                "engine": "native",
                "strategy": "example_sma",
                "symbol": symbol,
                "timeframe": "1h",
                "start": WINDOW["start"],
                "end": WINDOW["end"],
            },
            rjob.resolve_strategy_path("example_sma"),
            data_dir=Path(data_dir or DATA_DIR),
            backtests_dir=Path("unused"),
        )
    return saved[0].stats


def test_an_empty_data_dir_is_recorded_as_the_default_store():
    result = SimpleNamespace(meta=SimpleNamespace(data={"kept": 1}))

    record_data_dir(result, "")

    assert result.meta.data == {"kept": 1, "data_dir": str(DATA_DIR)}


@pytest.mark.parametrize(
    ("symbol", "run"),
    [("CVOPT", _optimizer_trial_stats), ("CVWALK", _walkforward_fold_stats)],
)
def test_optimizer_and_walkforward_use_the_cached_broker_schedule(
    symbol, run, monkeypatch, tmp_path
):
    """Every path counts the trading days the broker schedule names (#834)."""
    _write_store(symbol, asset_class="forex", source="ctrader")
    weekday_grid = run(symbol)["sharpe_ratio"]
    save_cached_calendar(
        data_dir=DATA_DIR,
        source="ctrader",
        symbol=symbol,
        payload={
            **CTRADER_WEEKDAY_SCHEDULE,
            "name": f"ctrader-{symbol}",
            "symbol": symbol,
            "schedule": [{"start_second": 86_400, "end_second": 4 * 86_400}],
        },
    )

    cli = _cli_artifact(symbol, tmp_path / "cli.json", monkeypatch).stats
    stats = run(symbol)

    assert cli["sharpe_ratio"] != weekday_grid
    assert stats["sharpe_ratio"] == cli["sharpe_ratio"]
    assert stats["p_value"] == cli["p_value"]


@pytest.mark.parametrize(
    ("symbol", "run"),
    [
        ("CVOPTDIR", _optimizer_trial_stats),
        ("CVWALKDIR", _walkforward_fold_stats),
        ("CVREGENDIR", _regenerated_stats),
    ],
)
def test_every_direct_engine_run_uses_the_schedule_of_the_store_it_reads(
    symbol, run, tmp_path
):
    """A schedule in another store than the default one counts for runs on that store."""
    _write_store(symbol, asset_class="forex", source="ctrader")
    other = tmp_path / "other-store"
    shutil.copytree(DATA_DIR, other)
    save_cached_calendar(
        data_dir=other,
        source="ctrader",
        symbol=symbol,
        payload={
            **CTRADER_WEEKDAY_SCHEDULE,
            "name": f"ctrader-{symbol}",
            "symbol": symbol,
            "schedule": [{"start_second": 86_400, "end_second": 4 * 86_400}],
        },
    )

    default_store = run(symbol)
    other_store = run(symbol, str(other))

    assert other_store["max_drawdown_pct"] == default_store["max_drawdown_pct"]
    assert other_store["sharpe_ratio"] != default_store["sharpe_ratio"]


def test_identity_carries_stats_convention_version(tmp_path, monkeypatch):
    _write_store("CVIDENT")
    _row, artifact = _backtest_grid_artifact("CVIDENT", tmp_path / "out")
    identity = grid_identity.identity_from_result_meta(artifact.meta)
    assert identity["config"]["stats_convention_version"] == STATS_CONVENTION_VERSION
    assert grid_identity.data_staleness_reason(identity) is None


def test_resume_recomputes_an_artifact_from_an_older_stats_convention(tmp_path):
    _write_store("CVOLD")
    output_dir = tmp_path / "out"
    row, _artifact = _backtest_grid_artifact("CVOLD", output_dir)
    path = Path(row["output"])

    payload = json.loads(path.read_text(encoding="utf-8"))
    identity = payload["meta"]["data"][grid_identity.GRID_IDENTITY_KEY]
    del identity["config"]["stats_convention_version"]
    path.write_text(json.dumps(payload), encoding="utf-8")

    # The viewer has no request to compare against; it refuses on the version.
    reason = grid_identity.data_staleness_reason(identity)
    assert "stats convention" in (reason or "")

    row, _artifact = _backtest_grid_artifact("CVOLD", output_dir, skip_existing=True)
    assert row["status"] == "ok"


def test_best_row_is_the_row_behind_best_sharpe():
    """A measured 0.0 (a flat canonical curve) outranks a losing cell."""
    rows = [
        {"strategy": "s", "status": "ok", "symbol": "LOSS", "sharpe_ratio": -1.0},
        {"strategy": "s", "status": "ok", "symbol": "FLAT", "sharpe_ratio": 0.0},
    ]
    (overview,) = backtest_matrix.build_strategy_overview(rows)
    assert overview["best_sharpe"] == 0.0
    assert overview["best_symbol"] == "FLAT"


def test_no_best_cell_without_a_measured_sharpe():
    rows = [{"strategy": "s", "status": "ok", "symbol": "A", "sharpe_ratio": None}]
    (overview,) = backtest_matrix.build_strategy_overview(rows)
    assert overview["best_sharpe"] is None
    assert overview["best_symbol"] is None
    assert overview["best_run_id"] is None


def test_overview_sorts_a_flat_strategy_above_a_losing_and_an_unmeasured_one():
    rows = [
        {"strategy": name, "status": "ok", "symbol": "A", "sharpe_ratio": sharpe}
        for name, sharpe in (("none", None), ("loss", -1.0), ("flat", 0.0))
    ]
    overview = backtest_matrix.build_strategy_overview(rows)
    assert [row["strategy"] for row in overview] == ["flat", "loss", "none"]


def test_a_cell_reused_by_a_resumed_run_is_ranked_like_a_new_one():
    """The overview of a resumed matrix used to rank only the new cells (#872)."""
    rows = [
        {
            "strategy": "s",
            "status": "skipped_existing",
            "symbol": "REUSED",
            "run_id": "r1",
            "sharpe_ratio": 2.0,
            "net_profit_pct": 9.0,
            "total_trades": 4,
        },
        {
            "strategy": "s",
            "status": "ok",
            "symbol": "NEW",
            "run_id": "r2",
            "sharpe_ratio": 1.0,
            "net_profit_pct": 3.0,
            "total_trades": 5,
        },
        {"strategy": "s", "status": "failed", "symbol": "BAD", "sharpe_ratio": 99.0},
    ]
    (overview,) = backtest_matrix.build_strategy_overview(rows)
    assert (overview["best_symbol"], overview["best_run_id"]) == ("REUSED", "r1")
    assert (overview["best_sharpe"], overview["best_net_profit_pct"]) == (2.0, 9.0)
    assert overview["total_trades"] == 9
    assert (overview["ok_cells"], overview["skipped_existing_cells"]) == (1, 1)
    assert overview["failed_cells"] == 1
