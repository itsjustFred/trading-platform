"""`GET /api/live/balances/{id}?max_points=` reduces a long balance history.

The Live Hub draws one 300 px sparkline per account but fetched every balance
row: 14 demo accounts carried 32k-139k rows each (~70 MB), and the hub showed
nothing until all of it had arrived. The reduction keeps each bucket's lowest
and highest equity in time order plus the first and last row.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from fastapi.testclient import TestClient

import viewer.main as viewer_main_module
import viewer.routers.live as live_router


def _records(equities: list[float]) -> list[SimpleNamespace]:
    start = datetime(2026, 1, 1, tzinfo=timezone.utc)
    return [
        SimpleNamespace(
            id=f"row-{index}",
            account_id="acct",
            timestamp=start + timedelta(minutes=index),
            balance=equity,
            equity=equity,
        )
        for index, equity in enumerate(equities)
    ]


def _client(monkeypatch, equities: list[float]) -> TestClient:
    monkeypatch.setattr(live_router, "list_live_balances", lambda _account_id: _records(equities))
    return TestClient(viewer_main_module.app)


def test_without_max_points_every_row_is_returned(monkeypatch):
    client = _client(monkeypatch, [float(value) for value in range(5_000)])

    series = client.get("/api/live/balances/acct").json()["series"]

    assert len(series) == 5_000


def test_max_points_keeps_first_last_and_the_extremes_in_time_order(monkeypatch):
    equities = [100_000.0 + (index % 97) for index in range(20_000)]
    equities[4_321] = 90_000.0
    equities[15_000] = 120_000.0
    client = _client(monkeypatch, equities)

    series = client.get("/api/live/balances/acct", params={"max_points": 300}).json()["series"]

    assert len(series) <= 300
    ids = [row["id"] for row in series]
    assert ids[0] == "row-0"
    assert ids[-1] == "row-19999"
    assert "row-4321" in ids and "row-15000" in ids
    times = [row["time"] for row in series]
    assert times == sorted(times)


def test_a_short_history_is_not_reduced(monkeypatch):
    client = _client(monkeypatch, [1.0, 2.0, 3.0])

    series = client.get("/api/live/balances/acct", params={"max_points": 300}).json()["series"]

    assert [row["equity"] for row in series] == [1.0, 2.0, 3.0]


def test_max_points_below_two_is_refused(monkeypatch):
    client = _client(monkeypatch, [1.0, 2.0, 3.0])

    assert client.get("/api/live/balances/acct", params={"max_points": 1}).status_code == 422


def test_every_max_points_is_an_upper_bound(monkeypatch):
    equities = [float((index * 7919) % 1_000) for index in range(3_001)]
    client = _client(monkeypatch, equities)

    for max_points in (2, 3, 4, 5, 17, 300):
        series = client.get(
            "/api/live/balances/acct", params={"max_points": max_points}
        ).json()["series"]
        assert 2 <= len(series) <= max_points, max_points
        assert series[0]["id"] == "row-0" and series[-1]["id"] == "row-3000"
