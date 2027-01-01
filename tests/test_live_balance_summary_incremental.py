"""The drawdown of an account continues from the last read instead of walking every snapshot."""

from __future__ import annotations

import random
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import event
from sqlmodel import Session, col, delete, select

from live_runner.accounts_store import save_live_balance
from live_runner.ledger import store
from live_runner.ledger.store import LiveBalanceSummary, load_live_account_stats_inputs
from shared.db import core as db_core
from shared.db.live_models import LiveBalanceModel
from shared.models import LiveBalanceRecord

START = datetime(2026, 1, 1, tzinfo=timezone.utc)


def _record(minute: float, balance: float, account: str = "acct") -> LiveBalanceRecord:
    return LiveBalanceRecord(
        account_id=account,
        timestamp=START + timedelta(minutes=minute),
        balance=balance,
        equity=balance + 1.0,
    )


def _summary(account: str = "acct") -> LiveBalanceSummary | None:
    return load_live_account_stats_inputs(account)[0]


def _walked(account: str = "acct") -> LiveBalanceSummary | None:
    """The reference: one Python step per stored snapshot, oldest first."""
    with Session(db_core.get_engine()) as session:
        rows = session.exec(
            select(LiveBalanceModel)
            .where(LiveBalanceModel.account_id == account)
            .order_by(col(LiveBalanceModel.timestamp).asc(), col(LiveBalanceModel.id).asc())
        ).all()
    if not rows:
        return None
    peak = drop = drop_pct = 0.0
    for row in rows:
        peak = max(peak, row.balance)
        if peak > 0:
            drop = max(drop, peak - row.balance)
            drop_pct = max(drop_pct, (peak - row.balance) / peak * 100.0)
    return LiveBalanceSummary(rows[-1].balance, rows[-1].equity, drop, drop_pct)


@pytest.mark.parametrize("seed", range(6))
def test_every_read_of_a_growing_history_equals_a_full_walk(isolated_db, seed):
    """Batches of any size, tied times, late rows and balances at or below zero."""
    rng = random.Random(seed)
    low = -400.0 if seed % 2 else 50.0
    minute = 0.0
    assert _summary() is None
    for _ in range(25):
        for _ in range(rng.choice([0, 1, 1, 2, 7])):
            minute += rng.choice([0.0, 0.0, 1.0, 3.5])
            late = rng.choice([0.0, 0.0, 0.0, 9.0])
            save_live_balance(_record(minute - late, rng.uniform(low, 500.0)))
        assert _summary() == _walked()


def test_a_new_snapshot_is_in_the_next_answer(isolated_db):
    save_live_balance(_record(0, 100.0))
    assert _summary() == LiveBalanceSummary(100.0, 101.0, 0.0, 0.0)
    save_live_balance(_record(1, 75.0))
    assert _summary() == LiveBalanceSummary(75.0, 76.0, 25.0, 25.0)


def test_removed_and_late_snapshots_start_the_walk_over(isolated_db):
    for minute, balance in enumerate([100.0, 400.0, 200.0, 300.0]):
        save_live_balance(_record(minute, balance))
    assert _summary() == LiveBalanceSummary(300.0, 301.0, 200.0, 50.0)

    with Session(db_core.get_engine()) as session:
        session.exec(delete(LiveBalanceModel).where(col(LiveBalanceModel.balance) == 400.0))
        session.commit()
    assert _summary() == LiveBalanceSummary(300.0, 301.0, 0.0, 0.0)

    save_live_balance(_record(0.5, 600.0))
    assert _summary() == _walked() == LiveBalanceSummary(300.0, 301.0, 400.0, 400.0 / 600.0 * 100.0)


def test_a_removed_and_a_late_snapshot_at_once_start_the_walk_over(isolated_db):
    """The number of rows is the same afterwards."""
    for minute, balance in enumerate([100.0, 400.0, 200.0, 300.0]):
        save_live_balance(_record(minute, balance))
    _summary()
    with Session(db_core.get_engine()) as session:
        session.exec(delete(LiveBalanceModel).where(col(LiveBalanceModel.balance) == 400.0))
        session.commit()
    save_live_balance(_record(1.5, 600.0))
    assert _summary() == _walked() == LiveBalanceSummary(300.0, 301.0, 400.0, 400.0 / 600.0 * 100.0)


def test_a_corrected_old_snapshot_starts_the_walk_over(isolated_db):
    for minute, balance in enumerate([100.0, 400.0, 200.0, 300.0]):
        save_live_balance(_record(minute, balance))
    _summary()
    with Session(db_core.get_engine()) as session:
        row = session.exec(select(LiveBalanceModel).where(col(LiveBalanceModel.balance) == 400.0)).one()
        row.balance = 400.01
        session.add(row)
        session.commit()
    assert _summary() == _walked()


def test_a_moved_old_snapshot_starts_the_walk_over(isolated_db):
    """The walk goes by time: the same balances in another order have another drawdown."""
    for minute, balance in enumerate([100.0, 400.0, 200.0, 300.0]):
        save_live_balance(_record(minute, balance))
    assert _summary() == LiveBalanceSummary(300.0, 301.0, 200.0, 50.0)
    with Session(db_core.get_engine()) as session:
        row = session.exec(select(LiveBalanceModel).where(col(LiveBalanceModel.balance) == 400.0)).one()
        row.timestamp += timedelta(minutes=1.5)
        session.add(row)
        session.commit()
    assert _summary() == _walked() == LiveBalanceSummary(300.0, 301.0, 100.0, 25.0)


@pytest.mark.parametrize("swapped", ["balance", "timestamp"])
def test_two_swapped_old_snapshots_start_the_walk_over(isolated_db, swapped):
    """Every sum over a single column is the same afterwards."""
    for minute, balance in enumerate([100.0, 400.0, 200.0, 300.0]):
        save_live_balance(_record(minute, balance))
    before = _summary()
    with Session(db_core.get_engine()) as session:
        rows = session.exec(select(LiveBalanceModel).order_by(col(LiveBalanceModel.balance))).all()
        low, high = rows[1], rows[3]
        first, second = getattr(low, swapped), getattr(high, swapped)
        setattr(low, swapped, second)
        setattr(high, swapped, first)
        session.add_all([low, high])
        session.commit()
    assert _summary() == _walked() != before


def test_there_is_no_drawdown_without_a_positive_peak(isolated_db):
    for minute, balance in enumerate([0.0, -50.0]):
        save_live_balance(_record(minute, balance))
        assert _summary() == LiveBalanceSummary(balance, balance + 1.0, 0.0, 0.0)
    save_live_balance(_record(2, -80.0))
    assert _summary() == LiveBalanceSummary(-80.0, -79.0, 0.0, 0.0)


def test_accounts_do_not_share_a_walk(isolated_db):
    for minute, balance in enumerate([100.0, 50.0]):
        save_live_balance(_record(minute, balance))
        save_live_balance(_record(minute, balance * 10.0 + minute * 900.0, "other"))
    assert _summary() == _walked()
    assert _summary("other") == _walked("other")
    assert _summary() == _walked()


def test_a_second_read_runs_no_window_over_the_known_history(isolated_db):
    """The cost must not grow with the history: only snapshots after the known one are walked."""
    for minute in range(30):
        save_live_balance(_record(minute, 100.0 + minute % 7))
    _summary()
    save_live_balance(_record(40, 90.0))
    walks: list[tuple[str, object]] = []

    def _record_walk(_conn, _cursor, statement, parameters, _context, _many):
        if "OVER (" in statement:
            walks.append((statement, parameters))

    event.listen(db_core.get_engine(), "before_cursor_execute", _record_walk)
    try:
        summary = _summary()
    finally:
        event.remove(db_core.get_engine(), "before_cursor_execute", _record_walk)
    assert summary == _walked()
    assert len(walks) == 1
    assert ") > (" in walks[0][0]
    key = (str(db_core.get_engine().url), "acct")
    assert store._BALANCE_WALKS[key].rows == 31
