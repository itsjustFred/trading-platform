"""The backtest list re-reads only what changed and shows the same as a full read."""

from __future__ import annotations

import os
from collections.abc import Callable
from typing import Any

import numpy as np
import pytest
from sqlalchemy import event, text

import shared.backtest_store as store
import viewer.http_helpers as helpers
import viewer.state as state
from shared.models import BacktestMeta, BacktestResult, EquityPoint
from viewer.routers import backtests as backtests_router

#: The query the previews were read with before; it defines which points are shown.
_REFERENCE_QUERY = text(
    """
    WITH ordered AS (
        SELECT id, time, equity,
               ROW_NUMBER() OVER (ORDER BY time ASC, id ASC) AS row_number,
               COUNT(*) OVER () AS total_count
        FROM equity_points WHERE backtest_id = :id
    ),
    bucketed AS (
        SELECT *, CASE
            WHEN total_count <= :limit THEN row_number
            ELSE CAST(((row_number - 1) * 1.0 * (:limit - 1)) / (total_count - 1) AS INTEGER) + 1
        END AS bucket
        FROM ordered
    ),
    picked AS (
        SELECT *,
               ROW_NUMBER() OVER (PARTITION BY bucket ORDER BY row_number ASC) AS first_rank,
               ROW_NUMBER() OVER (PARTITION BY bucket ORDER BY row_number DESC) AS last_rank
        FROM bucketed
    )
    SELECT equity FROM picked
    WHERE total_count <= :limit
       OR (bucket = :limit AND last_rank = 1)
       OR (bucket != :limit AND first_rank = 1)
    ORDER BY time ASC, row_number ASC
    """
)


def _result(backtest_id: str, equity: list[float], **stats: Any) -> BacktestResult:
    return BacktestResult(
        meta=BacktestMeta(
            id=backtest_id,
            created_at="2024-02-01T00:00:00Z",
            engine="native",
            strategies=["demo"],
            backtest_start="2024-01-01",
            backtest_end="2024-02-01",
            data={"symbols": ["AAPL"], "timeframes": ["1h"]},
            initial_capital=1000.0,
        ),
        trades=[],
        equity_curve=[
            # Every third time repeats, so the order within a time matters too.
            EquityPoint(time=f"2024-01-01T{(i - i % 3) // 60:04d}:{(i - i % 3) % 60:02d}", equity=v)
            for i, v in enumerate(equity)
        ],
        stats={"sharpe_ratio": 1.0, "ruined": False, **stats},
    )


@pytest.fixture
def engine(isolated_db, monkeypatch, tmp_path):
    _module, engine, _data_dir = isolated_db
    clock = tmp_path / "clock"  # stands for the database file, whose date the cache follows
    clock.touch()
    monkeypatch.setattr(helpers, "BACKTEST_DB_PATH", clock)
    state._BACKTEST_META_CACHE.clear()
    state._BACKTEST_META_CACHE_SOURCE_MTIME_NS = 0
    state._BACKTEST_EQUITY_PREVIEW_CACHE.clear()
    state._BACKTEST_EQUITY_PREVIEW_SOURCES.clear()
    return engine


def _file_changed() -> None:
    os.utime(helpers.BACKTEST_DB_PATH, ns=(0, helpers._current_backtest_store_mtime_ns() + 1))


@pytest.fixture
def reads(monkeypatch) -> list[str]:
    """Ids of the backtests whose curve was read for a preview."""
    seen: list[str] = []
    real = helpers.load_backtest_equity_preview_map

    def recorded(backtest_ids: list[str], limit: int = 50) -> dict[str, list[float]]:
        seen.extend(backtest_ids)
        return real(backtest_ids, limit=limit)

    monkeypatch.setattr(helpers, "load_backtest_equity_preview_map", recorded)
    return seen


def _shown() -> dict[str, Any]:
    rows = helpers._snapshot_backtest_meta_cache()
    return {
        row["id"]: (row, helpers._cached_backtest_equity_preview_only(row["id"])) for row in rows
    }


def _fresh() -> dict[str, Any]:
    rows = store.list_backtest_metadata_rows()
    previews = store.load_backtest_equity_preview_map([row["id"] for row in rows])
    return {row["id"]: (row, previews[row["id"]]) for row in rows}


@pytest.mark.parametrize("points", [0, 1, 2, 3, 49, 50, 51, 52, 99, 100, 101, 137, 997, 2500])
def test_previews_show_the_points_of_the_window_query(engine, points: int) -> None:
    curve = np.random.default_rng(points).normal(1000, 10, points).tolist()
    store.save_result_to_sqlite(_result("other", [1.0, 2.0]))
    store.save_result_to_sqlite(_result("bt", curve))
    with engine.connect() as connection:
        for limit in (1, 2, 3, 7, 48, 50, 100, 200):
            expected = connection.execute(_REFERENCE_QUERY, {"id": "bt", "limit": limit})
            got = store.load_backtest_equity_preview_map(["bt", "missing"], limit=limit)
            assert got == {"bt": [row[0] for row in expected], "missing": []}


def test_a_write_elsewhere_reads_no_curve_again(engine, reads: list[str]) -> None:
    for name in ("a", "b"):
        store.save_result_to_sqlite(_result(name, [1.0, 2.0, 3.0]))
    first = _shown()
    helpers._bulk_warm_backtest_equity_preview(["a"], limit=80)
    reads.clear()
    statements: list[str] = []
    event.listen(
        engine, "before_cursor_execute", lambda *args: statements.append(args[2])
    )
    _file_changed()

    assert _shown() == first == _fresh()
    assert reads == []
    assert ("a", 80) in state._BACKTEST_EQUITY_PREVIEW_CACHE
    listing = [s for s in statements if "FROM backtests" in s]
    assert listing
    assert not any("equity_curve" in s or "parameters" in s for s in listing)


def _overwrite(result: BacktestResult) -> Callable[[Any], None]:
    return lambda _engine: store.save_result_to_sqlite(result)


@pytest.mark.parametrize(
    ("change", "read"),
    [
        # The last backtest gets the ids of its deleted points again.
        (_overwrite(_result("b", [1.0, 2.0, 9.0])), ["b"]),
        (_overwrite(_result("b", [9.0, 2.0, 3.0])), ["b"]),
        (_overwrite(_result("b", [1.0, 9.0, 3.0], sharpe_ratio=2.0)), ["b"]),
        (_overwrite(_result("b", [1.0, 2.0])), ["b"]),
        (_overwrite(_result("b", [])), ["b"]),
        (_overwrite(_result("a", [1.0, 5.0, 3.0])), ["a"]),
        (_overwrite(_result("c", [4.0])), ["c"]),
        (lambda _engine: store.delete_backtest("b"), []),
    ],
)
def test_a_changed_backtest_is_shown_as_stored(
    engine, reads: list[str], change: Callable[[Any], None], read: list[str]
) -> None:
    for name in ("a", "b"):
        store.save_result_to_sqlite(_result(name, [1.0, 2.0, 3.0]))
    _shown()
    reads.clear()
    change(engine)
    _file_changed()

    assert _shown() == _fresh()
    assert reads == read


def test_ruin_of_old_rows_still_comes_from_their_curve(engine) -> None:
    for name, curve in {"alive": [1.0, 2.0], "ruined": [1.0, 0.0], "none": []}.items():
        store.save_result_to_sqlite(_result(name, curve))
    store.save_result_to_sqlite(_result("flagged", [1.0, 0.0], ruined=False))
    with engine.begin() as connection:
        connection.execute(
            text(
                "UPDATE backtests SET stats = json_remove(stats, '$.ruined') WHERE id != 'flagged'"
            )
        )
        curve = '[{"time": "x", "equity": null}]'
        connection.execute(
            text("UPDATE backtests SET equity_curve = :c WHERE id = 'none'"), {"c": curve}
        )
    rows = store.list_backtest_metadata_rows()
    assert {row["id"]: row["ruined"] for row in rows} == {
        "alive": False,
        "ruined": True,
        "none": True,
        "flagged": False,
    }
    # One by one, with the complete row, the answer is the same.
    assert {row["id"]: row for row in rows} == {
        row["id"]: store.load_backtest_metadata_row(row["id"]) for row in rows
    }


def test_a_deletion_while_the_list_is_read_does_not_break_it(engine) -> None:
    """The rows and the curves of old rows are two reads; both see one state."""
    for name in ("kept", "deleted"):
        store.save_result_to_sqlite(_result(name, [1.0, 0.0]))
    with engine.begin() as connection:
        connection.execute(text("UPDATE backtests SET stats = json_remove(stats, '$.ruined')"))
    deleted: list[bool] = []

    def delete_after_the_list(_conn, _cursor, statement: str, *_rest: Any) -> None:
        if "trade_count" in statement and not deleted:
            deleted.append(True)
            deleted[0] = store.delete_backtest("deleted")

    event.listen(engine, "after_cursor_execute", delete_after_the_list)
    try:
        rows = store.list_backtest_metadata_rows()
    finally:
        event.remove(engine, "after_cursor_execute", delete_after_the_list)
    assert deleted == [True]
    assert {row["id"]: row["ruined"] for row in rows} == {"kept": True, "deleted": True}
    assert [row["id"] for row in store.list_backtest_metadata_rows()] == ["kept"]


def test_a_dropped_preview_of_an_unchanged_backtest_is_read_again(engine) -> None:
    """A deletion that stops at a left-over file drops the entry but keeps the row."""
    store.save_result_to_sqlite(_result("kept", [1.0, 2.0, 3.0]))
    assert _shown() == _fresh()
    backtests_router._remove_backtest_meta_cache("kept")
    _file_changed()
    assert _shown() == _fresh()
    assert _shown()["kept"][1] == [1.0, 2.0, 3.0]
