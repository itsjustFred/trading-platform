"""Tests for database migrations and model persistence."""

import json
import logging
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy import func, text
from sqlmodel import select

from live_runner.ledger.store import save_live_signal
from shared.backtest_store import migrate_json_to_sqlite
from shared.db import core as _db_core
from shared.db.core import _normalize_optional_id, get_session
from shared.db.live_models import LiveSignalModel
from shared.db.models import BacktestRecord, EquityPoint, TradeRecord
from shared.models import (
    BacktestMeta,
    BacktestResult,
    LiveAccountConfig,
    LiveSignal,
    Trade,
    TradeExit,
)
from shared.models import (
    EquityPoint as EquityPointModel,
)
from tests.builders import make_live_signal
from tests.conftest import seed_live_deployments


def test_backtest_record_equity_curve_persistence(isolated_db) -> None:
    """Test that equity_curve can be stored and retrieved from SQLite."""
    _database_module, _engine, _data_dir, _backtests_dir = isolated_db
    _db_core.init_db()

    record_id = (
        "test_equity_curve_record_"
        f"{datetime.now(timezone.utc).strftime('%Y%m%d_%H%M%S_%f')}"
    )

    with get_session() as session:
        # Create a test record
        record = BacktestRecord(
            id=record_id,
            strategies=["test_strategy"],
            engine="native",
            equity_curve=[
                {"time": 1700000000, "equity": 100000.0},
                {"time": 1700000060, "equity": 101000.0},
            ],
        )
        session.add(record)
        session.commit()

        # Retrieve and verify
        retrieved = session.exec(
            select(BacktestRecord).where(BacktestRecord.id == record_id)
        ).first()

        assert retrieved is not None
        assert retrieved.equity_curve[0]["time"] == 1700000000
        assert retrieved.equity_curve[0]["equity"] == 100000.0
        assert len(retrieved.equity_curve) == 2


def test_migrate_json_to_sqlite_is_idempotent(isolated_db) -> None:
    """Legacy JSON migration should skip existing backtest IDs on later runs."""
    _database, _engine, _data_dir, backtests_dir = isolated_db

    result = BacktestResult(
        meta=BacktestMeta(
            id="legacy_json_backtest",
            created_at=datetime.now(timezone.utc).isoformat(),
            engine="native",
            strategies=["legacy_strategy"],
            backtest_start="2024-01-01",
            backtest_end="2024-01-02",
            data={"symbols": ["AAPL"], "timeframes": ["1d"]},
            initial_capital=100000.0,
        ),
        trades=[
            Trade(
                id=1,
                symbol="AAPL",
                direction="LONG",
                entry_time="2024-01-01T00:00:00+00:00",
                entry_price=100.0,
                quantity=1.0,
                exits=[
                    TradeExit(
                        time="2024-01-02T00:00:00+00:00",
                        price=101.0,
                        quantity=1.0,
                        pnl=1.0,
                    )
                ],
                pnl=1.0,
            )
        ],
        equity_curve=[
            EquityPointModel(time="2024-01-01T00:00:00+00:00", equity=100000.0),
            EquityPointModel(time="2024-01-02T00:00:00+00:00", equity=100001.0),
        ],
        stats={"sharpe_ratio": 1.0},
    )
    result.save(backtests_dir / "legacy_json_backtest.trades.json")

    first = migrate_json_to_sqlite()
    second = migrate_json_to_sqlite()

    assert first == {"migrated": 1, "skipped": 0, "failed": 0, "total": 1}
    assert second == {"migrated": 0, "skipped": 1, "failed": 0, "total": 1}

    with get_session() as session:
        records = session.exec(
            select(BacktestRecord).where(BacktestRecord.id == "legacy_json_backtest")
        ).all()
        trade_count = session.exec(
            select(func.count(TradeRecord.id)).where(
                TradeRecord.backtest_id == "legacy_json_backtest"
            )
        ).one()
        equity_count = session.exec(
            select(func.count(EquityPoint.id)).where(
                EquityPoint.backtest_id == "legacy_json_backtest"
            )
        ).one()

    assert len(records) == 1
    assert trade_count == 1
    assert equity_count == 2


# ─── Isolation fixture ────────────────────────────────────────────────────────


@pytest.fixture
def isolated_db(isolated_db_sandbox):
    """Sandbox DB (identical patch set to tests/conftest.py::isolated_db_sandbox)
    plus a pre-created ``backtests/`` dir for this module's legacy-JSON
    backfill tests. Yields ``(database_module, engine, data_dir, backtests_dir)``.
    """
    database, engine, data_dir = isolated_db_sandbox
    backtests_dir = data_dir / "backtests"
    backtests_dir.mkdir(parents=True)
    return database, engine, data_dir, backtests_dir


@pytest.fixture
def signal_parent(isolated_db):
    """The deployment ``_make_live_signal`` names.

    ``live_signals.deployment_id`` carries a foreign key, so the factory's synthetic id needs a
    parent row. Kept as its own fixture rather than seeded in ``isolated_db``, because other tests
    in this module stage and rebuild these tables from scratch.
    """
    database, _engine, _data_dir, _backtests_dir = isolated_db
    seed_live_deployments(database, ["dep-1"])


def _make_live_signal(
    *, discord_message_id=None, broker_order_id=None, deployment_id="dep-1", **extra
) -> LiveSignal:
    metadata: dict = {}
    if discord_message_id is not None:
        metadata["discord_message_id"] = discord_message_id
    if broker_order_id is not None:
        metadata["broker_order_id"] = broker_order_id
    metadata.update(extra)
    return make_live_signal(
        id=uuid4(),
        deployment_id=deployment_id,
        symbol="AAPL",
        action="buy",
        theoretical_price=100.0,
        timestamp=datetime.now(timezone.utc),
        metadata=metadata,
    )


# ─── Finding 4: discord_message_id normalization ─────────────────────────────


def test_normalize_optional_id_collapses_missing_and_blank() -> None:
    assert _normalize_optional_id(None) is None
    assert _normalize_optional_id("") is None
    assert _normalize_optional_id("   ") is None
    assert _normalize_optional_id("123") == "123"
    assert _normalize_optional_id(123) == "123"
    assert _normalize_optional_id("  123  ") == "123"


def test_from_live_signal_missing_discord_id_is_real_null() -> None:
    signal = _make_live_signal()
    model = LiveSignalModel.from_live_signal(signal)
    assert model.discord_message_id is None  # not the literal string "None"


def test_two_signals_without_discord_id_both_saved(isolated_db, signal_parent) -> None:
    save_live_signal(_make_live_signal())
    save_live_signal(_make_live_signal())
    with get_session() as session:
        count = session.exec(select(func.count(LiveSignalModel.id))).one()
    assert count == 2


def test_empty_string_discord_id_treated_as_missing(isolated_db, signal_parent) -> None:
    save_live_signal(_make_live_signal(discord_message_id=""))
    save_live_signal(_make_live_signal(discord_message_id="   "))
    with get_session() as session:
        rows = session.exec(select(LiveSignalModel)).all()
        count = len(rows)
    assert count == 2
    assert all(r.discord_message_id is None for r in rows)


def test_two_signals_same_discord_id_deduped(isolated_db, signal_parent) -> None:
    save_live_signal(_make_live_signal(discord_message_id="discord-42"))
    save_live_signal(_make_live_signal(discord_message_id="discord-42"))
    with get_session() as session:
        count = session.exec(
            select(func.count(LiveSignalModel.id)).where(
                LiveSignalModel.discord_message_id == "discord-42"
            )
        ).one()
    assert count == 1


# ─── Finding 6: concurrent / IntegrityError race ─────────────────────────────


def test_concurrent_same_discord_id_yields_one_record(isolated_db, signal_parent) -> None:
    """Simulate the race: pre-check sees nothing, then commit hits the unique index."""
    database, engine, _data_dir, _bt = isolated_db

    # First writer wins normally.
    save_live_signal(_make_live_signal(discord_message_id="race-1"))

    # Force ONLY the second writer's pre-check (the first discord SELECT during
    # this save) to find nothing, so it proceeds to commit and must rely on the
    # IntegrityError guard. The later reload-by-id query must still work.
    real_exec = database.Session.exec
    state = {"precheck_done": False}

    def fake_exec(self, statement, *args, **kwargs):  # noqa: ANN001
        stmt_text = str(statement).lower()
        if (
            not state["precheck_done"]
            and "discord_message_id" in stmt_text
            and "select" in stmt_text
        ):
            state["precheck_done"] = True

            class _Empty:
                def first(self_inner):  # noqa: N805
                    return None

                def all(self_inner):  # noqa: N805
                    return []

            return _Empty()
        return real_exec(self, statement, *args, **kwargs)

    database.Session.exec = fake_exec
    try:
        # Should not raise even though the pre-check was bypassed.
        save_live_signal(_make_live_signal(discord_message_id="race-1"))
    finally:
        database.Session.exec = real_exec

    with engine.connect() as conn:
        count = conn.execute(
            text(
                "SELECT count(*) FROM live_signals "
                "WHERE discord_message_id = 'race-1'"
            )
        ).scalar()
    assert count == 1


# ─── Finding 7: broker_order_id top-up on dedupe ─────────────────────────────


def test_dedupe_fills_missing_broker_order_id(isolated_db, signal_parent) -> None:
    save_live_signal(_make_live_signal(discord_message_id="ord-1"))
    save_live_signal(
        _make_live_signal(discord_message_id="ord-1", broker_order_id="BRK-999")
    )
    with get_session() as session:
        rows = session.exec(
            select(LiveSignalModel).where(
                LiveSignalModel.discord_message_id == "ord-1"
            )
        ).all()
    assert len(rows) == 1
    assert rows[0].broker_order_id == "BRK-999"
    assert rows[0].metadata_json.get("broker_order_id") == "BRK-999"


def test_dedupe_does_not_overwrite_existing_broker_order_id(isolated_db, signal_parent) -> None:
    save_live_signal(
        _make_live_signal(discord_message_id="ord-2", broker_order_id="BRK-AAA")
    )
    save_live_signal(
        _make_live_signal(discord_message_id="ord-2", broker_order_id="BRK-BBB")
    )
    with get_session() as session:
        rows = session.exec(
            select(LiveSignalModel).where(
                LiveSignalModel.discord_message_id == "ord-2"
            )
        ).all()
    assert len(rows) == 1
    assert rows[0].broker_order_id == "BRK-AAA"


def test_conflicting_broker_order_id_is_persisted_and_reported(
    isolated_db, signal_parent, caplog
) -> None:
    """Issue #126: a conflicting id is recorded on the signal, not only logged."""
    from live_runner.ledger.store import list_live_signal_broker_order_conflicts

    first_id, _ = save_live_signal(
        _make_live_signal(discord_message_id="ord-3", broker_order_id="BRK-AAA")
    )
    with caplog.at_level("ERROR"):
        for _ in range(2):  # redelivery of the same conflict is recorded once
            save_live_signal(
                _make_live_signal(discord_message_id="ord-3", broker_order_id="BRK-BBB")
            )
    with get_session() as session:
        row = session.get(LiveSignalModel, first_id)
        assert row.broker_order_id == "BRK-AAA"
        assert row.metadata_json["conflicting_broker_order_ids"] == ["BRK-BBB"]
    assert any("BRK-BBB" in record.getMessage() for record in caplog.records)
    assert list_live_signal_broker_order_conflicts() == [
        {
            "signal_id": first_id,
            "deployment_id": "dep-1",
            "symbol": "AAPL",
            "broker_order_id": "BRK-AAA",
            "conflicting_broker_order_ids": ["BRK-BBB"],
        }
    ]


#: Deployment ids used by the broker-order-conflict halt tests. Real UUIDs, because
#: `LiveDeploymentModel.to_live_deployment` rehydrates a pydantic `LiveDeploymentConfig`
#: and a synthetic "dep-1" id cannot round-trip through it.
CONFLICT_DEPLOYMENT = "11111111-1111-1111-1111-111111111111"
OTHER_DEPLOYMENT = "22222222-2222-2222-2222-222222222222"


def _haltable_deployments(database, deployment_ids) -> None:
    """Seed deployments as ACTIVE, so a conflict can actually halt them.

    ``seed_live_deployments`` writes PAUSED by default; a test of the halt needs the
    starting state the production conflict arrives in.
    """
    seed_live_deployments(database, deployment_ids)
    from live_runner.deployments_store import update_live_deployment_status

    for deployment_id in deployment_ids:
        update_live_deployment_status(deployment_id, "ACTIVE")


def _deployment_status(database, deployment_id: str) -> str:
    with _db_core.get_session() as session:
        row = session.get(database.LiveDeploymentModel, deployment_id)
        assert row is not None
        return str(row.status)


def test_conflicting_broker_order_id_halts_the_affected_deployment(
    isolated_db, caplog
) -> None:
    """Issue #126 decision: the conflict fails closed - the deployment is paused.

    The other deployments on the account are left alone: a halt is narrow, or one broker
    order id nobody can explain would stop the whole account trading.
    """
    database, _engine, _data_dir, _backtests_dir = isolated_db
    _haltable_deployments(database, [CONFLICT_DEPLOYMENT, OTHER_DEPLOYMENT])
    from live_runner.ledger.store import list_live_signal_broker_order_conflicts

    save_live_signal(
        _make_live_signal(
        deployment_id=CONFLICT_DEPLOYMENT,
        discord_message_id="ord-halt", broker_order_id="BRK-AAA"
    )
    )
    assert _deployment_status(database, CONFLICT_DEPLOYMENT) == "ACTIVE"
    with caplog.at_level("ERROR"):
        save_live_signal(
            _make_live_signal(
        deployment_id=CONFLICT_DEPLOYMENT,
        discord_message_id="ord-halt", broker_order_id="BRK-BBB")
        )

    assert _deployment_status(database, CONFLICT_DEPLOYMENT) == "PAUSED"
    assert _deployment_status(database, OTHER_DEPLOYMENT) == "ACTIVE"
    conflicts = list_live_signal_broker_order_conflicts()
    assert [row["conflicting_broker_order_ids"] for row in conflicts] == [["BRK-BBB"]]
    alert = [r for r in caplog.records if r.levelno == logging.ERROR]
    assert len(alert) == 1
    assert "BRK-BBB" in alert[0].getMessage()
    assert "halted" in alert[0].getMessage()
    # The StructuredData the logging integration and Sentry read, not just the text.
    assert alert[0].data["alert"] == "live_broker_order_id_conflict"
    assert alert[0].data["deployment_halt"] == "PAUSED"


def test_conflicting_broker_order_id_keeps_a_stopped_deployment_stopped(
    isolated_db, caplog
) -> None:
    """STOPPED is the stronger intent: a conflict must never downgrade it to PAUSED.

    Downgrading would clear `stopped_enforced_at` and re-open the claim gate on a
    deployment whose cancel-and-flatten sweep already ran.
    """
    database, _engine, _data_dir, _backtests_dir = isolated_db
    _haltable_deployments(database, [CONFLICT_DEPLOYMENT])
    from live_runner.control_state import mark_live_deployment_stopped_enforced
    from live_runner.deployments_store import update_live_deployment_status

    update_live_deployment_status(CONFLICT_DEPLOYMENT, "STOPPED")
    assert mark_live_deployment_stopped_enforced(CONFLICT_DEPLOYMENT) is True

    with caplog.at_level("ERROR"):
        save_live_signal(
            _make_live_signal(
        deployment_id=CONFLICT_DEPLOYMENT,
        discord_message_id="ord-stop", broker_order_id="BRK-AAA")
        )
        save_live_signal(
            _make_live_signal(
        deployment_id=CONFLICT_DEPLOYMENT,
        discord_message_id="ord-stop", broker_order_id="BRK-BBB")
        )

    assert _deployment_status(database, CONFLICT_DEPLOYMENT) == "STOPPED"
    with _db_core.get_session() as session:
        row = session.get(database.LiveDeploymentModel, CONFLICT_DEPLOYMENT)
        assert row.stopped_enforced_at is not None
    assert [
        r.data["deployment_halt"] for r in caplog.records if r.levelno == logging.ERROR
    ] == ["already-halted"]


def test_redelivered_conflict_keeps_the_deployment_paused_and_reports_no_new_halt(
    isolated_db, caplog
) -> None:
    """A redelivery conflicts again on every save: no fresh halt is claimed, none lost."""
    database, _engine, _data_dir, _backtests_dir = isolated_db
    _haltable_deployments(database, [CONFLICT_DEPLOYMENT])

    save_live_signal(
        _make_live_signal(
        deployment_id=CONFLICT_DEPLOYMENT,
        discord_message_id="ord-again", broker_order_id="BRK-AAA")
    )
    with caplog.at_level("ERROR"):
        for _ in range(2):
            save_live_signal(
                _make_live_signal(
        deployment_id=CONFLICT_DEPLOYMENT,
        discord_message_id="ord-again", broker_order_id="BRK-BBB")
            )

    assert _deployment_status(database, CONFLICT_DEPLOYMENT) == "PAUSED"
    halts = [r.data["deployment_halt"] for r in caplog.records if r.levelno == logging.ERROR]
    assert halts == ["PAUSED", "already-halted"]


def test_no_conflict_never_halts_a_deployment(isolated_db, caplog) -> None:
    """The backfill and the identical-redelivery paths must not pause anything."""
    database, _engine, _data_dir, _backtests_dir = isolated_db
    _haltable_deployments(database, [CONFLICT_DEPLOYMENT])

    save_live_signal(
        _make_live_signal(
        deployment_id=CONFLICT_DEPLOYMENT,
        discord_message_id="ord-clean-1", broker_order_id=None
    )
    )
    save_live_signal(
        _make_live_signal(
        deployment_id=CONFLICT_DEPLOYMENT,
        discord_message_id="ord-clean-1", broker_order_id="BRK-1")
    )
    save_live_signal(
        _make_live_signal(
        deployment_id=CONFLICT_DEPLOYMENT,
        discord_message_id="ord-clean-1", broker_order_id="BRK-1")
    )
    save_live_signal(
        _make_live_signal(
        deployment_id=CONFLICT_DEPLOYMENT,
        discord_message_id="ord-clean-2", broker_order_id="BRK-1")
    )

    assert _deployment_status(database, CONFLICT_DEPLOYMENT) == "ACTIVE"
    assert not [r for r in caplog.records if r.levelno == logging.ERROR]


def test_deployments_with_broker_order_conflicts_groups_by_deployment(isolated_db) -> None:
    """One query answers "which deployments are halted for a conflict and why"."""
    database, _engine, _data_dir, _backtests_dir = isolated_db
    _haltable_deployments(database, [CONFLICT_DEPLOYMENT, OTHER_DEPLOYMENT])
    from live_runner.ledger.store import deployments_with_broker_order_conflicts

    save_live_signal(
        _make_live_signal(
            deployment_id=CONFLICT_DEPLOYMENT,
            discord_message_id="ord-grp-1",
            broker_order_id="BRK-AAA",
        )
    )
    save_live_signal(
        _make_live_signal(
            deployment_id=CONFLICT_DEPLOYMENT,
            discord_message_id="ord-grp-1",
            broker_order_id="BRK-BBB",
        )
    )
    save_live_signal(
        _make_live_signal(
            deployment_id=OTHER_DEPLOYMENT,
            discord_message_id="ord-grp-2",
            broker_order_id="BRK-CCC",
        )
    )
    save_live_signal(
        _make_live_signal(
            deployment_id=OTHER_DEPLOYMENT,
            discord_message_id="ord-grp-2",
            broker_order_id="BRK-DDD",
        )
    )

    grouped = deployments_with_broker_order_conflicts()
    assert set(grouped) == {CONFLICT_DEPLOYMENT, OTHER_DEPLOYMENT}
    assert grouped[CONFLICT_DEPLOYMENT][0]["conflicting_broker_order_ids"] == ["BRK-BBB"]
    assert grouped[OTHER_DEPLOYMENT][0]["conflicting_broker_order_ids"] == ["BRK-DDD"]


def test_matching_or_missing_broker_order_id_records_no_conflict(
    isolated_db, signal_parent
) -> None:
    from live_runner.ledger.store import list_live_signal_broker_order_conflicts

    save_live_signal(_make_live_signal(discord_message_id="ord-4", broker_order_id="BRK-1"))
    save_live_signal(_make_live_signal(discord_message_id="ord-4", broker_order_id="BRK-1"))
    save_live_signal(_make_live_signal(discord_message_id="ord-4"))
    assert list_live_signal_broker_order_conflicts() == []


def _make_live_signal_at(
    timestamp: datetime, *, discord_message_id: str, broker_order_id: str | None = None
) -> LiveSignal:
    metadata: dict = {"discord_message_id": discord_message_id}
    if broker_order_id is not None:
        metadata["broker_order_id"] = broker_order_id
    return make_live_signal(
        id=uuid4(),
        deployment_id="dep-1",
        symbol="AAPL",
        action="buy",
        theoretical_price=100.0,
        timestamp=timestamp,
        metadata=metadata,
    )


def test_conflict_merge_does_not_drop_ids_committed_by_another_writer(
    isolated_db, signal_parent
) -> None:
    """Read-modify-write race: a writer holding a stale copy must merge, not overwrite."""
    from live_runner.ledger.store import (
        _reconcile_existing_live_signal,
        list_live_signal_broker_order_conflicts,
    )

    first_id, _ = save_live_signal(
        _make_live_signal(discord_message_id="ord-6", broker_order_id="BRK-AAA")
    )
    with get_session() as stale_session:
        stale_existing = stale_session.get(LiveSignalModel, first_id)
        assert stale_existing is not None
        # Another writer records BRK-BBB and commits while this one still holds its copy.
        save_live_signal(
            _make_live_signal(discord_message_id="ord-6", broker_order_id="BRK-BBB")
        )
        incoming = LiveSignalModel.from_live_signal(
            _make_live_signal(discord_message_id="ord-6", broker_order_id="BRK-CCC")
        )
        _reconcile_existing_live_signal(stale_session, stale_existing, incoming)

    with get_session() as session:
        row = session.get(LiveSignalModel, first_id)
        assert row.metadata_json["conflicting_broker_order_ids"] == ["BRK-BBB", "BRK-CCC"]
    assert list_live_signal_broker_order_conflicts()[0]["conflicting_broker_order_ids"] == [
        "BRK-BBB",
        "BRK-CCC",
    ]


@pytest.mark.parametrize("stored", [42, "BRK-BBB", {"BRK-BBB": True}])
def test_malformed_stored_conflict_value_is_ignored_not_iterated(
    isolated_db, signal_parent, stored
) -> None:
    """A non-list value under the reserved key must not crash redelivery or leak fake ids."""
    from live_runner.ledger.store import list_live_signal_broker_order_conflicts

    first_id, _ = save_live_signal(
        _make_live_signal(discord_message_id="ord-7", broker_order_id="BRK-AAA")
    )
    with get_session() as session:
        row = session.get(LiveSignalModel, first_id)
        row.metadata_json = {**row.metadata_json, "conflicting_broker_order_ids": stored}
        session.add(row)
        session.commit()

    # Must not raise (TypeError on int, char-by-char split on str).
    save_live_signal(_make_live_signal(discord_message_id="ord-7", broker_order_id="BRK-CCC"))

    with get_session() as session:
        row = session.get(LiveSignalModel, first_id)
        assert row.metadata_json["conflicting_broker_order_ids"] == ["BRK-CCC"]
    assert list_live_signal_broker_order_conflicts()[0]["conflicting_broker_order_ids"] == [
        "BRK-CCC"
    ]


@pytest.mark.parametrize("stored", ["BRK-BBB", 42, {"id": "BRK-BBB"}])
def test_conflict_query_skips_a_malformed_row_and_keeps_valid_ones(
    isolated_db, signal_parent, stored
) -> None:
    """One row with a non-list value under the key must not break the whole report."""
    from live_runner.ledger.store import list_live_signal_broker_order_conflicts

    save_live_signal(_make_live_signal(discord_message_id="ord-ok", broker_order_id="BRK-AAA"))
    save_live_signal(_make_live_signal(discord_message_id="ord-ok", broker_order_id="BRK-CCC"))
    bad_id, _ = save_live_signal(
        _make_live_signal(discord_message_id="ord-bad", broker_order_id="BRK-DDD")
    )
    with get_session() as session:
        row = session.get(LiveSignalModel, bad_id)
        row.metadata_json = {**row.metadata_json, "conflicting_broker_order_ids": stored}
        session.add(row)
        session.commit()

    conflicts = list_live_signal_broker_order_conflicts()

    assert [c["conflicting_broker_order_ids"] for c in conflicts] == [["BRK-CCC"]]


def test_producer_cannot_preseed_the_conflict_ledger(isolated_db, signal_parent) -> None:
    """The reserved key is written only by the conflict ledger, never by producer metadata."""
    from live_runner.ledger.store import list_live_signal_broker_order_conflicts

    forged = _make_live_signal(discord_message_id="ord-8", broker_order_id="BRK-AAA")
    forged.metadata["conflicting_broker_order_ids"] = ["BRK-FORGED"]
    first_id, _ = save_live_signal(forged)

    with get_session() as session:
        row = session.get(LiveSignalModel, first_id)
        assert "conflicting_broker_order_ids" not in row.metadata_json
    assert list_live_signal_broker_order_conflicts() == []

    save_live_signal(_make_live_signal(discord_message_id="ord-8", broker_order_id="BRK-BBB"))
    assert list_live_signal_broker_order_conflicts()[0]["conflicting_broker_order_ids"] == [
        "BRK-BBB"
    ]


def test_conflict_query_applies_limit_and_newest_first_before_truncating(
    isolated_db, signal_parent
) -> None:
    """The cap must count only conflicted signals, newest first, and must bound the scan."""
    from live_runner.ledger.store import list_live_signal_broker_order_conflicts

    base = datetime(2026, 11, 1, tzinfo=timezone.utc)
    for day in range(4):
        ts = base.replace(day=day + 1)
        save_live_signal(
            _make_live_signal_at(ts, discord_message_id=f"q-{day}", broker_order_id="BRK-A")
        )
        save_live_signal(
            _make_live_signal_at(ts, discord_message_id=f"q-{day}", broker_order_id="BRK-B")
        )
    # A newer signal with no conflict must not consume the limit.
    save_live_signal(
        _make_live_signal_at(
            base.replace(day=20), discord_message_id="q-clean", broker_order_id="BRK-A"
        )
    )
    save_live_signal(
        _make_live_signal_at(base.replace(day=20), discord_message_id="q-clean")
    )
    # An even newer signal carrying an empty ledger list is not a conflict either.
    empty_list_id, _ = save_live_signal(
        _make_live_signal_at(
            base.replace(day=25), discord_message_id="q-empty", broker_order_id="BRK-A"
        )
    )
    with get_session() as session:
        empty_row = session.get(LiveSignalModel, empty_list_id)
        empty_row.metadata_json = {
            **empty_row.metadata_json,
            "conflicting_broker_order_ids": [],
        }
        session.add(empty_row)
        session.commit()

    rows = list_live_signal_broker_order_conflicts(limit=2)
    assert [row["conflicting_broker_order_ids"] for row in rows] == [["BRK-B"], ["BRK-B"]]
    assert len(list_live_signal_broker_order_conflicts()) == 4
    assert len(list_live_signal_broker_order_conflicts(limit=0)) == 1
    # Newest-first: the first returned row is the day-4 conflict.
    with get_session() as session:
        newest = session.get(LiveSignalModel, rows[0]["signal_id"])
        assert newest.discord_message_id == "q-3"
        second = session.get(LiveSignalModel, rows[1]["signal_id"])
        assert second.discord_message_id == "q-2"


def test_concurrent_loser_records_its_conflicting_broker_order_id(
    isolated_db, signal_parent
) -> None:
    """Loser of the unique-constraint race must not drop a differing broker id silently."""
    from live_runner.ledger.store import list_live_signal_broker_order_conflicts

    database, _engine, _data_dir, _bt = isolated_db
    winner_id, _ = save_live_signal(
        _make_live_signal(discord_message_id="race-2", broker_order_id="BRK-AAA")
    )

    real_exec = database.Session.exec
    state = {"precheck_done": False}

    def fake_exec(self, statement, *args, **kwargs):  # noqa: ANN001
        stmt_text = str(statement).lower()
        if (
            not state["precheck_done"]
            and "discord_message_id" in stmt_text
            and "select" in stmt_text
        ):
            state["precheck_done"] = True

            class _Empty:
                def first(self_inner):  # noqa: N805
                    return None

                def all(self_inner):  # noqa: N805
                    return []

            return _Empty()
        return real_exec(self, statement, *args, **kwargs)

    database.Session.exec = fake_exec
    try:
        loser_id, created = save_live_signal(
            _make_live_signal(discord_message_id="race-2", broker_order_id="BRK-BBB")
        )
    finally:
        database.Session.exec = real_exec

    assert created is False
    assert loser_id == winner_id
    assert list_live_signal_broker_order_conflicts()[0]["conflicting_broker_order_ids"] == [
        "BRK-BBB"
    ]


# ─── Finding 5: migration backfill of discord_message_id ─────────────────────


def _legacy_signals_db(engine) -> None:
    """Create a live_signals table WITHOUT discord_message_id / unique index.

    Also creates the deployment the legacy rows name. A real legacy database has both tables, and
    ``live_signals.deployment_id`` now carries a foreign key - without the parent row the migration
    would refuse the whole database, which is the correct behaviour but not what these two tests are
    about.
    """
    with engine.begin() as conn:
        conn.execute(
            text(
                "CREATE TABLE live_accounts (id TEXT PRIMARY KEY, broker TEXT, name TEXT)"
            )
        )
        conn.execute(
            text(
                "CREATE TABLE live_deployments (id TEXT PRIMARY KEY, strategy_name TEXT, "
                "account_id TEXT, symbols TEXT, timeframe TEXT, status TEXT, "
                "created_at TEXT, updated_at TEXT)"
            )
        )
        conn.execute(
            text(
                "INSERT INTO live_accounts (id, broker, name) "
                "VALUES ('acct-legacy', 'ctrader', 'a')"
            )
        )
        conn.execute(
            text(
                "INSERT INTO live_deployments (id, strategy_name, account_id, symbols, timeframe, "
                "status, created_at, updated_at) VALUES "
                "('dep', 'legacy', 'acct-legacy', '[]', '1m', 'PAUSED', '', '')"
            )
        )
        conn.execute(
            text(
                "CREATE TABLE live_signals ("
                "id TEXT PRIMARY KEY, deployment_id TEXT, symbol TEXT, action TEXT, "
                "theoretical_price FLOAT, timestamp TEXT, source TEXT DEFAULT 'internal', "
                "broker_order_id TEXT DEFAULT '', metadata TEXT)"
            )
        )


def _insert_legacy_signal(engine, *, row_id, timestamp, metadata) -> None:
    with engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO live_signals (id, deployment_id, symbol, action, "
                "theoretical_price, timestamp, source, broker_order_id, metadata) "
                "VALUES (:id, 'dep', 'AAPL', 'buy', 1.0, :ts, 'internal', '', :md)"
            ),
            {"id": row_id, "ts": timestamp, "md": json.dumps(metadata)},
        )


@pytest.fixture
def legacy_db(isolated_db_no_schema):
    """No-schema sandbox (see tests/conftest.py::isolated_db_no_schema): these
    tests exercise init_db()'s migration path over a pre-existing legacy
    live_signals table. Yields ``(database_module, engine, data_dir)``."""
    database, engine, data_dir = isolated_db_no_schema
    return database, engine, data_dir


def test_migration_backfills_discord_id_from_metadata(legacy_db) -> None:
    _database, engine, _data_dir = legacy_db
    _legacy_signals_db(engine)
    _insert_legacy_signal(
        engine,
        row_id="s1",
        timestamp="2024-01-01T00:00:00",
        metadata={"discord_message_id": "D-1"},
    )
    _insert_legacy_signal(
        engine, row_id="s2", timestamp="2024-01-01T00:01:00", metadata={"other": "x"}
    )

    _db_core.init_db()

    with engine.connect() as conn:
        rows = dict(
            conn.execute(text("SELECT id, discord_message_id FROM live_signals")).fetchall()
        )
    assert rows["s1"] == "D-1"
    assert rows["s2"] is None  # no metadata id => stays NULL


def test_migration_fails_closed_for_duplicate_discord_ids_within_deployment(legacy_db) -> None:
    _database, engine, _data_dir = legacy_db
    _legacy_signals_db(engine)
    _insert_legacy_signal(
        engine,
        row_id="dup_b",
        timestamp="2024-01-02T00:00:00",
        metadata={"discord_message_id": "DUP"},
    )
    _insert_legacy_signal(
        engine,
        row_id="dup_a",
        timestamp="2024-01-01T00:00:00",
        metadata={"discord_message_id": "DUP"},
    )

    with pytest.raises(RuntimeError, match="No rows were deleted"):
        _db_core.init_db()

    with engine.connect() as conn:
        columns = {
            str(row[1])
            for row in conn.execute(text("PRAGMA table_info('live_signals')")).fetchall()
        }
        rows = dict(
            conn.execute(text("SELECT id, metadata FROM live_signals")).fetchall()
        )
        idx = conn.execute(
            text(
                "SELECT name FROM sqlite_master WHERE type='index' "
                "AND name='uq_live_signals_deployment_discord_msg'"
            )
        ).first()
        legacy_table = conn.execute(
            text(
                "SELECT name FROM sqlite_master WHERE type='table' "
                "AND name='live_signals__discord_legacy'"
            )
        ).first()
    assert idx is None
    assert legacy_table is None
    assert "discord_message_id" not in columns
    recovered = {
        row_id: json.loads(metadata)["discord_message_id"]
        for row_id, metadata in rows.items()
    }
    assert recovered == {"dup_a": "DUP", "dup_b": "DUP"}


def test_migration_discord_backfill_is_idempotent(legacy_db) -> None:
    _database, engine, _data_dir = legacy_db
    _legacy_signals_db(engine)
    _insert_legacy_signal(
        engine,
        row_id="s1",
        timestamp="2024-01-01T00:00:00",
        metadata={"discord_message_id": "D-1"},
    )

    _db_core.init_db()
    with engine.connect() as conn:
        before = dict(
            conn.execute(text("SELECT id, discord_message_id FROM live_signals")).fetchall()
        )

    # Force a second migration pass.
    _db_core._DB_INITIALIZED = False
    _db_core._migrate_schema()
    with engine.connect() as conn:
        after = dict(
            conn.execute(text("SELECT id, discord_message_id FROM live_signals")).fetchall()
        )
    assert before == after == {"s1": "D-1"}


# ─── Finding 8: equity_curve backfill ────────────────────────────────────────


def test_equity_curve_column_add_and_backfill_happen_in_same_migration(isolated_db) -> None:
    _database, engine, _data_dir, _backtests_dir = isolated_db
    with engine.begin() as connection:
        connection.execute(text("ALTER TABLE backtests DROP COLUMN equity_curve"))
        connection.execute(
            text(
                "INSERT INTO backtests ("
                "id, strategies, engine, backtest_start, backtest_end, data, "
                "initial_capital, parameters, tags, stats, notes, created_at"
                ") VALUES ("
                ":id, :strategies, :engine, '', '', '{}', 100000, '{}', '[]', '{}', '', ''"
                ")"
            ),
            {"id": "bt_legacy", "strategies": "[]", "engine": "native"},
        )
        connection.execute(
            text(
                "INSERT INTO equity_points (backtest_id, time, equity) "
                "VALUES (:id, :time, :equity)"
            ),
            {"id": "bt_legacy", "time": "2024-01-01", "equity": 123.0},
        )

    _db_core._migrate_schema()

    with engine.connect() as connection:
        curve = connection.execute(
            text("SELECT equity_curve FROM backtests WHERE id = :id"),
            {"id": "bt_legacy"},
        ).scalar_one()
    assert json.loads(curve) == [{"time": "2024-01-01", "equity": 123.0}]


def test_equity_curve_backfill_from_equity_points(isolated_db) -> None:
    _database, _engine, _data_dir, _bt = isolated_db
    _db_core.init_db()
    with get_session() as session:
        session.add(
            BacktestRecord(id="bt_pts", strategies=["s"], engine="native", equity_curve=[])
        )
        session.add(EquityPoint(backtest_id="bt_pts", time="2024-01-01", equity=100.0))
        session.add(EquityPoint(backtest_id="bt_pts", time="2024-01-02", equity=110.0))
        session.commit()

    # Re-run schema migration to trigger the equity_curve backfill.
    _db_core._DB_INITIALIZED = False
    _db_core._migrate_schema()

    with get_session() as session:
        record = session.get(BacktestRecord, "bt_pts")
    assert len(record.equity_curve) == 2
    assert record.equity_curve[0]["equity"] == 100.0
    assert record.equity_curve[1]["equity"] == 110.0


def test_equity_curve_backfill_from_json_file(isolated_db) -> None:
    _database, _engine, _data_dir, backtests_dir = isolated_db
    _db_core.init_db()
    with get_session() as session:
        session.add(
            BacktestRecord(id="bt_json", strategies=["s"], engine="native", equity_curve=[])
        )
        session.commit()

    (backtests_dir / "bt_json.trades.json").write_text(
        json.dumps(
            {
                "meta": {"id": "bt_json"},
                "equity_curve": [
                    {"time": "2024-01-01", "equity": 200.0},
                    {"time": "2024-01-02", "equity": 250.0},
                ],
            }
        ),
        encoding="utf-8",
    )

    _db_core._DB_INITIALIZED = False
    _db_core._migrate_schema()

    with get_session() as session:
        record = session.get(BacktestRecord, "bt_json")
    assert len(record.equity_curve) == 2
    assert record.equity_curve[1]["equity"] == 250.0


def test_equity_curve_backfill_rejects_json_with_mismatched_id(isolated_db) -> None:
    _database, _engine, _data_dir, backtests_dir = isolated_db
    _db_core.init_db()
    with get_session() as session:
        session.add(
            BacktestRecord(id="bt_target", strategies=["s"], engine="native", equity_curve=[])
        )
        session.commit()

    (backtests_dir / "bt_target.trades.json").write_text(
        json.dumps(
            {
                "meta": {"id": "bt_other"},
                "equity_curve": [{"time": "2024-01-01", "equity": 999.0}],
            }
        ),
        encoding="utf-8",
    )

    _db_core._DB_INITIALIZED = False
    _db_core._migrate_schema()

    with get_session() as session:
        record = session.get(BacktestRecord, "bt_target")
    assert record is not None
    assert record.equity_curve == []


def test_equity_curve_backfill_does_not_overwrite_non_empty(isolated_db) -> None:
    _database, _engine, _data_dir, _backtests_dir = isolated_db
    _db_core.init_db()
    original = [{"time": "2024-01-01", "equity": 1.0}]
    with get_session() as session:
        session.add(
            BacktestRecord(id="bt_keep", strategies=["s"], engine="native", equity_curve=original)
        )
        # Conflicting equity_points that must NOT clobber the existing curve.
        session.add(EquityPoint(backtest_id="bt_keep", time="2099-01-01", equity=999.0))
        session.commit()

    _db_core._DB_INITIALIZED = False
    _db_core._migrate_schema()

    with get_session() as session:
        record = session.get(BacktestRecord, "bt_keep")
    assert record.equity_curve == original


def test_migrate_json_tops_up_empty_equity_curve_when_skipping(isolated_db) -> None:
    _database, _engine, _data_dir, backtests_dir = isolated_db
    _db_core.init_db()
    # Existing row with an empty equity_curve (simulates earlier migration).
    with get_session() as session:
        session.add(
            BacktestRecord(id="topup_bt", strategies=["s"], engine="native", equity_curve=[])
        )
        session.commit()

    result = BacktestResult(
        meta=BacktestMeta(
            id="topup_bt",
            created_at=datetime.now(timezone.utc).isoformat(),
            engine="native",
            strategies=["s"],
        ),
        trades=[],
        equity_curve=[
            EquityPointModel(time="2024-01-01", equity=300.0),
            EquityPointModel(time="2024-01-02", equity=305.0),
        ],
        stats={},
    )
    result.save(backtests_dir / "topup_bt.trades.json")

    summary = migrate_json_to_sqlite(skip_existing=True)
    assert summary["migrated"] == 1  # topped up rather than plain skipped

    with get_session() as session:
        record = session.get(BacktestRecord, "topup_bt")
    assert len(record.equity_curve) == 2

    # Second run must be a no-op (curve already non-empty).
    summary2 = migrate_json_to_sqlite(skip_existing=True)
    assert summary2["migrated"] == 0
    assert summary2["skipped"] == 1


def test_upserting_an_existing_account_preserves_is_demo(isolated_db) -> None:
    """Re-saving an account must not reset the flag it is not carrying.

    `LiveAccountConfig` has no `is_demo`, so `from_live_account` always builds a model with the
    Python default `False`. That is correct for a *new* account and would silently un-flag a demo
    account if the update path merged a config-built model. It does not - the update path sets
    fields explicitly - and this pins that, because the failure would be invisible: the account
    keeps working, it just stops being reported as demo.
    """
    database, _engine, _data_dir, _backtests_dir = isolated_db
    _db_core.init_db()
    with _db_core.get_session() as session:
        session.add(
            database.LiveAccountModel(
                id="acct-demo", broker="ctrader", name="demo", is_demo=True
            )
        )
        session.commit()

    database.upsert_live_accounts(
        [LiveAccountConfig(id="acct-demo", broker="ctrader", name="renamed")]
    )

    with _db_core.get_session() as session:
        row = session.get(database.LiveAccountModel, "acct-demo")
    assert row is not None
    assert row.is_demo is True, "re-saving the account reset a stored is_demo flag"
    assert row.name == "renamed", "the update path stopped applying the fields it does carry"


def test_migrate_schema_adds_is_demo_to_a_legacy_live_accounts_table(isolated_db) -> None:
    """A database built before `is_demo` was mapped must gain the column.

    Mapping a column in the model makes every `SELECT live_accounts.*` name it, so a database whose
    `live_accounts` predates the mapping fails outright - the same shape as the four scalar stat
    columns in `backtests`. Production's definition is `NOT NULL DEFAULT 0`; a migrated database
    must end up with the same shape as a fresh one.
    """
    _database, _engine, _data_dir, _backtests_dir = isolated_db
    db_path = Path(_db_core.DB_PATH)
    conn = sqlite3.connect(db_path)
    try:
        conn.execute("DROP TABLE live_accounts")
        conn.execute("CREATE TABLE live_accounts (id TEXT PRIMARY KEY, broker TEXT, name TEXT)")
        conn.commit()
    finally:
        conn.close()

    _db_core._migrate_schema()

    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        columns = {str(row[1]): row for row in conn.execute("PRAGMA table_info(live_accounts)")}
    finally:
        conn.close()
    assert "is_demo" in columns, "the migration did not add live_accounts.is_demo"
    not_null, default = columns["is_demo"][3], columns["is_demo"][4]
    assert not_null == 1, "is_demo must be NOT NULL, matching production"
    assert default is not None and str(default).strip("'") == "0", (
        f"is_demo must default to 0, matching production; got {default!r}"
    )

    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        indexes = {str(row[1]) for row in conn.execute("PRAGMA index_list(live_accounts)")}
    finally:
        conn.close()
    assert "ix_live_accounts_is_demo" in indexes, (
        f"the model declares is_demo with index=True, so a fresh database has "
        f"ix_live_accounts_is_demo and a migrated one must too; got {sorted(indexes)}"
    )


def test_migrate_schema_parents_smoke_orphans_and_lands_the_foreign_key(legacy_db) -> None:
    """The whole slice, end to end, on a database shaped like production.

    A legacy `live_signals` with no foreign key and a smoke-prefixed orphan whose account exists:
    `init_db()` must (a) create the parent deployment, (b) repoint the signal at it, and (c) finish
    with the `deployment_id` foreign key present and no orphans left. This is the one path that ties
    the two halves together - the unit tests each exercise a piece, and neither would fail if
    `_migrate_schema` forgot to call them in that order.
    """
    _database, engine, _data_dir = legacy_db
    _legacy_signals_db(engine)
    with engine.begin() as conn:
        # A smoke orphan rather than the fixture's default 'dep'-parented row: this is the shape the
        # backfill exists to resolve.
        conn.execute(
            text(
                "INSERT INTO live_signals (id, deployment_id, symbol, action, theoretical_price, "
                "timestamp, source, broker_order_id, metadata) "
                "VALUES ('smoke-1', 'ctrader-demo-smoke-acct-legacy', 'EURUSD', 'buy', 1.0, "
                "'2024-01-01T00:00:00', 'internal', '', '{}')"
            )
        )

    _db_core.init_db()

    with engine.connect() as conn:
        fks = conn.execute(text("PRAGMA foreign_key_list(live_signals)")).fetchall()
        orphans = conn.execute(
            text(
                "SELECT count(*) FROM live_signals s "
                "WHERE s.deployment_id NOT IN (SELECT id FROM live_deployments)"
            )
        ).scalar_one()
        parents = conn.execute(
            text(
                "SELECT count(*) FROM live_deployments "
                "WHERE strategy_name = 'ctrader-demo-smoke-acct-legacy'"
            )
        ).scalar_one()
    assert any(
        (row[2], row[3], row[4]) == ("live_deployments", "deployment_id", "id") for row in fks
    ), "init_db() did not land the deployment_id foreign key on a smoke-only database"
    assert parents == 1, "the smoke orphan's parent was not created"
    assert orphans == 0, "a smoke orphan survived the migration, so the FK was left blocked"


def test_backfill_does_not_lose_an_id_when_another_writer_backfilled_first(
    isolated_db, signal_parent
) -> None:
    """Two redeliveries with different ids on an empty tracked id: neither id may vanish."""
    from live_runner.ledger.store import (
        _reconcile_existing_live_signal,
        list_live_signal_broker_order_conflicts,
    )

    first_id, _ = save_live_signal(
        _make_live_signal(discord_message_id="ord-bf-1", broker_order_id="")
    )
    with get_session() as stale_session:
        stale_existing = stale_session.get(LiveSignalModel, first_id)
        assert stale_existing is not None
        assert not (stale_existing.broker_order_id or "").strip()
        # Another redelivery backfills BRK-BBB and commits while this one holds its empty copy.
        save_live_signal(
            _make_live_signal(discord_message_id="ord-bf-1", broker_order_id="BRK-BBB")
        )
        incoming = LiveSignalModel.from_live_signal(
            _make_live_signal(discord_message_id="ord-bf-1", broker_order_id="BRK-CCC")
        )
        _reconcile_existing_live_signal(stale_session, stale_existing, incoming)

    with get_session() as session:
        row = session.get(LiveSignalModel, first_id)
        assert row.broker_order_id == "BRK-BBB"
        assert row.metadata_json["broker_order_id"] == "BRK-BBB"
        assert row.metadata_json["conflicting_broker_order_ids"] == ["BRK-CCC"]
    assert list_live_signal_broker_order_conflicts()[0]["conflicting_broker_order_ids"] == [
        "BRK-CCC"
    ]


def test_backfill_with_the_id_another_writer_already_stored_is_a_plain_duplicate(
    isolated_db, signal_parent
) -> None:
    from live_runner.ledger.store import _reconcile_existing_live_signal

    first_id, _ = save_live_signal(
        _make_live_signal(discord_message_id="ord-bf-2", broker_order_id="")
    )
    with get_session() as stale_session:
        stale_existing = stale_session.get(LiveSignalModel, first_id)
        save_live_signal(
            _make_live_signal(discord_message_id="ord-bf-2", broker_order_id="BRK-BBB")
        )
        incoming = LiveSignalModel.from_live_signal(
            _make_live_signal(discord_message_id="ord-bf-2", broker_order_id="BRK-BBB")
        )
        _reconcile_existing_live_signal(stale_session, stale_existing, incoming)

    with get_session() as session:
        row = session.get(LiveSignalModel, first_id)
        assert row.broker_order_id == "BRK-BBB"
        assert "conflicting_broker_order_ids" not in row.metadata_json
    # The write lock was released: another writer can save right away.
    save_live_signal(_make_live_signal(discord_message_id="ord-bf-3", broker_order_id="BRK-ZZZ"))


def test_reconcile_takes_write_lock_before_re_reading(isolated_db, signal_parent) -> None:
    """The write lock must be taken before the refresh that re-reads the row.

    A competing-commit test cannot observe the lock (its commit lands before the reconcile runs),
    so record the statement order on the engine: ``BEGIN IMMEDIATE`` has to come before the refresh.
    """
    from sqlalchemy import event

    from live_runner.ledger.store import _reconcile_existing_live_signal
    from shared.db.core import get_engine

    first_id, _ = save_live_signal(
        _make_live_signal(discord_message_id="ord-lock-1", broker_order_id="")
    )
    events: list[str] = []

    def _record_statement(conn, cursor, statement, parameters, context, executemany) -> None:
        if statement.strip().upper() == "BEGIN IMMEDIATE":
            events.append("lock")

    engine = get_engine()
    event.listen(engine, "before_cursor_execute", _record_statement)
    try:
        with get_session() as session:
            existing = session.get(LiveSignalModel, first_id)
            original_refresh = session.refresh

            def _refresh(instance, *args, **kwargs):
                events.append("refresh")
                return original_refresh(instance, *args, **kwargs)

            session.refresh = _refresh
            incoming = LiveSignalModel.from_live_signal(
                _make_live_signal(discord_message_id="ord-lock-1", broker_order_id="BRK-NEW")
            )
            _reconcile_existing_live_signal(session, existing, incoming)
    finally:
        event.remove(engine, "before_cursor_execute", _record_statement)

    assert events == ["lock", "refresh"]
    with get_session() as session:
        assert session.get(LiveSignalModel, first_id).broker_order_id == "BRK-NEW"


def test_blank_broker_id_redelivery_never_records_a_conflict(isolated_db, signal_parent) -> None:
    """A blank id means no id: it must not be recorded as a conflict, even against a tracked id."""
    from live_runner.ledger.store import list_live_signal_broker_order_conflicts

    signal_id, _ = save_live_signal(
        _make_live_signal(discord_message_id="ord-blank-1", broker_order_id="BRK-1")
    )
    save_live_signal(_make_live_signal(discord_message_id="ord-blank-1", broker_order_id=""))
    with get_session() as session:
        row = session.get(LiveSignalModel, signal_id)
        assert row.broker_order_id == "BRK-1"
        assert "conflicting_broker_order_ids" not in row.metadata_json
    assert list_live_signal_broker_order_conflicts() == []


def test_both_duplicate_skip_paths_log_the_one_shared_line(isolated_db, signal_parent) -> None:
    """The pre-lock and post-refresh skips log the same line, once per skipped redelivery.

    They share a helper so the two paths cannot drift; attaching to the module logger is needed
    because the trading loggers set ``propagate = False`` and caplog would see nothing.
    """
    from live_runner.ledger.store import _reconcile_existing_live_signal
    from shared.db.core import logger as db_logger

    messages: list[str] = []

    class _Recorder(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            messages.append(record.getMessage())

    handler = _Recorder(level=logging.INFO)
    db_logger.addHandler(handler)
    try:
        # Pre-lock skip: the duplicate carries the id the stored row already tracks.
        save_live_signal(
            _make_live_signal(discord_message_id="ord-log-1", broker_order_id="BRK-AAA")
        )
        messages.clear()
        save_live_signal(
            _make_live_signal(discord_message_id="ord-log-1", broker_order_id="BRK-AAA")
        )
        assert messages == ["Skipping duplicate live signal (discord_message_id=ord-log-1)"]
        messages.clear()
        # Post-refresh skip: the stale copy is empty, but the competing writer stored this id.
        first_id, _ = save_live_signal(
            _make_live_signal(discord_message_id="ord-log-2", broker_order_id="")
        )
        with get_session() as stale_session:
            stale_existing = stale_session.get(LiveSignalModel, first_id)
            save_live_signal(
                _make_live_signal(discord_message_id="ord-log-2", broker_order_id="BRK-BBB")
            )
            incoming = LiveSignalModel.from_live_signal(
                _make_live_signal(discord_message_id="ord-log-2", broker_order_id="BRK-BBB")
            )
            messages.clear()
            _reconcile_existing_live_signal(stale_session, stale_existing, incoming)
    finally:
        db_logger.removeHandler(handler)

    assert messages == ["Skipping duplicate live signal (discord_message_id=ord-log-2)"]


def test_fresh_schema_matches_pre_split_golden(isolated_db_no_schema) -> None:
    """``init_db()`` must build the same schema the pre-split module built.

    The golden snapshot in ``tests/fixtures/db_schema_golden.json`` was captured
    on pre-split main (7cc17479) from a fresh ``init_db()`` database: sorted
    ``sqlite_master`` rows (type, name, tbl_name, sql), ``PRAGMA user_version``
    and the ``schema_data_migrations`` keys. Part 2 of the database split reuses
    this same snapshot — update it only together with an explained schema change.
    """
    _database, engine, _data_dir = isolated_db_no_schema
    _db_core.init_db()

    with engine.connect() as conn:
        rows = [
            list(row)
            for row in conn.execute(
                text(
                    "SELECT type, name, tbl_name, sql FROM sqlite_master "
                    "ORDER BY type, name, tbl_name"
                )
            ).fetchall()
        ]
        user_version = conn.execute(text("PRAGMA user_version")).scalar_one()
        migrations = [
            row[0]
            for row in conn.execute(
                text("SELECT name FROM schema_data_migrations ORDER BY name")
            ).fetchall()
        ]

    golden = json.loads(
        (Path(__file__).parent / "fixtures" / "db_schema_golden.json").read_text()
    )
    assert user_version == golden["user_version"]
    assert migrations == golden["schema_data_migrations"]
    assert rows == golden["sqlite_master"]
