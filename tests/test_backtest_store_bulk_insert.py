"""Differential tests for the bulk child-row insert in ``save_result_to_sqlite``.

``_save_result_to_sqlite_row_by_row`` below is a frozen copy of the pre-bulk
implementation (one ``session.add`` per row). The differential tests save the
same ``BacktestResult`` through it and through the current implementation into
two separate SQLite databases, then compare every row of every touched table
as raw DBAPI values — so any drift in stored bytes (JSON text, NULL vs JSON
null, NaN, Unicode, column order, autoincrement ids) fails here.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import delete
from sqlalchemy.exc import StatementError

import shared.backtest_store as backtest_store
from shared.backtest_store import (
    _BULK_INSERT_CHUNK,
    _scalar_stats_for_save,
    _take_write_lock,
    save_result_to_sqlite,
)
from shared.db import core as _db_core
from shared.db.core import get_session, init_db
from shared.db.models import (
    BacktestRecord,
    DrawingRecord,
    EquityPoint,
    IndicatorRecord,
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

# ─── Frozen pre-change implementation ────────────────────────────────────────


def _save_result_to_sqlite_row_by_row(
    result: BacktestResult, *, only_if_absent: bool = False
) -> bool:
    """Write the backtest row and its children; return whether a row was written.

    With ``only_if_absent`` the existence check runs *inside* the write
    transaction, so two concurrent writers cannot both pass it: the second
    one blocks on the first one's write lock and then sees the row. The row
    is still written with :meth:`session.merge`, so an ordinary call is an
    upsert either way — ``only_if_absent`` is about not redoing work, and is
    the JSON→SQLite import path's contract.
    """
    init_db()
    with get_session() as session:
        backtest_id = result.meta.id
        if only_if_absent:
            # WAL lets a reader run beside a writer, so a plain check inside a
            # deferred transaction does not block anyone. Take the write lock
            # first: the second importer waits here (busy_timeout) and then
            # sees the row the first one committed.
            _take_write_lock(session)
            if session.get(BacktestRecord, backtest_id) is not None:
                return False
        session.exec(delete(TradeRecord).where(TradeRecord.backtest_id == backtest_id))
        session.exec(delete(EquityPoint).where(EquityPoint.backtest_id == backtest_id))
        session.exec(delete(DrawingRecord).where(DrawingRecord.backtest_id == backtest_id))
        session.exec(delete(IndicatorRecord).where(IndicatorRecord.backtest_id == backtest_id))

        stored_data = dict(result.meta.data or {})
        stored_data["_backtest_config"] = {
            "risk_per_trade_pct": result.meta.risk_per_trade_pct,
            "max_position_exposure_pct": result.meta.max_position_exposure_pct,
            "max_leverage": result.meta.max_leverage,
            "modeling_resolution": result.meta.modeling_resolution,
            "signal_exit_fill": result.meta.signal_exit_fill,
            "allow_fallback_stop": result.meta.allow_fallback_stop,
            "reject_missing_stop": result.meta.reject_missing_stop,
            "require_explicit_column_roles": result.meta.require_explicit_column_roles,
            "currency": result.meta.currency,
            "duration_days": result.meta.duration_days,
            "total_bars": result.meta.total_bars,
        }
        scalar_stats = _scalar_stats_for_save(session, backtest_id, result.stats or {})

        backtest_record = BacktestRecord(
            id=backtest_id,
            **scalar_stats,
            strategies=result.meta.strategies,
            engine=result.meta.engine,
            backtest_start=result.meta.backtest_start,
            backtest_end=result.meta.backtest_end,
            data=stored_data,
            initial_capital=result.meta.initial_capital,
            parameters=result.meta.parameters,
            tags_json=result.meta.tags or [],
            stats=result.stats or {},
            notes=result.meta.notes,
            created_at=result.meta.created_at,
            equity_curve=[point.to_dict() for point in result.equity_curve],
        )
        session.merge(backtest_record)

        for trade in result.trades:
            exit_reason = trade.exit_reason
            if exit_reason is None and trade.exits:
                exit_reason = trade.exits[-1].reason
            session.add(
                TradeRecord(
                    backtest_id=backtest_id,
                    trade_nr=trade.id,
                    symbol=trade.symbol,
                    direction=trade.direction,
                    entry_time=trade.entry_time,
                    entry_price=trade.entry_price,
                    quantity=trade.quantity,
                    position_size=trade.position_size,
                    risk_amount=trade.risk_amount,
                    risk_percent=trade.risk_percent,
                    exits=[exit_item.to_dict() for exit_item in trade.exits],
                    pnl=trade.pnl,
                    pnl_pct=trade.pnl_pct,
                    fees=trade.fees,
                    net_pnl=trade.net_pnl,
                    r_multiple=trade.r_multiple,
                    mae=trade.mae,
                    mfe=trade.mfe,
                    holding_bars=trade.holding_bars,
                    exit_reason=exit_reason,
                    meta=trade.meta,
                    tags=trade.tags,
                )
            )

        for point in result.equity_curve:
            session.add(EquityPoint(backtest_id=backtest_id, time=point.time, equity=point.equity))

        for drawing in result.drawings:
            drawing_payload = dict(drawing)
            session.add(
                DrawingRecord(
                    backtest_id=backtest_id,
                    trade_nr=drawing_payload.get("trade_nr"),
                    type=str(drawing_payload.get("type", "")),
                    data=drawing_payload,
                )
            )

        for idx, indicator in enumerate(result.indicators):
            session.add(
                IndicatorRecord(
                    backtest_id=backtest_id,
                    series_nr=idx,
                    data=indicator.to_dict(),
                )
            )

        session.commit()
    return True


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

    Yields ``(db_a_path, db_b_path)``. Saves must go to A while ``ENGINE`` is
    the sandbox engine and to B inside the yielded context manager.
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

    yield db_a, db_b, _Redirect()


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


def test_a_row_missing_a_column_is_refused(isolated_db, monkeypatch) -> None:
    """A column added to the model but not to the row builder must not be stored empty."""

    def _rows(backtest_id, result):
        return iter([{"backtest_id": backtest_id, "time": "2024-01-01"}])

    monkeypatch.setattr(backtest_store, "_equity_rows", _rows)
    with pytest.raises(ValueError, match=r"equity_points.*equity"):
        save_result_to_sqlite(_make_result("bt-missing", n_trades=1, n_points=1))
