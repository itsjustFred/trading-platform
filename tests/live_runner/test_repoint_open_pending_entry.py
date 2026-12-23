"""A deployment is not moved while a pending entry may rest at the old broker (#835).

Its signals move along, so reconciliation would ask the new account's broker for
an order it never had and halt new entries there.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

import pytest

from live_runner.deployments_store import (
    get_live_deployment,
    update_live_deployment_account,
    update_live_deployment_status,
)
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
from shared.db.core import _utcnow_naive, get_session
from shared.db.live_models import (
    LiveDeploymentModel,
    LiveDeploymentSubmissionClaimModel,
)
from tests.builders import make_live_signal
from tests.test_broker_reconciliation import (
    ACCOUNT_ID,
    DEPLOYMENT_ID,
    FakeAdapter,
    _deployment,
    _manager,
    _reconcile,
)

NEW_ACCOUNT_ID = "acct-new"
NOW = datetime.now(timezone.utc)


@pytest.fixture
def ledger(isolated_db: Any) -> None:
    database, _engine, _data_dir = isolated_db
    for account_id in (ACCOUNT_ID, NEW_ACCOUNT_ID):
        database.ensure_live_account(account_id, "alpaca", is_demo=True)
    with get_session() as session:
        session.add(LiveDeploymentModel.from_live_deployment(_deployment()))
        session.commit()
    update_live_deployment_status(DEPLOYMENT_ID, "PAUSED")


def _entry(
    order_id: str = "ord-pending",
    *,
    age_days: float = 1,
    expiry: datetime | None = None,
    pending: bool = True,
) -> str:
    metadata: dict[str, Any] = {"broker_order_id": order_id, "qty": 10.0}
    if pending:
        metadata[PENDING_ENTRY_ORDER_TYPE_KEY] = "limit"
        metadata[PENDING_ENTRY_LEVEL_KEY] = 100.0
    if expiry is not None:
        metadata[PENDING_ENTRY_EXPIRY_TIME_KEY] = expiry.isoformat()
    signal_id, _ = save_live_signal(
        make_live_signal(
            deployment_id=DEPLOYMENT_ID,
            symbol="AAPL",
            action="buy",
            theoretical_price=100.0,
            timestamp=NOW - timedelta(days=age_days),
            metadata=metadata,
        )
    )
    return signal_id


def _account() -> str:
    deployment = get_live_deployment(DEPLOYMENT_ID)
    assert deployment is not None
    return str(deployment.account_id)


@pytest.mark.parametrize(
    ("age_days", "status"), [(1, "PAUSED"), (30, "PAUSED"), (1, "STOPPED")]
)
def test_a_move_is_refused_while_a_pending_entry_may_rest(
    ledger: None, age_days: float, status: str
) -> None:
    signal_id = _entry(age_days=age_days)
    update_live_deployment_status(DEPLOYMENT_ID, status)

    with pytest.raises(ValueError, match=r"pending entry.*ord-pending"):
        update_live_deployment_account(DEPLOYMENT_ID, NEW_ACCOUNT_ID)

    assert _account() == ACCOUNT_ID
    assert PENDING_ENTRY_ENDED_AT_KEY not in get_live_signal_metadata(signal_id)


def test_an_acknowledged_move_ends_the_entry_and_the_new_account_stays_clean(
    ledger: None, tmp_path: Any
) -> None:
    signal_id = _entry(age_days=30)

    update_live_deployment_account(
        DEPLOYMENT_ID, NEW_ACCOUNT_ID, acknowledge_unreconciled=True
    )

    assert _account() == NEW_ACCOUNT_ID
    assert get_live_signal_metadata(signal_id)[PENDING_ENTRY_ENDED_AT_KEY]
    moved = _deployment().model_copy(update={"account_id": NEW_ACCOUNT_ID})
    report = _reconcile(
        _manager(tmp_path, []), [moved], {NEW_ACCOUNT_ID: FakeAdapter()}
    )
    assert report[NEW_ACCOUNT_ID].findings == ()


@pytest.mark.parametrize("state", ["none", "ended", "expired", "market"])
def test_a_move_without_an_open_pending_entry_is_allowed(
    ledger: None, state: str
) -> None:
    if state == "ended":
        stamp_live_pending_entry_ended(_entry(), NOW)
    elif state == "expired":
        _entry(age_days=30, expiry=NOW - timedelta(days=20))
    elif state == "market":
        _entry(pending=False)

    update_live_deployment_account(DEPLOYMENT_ID, NEW_ACCOUNT_ID)

    assert _account() == NEW_ACCOUNT_ID


def test_moving_to_the_same_account_does_not_end_the_entry(ledger: None) -> None:
    signal_id = _entry()
    ended: list[str] = []

    update_live_deployment_account(
        DEPLOYMENT_ID,
        ACCOUNT_ID,
        acknowledge_unreconciled=True,
        ended_pending_orders=ended,
    )

    assert ended == []
    assert PENDING_ENTRY_ENDED_AT_KEY not in get_live_signal_metadata(signal_id)


def test_one_refusal_names_the_expired_lease_and_the_open_order(ledger: None) -> None:
    """One acknowledgement covers both, so the operator must see both first."""
    _entry()
    with get_session() as session:
        session.add(
            LiveDeploymentSubmissionClaimModel(
                deployment_id=DEPLOYMENT_ID,
                token="stale",
                expires_at=_utcnow_naive() - timedelta(minutes=1),
            )
        )
        session.commit()

    with pytest.raises(ValueError, match=r"lease.*ord-pending"):
        update_live_deployment_account(DEPLOYMENT_ID, NEW_ACCOUNT_ID)

    assert _account() == ACCOUNT_ID
