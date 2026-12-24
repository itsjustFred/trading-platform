"""Realized figures and last signal per live deployment (#754, item 3).

The figures come from the account's own round-trip walk, so an account's
deployments add up to the account wherever each round trip belongs to one of them.
"""

from __future__ import annotations

import random
from datetime import datetime, timedelta, timezone
from typing import Any
from uuid import NAMESPACE_OID, uuid5

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import event, text
from sqlmodel import Session

import viewer.main as viewer_main_module
from shared.db import core as db_core
from shared.db.live_models import (
    LiveAccountModel,
    LiveBalanceModel,
    LiveDeploymentModel,
    LiveExecutionModel,
    LiveSignalModel,
    LiveSignalRejectionModel,
)

ACCOUNT = "acct-demo"
START = datetime(2026, 1, 1, 10, 0, tzinfo=timezone.utc)


#: Signals of old rows can carry these instead of a deployment's id.
_LEGACY_IDS = {ACCOUNT, "strategy-a"}


def _uuid(name: str) -> str:
    if name in _LEGACY_IDS:
        return name
    return str(uuid5(NAMESPACE_OID, name))


_NAMES = {
    _uuid(name): name
    for name in (
        "a", "b", "c", "old", "new", "apart", "holder", "closer", "before", "later",
        "traded", "idle", "refused", "silent",
    )
}  # fmt: skip


class _Ledger:
    """Writes one account's deployments, signals and fills to the test database."""

    def __init__(self, broker: str, deployments: list[str]) -> None:
        db_core.init_db()
        self._session = Session(db_core.get_engine())
        self._minute = 0
        for account_id in (ACCOUNT, "other-account"):
            self._session.add(LiveAccountModel(id=account_id, broker=broker, name="Demo"))
        for deployment_id in deployments:
            self.deployment(deployment_id, ACCOUNT)
        self._session.commit()

    def deployment(self, deployment_id: str, account_id: str) -> None:
        self._session.add(
            LiveDeploymentModel(
                id=_uuid(deployment_id),
                account_id=account_id,
                strategy_name=f"strategy-{deployment_id}",
                timeframe="1h",
            )
        )

    def signal(self, deployment_id: str, *, minute: int, source: str = "internal") -> None:
        self._session.add(
            LiveSignalModel(
                id=f"only-signal-{deployment_id}-{minute}",
                deployment_id=_uuid(deployment_id),
                symbol="AAPL",
                action="buy",
                timestamp=START + timedelta(minutes=minute),
                source=source,
            )
        )
        self._session.commit()

    def refusal(self, deployment_id: str, *, minute: int) -> None:
        self._session.add(
            LiveSignalRejectionModel(
                deployment_id=_uuid(deployment_id),
                signal_id=f"refused-{deployment_id}-{minute}",
                symbol="AAPL",
                action="buy",
                timestamp=START + timedelta(minutes=minute),
                stage="prepare",
                reason="spread too wide",
            )
        )
        self._session.commit()

    def fill(
        self,
        deployment_id: str,
        action: str,
        price: float,
        qty: float = 1.0,
        *,
        symbol: str = "AAPL",
        position: int | None = None,
        pip_value: float | None = None,
        observed: str = "observed",
        source: str = "internal",
        metadata: dict[str, Any] | None = None,
    ) -> None:
        self._minute += 1
        key = f"{self._minute:05d}"
        stamp = START + timedelta(minutes=self._minute)
        self._session.add(
            LiveSignalModel(
                id=f"signal-{key}",
                deployment_id=_uuid(deployment_id),
                symbol=symbol,
                action=action,
                theoretical_price=price,
                timestamp=stamp,
                source=source,
                metadata_json=metadata or {},
            )
        )
        self._session.flush()
        self._session.add(
            LiveExecutionModel(
                id=f"execution-{key}",
                signal_id=f"signal-{key}",
                actual_price=price,
                filled_qty=qty,
                commission=0.0,
                timestamp=stamp,
                broker_order_id=f"order-{key}",
                broker_position_id=position,
                pip_value=pip_value,
                actual_price_observed=observed,
            )
        )
        self._session.commit()


def _get(path: str) -> dict[str, Any]:
    response = TestClient(viewer_main_module.app).get(path)
    assert response.status_code == 200, response.text
    return response.json()


def _payload() -> dict[str, Any]:
    return _get(f"/api/live/deployment-stats/{ACCOUNT}")


def _by_id(payload: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {_NAMES[item["deployment_id"]]: item for item in payload["deployments"]}


def _account() -> dict[str, Any]:
    return _get(f"/api/live/stats/{ACCOUNT}")


def _assert_unknown(item: dict[str, Any], reason: str) -> None:
    for key in ("total_pnl", "total_trades", "winning_trades", "losing_trades", "win_rate"):
        assert item[key] is None, key
        assert reason in item["missing_reasons"][key]


def test_attributed_trades_add_up_to_the_account(isolated_db):
    """Random round trips, partial closes, adds and reversals, one symbol per deployment."""
    ledger = _Ledger("alpaca", ["a", "b", "c"])
    rng = random.Random(754)
    symbols = {"a": ["AAPL", "TSLA"], "b": ["MSFT"], "c": ["NVDA"]}
    for _ in range(90):
        deployment = rng.choice("abc")
        ledger.fill(
            deployment,
            rng.choice(["buy", "sell"]),
            round(rng.uniform(90.0, 110.0), 2),
            float(rng.randint(1, 5)),
            symbol=rng.choice(symbols[deployment]),
        )

    account = _account()
    payload = _payload()
    items = payload["deployments"]

    assert account["total_trades"] > 20
    assert sum(item["total_trades"] for item in items) == account["total_trades"]
    assert sum(item["winning_trades"] for item in items) == account["winning_trades"]
    assert sum(item["losing_trades"] for item in items) == account["losing_trades"]
    # Every published total is rounded to cents on its own.
    assert sum(item["total_pnl"] for item in items) == pytest.approx(
        account["total_pnl"], abs=0.005 * (len(items) + 1)
    )
    assert payload["unattributed"] == {"shared_position_closes": 0, "unlisted_deployment_closes": 0}


def test_ctrader_positions_add_up_and_scale_by_pip_value(isolated_db):
    ledger = _Ledger("ctrader", ["a", "b"])
    ledger.fill("a", "buy", 1.10, 10, position=1, pip_value=1000.0)
    ledger.fill("b", "sell", 1.20, 10, position=2, pip_value=1000.0)
    ledger.fill("a", "sell", 1.11, 10, position=1, pip_value=1000.0)
    ledger.fill("b", "buy", 1.22, 10, position=2, pip_value=1000.0)

    items = _by_id(_payload())
    assert items["a"]["total_pnl"] == pytest.approx(100.0)
    assert items["a"]["win_rate"] == pytest.approx(100.0)
    assert items["b"]["total_pnl"] == pytest.approx(-200.0)
    assert items["b"]["win_rate"] == pytest.approx(0.0)
    assert _account()["total_pnl"] == pytest.approx(-100.0)


def test_a_broker_close_counts_for_its_deployment(isolated_db):
    ledger = _Ledger("alpaca", ["a"])
    ledger.fill("a", "buy", 100.0)
    ledger.fill("a", "sell", 95.0, source="broker_close")

    item = _by_id(_payload())["a"]
    assert (item["total_pnl"], item["losing_trades"]) == (-5.0, 1)


def test_no_closed_trade_has_no_win_rate(isolated_db):
    ledger = _Ledger("alpaca", ["traded", "idle"])
    ledger.fill("traded", "buy", 100.0)

    account = _account()
    for item in _payload()["deployments"]:
        for key in ("total_trades", "winning_trades", "losing_trades", "win_rate", "total_pnl"):
            assert item[key] == account[key], key
        assert item["win_rate"] is None
        assert item["missing_reasons"]["win_rate"] == account["missing_reasons"]["win_rate"]
        assert "total_pnl" not in item["missing_reasons"]


def test_a_shared_netted_position_belongs_to_no_deployment(isolated_db):
    ledger = _Ledger("alpaca", ["a", "b", "c"])
    ledger.fill("a", "buy", 100.0)
    ledger.fill("b", "buy", 110.0)
    ledger.fill("a", "sell", 120.0)
    ledger.fill("c", "buy", 50.0, symbol="MSFT")
    ledger.fill("c", "sell", 60.0, symbol="MSFT")

    payload = _payload()
    items = _by_id(payload)
    _assert_unknown(items["a"], "shared with another deployment")
    _assert_unknown(items["b"], "shared with another deployment")
    assert items["c"]["total_pnl"] == 10.0
    assert payload["unattributed"]["shared_position_closes"] == 1
    assert _account()["total_pnl"] == 25.0


def test_the_same_symbol_one_after_the_other_is_not_shared(isolated_db):
    ledger = _Ledger("alpaca", ["a", "b"])
    ledger.fill("a", "buy", 100.0)
    ledger.fill("a", "sell", 103.0)
    ledger.fill("b", "buy", 100.0)
    ledger.fill("b", "sell", 99.0)

    items = _by_id(_payload())
    assert (items["a"]["total_pnl"], items["b"]["total_pnl"]) == (3.0, -1.0)


def test_a_reversal_starts_a_position_of_the_reversing_deployment(isolated_db):
    ledger = _Ledger("alpaca", ["a", "b"])
    ledger.fill("a", "buy", 100.0, 1)
    ledger.fill("b", "sell", 110.0, 3)
    ledger.fill("b", "buy", 105.0, 2)
    ledger.fill("a", "buy", 100.0, 1)
    ledger.fill("a", "sell", 101.0, 1)

    payload = _payload()
    # b closed a's share: that one close is shared, b's own short afterwards is not.
    assert payload["unattributed"]["shared_position_closes"] == 1
    for item in payload["deployments"]:
        _assert_unknown(item, "1 close(s)")


def test_an_unknown_price_only_affects_the_deployments_of_that_position(isolated_db):
    ledger = _Ledger("alpaca", ["a", "b", "later", "before"])
    ledger.fill("before", "buy", 100.0)
    ledger.fill("before", "sell", 101.0)
    ledger.fill("a", "buy", 100.0)
    ledger.fill("a", "sell", 0.0, observed="absent")
    ledger.fill("later", "buy", 100.0)
    ledger.fill("b", "buy", 50.0, symbol="MSFT")
    ledger.fill("b", "sell", 55.0, symbol="MSFT")

    assert _account()["total_pnl"] is None
    items = _by_id(_payload())
    _assert_unknown(items["a"], "1 fill(s) have an unknown price")
    _assert_unknown(items["later"], "1 fill(s) have an unknown price")
    assert items["before"]["total_pnl"] == 1.0
    assert items["b"]["total_pnl"] == 5.0


def test_another_deployments_unpriced_fill_makes_the_open_position_unknown(isolated_db):
    ledger = _Ledger("alpaca", ["holder", "closer"])
    ledger.fill("holder", "buy", 100.0)
    ledger.fill("closer", "sell", 0.0, observed="absent")

    items = _by_id(_payload())
    _assert_unknown(items["holder"], "unknown price")
    _assert_unknown(items["closer"], "unknown price")


def test_a_missing_pip_value_hides_the_money_not_the_counts(isolated_db):
    ledger = _Ledger("ctrader", ["a", "b"])
    ledger.fill("a", "buy", 1.10, position=1, pip_value=1000.0)
    ledger.fill("a", "sell", 1.11, position=1)
    ledger.fill("b", "buy", 1.10, position=2, pip_value=1000.0)
    ledger.fill("b", "sell", 1.11, position=2, pip_value=1000.0)

    items = _by_id(_payload())
    assert items["a"]["total_pnl"] is None
    assert (items["a"]["total_trades"], items["a"]["win_rate"]) == (1, 100.0)
    assert set(items["a"]["missing_reasons"]) == {"total_pnl"}
    assert "pip" in items["a"]["missing_reasons"]["total_pnl"]
    assert items["b"]["total_pnl"] == pytest.approx(10.0)


def test_an_unmatched_position_is_unknown_for_every_deployment_it_may_have_moved(isolated_db):
    ledger = _Ledger("ctrader", ["old", "new", "apart"])
    # No position id on the first fill: the second closed it or opened next to it.
    ledger.fill("old", "buy", 1.10, pip_value=1000.0)
    ledger.fill("new", "sell", 1.11, position=7, pip_value=1000.0)
    ledger.fill("apart", "buy", 1.10, position=8, symbol="GBPUSD", pip_value=1000.0)
    ledger.fill("apart", "sell", 1.11, position=8, symbol="GBPUSD", pip_value=1000.0)

    assert _account()["total_pnl"] is None
    items = _by_id(_payload())
    _assert_unknown(items["old"], "cannot be matched")
    _assert_unknown(items["new"], "cannot be matched")
    assert items["apart"]["total_pnl"] == pytest.approx(10.0)


def test_last_signal_is_the_newest_strategy_signal(isolated_db):
    ledger = _Ledger("alpaca", ["a", "refused", "silent"])
    ledger.signal("a", minute=5)
    ledger.signal("a", minute=3)
    # The broker's own close is stored as a signal row, but the strategy did not signal.
    ledger.signal("a", minute=9, source="broker_close")
    ledger.signal("refused", minute=1)
    ledger.refusal("refused", minute=20)

    items = _by_id(_payload())
    assert items["a"]["last_signal_at"] == "2026-01-01T10:05:00+00:00"
    assert items["a"]["last_signal_refused"] is False
    assert items["refused"]["last_signal_at"] == "2026-01-01T10:20:00+00:00"
    assert items["refused"]["last_signal_refused"] is True
    assert items["silent"]["last_signal_at"] is None
    assert items["silent"]["last_signal_refused"] is None
    assert "last_signal_at" in items["silent"]["missing_reasons"]


def test_other_accounts_are_left_out(isolated_db):
    ledger = _Ledger("alpaca", ["a"])
    ledger.deployment("elsewhere", "other-account")
    ledger.fill("elsewhere", "buy", 100.0)
    ledger.fill("elsewhere", "sell", 200.0)

    assert list(_by_id(_payload())) == ["a"]
    assert _get("/api/live/deployment-stats/unknown")["deployments"] == []


def test_the_balance_history_is_not_read(isolated_db):
    """The history is by far the largest live table (#786) and says nothing about a deployment."""
    ledger = _Ledger("alpaca", ["a"])
    ledger.fill("a", "buy", 100.0)
    statements: list[str] = []

    def _record(_conn, _cursor, statement, *_args) -> None:
        statements.append(statement)

    engine = db_core.get_engine()
    event.listen(engine, "before_cursor_execute", _record)
    try:
        _payload()
    finally:
        event.remove(engine, "before_cursor_execute", _record)

    assert any("live_executions" in statement for statement in statements)
    assert not [s for s in statements if LiveBalanceModel.__tablename__ in s]
    assert not [s for s in statements if not s.lstrip().upper().startswith(("SELECT", "PRAGMA"))]


@pytest.mark.parametrize("legacy_id", sorted(_LEGACY_IDS))
def test_closes_under_a_legacy_id_are_counted_apart(isolated_db, legacy_id):
    """A strategy name can be shared, so its rows are not guessed onto a deployment."""
    ledger = _Ledger("alpaca", ["a"])
    ledger.deployment(legacy_id, "other-account")
    ledger.fill(legacy_id, "buy", 100.0)
    ledger.fill(legacy_id, "sell", 107.0)
    # A breakeven close is a close, though it is neither won nor lost.
    ledger.fill(legacy_id, "buy", 100.0)
    ledger.fill(legacy_id, "sell", 100.0)

    payload = _payload()
    assert _account()["total_pnl"] == 7.0
    assert payload["unattributed"]["unlisted_deployment_closes"] == 2
    assert _by_id(payload)["a"]["total_pnl"] == 0.0


def test_an_account_without_deployments_still_reports_its_closes(isolated_db):
    ledger = _Ledger("alpaca", [])
    ledger.deployment(ACCOUNT, "other-account")
    ledger.fill(ACCOUNT, "buy", 100.0)
    ledger.fill(ACCOUNT, "sell", 107.0)

    payload = _payload()
    assert _account()["total_pnl"] == 7.0
    assert payload["deployments"] == []
    assert payload["unattributed"]["unlisted_deployment_closes"] == 1


def test_a_signal_without_a_stored_source_counts_as_a_signal(isolated_db):
    """Only a schema older than the column's NOT NULL can hold such a row."""
    ledger = _Ledger("alpaca", ["a"])
    ledger.signal("a", minute=5)
    with db_core.get_engine().begin() as connection:
        connection.execute(text("PRAGMA writable_schema = ON"))
        connection.execute(
            text(
                "UPDATE sqlite_master SET sql = replace(sql, "
                "'source VARCHAR DEFAULT ''internal'' NOT NULL', 'source VARCHAR') "
                "WHERE name = 'live_signals'"
            )
        )
        connection.execute(text("PRAGMA writable_schema = RESET"))
        connection.execute(text("UPDATE live_signals SET source = NULL"))

    assert _by_id(_payload())["a"]["last_signal_at"] == "2026-01-01T10:05:00+00:00"


def test_a_ctrader_close_without_a_position_id(isolated_db):
    """It belongs to its deployment's only open position; with two open nobody can tell."""
    ledger = _Ledger("ctrader", ["a", "b"])
    ledger.fill("a", "buy", 1.10, position=1, pip_value=1000.0)
    ledger.fill("b", "buy", 1.10, position=2, pip_value=1000.0)
    ledger.fill("b", "buy", 1.12, position=3, pip_value=1000.0)
    ledger.fill("a", "sell", 1.11, source="broker_close", pip_value=1000.0)
    ledger.fill("b", "sell", 1.13, source="broker_close", pip_value=1000.0)

    items = _by_id(_payload())
    assert items["a"]["total_pnl"] == pytest.approx(10.0)
    _assert_unknown(items["b"], "cannot be matched")


def test_an_unpriced_fill_of_an_uncertain_position_names_the_price(isolated_db):
    ledger = _Ledger("ctrader", ["old", "new"])
    ledger.fill("old", "buy", 1.10, pip_value=1000.0)
    ledger.fill("new", "sell", 0.0, position=7, observed="absent")

    items = _by_id(_payload())
    _assert_unknown(items["new"], "1 fill(s) have an unknown price")
    _assert_unknown(items["old"], "cannot be matched")


def test_a_netted_exit_without_its_opening_only_affects_who_is_in_that_position(isolated_db):
    ledger = _Ledger("alpaca", ["before", "holder", "closer", "later", "apart"])
    exit_only = {"exit_only": True}
    ledger.fill("before", "buy", 100.0)
    ledger.fill("before", "sell", 103.0, metadata=exit_only)
    ledger.fill("holder", "buy", 100.0)
    ledger.fill("closer", "sell", 110.0, 3.0, metadata=exit_only)
    ledger.fill("later", "buy", 100.0)
    ledger.fill("later", "sell", 101.0, metadata=exit_only)
    ledger.fill("apart", "buy", 50.0, symbol="MSFT")
    ledger.fill("apart", "sell", 55.0, symbol="MSFT", metadata=exit_only)

    account = _account()
    for key in ("total_pnl", "net_pnl", "total_trades", "winning_trades", "win_rate"):
        assert account[key] is None, key
    items = _by_id(_payload())
    for name in ("holder", "closer", "later"):
        _assert_unknown(items[name], "cannot be matched")
    assert items["before"]["total_pnl"] == 3.0
    assert items["apart"]["total_pnl"] == 5.0
