"""`GET /api/live/balances/{id}?max_points=` reduces a long balance history.

The Live Hub draws one 300 px sparkline per account but fetched every balance
row: 14 demo accounts carried 32k-139k rows each (~70 MB), and the hub showed
nothing until all of it had arrived. The reduction keeps each bucket's lowest
and highest equity in time order plus the first and last row.
"""

from __future__ import annotations

import random
import sqlite3
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import event
from sqlmodel import Session

import viewer.main as viewer_main_module
from live_runner.accounts_store import list_live_balances
from shared.db import core as db_core
from shared.db.live_models import LiveBalanceModel


def _seed(equities: list[float], *, account_id: str = "acct", per_minute: int = 1) -> None:
    """Rows ``row-000000``, ``row-000001``, ... in time order, inserted out of order."""
    start = datetime(2026, 1, 1, tzinfo=timezone.utc)
    prefix = "row" if account_id == "acct" else account_id
    rows = [
        LiveBalanceModel(
            id=f"{prefix}-{index:06d}",
            account_id=account_id,
            timestamp=start + timedelta(minutes=index // per_minute),
            balance=equity + 1.0,
            equity=equity,
        )
        for index, equity in enumerate(equities)
    ]
    random.Random(7).shuffle(rows)
    db_core.init_db()
    with Session(db_core.get_engine()) as session:
        session.add_all(rows)
        session.commit()


def _client(equities: list[float]) -> TestClient:
    _seed(equities)
    return TestClient(viewer_main_module.app)


def _reduced(values: list[float], max_points: int) -> list[int]:
    """The reduction written out: bucket ``b`` of ``B`` starts at row ``1 + b * inner // B``."""
    inner, buckets = len(values) - 2, (max_points - 2) // 2
    kept = {0, len(values) - 1}
    for bucket in range(buckets):
        window = range(1 + bucket * inner // buckets, 1 + (bucket + 1) * inner // buckets)
        kept |= {min(window, key=values.__getitem__), max(window, key=values.__getitem__)}
    return sorted(kept)


def test_without_max_points_every_row_is_returned(isolated_db):
    client = _client([float(value) for value in range(5_000)])

    series = client.get("/api/live/balances/acct").json()["series"]

    assert len(series) == 5_000


def test_max_points_keeps_first_last_and_the_extremes_in_time_order(isolated_db):
    equities = [100_000.0 + (index % 97) for index in range(20_000)]
    equities[4_321] = 90_000.0
    equities[15_000] = 120_000.0
    client = _client(equities)

    series = client.get("/api/live/balances/acct", params={"max_points": 300}).json()["series"]

    assert len(series) <= 300
    ids = [row["id"] for row in series]
    assert ids[0] == "row-000000"
    assert ids[-1] == "row-019999"
    assert "row-004321" in ids and "row-015000" in ids
    times = [row["time"] for row in series]
    assert times == sorted(times)


def test_a_short_history_is_not_reduced(isolated_db):
    client = _client([1.0, 2.0, 3.0])

    series = client.get("/api/live/balances/acct", params={"max_points": 300}).json()["series"]

    assert [row["equity"] for row in series] == [1.0, 2.0, 3.0]


def test_max_points_below_two_is_refused(isolated_db):
    client = _client([1.0, 2.0, 3.0])

    assert client.get("/api/live/balances/acct", params={"max_points": 1}).status_code == 422


def test_every_max_points_is_an_upper_bound(isolated_db):
    equities = [float((index * 7919) % 1_000) for index in range(3_001)]
    client = _client(equities)

    for max_points in (2, 3, 4, 5, 17, 300):
        series = client.get(
            "/api/live/balances/acct", params={"max_points": max_points}
        ).json()["series"]
        assert 2 <= len(series) <= max_points, max_points
        assert series[0]["id"] == "row-000000" and series[-1]["id"] == "row-003000"


@pytest.mark.parametrize("max_points", [2, 3, 4, 5, 17, 300, 998, 999])
@pytest.mark.parametrize("shape", ["walk", "flat", "few_values", "tied_timestamps"])
def test_the_reduction_keeps_the_first_lowest_and_highest_row_of_each_bucket(
    isolated_db, shape, max_points
):
    rng = random.Random(shape)
    equities = {
        "flat": lambda: 5.0,
        "few_values": lambda: float(rng.randrange(3)),
    }.get(shape, lambda: rng.uniform(-500.0, 500.0))
    values = [equities() for _ in range(1_000)]
    _seed(values, per_minute=4 if shape == "tied_timestamps" else 1)
    _seed([-9_999.0, 9_999.0] * 50, account_id="other")

    rows = list_live_balances("acct", max_points=max_points)

    expected = _reduced(values, max_points)
    assert [row.id for row in rows] == [f"row-{index:06d}" for index in expected]
    assert [row.equity for row in rows] == [values[index] for index in expected]
    assert [row.balance for row in rows] == [values[index] + 1.0 for index in expected]


@pytest.mark.parametrize(("count", "returned"), [(0, 0), (1, 1), (4, 4), (5, 4)])
def test_a_history_is_reduced_only_above_max_points(isolated_db, count, returned):
    _seed([float(index) for index in range(count)])

    assert len(list_live_balances("acct", max_points=4)) == returned


def test_a_history_of_exactly_max_points_is_returned_in_full(isolated_db):
    """Reducing it would drop a row: equal equities leave one row per bucket."""
    _seed([10.0, 20.0, 20.0, 30.0])

    assert [row.equity for row in list_live_balances("acct", max_points=4)] == [
        10.0,
        20.0,
        20.0,
        30.0,
    ]


def test_a_reduced_history_is_not_fetched_in_full(isolated_db):
    """SQLite takes the interpreter lock once per fetched row, so fetching 140,000 rows to
    draw 500 points took 10 to 20 s next to other requests (#786)."""
    client = _client([float((index * 7919) % 1_000) for index in range(3_000)])
    db_core.get_engine().dispose()
    fetched: list[Any] = []

    def _count_rows(connection: Any, _record: Any) -> None:
        def _row(_cursor: sqlite3.Cursor, row: tuple[Any, ...]) -> tuple[Any, ...]:
            fetched.append(row)
            return row

        connection.row_factory = _row

    event.listen(db_core.get_engine(), "connect", _count_rows)
    try:
        response = client.get("/api/live/balances/acct", params={"max_points": 100})
    finally:
        event.remove(db_core.get_engine(), "connect", _count_rows)
        db_core.get_engine().dispose()

    assert 2 < len(response.json()["series"]) <= 100
    assert 0 < len(fetched) < 300
