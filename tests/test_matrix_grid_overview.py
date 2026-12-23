"""The matrix overview artifact's ``generated_at`` must be a parseable UTC stamp.

The generator used to stamp ``datetime.utcnow()`` (deprecated, and a naive
time). The rewrite keeps the wall clock UTC and appends a single ``Z``; pin that
the stamp stays a single-offset ISO-8601 instant a consumer can parse, rather
than drifting into ``+00:00Z`` (two offsets, unparseable).
"""

from __future__ import annotations

import importlib.util
import io
import json
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT = REPO_ROOT / "scripts" / "generate_matrix_grid_overview.py"
EMPTY_REPORT = json.dumps({"strategies": [], "started_at": None, "updated_at": None})


@contextmanager
def _stubbed_paths() -> Iterator[None]:
    """Stub the generator's fixed machine paths for an import.

    The script reads the discovery report and writes the overview artifact at
    absolute, machine-specific paths (it predates tmp_path discipline), so the
    load replaces file IO with an empty report and a captured artifact.
    """

    def _fake_open(self: Path, mode: str = "r", *args: Any, **kwargs: Any) -> Any:
        if "w" in mode:
            return _Capture()
        return io.StringIO(EMPTY_REPORT)

    with (
        patch.object(Path, "exists", lambda self: False),
        patch.object(Path, "mkdir", return_value=None),
        patch.object(Path, "open", _fake_open),
    ):
        yield


class _Capture(io.StringIO):
    """A StringIO that stays readable after the script's `with` block closes it."""

    def close(self) -> None:  # pragma: no cover - trivial override
        pass


def _load_generator() -> Any:
    spec = importlib.util.spec_from_file_location("matrix_grid_overview_under_test", str(SCRIPT))
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    with _stubbed_paths():
        spec.loader.exec_module(module)
    return module


def test_generated_at_is_a_parseable_utc_z_timestamp() -> None:
    """The artifact's stamp parses as ISO-8601 with exactly one, terminal, Z."""
    module = _load_generator()
    stamp = module.overview["generated_at"]

    assert stamp.endswith("Z")
    assert stamp.count("Z") == 1
    parsed = datetime.fromisoformat(stamp)
    assert parsed.tzinfo is not None
    assert parsed.utcoffset() == timezone.utc.utcoffset(parsed)


def test_generated_at_has_no_double_offset() -> None:
    """The stamp carries no second offset before the Z (the tzinfo=None fix)."""
    module = _load_generator()
    stamp = module.overview["generated_at"]

    body = stamp[:-1]
    assert "+" not in body
    assert not body.endswith("-00:00")


def test_the_written_artifact_carries_the_same_stamp() -> None:
    """What lands in the artifact file is the stamped overview itself."""
    spec = importlib.util.spec_from_file_location("matrix_grid_overview_written", str(SCRIPT))
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    written = _Capture()

    def _fake_open(self: Path, mode: str = "r", *args: Any, **kwargs: Any) -> Any:
        return written if "w" in mode else io.StringIO(EMPTY_REPORT)

    with (
        patch.object(Path, "exists", lambda self: False),
        patch.object(Path, "mkdir", return_value=None),
        patch.object(Path, "open", _fake_open),
    ):
        spec.loader.exec_module(module)

    payload = json.loads(written.getvalue())
    assert payload["generated_at"] == module.overview["generated_at"]
    # Only the two-offset form ("+00:00Z") fails this parse. `fromisoformat`
    # has read a terminal "Z" as UTC since 3.11, so the retired naive
    # `utcnow().isoformat() + "Z"` produced the very same string and is NOT
    # rejected here; the clock that stamp came from is pinned by
    # `test_the_stamp_comes_from_utc_not_the_machine_clock` below.
    datetime.fromisoformat(payload["generated_at"])


def test_the_stamp_comes_from_utc_not_the_machine_clock() -> None:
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

    spec = importlib.util.spec_from_file_location("matrix_grid_overview_utc_clock", str(SCRIPT))
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    with _stubbed_paths(), patch("datetime.datetime", _RecordingDatetime):
        spec.loader.exec_module(module)

    assert seen == [timezone.utc]
    assert module.overview["generated_at"] == "2026-11-20T22:13:05Z"


def test_failed_cells_emit_null_metrics_not_zero() -> None:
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
    written = _Capture()
    spec = importlib.util.spec_from_file_location(
        "matrix_grid_overview_failed_cells", str(SCRIPT)
    )
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)

    def _fake_open(self: Path, mode: str = "r", *args: Any, **kwargs: Any) -> Any:
        if "w" in mode:
            return written
        if self.name == "grid_summary.json":
            return io.StringIO(grid)
        return io.StringIO(report)

    with (
        patch.object(
            Path, "exists", lambda self: self.name == "grid_summary.json"
        ),
        patch.object(Path, "mkdir", return_value=None),
        patch.object(Path, "open", _fake_open),
    ):
        spec.loader.exec_module(module)

    rows = {(row["symbol"], row["timeframe"]): row for row in module.overview["rows"]}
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

    summary = module.overview["strategy_summaries"][0]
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
