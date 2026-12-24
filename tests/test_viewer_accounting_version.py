"""Results from an older ``ACCOUNTING_VERSION`` are served, but marked (#887).

The grid, matrix and comparison endpoints keep answering for such results (no
409, unlike stale data); each result says whether its numbers were computed
under the accounting the viewer runs now.
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient

import viewer.http_helpers
import viewer.routers.backtests as backtests_router
from data_tools.file_fingerprint import file_fingerprint
from runner.grid_identity import (
    ACCOUNTING_VERSION,
    GRID_IDENTITY_KEY,
    GRID_IDENTITY_VERSION,
    accounting_version_state,
    data_staleness_reason,
    fingerprint_of,
)
from runner.stats import STATS_CONVENTION_VERSION
from scripts.generate_matrix_grid_overview import build_overview
from shared.models import BacktestMeta, BacktestResult

_MISSING = object()

#: Recorded version -> what a reader is told. Only the exact current integer is
#: "current"; anything that cannot be placed is "unknown", never "current".
_CASES = [
    pytest.param(ACCOUNTING_VERSION, "current", ACCOUNTING_VERSION, id="current"),
    pytest.param(ACCOUNTING_VERSION - 1, "older", ACCOUNTING_VERSION - 1, id="older"),
    pytest.param(1, "older", 1, id="first"),
    pytest.param(ACCOUNTING_VERSION + 1, "unknown", ACCOUNTING_VERSION + 1, id="newer"),
    pytest.param(_MISSING, "unknown", None, id="missing"),
    pytest.param(None, "unknown", None, id="null"),
    pytest.param(str(ACCOUNTING_VERSION), "unknown", None, id="string"),
    pytest.param(float(ACCOUNTING_VERSION), "unknown", None, id="float"),
    pytest.param(True, "unknown", None, id="bool"),
    pytest.param(0, "unknown", None, id="zero"),
]


def _identity(tmp_path: Path, version: Any) -> dict[str, Any]:
    """An identity whose data half verifies, so only the accounting differs."""
    frame = tmp_path / "frame.parquet"
    if not frame.exists():
        frame.write_bytes(b"synthetic")
    stat = file_fingerprint(frame)
    assert stat is not None
    files = [{"path": frame.as_posix(), "mtime_ns": stat[0], "size_bytes": stat[1]}]
    config: dict[str, Any] = {"stats_convention_version": STATS_CONVENTION_VERSION}
    if version is not _MISSING:
        config["accounting_version"] = version
    return {
        "version": GRID_IDENTITY_VERSION,
        "config": config,
        "data": {"files": files, "fingerprint": fingerprint_of(files)},
    }


def _row(tmp_path: Path, name: str, version: Any, **overrides: Any) -> dict[str, Any]:
    artifact = tmp_path / f"{name}.trades.json"
    artifact.write_text(
        json.dumps({"meta": {"data": {GRID_IDENTITY_KEY: _identity(tmp_path, version)}}}),
        encoding="utf-8",
    )
    return {
        "strategy": "demo",
        "symbol": name,
        "timeframe": "1h",
        "status": "ok",
        "run_id": name,
        "sharpe": 1.2,
        "output": str(artifact),
        **overrides,
    }


@pytest.fixture
def serve_rows(viewer_client: TestClient, monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    """Serve ``rows`` from the grid or the matrix endpoint; returns the served rows."""

    def _serve(endpoint: str, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        if endpoint == "grid":
            overview = tmp_path / "overview.json"
            overview.write_text(json.dumps({"rows": rows}), encoding="utf-8")
            monkeypatch.setattr(backtests_router, "MATRIX_GRID_OVERVIEW_PATH", overview)
            response = viewer_client.get("/api/grid/all?trades_limit=0")
            key = "rows"
        else:
            (tmp_path / "matrix_summary.json").write_text(
                json.dumps({"ok_cells": len(rows), "runs": rows}), encoding="utf-8"
            )
            monkeypatch.setattr(backtests_router, "MATRIX_RESULTS_DIR", tmp_path)
            response = viewer_client.get("/api/backtests/matrix/summary")
            key = "runs"
        assert response.status_code == 200, response.text
        return response.json()[key]

    return _serve


@pytest.mark.parametrize(("recorded", "status", "version"), _CASES)
def test_the_recorded_version_is_classified(tmp_path, recorded, status, version):
    assert accounting_version_state(_identity(tmp_path, recorded)) == (status, version)


@pytest.mark.parametrize(
    "identity",
    [None, {}, "x", {"version": GRID_IDENTITY_VERSION}, {"version": GRID_IDENTITY_VERSION, "config": []}],
)
def test_an_unreadable_identity_is_unknown(identity):
    assert accounting_version_state(identity) == ("unknown", None)


def test_another_identity_shape_is_unknown(tmp_path):
    """Its fields cannot be read as this version's, not even a matching number."""
    identity = {**_identity(tmp_path, ACCOUNTING_VERSION), "version": GRID_IDENTITY_VERSION + 1}
    assert accounting_version_state(identity) == ("unknown", None)


def test_an_older_version_is_not_stale_data(tmp_path):
    """The marker must not become a refusal."""
    assert data_staleness_reason(_identity(tmp_path, ACCOUNTING_VERSION - 1)) is None


@pytest.mark.parametrize("endpoint", ["grid", "matrix"])
@pytest.mark.parametrize(("recorded", "status", "version"), _CASES)
def test_a_served_cell_says_which_accounting_it_used(
    serve_rows, tmp_path, endpoint, recorded, status, version
):
    [served] = serve_rows(endpoint, [_row(tmp_path, "EURUSD", recorded)])

    assert served["accounting"] == {
        "status": status,
        "version": version,
        "current_version": ACCOUNTING_VERSION,
    }
    assert served["sharpe"] == 1.2


@pytest.mark.parametrize("endpoint", ["grid", "matrix"])
def test_only_rows_with_a_result_are_classified(serve_rows, tmp_path, endpoint):
    """A failed cell has no numbers; a reused one does; no artifact is unknown."""
    served = serve_rows(
        endpoint,
        [
            _row(tmp_path, "A", ACCOUNTING_VERSION, status="skipped_existing"),
            _row(tmp_path, "B", ACCOUNTING_VERSION, status="failed"),
            _row(tmp_path, "C", ACCOUNTING_VERSION, output=None),
        ],
    )

    assert [(row["accounting"] or {}).get("status") for row in served] == [
        "current",
        None,
        "unknown",
    ]


def _rerun_that_failed(tmp_path: Path) -> list[dict[str, Any]]:
    """Grid runs where OLD's re-run failed and left its previous artifact behind."""
    runs = []
    for name, version, psr, status in (
        ("NEW", ACCOUNTING_VERSION, 0.6, "ok"),
        ("OLD", ACCOUNTING_VERSION - 1, 0.99, "failed"),
    ):
        artifact = tmp_path / f"{name}.trades.json"
        meta = {"id": name, "data": {GRID_IDENTITY_KEY: _identity(tmp_path, version)}}
        stats = {"psr": psr, "rejected_signals": {"count": 7}}
        artifact.write_text(
            json.dumps({"meta": meta, "stats": stats, "trades": []}), encoding="utf-8"
        )
        runs.append(
            {
                "run_id": name,
                "symbol": name,
                "timeframe": "1h",
                "status": status,
                "output": str(artifact),
            }
        )
    return runs


def test_a_failed_rerun_takes_no_number_from_the_artifact_it_left(tmp_path):
    """It would be the old accounting's, on a row that carries no marker."""
    grid = tmp_path / "matrix" / "demo"
    grid.mkdir(parents=True)
    (grid / "grid_summary.json").write_text(
        json.dumps({"runs": _rerun_that_failed(tmp_path)}), encoding="utf-8"
    )

    overview = build_overview(tmp_path / "matrix")

    assert {row["symbol"]: row["psr"] for row in overview["rows"]} == {"NEW": 0.6, "OLD": None}
    [old] = [row for row in overview["rows"] if row["symbol"] == "OLD"]
    assert [row["rejected_signals"] for row in overview["rows"] if row is not old] == [7]
    assert old["rejected_signals"] is None
    assert old["trade_data_available"] is False
    [summary] = overview["strategy_summaries"]
    assert summary["best_psr"] == summary["avg_psr"] == 0.6


def test_an_overview_written_earlier_serves_no_leftover_number(
    viewer_client, monkeypatch, tmp_path
):
    """Existing overview files still hold the leftover PSR, summary included."""
    rows = [
        _row(tmp_path, "NEW", ACCOUNTING_VERSION, psr=0.6),
        _row(tmp_path, "OLD", 1, status="failed", sharpe=None, psr=0.99, rejected_signals=7),
        _row(tmp_path, "OTHER", ACCOUNTING_VERSION, strategy="other", psr=0.7),
    ]
    summaries = [
        {
            "strategy": name,
            "avg_psr": 0.8,
            "best_psr": best,
            "best_psr_combo": {"symbol": "OLD", "timeframe": "1h"},
            "measured_cells": {"psr": 2, "sharpe": 1},
        }
        for name, best in (("demo", 0.99), ("other", 0.7))
    ]
    overview = tmp_path / "overview.json"
    overview.write_text(
        json.dumps({"rows": rows, "strategy_summaries": summaries}), encoding="utf-8"
    )
    monkeypatch.setattr(backtests_router, "MATRIX_GRID_OVERVIEW_PATH", overview)

    payload = viewer_client.get("/api/grid/all?trades_limit=0").json()

    assert [row["psr"] for row in payload["rows"]] == [0.6, None, 0.7]
    assert payload["rows"][1]["rejected_signals"] is None
    demo, other = payload["strategy_summaries"]
    assert demo["avg_psr"] is demo["best_psr"] is demo["best_psr_combo"] is None
    assert demo["measured_cells"] == {"psr": 0, "sharpe": 1}
    assert other == summaries[1]


def test_a_failed_rerun_shows_no_trades_of_the_previous_run(
    viewer_client, monkeypatch, tmp_path
):
    loaded: list[str] = []
    stored = SimpleNamespace(trades=[])
    monkeypatch.setattr(
        backtests_router, "_load_stored_result", lambda run_id: loaded.append(run_id) or stored
    )
    overview = tmp_path / "overview.json"
    rows = [
        _row(tmp_path, "NEW", ACCOUNTING_VERSION),
        _row(tmp_path, "OLD", 1, status="failed", total_trades=None),
    ]
    overview.write_text(json.dumps({"rows": rows}), encoding="utf-8")
    monkeypatch.setattr(backtests_router, "MATRIX_GRID_OVERVIEW_PATH", overview)

    new, old = viewer_client.get("/api/grid/all").json()["rows"]

    assert loaded == ["NEW"]
    assert new["total_trades"] == 0
    assert old["total_trades"] is None
    assert old["trade_data_available"] is False


@pytest.mark.parametrize("endpoint", ["grid", "matrix"])
def test_a_marker_stored_in_the_file_is_not_trusted(serve_rows, tmp_path, endpoint):
    row = _row(tmp_path, "EURUSD", ACCOUNTING_VERSION - 1)
    row["accounting"] = {"status": "current", "version": 1, "current_version": 1}

    [served] = serve_rows(endpoint, [row])

    assert served["accounting"]["status"] == "older"


@pytest.mark.parametrize("endpoint", ["grid", "matrix"])
def test_the_typed_response_adds_nothing_else(serve_rows, tmp_path, endpoint):
    """The response model must neither drop stored fields nor invent nulls."""
    row = _row(tmp_path, "EURUSD", ACCOUNTING_VERSION, custom={"nested": [1, None]})

    [served] = serve_rows(endpoint, [row])

    assert row.items() <= served.items()
    grid_extras = {"backtest_id", "backtest_url", "trades_url", "trades", "trade_sample_count"}
    assert set(served) - set(row) == {"accounting"} | (grid_extras if endpoint == "grid" else set())


def _result(
    tmp_path: Path, backtest_id: str, version: Any, *, grid_cell: bool = True
) -> BacktestResult:
    data: dict[str, Any] = {"symbols": ["EURUSD"], "timeframes": ["1h"]}
    if grid_cell:
        data[GRID_IDENTITY_KEY] = _identity(tmp_path, version)
    return BacktestResult(
        meta=BacktestMeta(
            id=backtest_id,
            created_at="2026-01-01T00:00:00+00:00",
            engine="native",
            strategies=["demo"],
            backtest_start="2024-01-01",
            backtest_end="2024-01-05",
            data=data,
        ),
        trades=[],
        equity_curve=[],
        stats={},
    )


@pytest.fixture
def stored(viewer_client: TestClient, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    results = {
        "new": _result(tmp_path, "new", ACCOUNTING_VERSION),
        "old": _result(tmp_path, "old", ACCOUNTING_VERSION - 1),
        "single": _result(tmp_path, "single", None, grid_cell=False),
    }
    monkeypatch.setattr(viewer.http_helpers, "_load_result", results.get)


@pytest.mark.parametrize(("other", "status"), [("old", "older"), ("single", "unknown")])
def test_a_comparison_marks_each_side(viewer_client, stored, other, status):
    response = viewer_client.get(f"/api/backtests/compare?ids=new,{other}")

    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["backtest1"]["accounting"]["status"] == "current"
    assert payload["backtest2"]["accounting"]["status"] == status
    assert payload["comparison"].keys() >= {"delta_sharpe", "delta_return"}


def test_the_combined_comparison_marks_each_strategy(viewer_client, stored):
    response = viewer_client.get("/api/compare?ids=new,old,single")

    assert response.status_code == 200, response.text
    assert [item["accounting"]["status"] for item in response.json()["strategies"]] == [
        "current",
        "older",
        "unknown",
    ]
