"""The matrix overview artifact's ``generated_at`` must be a parseable UTC stamp.

The generator used to stamp ``datetime.utcnow()`` (deprecated, and a naive
time). The rewrite keeps the wall clock UTC and appends a single ``Z``; pin that
the stamp stays a single-offset ISO-8601 instant a consumer can parse, rather
than drifting into ``+00:00Z`` (two offsets, unparseable).
"""

from __future__ import annotations

import importlib.util
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT = REPO_ROOT / "scripts" / "generate_matrix_grid_overview.py"
EMPTY_REPORT = json.dumps({"strategies": [], "started_at": None, "updated_at": None})


def _load_generator() -> Any:
    spec = importlib.util.spec_from_file_location("matrix_grid_overview_under_test", str(SCRIPT))
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _matrix_dir(tmp_path: Path, report: str = EMPTY_REPORT) -> Path:
    base = tmp_path / "matrix"
    base.mkdir()
    (base / "matrix_run_report.json").write_text(report, encoding="utf-8")
    return base


def test_generated_at_is_a_parseable_utc_z_timestamp(tmp_path: Path) -> None:
    """The artifact's stamp parses as ISO-8601 with exactly one, terminal, Z."""
    stamp = _load_generator().build_overview(_matrix_dir(tmp_path))["generated_at"]

    assert stamp.endswith("Z")
    assert stamp.count("Z") == 1
    parsed = datetime.fromisoformat(stamp)
    assert parsed.tzinfo is not None
    assert parsed.utcoffset() == timezone.utc.utcoffset(parsed)


def test_generated_at_has_no_double_offset(tmp_path: Path) -> None:
    """The stamp carries no second offset before the Z (the tzinfo=None fix)."""
    stamp = _load_generator().build_overview(_matrix_dir(tmp_path))["generated_at"]

    body = stamp[:-1]
    assert "+" not in body
    assert not body.endswith("-00:00")


def test_the_written_artifact_carries_the_same_stamp(tmp_path: Path) -> None:
    """What lands in the artifact file is the stamped overview itself."""
    module = _load_generator()
    base = _matrix_dir(tmp_path)
    out = tmp_path / "public" / "overview.json"
    overview = module.build_overview(base)

    with patch.object(module, "build_overview", lambda path: overview if path == base else None):
        module.main(["--base", str(base), "--out", str(out)])

    payload = json.loads(out.read_text(encoding="utf-8"))
    assert payload == overview
    # Only the two-offset form ("+00:00Z") fails this parse. `fromisoformat`
    # has read a terminal "Z" as UTC since 3.11, so the retired naive
    # `utcnow().isoformat() + "Z"` produced the very same string and is NOT
    # rejected here; the clock that stamp came from is pinned by
    # `test_the_stamp_comes_from_utc_not_the_machine_clock` below.
    datetime.fromisoformat(payload["generated_at"])


def test_the_stamp_comes_from_utc_not_the_machine_clock(tmp_path: Path) -> None:
    """The wall clock behind ``generated_at`` is UTC, not the machine's.

    The retired form (``datetime.utcnow().isoformat() + "Z"``) yields the same
    string the aware form yields on a UTC machine, and every assertion about the
    stamp itself therefore accepts both - which is why this pins the clock the
    generator asks for: ``datetime.now`` must be handed UTC, never the local
    zone and never nothing. A naive ``utcnow()`` never calls ``now`` at all, and
    a local ``datetime.now()`` calls it with no zone, so neither passes.
    """
    seen: list[object] = []

    class _RecordingDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            seen.append(tz)
            return datetime(2026, 11, 20, 22, 13, 5, tzinfo=tz)

    module = _load_generator()
    with patch.object(module, "datetime", _RecordingDatetime):
        overview = module.build_overview(_matrix_dir(tmp_path))

    assert seen == [timezone.utc]
    assert overview["generated_at"] == "2026-11-20T22:13:05Z"


def test_failed_cells_emit_null_metrics_not_zero(tmp_path: Path) -> None:
    """A cell that never measured a metric stores null, not a fabricated 0.

    ``runner/backtest_grid.py`` failed cells carry no metric keys; the
    overview must keep them null so the artifact cannot print "+0.00%"
    beside the cell's other em-dashes, and ``build_summary`` must refuse to
    fold an unmeasured cell into ``total_pnl`` as a zero (G22).
    """
    report = json.dumps(
        {
            "strategies": [
                {
                    "strategy": "strat_a",
                    "status": "done",
                    "ok": 1,
                    "failed": 1,
                    "requested": 2,
                    "trades": 3,
                }
            ],
            "started_at": None,
            "updated_at": None,
        }
    )
    grid = json.dumps(
        {
            "capital": 100000,
            "matrix_csv": "grid.csv",
            "runs": [
                {
                    "symbol": "EURUSD",
                    "timeframe": "H1",
                    "status": "failed",
                    "returncode": 1,
                    "run_id": "r-fail",
                },
                {
                    "symbol": "GBPUSD",
                    "timeframe": "H1",
                    "status": "ok",
                    "returncode": 0,
                    "run_id": "r-ok",
                    "total_pnl": 100.0,
                    "net_profit_pct": 0.1,
                    "sharpe": 1.0,
                    "total_trades": 3,
                },
            ],
        }
    )
    base = _matrix_dir(tmp_path, report)
    (base / "strat_a").mkdir()
    (base / "strat_a" / "grid_summary.json").write_text(grid, encoding="utf-8")
    overview = _load_generator().build_overview(base)

    rows = {(row["symbol"], row["timeframe"]): row for row in overview["rows"]}
    failed = rows[("EURUSD", "H1")]
    for key in (
        "total_pnl",
        "net_profit_pct",
        "sharpe",
        "cagr",
        "max_drawdown_pct",
        "win_rate",
        "total_trades",
    ):
        assert failed[key] is None, f"failed cell must keep {key} unknown"

    summary = overview["strategy_summaries"][0]
    assert summary["total_pnl"] is None, (
        "one unmeasured cell must make the strategy total unknown, not a "
        "sum of the measured subset"
    )
    assert summary["total_trades"] is None, (
        "one unmeasured cell must make the trade count unknown, not a "
        "count of the measured subset"
    )


def test_as_float_rejects_bool() -> None:
    """A boolean is not a measurement: as_float must not read True as 1.0."""
    module = _load_generator()

    assert module.as_float(True) is None
    assert module.as_float(False) is None


def test_psr_is_the_runs_own_psr_when_the_artifact_has_one(tmp_path: Path) -> None:
    """The overview used to estimate PSR from per-trade returns annualised with
    sqrt(252) (a daily factor), which put PSR at 1.000 for most cells while the
    backtest itself reported e.g. 0.9185. The run's own stat wins."""
    module = _load_generator()
    artifact = tmp_path / "cell.trades.json"
    pnls = [500.0, -200.0, 800.0, -100.0, 300.0, 400.0]
    artifact.write_text(
        json.dumps(
            {
                "meta": {"initial_capital": 100000.0},
                "trades": [{"pnl": pnl} for pnl in pnls],
                "stats": {"psr": 0.9185},
            }
        ),
        encoding="utf-8",
    )

    assert module.compute_psr_from_trades(str(artifact), 100000.0) == 0.9185


def test_psr_falls_back_to_the_trade_estimate_for_artifacts_without_one(tmp_path: Path) -> None:
    module = _load_generator()
    artifact = tmp_path / "legacy.trades.json"
    artifact.write_text(
        json.dumps({"meta": {}, "trades": [{"pnl": p} for p in (500.0, -200.0, 800.0, -100.0)]}),
        encoding="utf-8",
    )

    estimate = module.compute_psr_from_trades(str(artifact), 100000.0)

    assert estimate is not None
    assert 0.0 <= estimate <= 1.0


def test_a_psr_the_engine_declared_undefined_stays_unknown(tmp_path: Path) -> None:
    module = _load_generator()
    trades = [{"pnl": p} for p in (500.0, -200.0, 800.0, -100.0)]
    declared_null = tmp_path / "null.trades.json"
    declared_null.write_text(
        json.dumps({"meta": {}, "trades": trades, "stats": {"psr": None, "undefined_metrics": ["psr"]}}),
        encoding="utf-8",
    )
    out_of_range = tmp_path / "corrupt.trades.json"
    out_of_range.write_text(json.dumps({"meta": {}, "trades": trades, "stats": {"psr": 42}}), encoding="utf-8")

    assert module.compute_psr_from_trades(str(declared_null), 100000.0) is None
    assert module.compute_psr_from_trades(str(out_of_range), 100000.0) is None


def test_a_malformed_artifact_has_no_psr_instead_of_breaking_the_overview(tmp_path: Path) -> None:
    module = _load_generator()
    artifact = tmp_path / "malformed.trades.json"
    artifact.write_text("[]", encoding="utf-8")

    assert module.compute_psr_from_trades(str(artifact), 100000.0) is None


def test_rejected_signal_count_separates_none_from_unknown(tmp_path: Path) -> None:
    """The Matrix page shows refused entries (#801); a broken artifact must not read as 0."""
    count = _load_generator().rejected_signal_count

    def artifact(name: str, payload: Any) -> str:
        path = tmp_path / name
        path.write_text(json.dumps(payload), encoding="utf-8")
        return str(path)

    assert count(artifact("some", {"stats": {"rejected_signals": {"count": 57, "entries": []}}})) == 57
    assert count(artifact("none", {"stats": {"psr": 0.5}})) == 0
    assert count(artifact("odd", {"stats": {"rejected_signals": {"count": "57"}}})) is None
    assert count(artifact("bare", {"trades": []})) is None
    assert count(str(tmp_path / "missing")) is None
    assert count("") is None


def test_importing_the_generator_reads_and_writes_nothing() -> None:
    """An import used to rewrite the overview file of the live checkout (#872)."""
    with (
        patch.object(Path, "open", side_effect=AssertionError("import opened a file")),
        patch.object(Path, "mkdir", side_effect=AssertionError("import made a directory")),
    ):
        module = _load_generator()

    assert module.DEFAULT_OUT == REPO_ROOT / "frontend" / "public" / "matrix-grid-overview.json"


def test_a_reused_cell_counts_as_ok(tmp_path: Path) -> None:
    report = json.dumps({"strategies": [{"strategy": "s", "status": "done"}]})
    base = _matrix_dir(tmp_path, report)
    (base / "s").mkdir()
    runs = [
        {"symbol": symbol, "timeframe": "1h", "status": status}
        for symbol, status in (("A", "ok"), ("B", "skipped_existing"), ("C", "failed"))
    ]
    (base / "s" / "grid_summary.json").write_text(json.dumps({"runs": runs}), encoding="utf-8")

    counts = _load_generator().build_overview(base)["counts"]
    assert (counts["rows"], counts["ok_rows"], counts["failed_rows"]) == (3, 2, 1)


def test_a_matrix_without_a_report_is_read_from_its_strategy_directories(tmp_path: Path) -> None:
    """``runner.cli matrix`` writes no ``matrix_run_report.json``."""
    runs = [
        {"symbol": "A", "timeframe": "1h", "status": "ok", "started_at": "2026-01-02", "finished_at": "2026-01-02"},
        {"symbol": "B", "timeframe": "1h", "status": "skipped_existing", "started_at": "2026-01-01", "finished_at": "2026-01-03"},
        {"symbol": "C", "timeframe": "1h", "status": "failed"},
    ]
    (tmp_path / "s").mkdir()
    (tmp_path / "s" / "grid_summary.json").write_text(json.dumps({"runs": runs}), encoding="utf-8")

    (tmp_path / "s" / "a.trades.json").write_text("{}", encoding="utf-8")
    skipped = [{"strategy": "bad", "status": "skipped_unavailable", "error": "no module"}]
    (tmp_path / "matrix_summary.json").write_text(
        json.dumps({"skipped_strategies": skipped}), encoding="utf-8"
    )

    overview = _load_generator().build_overview(tmp_path)

    assert overview["counts"]["ok_rows"] == 2
    (blocked,) = overview["blocked_strategies"]
    assert (blocked["strategy"], blocked["blocked_reason"]) == ("bad", "no module")
    (summary,) = overview["strategy_summaries"]
    assert summary["strategy"] == "s"
    assert [summary[key] for key in ("ok", "failed", "skipped_existing", "requested")] == [2, 1, 1, 3]
    assert summary["trades"] == 1
    assert (overview["report_started_at"], overview["report_updated_at"]) == ("2026-01-01", "2026-01-03")


def test_a_directory_without_matrix_results_is_refused(tmp_path: Path) -> None:
    with pytest.raises(SystemExit, match="holds neither"):
        _load_generator().build_overview(tmp_path)


def test_the_defaults_are_used_without_arguments(tmp_path: Path) -> None:
    module = _load_generator()
    out = tmp_path / "public" / "overview.json"
    with (
        patch.object(module, "DEFAULT_BASE", _matrix_dir(tmp_path)),
        patch.object(module, "DEFAULT_OUT", out),
    ):
        module.main([])

    assert json.loads(out.read_text(encoding="utf-8"))["source"] == str(tmp_path / "matrix")
