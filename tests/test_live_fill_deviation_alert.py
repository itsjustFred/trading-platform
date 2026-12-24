"""A fill far from the signal's own price pages the ops channel (#304).

The check runs after the fill is stored and may never change what was booked,
so every test goes through the real ledger write.
"""

from __future__ import annotations

import logging
import uuid
from datetime import datetime, timezone

import pytest
from sqlmodel import Session, SQLModel, create_engine, select

import live_runner.ledger.store as store
from live_runner.fill_deviation import (
    DEFAULT_FILL_DEVIATION_BPS,
    FILL_DEVIATION_ALERT,
    FILL_DEVIATION_BPS_ENV,
    _parse_threshold,
    fill_deviation_threshold_bps,
)
from shared.db.live_models import (
    LiveAccountModel,
    LiveDeploymentModel,
    LiveExecutionModel,
    LiveSignalModel,
)
from shared.models import LiveExecution

NOW = datetime(2026, 9, 25, 10, 0, tzinfo=timezone.utc)


@pytest.fixture
def engine(monkeypatch):
    monkeypatch.delenv(FILL_DEVIATION_BPS_ENV, raising=False)
    engine = create_engine("sqlite://")
    SQLModel.metadata.create_all(engine)
    with Session(engine) as session:
        session.add(LiveAccountModel(id="acct", broker="ctrader", name="probe", ctid="1"))
        session.add(
            LiveDeploymentModel(
                id="dep", account_id="acct", strategy_name="s", symbol="XAUUSD", timeframe="1h"
            )
        )
        session.commit()
    monkeypatch.setattr(store, "get_session", lambda: Session(engine))
    monkeypatch.setattr(store, "init_db", lambda: None)
    return engine


def _signal(engine, *, action="buy", theoretical=2000.0, metadata=None) -> str:
    signal_id = str(uuid.uuid4())
    with Session(engine) as session:
        session.add(
            LiveSignalModel(
                id=signal_id,
                deployment_id="dep",
                symbol="XAUUSD",
                action=action,
                theoretical_price=theoretical,
                timestamp=NOW,
                metadata_json=metadata or {},
            )
        )
        session.commit()
    return signal_id


def _fill(signal_id: str, price: float, *, verdict="observed", key="deal:1") -> LiveExecution:
    return LiveExecution(
        signal_id=uuid.UUID(signal_id),
        actual_price=price,
        actual_price_observed=verdict,
        filled_qty=1.0,
        commission=0.0,
        timestamp=NOW,
        broker_order_id="order-1",
        dedupe_key=key,
    )


def _alerts(caplog) -> list[logging.LogRecord]:
    return [
        record
        for record in caplog.records
        if isinstance(getattr(record, "data", None), dict)
        and record.data.get("alert") == FILL_DEVIATION_ALERT
    ]


def _stored(engine) -> list[LiveExecutionModel]:
    with Session(engine) as session:
        return list(session.exec(select(LiveExecutionModel)).all())


@pytest.fixture
def records(caplog):
    caplog.set_level(logging.DEBUG)
    return caplog


@pytest.mark.parametrize(
    ("action", "price", "adverse_bps"),
    [("buy", 2020.0, 100.0), ("sell", 1980.0, 100.0), ("buy", 1970.0, -150.0)],
)
def test_a_fill_at_or_past_the_threshold_pages(engine, records, action, price, adverse_bps):
    signal_id = _signal(engine, action=action)

    assert store.save_live_execution(_fill(signal_id, price)) is True

    [record] = _alerts(records)
    assert record.levelno == logging.WARNING
    assert record.data["adverse_bps"] == pytest.approx(adverse_bps)
    assert record.data["expected_price"] == 2000.0
    assert record.data["actual_price"] == price
    # The sink's dedup scope.
    assert record.data["deployment_id"] == "dep"
    assert record.data["symbol"] == "XAUUSD"


def test_the_cumulative_write_path_pages_too(engine, records):
    signal_id = _signal(engine)

    assert store.save_live_execution_up_to_cumulative(_fill(signal_id, 2100.0), 1.0) == 1.0

    assert len(_alerts(records)) == 1


def test_a_redelivered_fill_does_not_page_again(engine, records):
    signal_id = _signal(engine)
    store.save_live_execution(_fill(signal_id, 2100.0))
    store.save_live_execution(_fill(signal_id, 2100.0))

    assert len(_alerts(records)) == 1


@pytest.mark.parametrize(
    ("theoretical", "price", "verdict"),
    [
        (2000.0, 2019.0, "observed"),  # 95 bps, below the default
        (0.0, 2100.0, "observed"),  # no expected price: a broker-side close
        (2000.0, 0.0, "absent"),  # no fill price
        (2000.0, 2100.0, "sent_bad"),  # a price the ledger itself does not trust
    ],
)
def test_no_page_without_a_measurable_large_deviation(
    engine, records, theoretical, price, verdict
):
    signal_id = _signal(engine, theoretical=theoretical)

    assert store.save_live_execution(_fill(signal_id, price, verdict=verdict)) is True

    assert _alerts(records) == []
    assert not [r for r in records.records if "check failed" in r.getMessage()]


def test_the_threshold_is_configurable_and_zero_turns_it_off(engine, records, monkeypatch):
    monkeypatch.setenv(FILL_DEVIATION_BPS_ENV, "10")
    store.save_live_execution(_fill(_signal(engine), 2003.0, key="deal:1"))
    assert len(_alerts(records)) == 1

    monkeypatch.setenv(FILL_DEVIATION_BPS_ENV, "0")
    store.save_live_execution(_fill(_signal(engine), 4000.0, key="deal:2"))
    assert len(_alerts(records)) == 1


def test_a_resting_entry_is_measured_against_the_submitted_level(
    engine, records, monkeypatch
):
    """The gate rounds the level onto the broker's tick; the signal keeps the raw one."""
    monkeypatch.setenv(FILL_DEVIATION_BPS_ENV, "10")
    metadata = {"pending_entry_order_type": "limit", "pending_entry_level": 5.0}
    signal_id = _signal(engine, theoretical=5.0099, metadata=metadata)

    store.save_live_execution(_fill(signal_id, 5.0, key="deal:1"))
    assert _alerts(records) == []

    store.save_live_execution(_fill(signal_id, 4.99, key="deal:2"))
    [record] = _alerts(records)
    assert record.data["expected_price"] == 5.0


def test_a_tiny_threshold_does_not_page_an_exact_fill(engine, records, monkeypatch):
    monkeypatch.setenv(FILL_DEVIATION_BPS_ENV, "1e-7")

    store.save_live_execution(_fill(_signal(engine), 2000.0))

    assert _alerts(records) == []


@pytest.mark.parametrize("raw", ["50,0", "abc", "-5", "nan", "inf"])
def test_an_unusable_threshold_falls_back_to_the_default_and_says_so_once(
    monkeypatch, records, raw
):
    _parse_threshold.cache_clear()
    monkeypatch.setenv(FILL_DEVIATION_BPS_ENV, raw)

    assert fill_deviation_threshold_bps() == DEFAULT_FILL_DEVIATION_BPS
    assert fill_deviation_threshold_bps() == DEFAULT_FILL_DEVIATION_BPS

    [record] = [r for r in records.records if FILL_DEVIATION_BPS_ENV in r.getMessage()]
    assert record.levelno == logging.WARNING


def test_an_unset_threshold_is_the_default_without_a_warning(monkeypatch, records):
    _parse_threshold.cache_clear()
    monkeypatch.setenv(FILL_DEVIATION_BPS_ENV, "")

    assert fill_deviation_threshold_bps() == DEFAULT_FILL_DEVIATION_BPS
    assert records.records == []


def test_a_failing_check_never_loses_the_booking(engine, records, monkeypatch):
    def broken(*args, **kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr(store, "report_fill_deviation", broken)
    signal_id = _signal(engine)

    assert store.save_live_execution(_fill(signal_id, 2100.0)) is True
    assert len(_stored(engine)) == 1
    # ERROR, so that a check that stopped working pages by default.
    [failed] = [r for r in records.records if "check failed" in r.getMessage()]
    assert failed.levelno == logging.ERROR
    assert failed.exc_info, "the traceback is the only hint at where the check broke"


def test_a_failing_read_leaves_the_booking_session_alone(engine, records, monkeypatch):
    """The close path commits again after the insert, so its session must stay usable."""
    booking: list[Session] = []
    calls = 0

    def sessions():
        nonlocal calls
        calls += 1
        if calls > 1:
            raise RuntimeError("database gone")
        booking.append(Session(engine))
        return booking[0]

    signal_id = _signal(engine)
    monkeypatch.setattr(store, "get_session", sessions)

    assert store.save_live_execution(_fill(signal_id, 2100.0)) is True

    assert calls == 2, "the check must read through its own session"
    assert not booking[0].in_transaction()
    assert _alerts(records) == []
    assert len(_stored(engine)) == 1
