"""The ledger read path fails closed on a corrupt stored commission (#646).

``live_executions.commission`` is guarded on write
(``shared.models.validate_commission_cost``), so a non-NULL value that is not
a finite non-negative number is corrupt data. The ledger readers must report
it as unknown (``None``, #124) instead of raising or publishing it, and keep
a known ``0.0`` distinct from ``None``.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone

import pytest
from sqlmodel import Session, create_engine, text

from live_runner.ledger.store import (
    list_live_executions_for_broker_orders,
    list_live_signal_executions_for_deployments,
    save_live_execution_up_to_cumulative,
)
from shared.models import LiveExecution

ACCOUNT = "acct-commission-read"
DEPLOYMENT = "dep-commission-read"
BROKER_ORDER = "bo-commission-read"


@pytest.fixture
def db(monkeypatch):
    from sqlmodel import SQLModel

    from shared.db.live_models import (
        LiveAccountModel,
        LiveDeploymentModel,
        LiveSignalModel,
    )

    engine = create_engine("sqlite://")
    SQLModel.metadata.create_all(engine)
    signal_id = str(uuid.uuid4())
    with Session(engine) as session:
        session.add(LiveAccountModel(id=ACCOUNT, broker="ctrader", name="probe", ctid="1"))
        session.add(
            LiveDeploymentModel(
                id=DEPLOYMENT,
                account_id=ACCOUNT,
                strategy_name="probe",
                symbol="XAUUSD",
                timeframe="1h",
            )
        )
        session.add(
            LiveSignalModel(
                id=signal_id,
                deployment_id=DEPLOYMENT,
                symbol="XAUUSD",
                action="buy",
                theoretical_price=261.7,
                timestamp=datetime(2026, 9, 25, 10, 0, tzinfo=timezone.utc),
                metadata_json={},
            )
        )
        session.commit()

    monkeypatch.setattr("live_runner.ledger.store.get_session", lambda: Session(engine))
    monkeypatch.setattr("live_runner.ledger.store.init_db", lambda: None)
    save_live_execution_up_to_cumulative(
        LiveExecution(
            signal_id=uuid.UUID(signal_id),
            actual_price=261.7,
            filled_qty=1.0,
            commission=0.0,
            timestamp=datetime(2026, 9, 25, 10, 0, tzinfo=timezone.utc),
            broker_order_id=BROKER_ORDER,
            dedupe_key="ctrader:deal:646",
        ),
        1.0,
    )
    return engine


def _store_raw_commission(engine, value) -> None:
    with Session(engine) as session:
        session.exec(text("update live_executions set commission = :v").bindparams(v=value))
        session.commit()


def _read_commissions() -> tuple[object, object]:
    (signal_row,) = list_live_signal_executions_for_deployments([DEPLOYMENT])
    (backfill_row,) = list_live_executions_for_broker_orders(ACCOUNT, [BROKER_ORDER])
    return signal_row["commission"], backfill_row["commission"]


@pytest.mark.parametrize(
    "corrupt",
    # A numeric string is not listed: SQLite's REAL affinity stores "1.5" as
    # 1.5, so it cannot reach the reader as text.
    ["garbage", -2.0, float("inf")],
    ids=["text", "negative", "inf"],
)
def test_corrupt_stored_commission_reads_as_unknown(db, corrupt):
    _store_raw_commission(db, corrupt)

    assert _read_commissions() == (None, None)


def test_known_zero_and_null_commissions_stay_distinct(db):
    assert _read_commissions() == (0.0, 0.0)

    _store_raw_commission(db, None)

    assert _read_commissions() == (None, None)
