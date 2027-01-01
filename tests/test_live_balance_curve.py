"""``GET /api/live/balances/{id}/curve`` sends the balance history once, then only new snapshots."""

from __future__ import annotations

import random
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlmodel import Session, col, delete

import viewer.main as viewer_main_module
from shared.db import core as db_core
from shared.db.live_models import LiveBalanceModel

START = datetime(2026, 1, 1, tzinfo=timezone.utc)
URL = "/api/live/balances/acct/curve"


@pytest.fixture
def client(isolated_db: Any) -> TestClient:
    db_core.init_db()
    return TestClient(viewer_main_module.app)


def _add(*rows: LiveBalanceModel) -> None:
    with Session(db_core.get_engine()) as session:
        session.add_all(rows)
        session.commit()


def _row(row_id: str, seconds: float, balance: float = 1000.0, account: str = "acct"):
    return LiveBalanceModel(
        id=row_id,
        account_id=account,
        timestamp=START + timedelta(seconds=seconds),
        balance=balance,
        equity=balance + 0.1,
    )


def _read(client: TestClient, after: str | None = None) -> dict[str, Any]:
    response = client.get(URL, params={} if after is None else {"after": after})
    assert response.status_code == 200
    return response.json()


def _points(answer: dict[str, Any]) -> list[tuple[int, float, float]]:
    return list(zip(answer["time"], answer["balance"], answer["equity"], strict=True))


def _full_series(client: TestClient) -> list[tuple[int, float, float]]:
    series = client.get("/api/live/balances/acct").json()["series"]
    return [(int(point["time"]), point["balance"], point["equity"]) for point in series]


def test_the_first_read_is_the_whole_history(client: TestClient) -> None:
    rng = random.Random(7)
    _add(
        *(
            _row(f"id-{index}", index // 3 * 20 + rng.random(), rng.uniform(-5, 9e5))
            for index in range(300)
        ),
        # SQLite rounds this to the next second when it formats the time itself.
        _row("late-in-the-second", 90_000.9999),
        _row("other", 5, account="other"),
    )

    answer = _read(client)

    assert answer["continues"] is False
    assert _points(answer) == _full_series(client)
    assert len(answer["time"]) == 301


def test_later_reads_add_up_to_the_whole_history(client: TestClient) -> None:
    known: list[tuple[int, float, float]] = []
    cursor = None
    for step in range(5):
        # Two rows share the timestamp, so the id has to order them.
        _add(_row(f"b{step}", step * 30), _row(f"a{step}", step * 30, 7.0 + step))
        answer = _read(client, cursor)
        assert answer["continues"] is (step > 0)
        assert len(answer["time"]) == 2
        known += _points(answer)
        cursor = answer["cursor"]
        assert known == _full_series(client)

    unchanged = _read(client, cursor)
    assert (unchanged["continues"], unchanged["time"], unchanged["cursor"]) == (True, [], cursor)


@pytest.mark.parametrize(
    "change",
    [
        "late row",
        "removed row",
        "removed and late row",
        "corrected row",
        "two rows swapped",
        "balance and equity swapped",
        "all removed",
    ],
)
def test_a_change_before_the_cursor_sends_the_whole_history(
    client: TestClient, change: str
) -> None:
    _add(*(_row(f"id-{index}", index * 30, 1000.0 + index) for index in range(4)))
    cursor = _read(client)["cursor"]
    with Session(db_core.get_engine()) as session:
        if change == "all removed":
            session.execute(delete(LiveBalanceModel))
        elif change.startswith("removed"):
            session.execute(delete(LiveBalanceModel).where(col(LiveBalanceModel.id) == "id-1"))
        elif change == "corrected row":
            session.merge(_row("id-1", 30, 1001.01))
        elif change == "two rows swapped":
            session.merge(_row("id-1", 30, 1002.0))
            session.merge(_row("id-2", 60, 1001.0))
        elif change == "balance and equity swapped":
            row = _row("id-1", 30, 1001.0)
            row.balance, row.equity = row.equity, row.balance
            session.merge(row)
        session.commit()
    if change.endswith("late row"):
        _add(_row("late", 45, 5.0))

    answer = _read(client, cursor)

    assert answer["continues"] is False
    assert _points(answer) == _full_series(client)


@pytest.mark.parametrize("cursor", ["", "x", "|", "2|", "two|2026|id", "2|2026-01-01|id'--", "0||"])
def test_an_unusable_cursor_sends_the_whole_history(client: TestClient, cursor: str) -> None:
    _add(_row("a", 0), _row("b", 30))

    answer = _read(client, cursor)

    assert answer["continues"] is False
    assert len(answer["time"]) == 2


def test_an_account_without_snapshots(client: TestClient) -> None:
    answer = _read(client)

    assert (answer["continues"], answer["cursor"], answer["time"]) == (False, None, [])


@pytest.mark.parametrize("encoding", ["gzip", "identity"])
def test_the_answer_is_compressed_only_on_request(client: TestClient, encoding: str) -> None:
    _add(*(_row(f"id-{index:03}", index) for index in range(200)))

    response = client.get(URL, headers={"accept-encoding": encoding})

    assert response.headers.get("content-encoding", "identity") == encoding
    assert "accept-encoding" in response.headers["vary"].lower()
    assert len(response.json()["time"]) == 200
