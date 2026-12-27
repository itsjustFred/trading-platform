"""Differential tests for the bulk child-row insert in ``save_result_to_sqlite``.

``_save_result_to_sqlite_row_by_row`` below stores the children the way it was
done before batching (one ``session.add`` per row). The differential tests save the
same ``BacktestResult`` through it and through the current implementation into
two separate SQLite databases, then compare every row of every touched table
as raw DBAPI values — so any drift in stored bytes (JSON text, NULL vs JSON
null, NaN, Unicode, column order, autoincrement ids) fails here.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy.exc import StatementError
from sqlmodel import select

import shared.backtest_store as backtest_store
from shared.backtest_store import (
    _BULK_INSERT_CHUNK,
    save_result_to_sqlite,
)
from shared.db import core as _db_core
from shared.db.core import get_session
from shared.db.models import (
    TradeRecord,
)
from shared.models import (
    BacktestMeta,
    BacktestResult,
    IndicatorSeries,
    Trade,
    TradeExit,
)
from shared.models import (
    EquityPoint as EquityPointModel,
)

# ─── Reference: one ORM object per row ────────────────────────────────────────


def _add_row_by_row(session, model, rows) -> None:
    """The insert before batching: one model object per row, flushed by the ORM."""
    for row in rows:
        session.add(model(**row))


def _save_result_to_sqlite_row_by_row(result: BacktestResult) -> bool:
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(backtest_store, "_bulk_insert", _add_row_by_row)
        return save_result_to_sqlite(result)


# ─── Fixtures / helpers ──────────────────────────────────────────────────────

_TABLES = ("backtests", "trades", "equity_points", "drawings", "indicators")


def _make_result(
    backtest_id: str,
    *,
    n_trades: int,
    n_points: int,
    n_drawings: int = 0,
    n_indicators: int = 0,
    bad_trade_index: int | None = None,
) -> BacktestResult:
    """A result exercising the stored-value edges: Unicode, nested JSON,
    ``NaN`` inside a JSON blob, numpy scalars, ``None`` fields, an empty
    ``exits`` list (``exit_reason`` stays NULL) and an exit-reason fallback."""
    import numpy as np

    meta = BacktestMeta(
        id=backtest_id,
        created_at="2026-01-01T00:00:00+00:00",
        engine="native",
        strategies=["strat-a", "strat-b"],
        backtest_start="2024-01-01",
        backtest_end="2024-12-31",
        duration_days=365,
        total_bars=9000,
        data={
            "symbols": ["AAPL", "MSFT"],
            "nested": {"list": [1, "two", 3.0], "unicode": "héllo→"},
            "none_value": None,
        },
        initial_capital=100000.0,
        currency="EUR",
        parameters={"window": 14, "flag": True},
        tags=["tag-a"],
        notes="unicode notes → ✓",
    )
    trades: list[Trade] = []
    for i in range(n_trades):
        exits = (
            []
            if i == 0 and n_trades > 0
            else [
                TradeExit(
                    time=f"2024-02-{(i % 28) + 1:02d}T00:00:00+00:00",
                    price=101.5 + i,
                    quantity=10.0,
                    pnl=5.0 + i,
                    reason="tp1",
                    fees=0.5,
                    tags=["partial"],
                ),
                TradeExit(
                    time=f"2024-03-{(i % 28) + 1:02d}T00:00:00+00:00",
                    price=102.5 + i,
                    quantity=5.0,
                    pnl=2.5 + i,
                    reason=None,
                ),
            ]
        )
        meta_payload: dict[str, Any] = {
            "i": i,
            "nested": {"x": [i, "y", None], "nan": float("nan"), "u": "héllo→"},
            "np_float": np.float64(1.25 + i),
        }
        if i == bad_trade_index:
            meta_payload["unserializable"] = object()
        trades.append(
            Trade(
                id=i + 1,
                symbol="AAPL" if i % 2 else "MSFT",
                direction="LONG" if i % 3 else "SHORT",
                entry_time=f"2024-01-{(i % 28) + 1:02d}T00:00:00+00:00",
                entry_price=100.0 + i * 0.01,
                quantity=10.0,
                exits=exits,
                pnl=7.5 + i,
                position_size=None if i % 4 == 0 else 1000.0 + i,
                risk_amount=50.0,
                risk_percent=0.5,
                exit_reason=None if i % 5 == 0 else "manual",
                pnl_pct=0.075,
                fees=1.0,
                net_pnl=6.5 + i,
                r_multiple=1.25,
                mae=-3.0,
                mfe=8.0,
                holding_bars=i % 30,
                tags=["t1"] if i % 2 else [],
                meta=meta_payload,
            )
        )
    curve = [
        EquityPointModel(
            time=f"2024-01-01T00:{i // 60:02d}:{i % 60:02d}+00:00",
            equity=100000.0 + i * 0.5,
        )
        for i in range(n_points)
    ]
    drawings = [
        (
            {"trade_nr": i, "type": "horizontal_line", "data": {"price": 100.0 + i, "u": "→"}}
            if i % 3
            else {"type": "vertical_line", "data": {"time": "2024-01-01", "extra": None}}
        )
        for i in range(n_drawings)
    ]
    indicators = [
        IndicatorSeries(
            name=f"ind-{k}",
            type="overlay" if k % 2 else "panel",
            data=[{"time": "2024-01-01T00:00:00+00:00", "value": float(k)}, {"time": "x", "value": None}],
            style={"color": "#fff", "width": 2},
        )
        for k in range(n_indicators)
    ]
    return BacktestResult(
        meta=meta,
        stats={
            "sharpe_ratio": 1.5,
            "total_trades": n_trades,
            "nested": {"a": [1, 2], "u": "héllo→"},
        },
        trades=trades,
        equity_curve=curve,
        drawings=drawings,
        indicators=indicators,
    )


def _dump_database(db_path: Path) -> dict[str, list[tuple[Any, ...]]]:
    """Every row of every table the save touches, as raw DBAPI values."""
    con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        return {
            table: con.execute(f"SELECT * FROM {table} ORDER BY id").fetchall()
            for table in _TABLES
        }
    finally:
        con.close()


@pytest.fixture
def second_database(isolated_db, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """A second throwaway database the current ``get_session`` can be pointed at.

    Returns ``(db_a_path, db_b_path)``. Saves must go to A while ``ENGINE`` is
    the sandbox engine and to B inside the returned context manager.
    """
    _mod, _engine_a, data_dir_a = isolated_db
    db_a = data_dir_a / "backtests.db"
    db_b = tmp_path / "data-b" / "backtests.db"
    db_b.parent.mkdir(parents=True)
    engine_b = _db_core.create_engine(
        f"sqlite:///{db_b.as_posix()}",
        connect_args={"check_same_thread": False},
    )
    _db_core.event.listen(engine_b, "connect", _db_core._configure_sqlite_connection)
    from sqlmodel import SQLModel

    SQLModel.metadata.create_all(engine_b)

    class _Redirect:
        def __enter__(self):
            monkeypatch.setattr(_db_core, "ENGINE", engine_b)
            monkeypatch.setattr(_db_core, "_DB_INITIALIZED", False)
            return self

        def __exit__(self, *exc):
            engine_b.dispose()
            return False

    return db_a, db_b, _Redirect()


# ─── Differential tests ──────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "shape",
    [
        # Empty children: only the parent row is written.
        dict(n_trades=0, n_points=0),
        # A single row per child table.
        dict(n_trades=1, n_points=1, n_drawings=1, n_indicators=1),
        # Chunk borders on every table at once.
        dict(
            n_trades=_BULK_INSERT_CHUNK - 1,
            n_points=_BULK_INSERT_CHUNK + 1,
            n_drawings=_BULK_INSERT_CHUNK,
            n_indicators=2,
        ),
        dict(
            n_trades=_BULK_INSERT_CHUNK,
            n_points=_BULK_INSERT_CHUNK,
            n_drawings=0,
            n_indicators=0,
        ),
        dict(
            n_trades=_BULK_INSERT_CHUNK + 1,
            n_points=_BULK_INSERT_CHUNK - 1,
            n_drawings=1,
            n_indicators=1,
        ),
    ],
)
def test_bulk_insert_stores_identical_rows(second_database, shape) -> None:
    db_a, db_b, redirect = second_database
    result = _make_result("bt-diff", **shape)

    assert _save_result_to_sqlite_row_by_row(result) is True
    with redirect:
        assert save_result_to_sqlite(result) is True

    dump_a = _dump_database(db_a)
    dump_b = _dump_database(db_b)
    assert dump_a.keys() == dump_b.keys()
    for table in _TABLES:
        assert dump_b[table] == dump_a[table], (
            f"table {table}: {len(dump_b[table])} vs {len(dump_a[table])} rows differ"
        )


def test_every_trade_field_reaches_its_column(isolated_db) -> None:
    result = _make_result("bt-fields", n_trades=6, n_points=1)
    assert save_result_to_sqlite(result) is True
    renamed = {"id", "backtest_id", "trade_nr", "exits", "exit_reason"}
    same_name = {c.name for c in TradeRecord.__table__.columns} - renamed
    with get_session() as session:
        stored = session.exec(select(TradeRecord).order_by(TradeRecord.trade_nr)).all()
    assert len(stored) == 6
    for row, trade in zip(stored, result.trades, strict=True):
        # repr: the JSON column holds a NaN, which never equals itself.
        assert {n: repr(getattr(row, n)) for n in same_name - {"meta"}} == {
            n: repr(getattr(trade, n)) for n in same_name - {"meta"}
        }
        assert row.meta["nested"]["x"] == trade.meta["nested"]["x"]
        assert row.trade_nr == trade.id
        assert row.exits == [item.to_dict() for item in trade.exits]
        last_exit = trade.exits[-1].reason if trade.exits else None
        assert row.exit_reason == (trade.exit_reason or last_exit)


def test_bulk_insert_overwrite_with_fewer_rows(isolated_db) -> None:
    """Re-saving the same id with fewer children leaves exactly the new rows."""
    big = _make_result("bt-overwrite", n_trades=50, n_points=50, n_drawings=10, n_indicators=2)
    small = _make_result("bt-overwrite", n_trades=3, n_points=3, n_drawings=1, n_indicators=1)

    assert save_result_to_sqlite(big) is True
    assert save_result_to_sqlite(small) is True

    _mod, _engine, data_dir = isolated_db
    dump = _dump_database(data_dir / "backtests.db")
    assert len(dump["trades"]) == 3
    assert len(dump["equity_points"]) == 3
    assert len(dump["drawings"]) == 1
    assert len(dump["indicators"]) == 1


def test_bulk_insert_only_if_absent(isolated_db) -> None:
    first = _make_result("bt-absent", n_trades=4, n_points=4)
    second = _make_result("bt-absent", n_trades=9, n_points=9)
    second.stats = {"sharpe_ratio": 9.9}

    assert save_result_to_sqlite(first, only_if_absent=True) is True
    assert save_result_to_sqlite(second, only_if_absent=True) is False

    _mod, _engine, data_dir = isolated_db
    dump = _dump_database(data_dir / "backtests.db")
    assert len(dump["trades"]) == 4
    assert len(dump["equity_points"]) == 4
    # The stored stats still carry the first save's values.
    import json as _json

    con = sqlite3.connect(f"file:{data_dir / 'backtests.db'}?mode=ro", uri=True)
    stats_text = con.execute(
        "SELECT stats FROM backtests WHERE id = 'bt-absent'"
    ).fetchone()[0]
    con.close()
    assert _json.loads(stats_text)["sharpe_ratio"] == 1.5


@pytest.mark.parametrize("saver", ["row_by_row", "bulk"])
def test_failed_save_rolls_back_everything(isolated_db, saver: str) -> None:
    """A failure in the middle of the child inserts must leave the previous
    backtest complete: deletes and inserts share the one transaction."""
    fn = (
        _save_result_to_sqlite_row_by_row
        if saver == "row_by_row"
        else save_result_to_sqlite
    )
    good = _make_result("bt-atomic", n_trades=7, n_points=7, n_drawings=2, n_indicators=1)
    assert fn(good) is True

    _mod, _engine, data_dir = isolated_db
    before = _dump_database(data_dir / "backtests.db")

    # The unserializable meta lands past the first chunk, so chunked inserts
    # have already run when it fails.
    bad = _make_result(
        "bt-atomic",
        n_trades=_BULK_INSERT_CHUNK + 3,
        n_points=_BULK_INSERT_CHUNK + 3,
        bad_trade_index=_BULK_INSERT_CHUNK,
    )
    # SQLAlchemy wraps the bind-side ``TypeError`` in ``StatementError``; the
    # cause is the original serialization error either way.
    with pytest.raises(StatementError) as exc_info:
        fn(bad)
    assert isinstance(exc_info.value.__cause__, TypeError)
    assert "not JSON serializable" in str(exc_info.value.__cause__)

    after = _dump_database(data_dir / "backtests.db")
    assert after == before


def test_child_insert_statement_count_is_per_chunk_not_per_row(isolated_db) -> None:
    """One executemany INSERT per chunk per child table, independent of rows."""
    from sqlalchemy import event

    _mod, engine, _data_dir = isolated_db
    child_tables = ("trades", "equity_points", "drawings", "indicators")
    counts: dict[str, int] = {t: 0 for t in child_tables}

    def _listener(conn, cursor, statement, parameters, context, executemany):  # noqa: ANN001
        for table in child_tables:
            if statement.startswith(f"INSERT INTO {table} "):
                counts[table] += 1

    event.listen(engine, "before_cursor_execute", _listener)
    try:
        base = _make_result(
            "bt-count-a",
            n_trades=_BULK_INSERT_CHUNK,
            n_points=_BULK_INSERT_CHUNK,
            n_drawings=3,
            n_indicators=2,
        )
        assert save_result_to_sqlite(base) is True
        counts_a = dict(counts)

        wider = _make_result(
            "bt-count-b",
            n_trades=2 * _BULK_INSERT_CHUNK,
            n_points=_BULK_INSERT_CHUNK,
            n_drawings=3,
            n_indicators=2,
        )
        assert save_result_to_sqlite(wider) is True
        counts_b = {t: counts[t] - counts_a[t] for t in child_tables}
    finally:
        event.remove(engine, "before_cursor_execute", _listener)

    # The base save (one chunk per child table) is one INSERT per table.
    assert counts_a == {
        "trades": 1,
        "equity_points": 1,
        "drawings": 1,
        "indicators": 1,
    }
    # Doubling the trades adds exactly one chunk's worth of statements:
    # one statement per chunk, constant per chunk, not per row. Every other
    # table is unchanged, so it still fires exactly one statement.
    assert counts_b == {
        "trades": 2,
        "equity_points": 1,
        "drawings": 1,
        "indicators": 1,
    }


@pytest.mark.parametrize("good_rows", [0, 1, 1500])
def test_a_row_missing_a_column_is_refused(isolated_db, monkeypatch, good_rows) -> None:
    """A column the row builder leaves out must not be stored empty, wherever the row is."""

    def _rows(backtest_id, result):
        for i in range(good_rows):
            yield {"backtest_id": backtest_id, "time": f"t{i:05d}", "equity": 1.0}
        yield {"backtest_id": backtest_id, "time": "2024-01-01"}

    monkeypatch.setattr(backtest_store, "_equity_rows", _rows)
    _mod, _engine, data_dir = isolated_db
    before = _dump_database(data_dir / "backtests.db")
    result = _make_result("bt-missing", n_trades=1, n_points=1)
    with pytest.raises(ValueError, match=r"equity_points.*equity"):
        save_result_to_sqlite(result)
    assert _dump_database(data_dir / "backtests.db") == before


def test_exit_reason_falls_back_to_the_last_exit(isolated_db) -> None:
    result = _make_result("bt-reason", n_trades=1, n_points=1)
    trade = result.trades[0]
    trade.exit_reason = None
    trade.exits = [
        TradeExit(time="2024-01-01T01:00:00+00:00", price=1.0, quantity=0.5, reason="tp1"),
        TradeExit(time="2024-01-01T02:00:00+00:00", price=1.0, quantity=0.5, reason="sl"),
    ]
    save_result_to_sqlite(result)
    stored = backtest_store.load_backtest_result("bt-reason")
    assert stored is not None
    assert stored.trades[0].exit_reason == "sl"


def test_curve_drawings_and_indicators_reach_their_columns(isolated_db) -> None:
    result = _make_result("bt-children", n_trades=1, n_points=4, n_drawings=4, n_indicators=3)
    save_result_to_sqlite(result)
    _mod, engine, _data_dir = isolated_db
    with engine.connect() as connection:

        def _rows(query: str) -> list[tuple[Any, ...]]:
            return [tuple(row) for row in connection.exec_driver_sql(query)]

        points = _rows("SELECT backtest_id, time, equity FROM equity_points ORDER BY id")
        drawings = _rows("SELECT backtest_id, trade_nr, type, data FROM drawings ORDER BY id")
        series = _rows("SELECT backtest_id, series_nr, data FROM indicators ORDER BY id")
    assert points == [("bt-children", p.time, p.equity) for p in result.equity_curve]
    assert [(b, nr, kind, json.loads(data)) for b, nr, kind, data in drawings] == [
        ("bt-children", d.get("trade_nr"), d["type"], d) for d in result.drawings
    ]
    assert [(b, nr, json.loads(data)) for b, nr, data in series] == [
        ("bt-children", nr, item.to_dict()) for nr, item in enumerate(result.indicators)
    ]
