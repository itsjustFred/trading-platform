"""A resting pending entry stays expected for as long as it may rest (#579)."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

import pytest

import live_runner.broker_reconciliation as recon
from live_runner.ledger.store import (
    get_live_signal_metadata,
    save_live_signal,
    stamp_live_pending_entry_ended,
)
from live_runner.pending_entries import (
    PENDING_ENTRY_ENDED_AT_KEY,
    PENDING_ENTRY_EXPIRY_TIME_KEY,
    PENDING_ENTRY_LEVEL_KEY,
    PENDING_ENTRY_ORDER_TYPE_KEY,
)
from tests.builders import make_live_signal
from tests.test_broker_reconciliation import (
    ACCOUNT_ID,
    DEPLOYMENT_ID,
    FakeAdapter,
    _deployment,
    _manager,
    _reconcile,
    _seed_db,
)

NOW = datetime.now(timezone.utc)


class _StatefulAdapter(FakeAdapter):
    """Answers ``get_order_state`` from ``states`` and records the lookups."""

    def __init__(self, states: dict[str, str] | None = None, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.states = dict(states or {})
        self.lookups: list[str] = []

    async def get_order_state(
        self, order_id: str, *, client_order_id: str = ""
    ) -> str | None:
        self.lookups.append(order_id)
        return self.states.get(order_id)


def _signal(
    order_id: str,
    *,
    age_days: float,
    expiry: datetime | str | None = None,
    pending: bool = True,
    symbol: str = "AAPL",
) -> str:
    metadata: dict[str, Any] = {"broker_order_id": order_id, "qty": 10.0}
    if pending:
        metadata[PENDING_ENTRY_ORDER_TYPE_KEY] = "limit"
        metadata[PENDING_ENTRY_LEVEL_KEY] = 100.0
    if expiry is not None:
        metadata[PENDING_ENTRY_EXPIRY_TIME_KEY] = (
            expiry.isoformat() if isinstance(expiry, datetime) else expiry
        )
    signal_id, _ = save_live_signal(
        make_live_signal(
            deployment_id=DEPLOYMENT_ID,
            symbol=symbol,
            action="buy",
            theoretical_price=100.0,
            timestamp=NOW - timedelta(days=age_days),
            metadata=metadata,
        )
    )
    return signal_id


def _missing(report: Any) -> set[str]:
    return {
        finding.detail["broker_order_id"]
        for finding in report[ACCOUNT_ID].findings
        if finding.kind == "missing_working_order"
    }


@pytest.fixture
def ledger(isolated_db: Any) -> None:
    database, _engine, _data_dir = isolated_db
    _seed_db(database)


@pytest.mark.parametrize(
    "expiry",
    [None, NOW + timedelta(days=1), "not-a-timestamp"],
    ids=["gtc", "expiry-ahead", "unreadable-expiry"],
)
def test_old_pending_entry_missing_at_the_broker_is_a_finding(
    ledger: None, tmp_path: Any, expiry: datetime | str | None
) -> None:
    _signal("ord-pending", age_days=30, expiry=expiry)

    report = _reconcile(
        _manager(tmp_path, []), [_deployment()], {ACCOUNT_ID: _StatefulAdapter()}
    )

    assert _missing(report) == {"ord-pending"}


def test_old_pending_entry_past_its_expiry_is_not_expected(
    ledger: None, tmp_path: Any
) -> None:
    _signal("ord-expired", age_days=30, expiry=NOW - timedelta(days=1))
    adapter = _StatefulAdapter()

    report = _reconcile(_manager(tmp_path, []), [_deployment()], {ACCOUNT_ID: adapter})

    assert report[ACCOUNT_ID].ok is True
    assert adapter.lookups == []


def test_young_pending_entry_past_its_expiry_is_still_expected(
    ledger: None, tmp_path: Any
) -> None:
    """The expiry only extends the seven days; the broker has to prove the end."""
    _signal("ord-young", age_days=2, expiry=NOW - timedelta(days=1))

    report = _reconcile(
        _manager(tmp_path, []), [_deployment()], {ACCOUNT_ID: _StatefulAdapter()}
    )

    assert _missing(report) == {"ord-young"}


@pytest.mark.parametrize(("offset", "expected"), [(-1, True), (0, False), (1, False)])
def test_an_old_pending_entry_may_rest_until_just_before_its_expiry(
    offset: int, expected: bool
) -> None:
    row = {
        "deployment_id": DEPLOYMENT_ID,
        "symbol": "AAPL",
        "metadata": {
            PENDING_ENTRY_ORDER_TYPE_KEY: "limit",
            PENDING_ENTRY_LEVEL_KEY: 100.0,
            PENDING_ENTRY_EXPIRY_TIME_KEY: NOW.isoformat(),
        },
    }

    assert (
        recon._pending_entry_may_rest(
            row,
            NOW - timedelta(days=30),
            newest={},
            now=NOW + timedelta(microseconds=offset),
        )
        is expected
    )


def test_plain_order_keeps_the_seven_day_horizon(ledger: None, tmp_path: Any) -> None:
    _signal("ord-market-old", age_days=8, pending=False)
    _signal("ord-market-young", age_days=6, pending=False)

    report = _reconcile(
        _manager(tmp_path, []), [_deployment()], {ACCOUNT_ID: _StatefulAdapter()}
    )

    assert _missing(report) == {"ord-market-young"}


@pytest.mark.parametrize(("offset", "expected"), [(-1, []), (0, ["ord-market"])])
def test_plain_order_is_expected_up_to_exactly_seven_days(
    offset: int, expected: list[str]
) -> None:
    row = {
        "signal_id": "sig-market",
        "broker_order_id": "ord-market",
        "deployment_id": DEPLOYMENT_ID,
        "symbol": "AAPL",
        "timestamp": NOW
        - recon.ORDER_EXPECTATION_MAX_AGE
        + timedelta(microseconds=offset),
        "metadata": {"qty": 10.0},
    }

    rows, _tracked = recon._order_expectations(
        [row],
        lambda _symbol: 0.0,
        step_for=lambda _symbol: None,
        expected_deployment_ids={DEPLOYMENT_ID},
        now=NOW,
    )

    assert [item["broker_order_id"] for item in rows] == expected


def test_only_the_newest_old_pending_entry_of_a_symbol_is_expected(
    ledger: None, tmp_path: Any
) -> None:
    """A new pending is only submitted once the older ones are proven retired."""
    for age in range(10, 40):
        _signal(f"ord-{age}", age_days=age)
    _signal("ord-other-symbol", age_days=60, symbol="MSFT")

    report = _reconcile(
        _manager(tmp_path, []), [_deployment()], {ACCOUNT_ID: _StatefulAdapter()}
    )

    assert _missing(report) == {"ord-10", "ord-other-symbol"}


@pytest.mark.parametrize("state", ["terminal", "filled"])
def test_ended_pending_entry_is_remembered_across_restarts(
    ledger: None, tmp_path: Any, state: str
) -> None:
    """One proof is enough: the broker may forget the order months later."""
    signal_id = _signal("ord-cancelled", age_days=30)
    adapter = _StatefulAdapter({"ord-cancelled": state})

    first = _reconcile(_manager(tmp_path, []), [_deployment()], {ACCOUNT_ID: adapter})
    adapter.states.clear()
    second = _reconcile(_manager(tmp_path, []), [_deployment()], {ACCOUNT_ID: adapter})

    assert first[ACCOUNT_ID].ok is True
    assert second[ACCOUNT_ID].ok is True
    assert adapter.lookups == ["ord-cancelled"]
    metadata = get_live_signal_metadata(signal_id) or {}
    assert datetime.fromisoformat(metadata[PENDING_ENTRY_ENDED_AT_KEY]).tzinfo


def test_the_first_ended_stamp_wins(ledger: None) -> None:
    signal_id = _signal("ord-cancelled", age_days=30)

    assert stamp_live_pending_entry_ended(signal_id, NOW)
    assert stamp_live_pending_entry_ended(signal_id, NOW + timedelta(days=1))

    metadata = get_live_signal_metadata(signal_id) or {}
    assert metadata[PENDING_ENTRY_ENDED_AT_KEY] == NOW.isoformat()


def test_an_unknown_signal_is_not_reported_as_stamped(ledger: None) -> None:
    assert stamp_live_pending_entry_ended("no-such-signal", NOW) is False


def test_plain_terminal_order_is_not_stamped(ledger: None, tmp_path: Any) -> None:
    signal_id = _signal("ord-ioc", age_days=1, pending=False)

    _reconcile(
        _manager(tmp_path, []),
        [_deployment()],
        {ACCOUNT_ID: _StatefulAdapter({"ord-ioc": "terminal"})},
    )

    assert PENDING_ENTRY_ENDED_AT_KEY not in (get_live_signal_metadata(signal_id) or {})


def test_failed_ended_stamp_does_not_break_the_pass(
    ledger: None, tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    _signal("ord-cancelled", age_days=30)

    def _locked(*_args: Any) -> bool:
        raise RuntimeError("database is locked")

    monkeypatch.setattr(recon, "stamp_live_pending_entry_ended", _locked)
    adapter = _StatefulAdapter({"ord-cancelled": "terminal"})
    manager = _manager(tmp_path, [])

    for _ in range(2):
        report = _reconcile(manager, [_deployment()], {ACCOUNT_ID: adapter})
        assert report[ACCOUNT_ID].ok is True
    assert adapter.lookups == ["ord-cancelled"] * 2


def test_working_old_pending_entry_is_clean_and_tracked(
    ledger: None, tmp_path: Any
) -> None:
    from live_runner.base_adapter import BrokerOrderView

    _signal("ord-pending", age_days=30)
    adapter = _StatefulAdapter(
        orders=[
            BrokerOrderView(
                order_id="ord-pending",
                client_order_id="",
                symbol="AAPL",
                side="buy",
                qty=10.0,
                order_type="limit",
            )
        ]
    )

    report = _reconcile(_manager(tmp_path, []), [_deployment()], {ACCOUNT_ID: adapter})

    assert report[ACCOUNT_ID].ok is True
    assert adapter.lookups == []
