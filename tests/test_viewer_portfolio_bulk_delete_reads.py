"""A bulk delete re-checks every id without reading all portfolios for each one."""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import update

import viewer.http_helpers as helpers
from shared.backtest_store import load_portfolio, save_portfolio
from shared.db.core import get_session
from shared.db.models import PortfolioComponentRecord, PortfolioRecord
from shared.models import Portfolio, PortfolioComponent
from viewer.routers import portfolios


@pytest.fixture
def client(isolated_db, monkeypatch, tmp_path) -> TestClient:
    from viewer.main import app

    monkeypatch.setattr(helpers, "PORTFOLIOS_DIR", tmp_path / "portfolios")
    (tmp_path / "portfolios").mkdir(exist_ok=True)
    return TestClient(app)


@pytest.fixture
def full_reads(monkeypatch) -> list[int]:
    reads: list[int] = []
    snapshot = helpers._snapshot_portfolio_payloads

    def counted() -> list[dict[str, Any]]:
        reads.append(1)
        return snapshot()

    monkeypatch.setattr(helpers, "_snapshot_portfolio_payloads", counted)
    return reads


def _component() -> dict[str, Any]:
    return {"strategy_name": "Trend", "symbol": "AAPL", "timeframe": "1h", "weight": 1.0}


def _record(portfolio_id: str, *, day: int = 1, components: int = 0) -> None:
    save_portfolio(
        Portfolio(
            id=portfolio_id,
            name=portfolio_id,
            created_at=f"2026-01-{day:02d}T00:00:00Z",
            components=[PortfolioComponent(**_component()) for _ in range(components)],
        )
    )


def _file(portfolio_id: str, *, day: int = 1, components: int = 0, age: float = 60.0) -> Path:
    path = helpers.PORTFOLIOS_DIR / f"{portfolio_id}.json"
    path.write_text(
        json.dumps(
            {
                "id": portfolio_id,
                "name": portfolio_id,
                "created_at": f"2026-01-{day:02d}T00:00:00Z",
                "account_capital": 100000.0,
                "components": [_component() for _ in range(components)],
                "trades": [],
                "combined_stats": {},
            }
        ),
        encoding="utf-8",
    )
    then = time.time() - age
    os.utime(path, (then, then))
    return path


def _settled(monkeypatch) -> None:
    """Treat files written by this test as old: ctime cannot be set."""
    monkeypatch.setattr(helpers, "_FILE_TIMESTAMP_SETTLE_NS", 0)


def _confirm(client: TestClient, action: str, ids: list[str]) -> dict[str, Any]:
    response = client.post(f"/api/portfolios/{action}", json={"dry_run": False, "ids": ids})
    assert response.status_code == 200
    return response.json()


def test_removing_many_empty_portfolios_reads_the_store_twice(client, monkeypatch, full_reads):
    _settled(monkeypatch)
    ids = [f"empty-{number}" for number in range(12)]
    for portfolio_id in ids[:6]:
        _record(portfolio_id)
    for portfolio_id in ids[6:]:
        _file(portfolio_id)
    _record("kept", components=1)

    payload = _confirm(client, "remove-empty", ids)

    assert payload["removed_ids"] == ids
    assert payload["remaining"] == 1
    assert len(full_reads) == 2  # the first re-check and the final count


def test_deduplicating_many_portfolios_reads_the_store_twice(client, monkeypatch, full_reads):
    _settled(monkeypatch)
    ids = [f"copy-{number}" for number in range(10)]
    for number, portfolio_id in enumerate(ids):
        write = _record if number % 2 else _file
        write(portfolio_id, day=20 - number, components=2)

    payload = _confirm(client, "deduplicate", ids)

    assert payload["deleted_ids"] == ids[1:]
    assert payload["skipped_ids"] == ids[:1]
    assert payload["items"][0]["reason"] == "now_kept_entry"
    assert len(full_reads) == 2  # the kept ids and the first re-check


def _change_during_first_delete(monkeypatch, change) -> None:
    delete = portfolios._delete_portfolio_with_artifacts
    done: list[str] = []

    def delete_then_change(portfolio_id: str) -> dict[str, Any]:
        result = delete(portfolio_id)
        if not done:
            change()
        done.append(portfolio_id)
        return result

    monkeypatch.setattr(portfolios, "_delete_portfolio_with_artifacts", delete_then_change)


@pytest.mark.parametrize("write", [_record, _file])
def test_a_portfolio_filled_during_the_request_is_kept(client, monkeypatch, write):
    _settled(monkeypatch)
    write("first")
    write("second")
    _change_during_first_delete(monkeypatch, lambda: write("second", components=1))

    payload = _confirm(client, "remove-empty", ["first", "second"])

    assert payload["removed_ids"] == ["first"]
    assert payload["items"][1]["reason"] == "no_longer_empty"


def test_the_last_copy_is_kept_when_the_newest_record_vanishes(client, monkeypatch):
    for number, portfolio_id in enumerate(["newest", "middle", "oldest"]):
        _record(portfolio_id, day=20 - number, components=1)
    _change_during_first_delete(monkeypatch, lambda: helpers.delete_portfolio_record("newest"))

    payload = _confirm(client, "deduplicate", ["middle", "oldest"])

    assert payload["deleted_ids"] == ["middle"]
    assert payload["items"][1]["reason"] == "no_longer_duplicate"
    assert load_portfolio("oldest") is not None


def test_a_changed_weight_ends_the_duplicate(client, monkeypatch):
    for number, portfolio_id in enumerate(["newest", "middle", "oldest"]):
        _record(portfolio_id, day=20 - number, components=1)

    def reweigh() -> None:
        # In place: a save would also give the component a new id.
        with get_session() as session:
            session.execute(
                update(PortfolioComponentRecord)
                .where(PortfolioComponentRecord.portfolio_id == "oldest")
                .values(weight=2.0)
            )
            session.commit()

    _change_during_first_delete(monkeypatch, reweigh)

    payload = _confirm(client, "deduplicate", ["middle", "oldest"])

    assert payload["items"][1]["reason"] == "no_longer_duplicate"


def test_a_changed_capital_ends_the_duplicate(client, monkeypatch):
    for number, portfolio_id in enumerate(["newest", "middle", "oldest"]):
        _record(portfolio_id, day=20 - number, components=1)

    def recapitalize() -> None:
        with get_session() as session:
            session.execute(
                update(PortfolioRecord)
                .where(PortfolioRecord.id == "oldest")
                .values(account_capital=200_000.0)
            )
            session.commit()

    _change_during_first_delete(monkeypatch, recapitalize)

    payload = _confirm(client, "deduplicate", ["middle", "oldest"])

    assert payload["items"][1]["reason"] == "no_longer_duplicate"
    assert load_portfolio("oldest") is not None


def test_a_file_written_just_now_is_read_again(client, full_reads):
    _file("first")
    _file("second")

    payload = _confirm(client, "remove-empty", ["first", "second"])

    assert payload["removed_ids"] == ["first", "second"]
    assert len(full_reads) == 3


def test_an_unreadable_state_falls_back_to_full_reads(client, monkeypatch, full_reads):
    def broken() -> dict[str, tuple[Any, ...]]:
        raise RuntimeError("database is locked")

    monkeypatch.setattr(helpers, "load_portfolio_identities", broken)
    _record("first")
    _record("second")

    payload = _confirm(client, "remove-empty", ["first", "second"])

    assert payload["removed_ids"] == ["first", "second"]
    assert len(full_reads) == 3


def test_a_damaged_file_stays_and_is_not_offered(client, monkeypatch):
    _settled(monkeypatch)
    _record("first")
    _record("second")
    damaged = helpers.PORTFOLIOS_DIR / "damaged.json"
    damaged.write_text('{"id": "damaged", "components": [', encoding="utf-8")

    payload = _confirm(client, "remove-empty", ["first", "damaged", "second"])

    assert payload["removed_ids"] == ["first", "second"]
    assert payload["items"][1]["reason"] == "not_found"
    assert damaged.exists()
