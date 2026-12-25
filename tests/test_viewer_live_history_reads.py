"""Live balance history reads stay column-only and give the same payloads (#786).

``live_balances`` grows by one row per account per poll. Hydrating every row
into an ORM object and then into a ``LiveBalanceRecord`` dominated the stats,
balances and dashboard requests.
"""

from __future__ import annotations

import random
import sqlite3
from datetime import datetime, timedelta, timezone
from typing import Any
from uuid import UUID

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import event, text
from sqlalchemy.exc import IntegrityError
from sqlmodel import Session, col, select

import viewer.live_stats as live_stats
import viewer.main as viewer_main_module
from live_runner.accounts_store import list_live_balances, save_live_balance
from live_runner.ledger.store import LiveBalanceSummary, load_live_account_stats_inputs
from shared.db import core as db_core
from shared.db.live_models import LiveBalanceModel
from shared.models import LiveBalanceRecord

BALANCE_INDEX = "ix_live_balances_account_timestamp"


def _history(account_id: str, shape: str) -> list[LiveBalanceRecord]:
    rng = random.Random(f"{account_id}-{shape}")
    start = datetime(2026, 1, 1, tzinfo=timezone.utc)
    count = {"empty": 0, "one_row": 1}.get(shape, 400)
    records: list[LiveBalanceRecord] = []
    value = 10_000.0
    for index in range(count):
        if shape == "gaps":
            when = start + timedelta(days=index // 50 * 30, minutes=index)
        elif shape == "tied_timestamps":
            when = start + timedelta(minutes=index // 4)
        else:
            when = start + timedelta(seconds=30 * index, microseconds=rng.randrange(1_000_000))
        if shape == "non_positive":
            value = rng.uniform(-500.0, 500.0) if index > 20 else 0.0
        elif shape == "never_positive":
            value = rng.uniform(-500.0, 0.0)
        elif shape == "monotonic_up":
            value += rng.uniform(0.0, 5.0)
        else:
            value += rng.uniform(-120.0, 100.0)
        records.append(
            LiveBalanceRecord(
                account_id=account_id,
                timestamp=when,
                balance=value,
                equity=value + rng.uniform(-30.0, 30.0),
            )
        )
    # Insertion order is not time order.
    rng.shuffle(records)
    return records


def _seed(records: list[LiveBalanceRecord]) -> None:
    db_core.init_db()
    with Session(db_core.get_engine()) as session:
        session.add_all(LiveBalanceModel.from_live_balance(record) for record in records)
        session.commit()


def _full_records(account_id: str, *, max_points: int | None = None) -> list[LiveBalanceRecord]:
    """The previous read path: one ORM object and one record per row."""
    with Session(db_core.get_engine()) as session:
        rows = session.exec(
            select(LiveBalanceModel)
            .where(LiveBalanceModel.account_id == account_id)
            .order_by(col(LiveBalanceModel.timestamp).asc(), col(LiveBalanceModel.id).asc())
        ).all()
    return [row.to_live_balance() for row in rows]


def _walked_summary(rows: list[LiveBalanceRecord]) -> LiveBalanceSummary | None:
    """The previous computation: one Python step per snapshot, oldest first."""
    if not rows:
        return None
    peak = max_drawdown = max_drawdown_pct = 0.0
    for row in rows:
        peak = max(peak, row.balance)
        if peak > 0:
            max_drawdown = max(max_drawdown, peak - row.balance)
            max_drawdown_pct = max(max_drawdown_pct, (peak - row.balance) / peak * 100.0)
    return LiveBalanceSummary(
        balance=rows[-1].balance,
        equity=rows[-1].equity,
        max_drawdown=max_drawdown,
        max_drawdown_pct=max_drawdown_pct,
    )


SHAPES = [
    "empty",
    "one_row",
    "walk",
    "gaps",
    "tied_timestamps",
    "non_positive",
    "never_positive",
    "monotonic_up",
]


@pytest.mark.parametrize("shape", SHAPES)
def test_stats_and_balance_payloads_match_the_full_record_read(isolated_db, monkeypatch, shape):
    _seed(_history("acct", shape) + _history("other", "walk"))
    client = TestClient(viewer_main_module.app)
    stats = client.get("/api/live/stats/acct").json()
    balances = client.get("/api/live/balances/acct").json()

    reference_rows = _full_records("acct")
    execution_rows = load_live_account_stats_inputs("acct")[1]
    assert stats == live_stats._live_account_stats_payload_from_inputs(
        "acct", _walked_summary(reference_rows), execution_rows, pip_value_required=False
    )
    assert load_live_account_stats_inputs("acct")[0] == _walked_summary(reference_rows)
    import viewer.routers.live as live_router

    monkeypatch.setattr(live_router, "list_live_balances", _full_records)
    assert balances == client.get("/api/live/balances/acct").json()
    assert len(balances["series"]) == len(reference_rows)


def test_balance_reads_build_no_orm_objects(isolated_db):
    _seed(_history("acct", "walk"))
    loaded: list[Any] = []

    def _count(instance: Any, _context: Any) -> None:
        loaded.append(instance)

    event.listen(LiveBalanceModel, "load", _count)
    try:
        assert len(list_live_balances("acct")) == 400
        assert load_live_account_stats_inputs("acct")[0] is not None
    finally:
        event.remove(LiveBalanceModel, "load", _count)
    assert loaded == []


def test_stats_fetch_the_same_number_of_rows_for_any_history(isolated_db):
    """SQLite takes the interpreter lock once per fetched row, so the history must not be
    fetched: 140,000 rows took 20 s next to one busy thread (#786)."""
    _seed(_history("acct", "walk") + _history("short", "one_row"))
    db_core.get_engine().dispose()
    fetched: list[Any] = []

    def _count_rows(connection: Any, _record: Any) -> None:
        def _row(cursor: sqlite3.Cursor, row: tuple[Any, ...]) -> tuple[Any, ...]:
            fetched.append(row)
            return row

        connection.row_factory = _row

    event.listen(db_core.get_engine(), "connect", _count_rows)
    try:
        load_live_account_stats_inputs("short")
        short = len(fetched)
        load_live_account_stats_inputs("acct")
    finally:
        event.remove(db_core.get_engine(), "connect", _count_rows)
        db_core.get_engine().dispose()

    assert short > 0
    assert len(fetched) - short == short

def test_balance_ids_are_canonical_uuid_strings(isolated_db):
    record = _history("acct", "one_row")[0]
    save_live_balance(record)

    assert UUID(list_live_balances("acct")[0].id) == record.id
    assert list_live_balances("acct")[0].id == str(record.id)


def test_the_schema_rejects_a_null_equity(isolated_db):
    """A NULL cannot reach the column-only read."""
    db_core.init_db()
    with pytest.raises(IntegrityError), db_core.get_engine().begin() as connection:
        connection.execute(
            text(
                "INSERT INTO live_balances (id, account_id, timestamp, balance, equity) "
                "VALUES ('x', 'acct', '2026-01-01 00:00:00', 1.0, NULL)"
            )
        )


def _balance_plan() -> str:
    with db_core.get_engine().connect() as connection:
        rows = connection.execute(
            text(
                "EXPLAIN QUERY PLAN SELECT balance, equity FROM live_balances "
                "WHERE account_id = 'acct' ORDER BY timestamp, id"
            )
        ).fetchall()
    return " | ".join(str(row[-1]) for row in rows)


def test_an_existing_database_gets_the_account_history_index(isolated_db):
    with db_core.get_engine().begin() as connection:
        connection.execute(text(f"DROP INDEX IF EXISTS {BALANCE_INDEX}"))
    assert "TEMP B-TREE" in _balance_plan()

    db_core.init_db()

    plan = _balance_plan()
    assert BALANCE_INDEX in plan
    assert "TEMP B-TREE" not in plan


def test_drawdown_is_measured_from_the_running_peak(isolated_db):
    start = datetime(2026, 1, 1, tzinfo=timezone.utc)
    _seed(
        [
            LiveBalanceRecord(
                account_id="acct",
                timestamp=start + timedelta(minutes=minute),
                balance=balance,
                equity=balance + 10.0,
            )
            for minute, balance in enumerate([1000.0, 1100.0, 880.0, 2200.0, 1950.0])
        ]
    )

    # 1100 -> 880 is the larger fall in percent, 2200 -> 1950 the larger one in money.
    summary = load_live_account_stats_inputs("acct")[0]
    assert summary is not None
    assert (summary.balance, summary.equity) == (1950.0, 1960.0)
    assert summary.max_drawdown == 250.0
    assert summary.max_drawdown_pct == pytest.approx(20.0)
