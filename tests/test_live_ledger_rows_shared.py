"""Fills are serialized and worked through once per ledger state, and never shown older."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest
from sqlalchemy import text
from sqlmodel import Session

import viewer.http_helpers as helpers
from live_runner.ledger import store
from shared.db import core as db_core
from shared.db.live_models import (
    LiveAccountModel,
    LiveDeploymentModel,
    LiveExecutionModel,
    LiveSignalModel,
)
from viewer import live_deployment_stats, live_stats

ACCOUNT = "acct"
DEPLOYMENT = "11111111-1111-4111-8111-111111111111"
OTHER = "22222222-2222-4222-8222-222222222222"
START = datetime(2026, 1, 1, tzinfo=timezone.utc)


def _write(statement: str, **values: Any) -> None:
    with db_core.get_engine().begin() as connection:
        connection.execute(text(statement), values)


def _add(*rows: Any) -> None:
    with Session(db_core.get_engine()) as session:
        for row in rows:
            session.add(row)
            session.flush()
        session.commit()


def _fill(number: int, action: str, price: float, *, minute: float | None = None) -> None:
    when = START + timedelta(minutes=number if minute is None else minute)
    _add(
        LiveSignalModel(
            id=f"s{number}",
            deployment_id=DEPLOYMENT,
            symbol="AAPL",
            action=action,
            theoretical_price=price,
            timestamp=when,
            metadata_json={"note": "a"},
        ),
        LiveExecutionModel(
            id=f"e{number}",
            signal_id=f"s{number}",
            actual_price=price,
            filled_qty=1.0,
            broker_order_id=f"o{number}",
            commission=0.1,
            timestamp=when,
        ),
    )


@pytest.fixture(autouse=True)
def ledger(isolated_db: Any) -> None:
    db_core.init_db()
    store._LEDGER_ROWS.clear()
    _add(
        LiveAccountModel(id=ACCOUNT, broker="alpaca", name="Demo"),
        LiveDeploymentModel(
            id=DEPLOYMENT, account_id=ACCOUNT, strategy_name="demo", timeframe="1h"
        ),
        LiveAccountModel(id="other", broker="alpaca", name="Other"),
        LiveDeploymentModel(id=OTHER, account_id="other", strategy_name="x", timeframe="1h"),
    )
    for number, (action, price) in enumerate([("buy", 10.0), ("sell", 12.0), ("buy", 11.0)]):
        _fill(number, action, price)


def _answers() -> dict[str, Any]:
    return {
        "stats": live_stats.live_account_stats_payload(ACCOUNT),
        "trades": asyncio.run(helpers._live_trades_payload(ACCOUNT)),
        "deployments": live_deployment_stats.live_deployment_stats_payload(ACCOUNT),
    }


def _fresh() -> dict[str, Any]:
    store._LEDGER_ROWS.clear()
    return _answers()


def test_the_fills_are_what_the_test_needs() -> None:
    answers = _answers()
    assert len(answers["trades"]["trades"]) == 3
    assert (answers["stats"]["total_pnl"], answers["stats"]["net_pnl"]) == (2.0, 1.8)
    assert answers["deployments"]["deployments"][0]["total_pnl"] == 2.0


def test_a_second_read_serializes_and_walks_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    first = _answers()
    for module, name in (
        (store, "_serialize_live_signal_execution_rows"),
        (live_stats, "_walk_realized_live_pnl"),
        (live_stats, "closed_round_trip_commission"),
        (live_deployment_stats, "_attribute"),
        (helpers, "_live_trades_from_rows"),
    ):
        monkeypatch.setattr(module, name, lambda *_a, _n=name, **_k: pytest.fail(_n))
    assert _answers() == first


@pytest.mark.parametrize(
    "statement",
    [
        "UPDATE live_executions SET actual_price = 13.5 WHERE id = 'e1'",
        "UPDATE live_executions SET commission = 0.25 WHERE id = 'e1'",
        "UPDATE live_executions SET filled_qty = 0.5 WHERE id = 'e0'",
        "UPDATE live_executions SET timestamp = '2026-01-01 05:00:00.000000' WHERE id = 'e0'",
        "UPDATE live_signals SET metadata = '{\"note\": \"b\"}' WHERE id = 's1'",
        "UPDATE live_signals SET theoretical_price = 9.0 WHERE id = 's0'",
        f"UPDATE live_signals SET deployment_id = '{OTHER}' WHERE id = 's2'",
        "DELETE FROM live_executions WHERE id = 'e2'",
    ],
)
def test_a_changed_fill_is_in_the_next_answer(statement: str) -> None:
    before = _answers()
    _write(statement)
    after = _answers()
    assert after != before
    assert after == _fresh()


def test_a_new_and_a_late_fill_are_in_the_next_answer() -> None:
    _answers()
    _fill(7, "sell", 14.0)
    assert len(_answers()["trades"]["trades"]) == 4
    _fill(8, "sell", 9.0, minute=0.5)
    after = _answers()
    assert len(after["trades"]["trades"]) == 5
    assert after == _fresh()


def test_an_answer_can_be_changed_without_changing_the_next_one() -> None:
    first = asyncio.run(helpers._live_trades_payload(ACCOUNT))
    first["trades"].clear()
    assert len(asyncio.run(helpers._live_trades_payload(ACCOUNT))["trades"]) == 3


def test_only_a_few_sets_of_fills_are_kept() -> None:
    for number in range(20):
        store.list_live_signal_executions_for_deployments([ACCOUNT, f"other-{number}"])
    assert len(store._LEDGER_ROWS) == store._KEPT_LEDGER_ROWS


def test_rows_written_to_while_they_are_read_are_not_kept(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def read_price() -> float:
        rows = store.list_live_signal_executions_for_deployments([DEPLOYMENT])
        return {row["execution_id"]: row for row in rows}["e1"]["actual_price"]

    def write_price(value: float) -> None:
        _write("UPDATE live_executions SET actual_price = :value WHERE id = 'e1'", value=value)

    original_query = Session.exec

    def written_to_before(self: Session, statement: Any, **kwargs: Any) -> Any:
        write_price(99.0)
        return original_query(self, statement, **kwargs)

    monkeypatch.setattr(Session, "exec", written_to_before)
    assert read_price() == 99.0
    monkeypatch.setattr(Session, "exec", original_query)
    # Back to what the first look at the ledger saw.
    write_price(12.0)
    assert read_price() == 12.0
