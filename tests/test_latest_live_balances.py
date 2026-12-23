"""``get_latest_live_balances`` seeks one row per account in the index (#786)."""

from __future__ import annotations

import random
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest
from sqlalchemy import event
from sqlmodel import Session, col, select

from live_runner.accounts_store import get_latest_live_balance, get_latest_live_balances
from shared.db import core as db_core
from shared.db.live_models import LiveBalanceModel
from shared.models import LiveBalanceRecord

BALANCE_INDEX = "ix_live_balances_account_timestamp"
START = datetime(2026, 1, 1, tzinfo=timezone.utc)


def _seed(rows: list[tuple[str, datetime]], seed: int = 0) -> None:
    rng = random.Random(seed)
    records = [
        LiveBalanceRecord(
            account_id=account_id,
            timestamp=when,
            balance=rng.uniform(0.0, 1e5),
            equity=rng.uniform(0.0, 1e5),
        )
        for account_id, when in rows
    ]
    db_core.init_db()
    with Session(db_core.get_engine()) as session:
        session.add_all(LiveBalanceModel.from_live_balance(record) for record in records)
        session.commit()


def _previous_query(account_ids: list[str]) -> dict[str, LiveBalanceRecord]:
    """The read before the change: sort all accounts together, keep a window."""
    ids = sorted({str(item or "").strip() for item in account_ids if str(item or "").strip()})
    if not ids:
        return {}
    latest: dict[str, LiveBalanceRecord] = {}
    with Session(db_core.get_engine()) as session:
        rows = session.exec(
            select(LiveBalanceModel)
            .where(col(LiveBalanceModel.account_id).in_(ids))
            .order_by(col(LiveBalanceModel.timestamp).desc(), col(LiveBalanceModel.id).desc())
            .limit(len(ids) * 50)
        ).all()
        for row in rows:
            latest.setdefault(row.account_id, row.to_live_balance())
    for account_id in ids:
        if account_id not in latest and (record := get_latest_live_balance(account_id)):
            latest[account_id] = record
    return latest


def _mixed_history(seed: int) -> list[tuple[str, datetime]]:
    rng = random.Random(seed)
    rows = [
        # Few distinct timestamps, so the newest one is shared and the id decides.
        (f"acct-{rng.randrange(6)}", START + timedelta(seconds=rng.randrange(40)))
        for _ in range(600)
    ]
    # Older than every row the previous query's window could reach.
    rows.append(("dormant", START - timedelta(days=30)))
    rng.shuffle(rows)
    return rows


@pytest.mark.parametrize("seed", range(5))
def test_the_result_equals_the_previous_query(isolated_db, seed):
    _seed(_mixed_history(seed), seed)
    everyone = [f"acct-{index}" for index in range(6)] + ["dormant"]

    for account_ids in (
        everyone,
        ["acct-3"],
        ["acct-1", "acct-1", " acct-1 ", "acct-2"],
        ["unknown", *everyone, "", "  "],
        ["unknown"],
        [None, "acct-0"],
        ["", " "],
        [],
    ):
        assert get_latest_live_balances(account_ids) == _previous_query(account_ids)

    assert set(get_latest_live_balances(["unknown", *everyone])) == set(everyone)


def test_ids_are_stripped_and_blank_ids_read_nothing(isolated_db):
    _seed([("acct", START), ("", START)])

    assert set(get_latest_live_balances([" acct "])) == {"acct"}
    padded = get_latest_live_balance(" acct ")
    assert padded is not None and padded.account_id == "acct"
    assert get_latest_live_balance("") is None
    assert get_latest_live_balance("  ") is None


def test_a_shared_newest_timestamp_goes_to_the_highest_id(isolated_db):
    _seed([("acct", START)] * 20 + [("acct", START - timedelta(seconds=1))] * 20)
    with Session(db_core.get_engine()) as session:
        ids = session.exec(
            select(LiveBalanceModel.id).where(LiveBalanceModel.timestamp == START)
        ).all()

    assert str(get_latest_live_balances(["acct"])["acct"].id) == max(ids)


def test_every_read_is_an_index_seek_without_a_sort(isolated_db):
    _seed(_mixed_history(0))
    engine = db_core.get_engine()
    statements: list[tuple[str, Any]] = []

    def _record(_conn, _cursor, statement, params, _context, _many) -> None:
        if "FROM live_balances" in statement:
            statements.append((statement, params))

    event.listen(engine, "before_cursor_execute", _record)
    try:
        get_latest_live_balances(["acct-0", "acct-1", "dormant", "unknown"])
    finally:
        event.remove(engine, "before_cursor_execute", _record)

    assert statements
    with engine.connect() as connection:
        for statement, params in statements:
            plan = " | ".join(
                str(row[-1])
                for row in connection.exec_driver_sql(f"EXPLAIN QUERY PLAN {statement}", params)
            )
            assert f"USING INDEX {BALANCE_INDEX} (account_id=?)" in plan, plan
            assert "TEMP B-TREE" not in plan, plan
            assert "LIMIT" in statement
