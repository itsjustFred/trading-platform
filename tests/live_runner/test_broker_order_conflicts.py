"""Broker order id conflict health read and halt enforcement (#126).

A duplicate live signal carrying a different non-empty ``broker_order_id`` than the
stored one means a broker order may exist that the ledger does not track, so the
affected deployment is halted. These tests pin the two facts that keep it fail closed:

* the conflict is *reported* (health payload), not only logged; and
* the halt *stays* applied - a restart, or a status write that undid it, must not
  leave a deployment with an untracked broker order trading again.
"""

from __future__ import annotations

import asyncio
import logging

import pytest

from live_runner.broker_order_conflicts import (
    check_broker_order_conflicts,
    enforce_broker_order_conflict_halts,
)
from live_runner.control_state import mark_live_deployment_stopped_enforced
from live_runner.deployments_store import (
    get_live_deployment,
    update_live_deployment_status,
)
from live_runner.ledger.store import save_live_signal
from shared.models import LiveSignal
from tests.conftest import seed_live_deployments

#: A UUID, because a persisted deployment row is rehydrated into a pydantic
#: ``LiveDeploymentConfig`` on every read and a synthetic id cannot round-trip.
DEPLOYMENT_ID = "11111111-1111-1111-1111-111111111111"
OTHER_DEPLOYMENT_ID = "22222222-2222-2222-2222-222222222222"


def _signal(*, discord_message_id: str, broker_order_id: str) -> LiveSignal:
    return LiveSignal(
        deployment_id=DEPLOYMENT_ID,
        symbol="AAPL",
        action="buy",
        theoretical_price=100.0,
        timestamp="2026-11-21T00:00:00+00:00",
        metadata={
            "discord_message_id": discord_message_id,
            "broker_order_id": broker_order_id,
        },
    )


@pytest.fixture
def conflict(isolated_db) -> str:
    """One persisted conflicting id on ``DEPLOYMENT_ID``, which starts out halted."""
    database, _engine, _data_dir = isolated_db
    seed_live_deployments(database, [DEPLOYMENT_ID, OTHER_DEPLOYMENT_ID])
    save_live_signal(_signal(discord_message_id="ord-1", broker_order_id="BRK-AAA"))
    save_live_signal(_signal(discord_message_id="ord-1", broker_order_id="BRK-BBB"))
    return DEPLOYMENT_ID


@pytest.fixture
def active_deployment(isolated_db) -> str:
    """One deployment of the account, seeded ACTIVE so a conflict can halt it."""
    database, _engine, _data_dir = isolated_db
    seed_live_deployments(database, [DEPLOYMENT_ID])
    update_live_deployment_status(DEPLOYMENT_ID, "ACTIVE")
    return DEPLOYMENT_ID


def test_check_reports_the_conflict_as_unhealthy(conflict) -> None:
    health = check_broker_order_conflicts()

    assert health["status"] == "error"
    assert health["deployment_ids"] == [DEPLOYMENT_ID]
    conflict_row = health["conflicts"][0]
    assert conflict_row["deployment_id"] == DEPLOYMENT_ID
    assert conflict_row["symbol"] == "AAPL"
    assert conflict_row["broker_order_id"] == "BRK-AAA"
    assert conflict_row["conflicting_broker_order_ids"] == ["BRK-BBB"]


def test_check_is_ok_without_conflicts(isolated_db) -> None:
    database, _engine, _data_dir = isolated_db
    seed_live_deployments(database, [DEPLOYMENT_ID])
    save_live_signal(_signal(discord_message_id="ord-1", broker_order_id="BRK-AAA"))
    save_live_signal(_signal(discord_message_id="ord-1", broker_order_id="BRK-AAA"))

    health = check_broker_order_conflicts()

    assert health == {"status": "ok", "deployment_ids": [], "conflicts": []}


def test_enforce_reasserts_the_halt_after_an_operator_resumes(conflict, caplog) -> None:
    """The core fail-closed case: the halt cannot be written away by a status change.

    Writing ACTIVE is exactly what an operator does when they are finished, so a
    deployment that still carries a conflict must come straight back to PAUSED.
    """
    assert get_live_deployment(DEPLOYMENT_ID).status == "PAUSED"
    update_live_deployment_status(DEPLOYMENT_ID, "ACTIVE")
    assert get_live_deployment(DEPLOYMENT_ID).status == "ACTIVE"

    with caplog.at_level(logging.ERROR):
        halted = enforce_broker_order_conflict_halts()

    assert get_live_deployment(DEPLOYMENT_ID).status == "PAUSED"
    assert [row["deployment_id"] for row in halted] == [DEPLOYMENT_ID]
    assert halted[0]["conflicting_broker_order_ids"] == ["BRK-BBB"]
    alert = [r for r in caplog.records if r.levelno == logging.ERROR]
    assert len(alert) == 1
    assert alert[0].data["alert"] == "live_broker_order_id_conflict"
    assert alert[0].data["deployment_id"] == DEPLOYMENT_ID


def test_enforce_leaves_an_already_halted_deployment_alone(conflict) -> None:
    """A re-halt of a halted deployment is a no-op, not a second stamp."""
    assert get_live_deployment(DEPLOYMENT_ID).status == "PAUSED"

    assert enforce_broker_order_conflict_halts() == []


def test_enforce_halts_only_the_deployments_that_carry_a_conflict(conflict) -> None:
    """The halt is narrow: another deployment on the same account keeps running."""
    assert get_live_deployment(OTHER_DEPLOYMENT_ID).status == "PAUSED"
    update_live_deployment_status(OTHER_DEPLOYMENT_ID, "ACTIVE")
    assert get_live_deployment(DEPLOYMENT_ID).status == "PAUSED"

    halted = enforce_broker_order_conflict_halts()

    assert halted == []
    assert get_live_deployment(OTHER_DEPLOYMENT_ID).status == "ACTIVE"


def test_enforce_reports_a_status_write_it_cannot_make(conflict, monkeypatch, caplog) -> None:
    """A halt that cannot be written must be loud, and must not stop the others."""
    update_live_deployment_status(DEPLOYMENT_ID, "ACTIVE")

    def _refuse(_deployment_id):
        raise RuntimeError("database is locked")

    monkeypatch.setattr(
        "live_runner.broker_order_conflicts.pause_live_deployment_for_order_conflict",
        _refuse,
    )

    with caplog.at_level(logging.ERROR):
        halted = enforce_broker_order_conflict_halts()

    assert halted == []
    assert get_live_deployment(DEPLOYMENT_ID).status == "ACTIVE"
    alerts = [r for r in caplog.records if r.levelno == logging.ERROR]
    assert [r.data["alert"] for r in alerts] == ["live_broker_order_id_conflict_halt_failed"]
    assert alerts[0].data["deployment_id"] == DEPLOYMENT_ID


def test_a_service_sync_tick_repauses_a_resumed_conflicted_deployment(
    conflict, monkeypatch
) -> None:
    """The wiring, not just the function: one tick undoes an operator's ACTIVE write.

    Enforcement was unit-tested while nothing drove the loop that calls it, so the call
    site could be deleted and the suite stayed green. This runs one
    ``sync_services_loop`` iteration with the conflict present and the deployment
    resumed - and with service discovery failing, which is the case that matters: the
    re-halt used to sit *after* ``scheduler.sync_services`` in one shared ``try``, so a
    bad service row or a failed credential reload skipped it on every tick and only
    warned "Service sync iteration failed".
    """
    import live_runner.daemon_supervisor as supervisor

    update_live_deployment_status(DEPLOYMENT_ID, "ACTIVE")
    assert get_live_deployment(DEPLOYMENT_ID).status == "ACTIVE"

    monkeypatch.setattr(supervisor, "list_services", lambda **_kwargs: [])

    async def _services_raise(_services) -> None:
        raise RuntimeError("a service row is unreadable")

    class _Scheduler:
        async def sync_services(self, _services) -> None:
            raise RuntimeError("a service row is unreadable")

    async def _stop_after_iteration(_seconds: float) -> None:
        raise asyncio.CancelledError

    monkeypatch.setattr(supervisor.asyncio, "sleep", _stop_after_iteration)

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(
            supervisor.sync_services_loop(
                _Scheduler(),
                interval_seconds=0,
            )
        )

    assert get_live_deployment(DEPLOYMENT_ID).status == "PAUSED"


def test_the_halt_enforcement_failure_is_loud_and_does_not_stop_the_tick(
    conflict, monkeypatch, caplog
) -> None:
    """A failed enforcement must be an ERROR, and the tick still syncs the services."""
    import live_runner.daemon_supervisor as supervisor

    update_live_deployment_status(DEPLOYMENT_ID, "ACTIVE")

    def _blow_up() -> list[dict[str, object]]:
        raise RuntimeError("database is locked")

    monkeypatch.setattr(
        supervisor, "enforce_broker_order_conflict_halts", _blow_up
    )
    monkeypatch.setattr(supervisor, "list_services", lambda **_kwargs: [])
    synced: list[object] = []

    class _Scheduler:
        async def sync_services(self, services) -> None:
            synced.append(services)

    async def _stop_after_iteration(_seconds: float) -> None:
        raise asyncio.CancelledError

    monkeypatch.setattr(supervisor.asyncio, "sleep", _stop_after_iteration)

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(
            supervisor.sync_services_loop(
                _Scheduler(),
                interval_seconds=0,
            )
        )

    alerts = [record for record in caplog.records if record.levelno == logging.ERROR]
    assert alerts, "a failed halt enforcement must not pass as a silent tick"
    assert alerts[0].data["alert"] == "live_broker_order_id_conflict_enforce_failed"
    # The rest of the tick still ran: the halt failing must not also freeze the services.
    assert synced == [[]]


def test_the_safety_reads_of_the_ledger_are_not_capped(
    conflict, monkeypatch
) -> None:
    """The health read and the enforcement ask for the whole ledger, not a slice.

    A cap is only honest where the caller can see that it bit: the resolution reports
    what it cleared, the enforcement reports what it halted. Neither can tell an older
    conflict it never read from one that does not exist, so a truncated read would leave
    a deployment that still carries a conflict running - and the operator resolving it
    would be told there was nothing to resolve.
    """
    import live_runner.broker_order_conflicts as conflicts_module

    limits: list[int | None] = []

    def _grouped(*args, **kwargs):
        limits.append(args[0] if args else kwargs.get("limit"))
        return {}

    monkeypatch.setattr(
        conflicts_module, "deployments_with_broker_order_conflicts", _grouped
    )

    assert check_broker_order_conflicts()["status"] == "ok"
    assert enforce_broker_order_conflict_halts() == []
    assert limits == [None, None]


def test_a_conflict_older_than_a_payload_cap_is_still_read_by_the_safety_paths(
    conflict,
) -> None:
    """The same conflict through the real reads: no cap, no truncation, no silence.

    The viewer caps its payload by an explicit limit that it reports as truncated; this
    pins that the ledger itself does not decide, for the reads where a missing conflict
    means a running deployment.
    """
    health = check_broker_order_conflicts()

    assert health["deployment_ids"] == [DEPLOYMENT_ID]
    assert enforce_broker_order_conflict_halts() == []
    assert get_live_deployment(DEPLOYMENT_ID).status == "PAUSED"


def test_enforce_never_downgrades_a_stopped_deployment(conflict) -> None:
    """A STOPPED row is a stronger operator intent; the halt may not weaken it.

    The database guards this with one conditional UPDATE, but the enforcement layer
    reads the row first and then tells the operator what happened, so its own copy of
    the rule has to be pinned: a downgrade clears ``stopped_enforced_at`` and takes the
    deployment out of the cancel-and-flatten sweep.
    """
    update_live_deployment_status(DEPLOYMENT_ID, "STOPPED")
    mark_live_deployment_stopped_enforced(DEPLOYMENT_ID)
    stamp = get_live_deployment(DEPLOYMENT_ID).stopped_enforced_at
    assert stamp is not None

    halted = enforce_broker_order_conflict_halts()

    assert halted == []
    assert get_live_deployment(DEPLOYMENT_ID).status == "STOPPED"
    assert get_live_deployment(DEPLOYMENT_ID).stopped_enforced_at == stamp


def test_a_failed_halt_does_not_skip_the_next_deployment(conflict, monkeypatch) -> None:
    """One unwritable halt must cost that deployment only, not the rest of the fleet."""
    import live_runner.broker_order_conflicts as conflicts_module

    update_live_deployment_status(DEPLOYMENT_ID, "ACTIVE")
    update_live_deployment_status(OTHER_DEPLOYMENT_ID, "ACTIVE")

    def _grouped(*_args, **_kwargs):
        conflict_row = {
            "signal_id": "11111111-1111-1111-1111-111111111111",
            "deployment_id": DEPLOYMENT_ID,
            "symbol": "AAPL",
            "broker_order_id": "BRK-AAA",
            "conflicting_broker_order_ids": ["BRK-BBB"],
        }
        return {
            DEPLOYMENT_ID: [conflict_row],
            OTHER_DEPLOYMENT_ID: [dict(conflict_row, deployment_id=OTHER_DEPLOYMENT_ID)],
        }

    monkeypatch.setattr(
        conflicts_module, "deployments_with_broker_order_conflicts", _grouped
    )

    # The real write for the second deployment: this test is about the loop continuing
    # past a failure, not about a stubbed status.
    real_halt = conflicts_module.pause_live_deployment_for_order_conflict

    def _halt(deployment_id: str) -> str:
        if deployment_id == DEPLOYMENT_ID:
            raise RuntimeError("database is locked")
        return real_halt(deployment_id)

    monkeypatch.setattr(
        conflicts_module, "pause_live_deployment_for_order_conflict", _halt
    )

    halted = enforce_broker_order_conflict_halts()

    assert [row["deployment_id"] for row in halted] == [OTHER_DEPLOYMENT_ID]
    assert get_live_deployment(DEPLOYMENT_ID).status == "ACTIVE"
    assert get_live_deployment(OTHER_DEPLOYMENT_ID).status == "PAUSED"


def test_resolve_clears_the_recordings_so_the_halt_can_be_lifted(
    conflict, caplog
) -> None:
    """The way out: clear the recorded ids, and the halt no longer re-asserts.

    Without this the halt is a dead end - every ACTIVE write would be undone at the
    next service sync tick and no operator action could recover the deployment.
    """
    from live_runner.broker_order_conflicts import resolve_broker_order_conflicts

    signal_id = check_broker_order_conflicts()["conflicts"][0]["signal_id"]
    cleared = resolve_broker_order_conflicts(DEPLOYMENT_ID)

    assert [row["signal_id"] for row in cleared] == [signal_id]
    assert cleared[0]["conflicting_broker_order_ids"] == ["BRK-BBB"]
    assert check_broker_order_conflicts()["status"] == "ok"
    assert check_broker_order_conflicts()["deployment_ids"] == []
    # With nothing recorded there is nothing left to enforce, and the halt is the
    # operator's to lift.
    update_live_deployment_status(DEPLOYMENT_ID, "ACTIVE")
    assert enforce_broker_order_conflict_halts() == []
    assert get_live_deployment(DEPLOYMENT_ID).status == "ACTIVE"
    # The resolve is an operator action on a money-path record, so it is logged with the
    # deployment it cleared and what it cleared. Asserting the records rather than a
    # non-empty list: a truthy list of *anything* cannot fail.
    warnings = [r for r in caplog.records if r.levelno >= logging.WARNING]
    assert [record.data["deployment_id"] for record in warnings] == [DEPLOYMENT_ID]
    assert warnings[0].data["resolved"] == [
        {
            "signal_id": signal_id,
            "deployment_id": DEPLOYMENT_ID,
            "symbol": "AAPL",
            "broker_order_id": "BRK-AAA",
            "conflicting_broker_order_ids": ["BRK-BBB"],
        }
    ]


def test_resolve_clears_every_conflict_of_the_deployment(active_deployment) -> None:
    """A partial clear would still halt the deployment, and would not say why."""
    from live_runner.broker_order_conflicts import resolve_broker_order_conflicts

    save_live_signal(
        _signal(discord_message_id="ord-two-1", broker_order_id="BRK-AAA")
    )
    save_live_signal(
        _signal(discord_message_id="ord-two-1", broker_order_id="BRK-BBB")
    )
    save_live_signal(
        _signal(discord_message_id="ord-two-2", broker_order_id="BRK-CCC")
    )
    save_live_signal(
        _signal(discord_message_id="ord-two-2", broker_order_id="BRK-DDD")
    )
    assert len(check_broker_order_conflicts()["conflicts"]) == 2

    cleared = resolve_broker_order_conflicts(DEPLOYMENT_ID)

    assert sorted(row["conflicting_broker_order_ids"][0] for row in cleared) == [
        "BRK-BBB",
        "BRK-DDD",
    ]
    assert check_broker_order_conflicts() == {
        "status": "ok",
        "deployment_ids": [],
        "conflicts": [],
    }


def test_resolve_reports_nothing_when_there_is_no_conflict(isolated_db) -> None:
    """A resolve on a clean deployment is an empty answer, not a partial one."""
    from live_runner.broker_order_conflicts import resolve_broker_order_conflicts

    database, _engine, _data_dir = isolated_db
    seed_live_deployments(database, [DEPLOYMENT_ID])
    save_live_signal(_signal(discord_message_id="ord-1", broker_order_id="BRK-AAA"))

    assert resolve_broker_order_conflicts(DEPLOYMENT_ID) == []
    assert check_broker_order_conflicts()["status"] == "ok"


def test_the_pause_by_conflict_survives_a_daemon_restart(conflict, caplog) -> None:
    """#126 decision: a paused-by-conflict deployment stays paused across a restart.

    PAUSED is a persisted status, so the daemon startup path (`_recover_failed_services`,
    which only ever retries FAILED services) cannot resurrect it, and the conflict
    enforcement on the restarted daemon still finds it halted.
    """
    import live_runner.daemon as daemon

    assert get_live_deployment(DEPLOYMENT_ID).status == "PAUSED"
    daemon._recover_failed_services()
    assert get_live_deployment(DEPLOYMENT_ID).status == "PAUSED"

    # A restart that still holds a stale in-memory ACTIVE snapshot re-halts here.
    update_live_deployment_status(DEPLOYMENT_ID, "ACTIVE")
    with caplog.at_level(logging.ERROR):
        daemon._recover_failed_services()
        enforce_broker_order_conflict_halts()

    assert get_live_deployment(DEPLOYMENT_ID).status == "PAUSED"
    assert check_broker_order_conflicts()["status"] == "error"


def _cancel_sleep_after(ticks: int):
    """An ``asyncio.sleep`` stand-in that ends the loop after ``ticks`` iterations."""
    calls = 0

    async def _sleep(_seconds: float) -> None:
        nonlocal calls
        calls += 1
        if calls >= ticks:
            raise asyncio.CancelledError

    return _sleep


def test_a_hung_conflict_enforcement_is_bounded_and_the_tick_continues(
    monkeypatch, caplog
) -> None:
    """The enforcement runs on a ``to_thread`` worker; unbounded, a wedged
    database call pins that thread until the shutdown join - fail-closed but
    late. The tick must wrap it in the named timeout, alert with the same key
    and still sync the services."""
    import threading

    import live_runner.daemon_supervisor as supervisor

    release = threading.Event()
    started = threading.Event()

    def _hang() -> list[dict]:
        started.set()
        release.wait(30)
        return []

    monkeypatch.setattr(
        supervisor, "enforce_broker_order_conflict_halts", _hang
    )
    monkeypatch.setattr(supervisor, "CONFLICT_ENFORCE_TIMEOUT_SECONDS", 0.05)
    monkeypatch.setattr(supervisor, "list_services", lambda **_kwargs: [])
    synced: list[object] = []

    class _Scheduler:
        async def sync_services(self, services) -> None:
            synced.append(services)

    # Release the abandoned worker well after the timeout fired, so the loop
    # close's executor join does not wait out the hang.
    threading.Timer(0.3, release.set).start()
    monkeypatch.setattr(supervisor.asyncio, "sleep", _cancel_sleep_after(1))

    loop = supervisor.sync_services_loop(_Scheduler(), interval_seconds=0)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(loop)

    assert started.is_set()
    assert synced == [[]], "a timed-out enforcement must not freeze the tick"
    alerts = [
        record
        for record in caplog.records
        if record.levelno >= logging.ERROR
        and getattr(record, "data", {}).get("alert")
        == "live_broker_order_id_conflict_enforce_failed"
    ]
    assert alerts, "a timed-out enforcement must alert like any other failure"
    assert "timed out" in str(alerts[0].data.get("error", ""))


def test_a_wedged_enforcement_worker_is_never_joined_by_a_second(
    monkeypatch, caplog
) -> None:
    """#660: ``wait_for`` abandons a timed-out ``to_thread`` worker but cannot
    kill it, so on a wedged database every tick used to add another stuck
    thread. While the previous worker is still running no new one starts; the
    tick reports the failure (same alert key) and still syncs the services."""
    import threading

    import live_runner.daemon_supervisor as supervisor

    release = threading.Event()
    calls: list[int] = []

    def _hang() -> list[dict]:
        calls.append(1)
        release.wait(30)
        return []

    monkeypatch.setattr(supervisor, "enforce_broker_order_conflict_halts", _hang)
    monkeypatch.setattr(supervisor, "CONFLICT_ENFORCE_TIMEOUT_SECONDS", 0.05)
    monkeypatch.setattr(supervisor, "list_services", lambda **_kwargs: [])
    synced: list[object] = []

    class _Scheduler:
        async def sync_services(self, services) -> None:
            synced.append(services)

    threading.Timer(0.3, release.set).start()
    monkeypatch.setattr(supervisor.asyncio, "sleep", _cancel_sleep_after(3))

    loop = supervisor.sync_services_loop(_Scheduler(), interval_seconds=0)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(loop)

    assert len(calls) == 1, "a second worker started beside the wedged one"
    assert synced == [[], [], []], "every tick must still sync the services"
    errors = [
        str(getattr(record, "data", {}).get("error", ""))
        for record in caplog.records
        if getattr(record, "data", {}).get("alert")
        == "live_broker_order_id_conflict_enforce_failed"
    ]
    assert len(errors) == 3
    assert "timed out" in errors[0]
    assert all("still running" in error for error in errors[1:])


def test_an_abandoned_enforcement_pass_is_collected_and_reported(caplog) -> None:
    """#694 review: the worker an earlier tick abandoned is collected by the next
    one - a re-halt it wrote late still gets the INFO summary, a late failure is
    logged, and asyncio is never left an unretrieved exception."""
    import live_runner.daemon_supervisor as supervisor

    handler_calls: list[dict] = []

    async def _drive() -> None:
        loop = asyncio.get_running_loop()
        loop.set_exception_handler(lambda _loop, context: handler_calls.append(context))
        worker = supervisor._ConflictEnforceWorker()
        assert worker.busy() is False

        gate = asyncio.Event()

        async def _late(rows):
            await gate.wait()
            return rows

        worker.task = asyncio.ensure_future(_late([{"deployment_id": "dep-1"}]))
        assert worker.busy() is True
        gate.set()
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert worker.busy() is False
        assert worker.task is None

        async def _boom():
            raise RuntimeError("db wedged")

        worker.task = asyncio.ensure_future(_boom())
        await asyncio.sleep(0)
        assert worker.busy() is False

        worker.task = asyncio.ensure_future(asyncio.sleep(10))
        worker.task.cancel()
        await asyncio.sleep(0)
        assert worker.busy() is False
        assert worker.task is None

    with caplog.at_level(logging.INFO, logger=supervisor.logger.name):
        asyncio.run(_drive())

    messages = [record.getMessage() for record in caplog.records]
    assert any(
        "Re-halted 1 deployment(s)" in m and "after its timeout" in m and "dep-1" in m
        for m in messages
    ), messages
    assert any("later failed" in m and "db wedged" in m for m in messages), messages
    assert handler_calls == [], "an abandoned task's exception went unretrieved"


def test_persistent_enforcement_failures_escalate_once_then_back_off(
    monkeypatch, caplog
) -> None:
    """A persistent outage (disk full, corruption) must not page identically
    every 60 s tick forever: the first ``CONFLICT_ENFORCE_ALERT_THRESHOLD``
    failures each get the ERROR, the next one escalates once, and the ticks
    after that stay quiet until the state changes."""
    import live_runner.daemon_supervisor as supervisor

    def _always_fails() -> list[dict]:
        raise RuntimeError("database is locked")

    monkeypatch.setattr(
        supervisor, "enforce_broker_order_conflict_halts", _always_fails
    )
    monkeypatch.setattr(supervisor, "list_services", lambda **_kwargs: [])

    class _Scheduler:
        async def sync_services(self, _services) -> None:
            return None

    threshold = supervisor.CONFLICT_ENFORCE_ALERT_THRESHOLD
    monkeypatch.setattr(
        supervisor.asyncio, "sleep", _cancel_sleep_after(threshold + 3)
    )

    loop = supervisor.sync_services_loop(_Scheduler(), interval_seconds=0)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(loop)

    records = [
        record
        for record in caplog.records
        if getattr(record, "data", {}).get("alert")
        == "live_broker_order_id_conflict_enforce_failed"
    ]
    errors = [r for r in records if r.levelno == logging.ERROR]
    escalations = [r for r in records if r.levelno >= logging.CRITICAL]
    assert len(errors) == threshold, (
        f"expected {threshold} per-tick ERROR alerts, got {len(errors)}"
    )
    assert len(escalations) == 1, (
        "the failure past the threshold must escalate exactly once"
    )
    # The escalation lands on the tick right after the ERRORs - a later tick
    # would delay the "this is not transient" signal by another interval.
    assert escalations[0].data["consecutive_failures"] == threshold + 1
    assert len(records) == threshold + 1, (
        "only the first ``threshold`` ticks and the one escalation carry the "
        "alert key; the backed-off ticks must not re-page"
    )
    backed_off = [
        r for r in caplog.records if "still failing" in r.getMessage()
    ]
    assert backed_off, "the persisted outage must stay in the journal"
    assert all(r.levelno == logging.INFO for r in backed_off), (
        "backed-off ticks log at INFO - visible at the usual production "
        "level without re-paging every tick"
    )


def test_enforcement_alerts_resume_after_a_successful_tick(
    monkeypatch, caplog
) -> None:
    """The backoff is a state, not a latch: one successful enforcement resets
    the count, so a NEW outage alerts from the first tick again."""
    import live_runner.daemon_supervisor as supervisor

    threshold = supervisor.CONFLICT_ENFORCE_ALERT_THRESHOLD
    outcomes: list[object] = [RuntimeError("down")] * (threshold + 2) + [
        [],
        RuntimeError("down again"),
    ]
    calls = 0

    def _scripted() -> list[dict]:
        nonlocal calls
        outcome = outcomes[min(calls, len(outcomes) - 1)]
        calls += 1
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome  # type: ignore[return-value]

    monkeypatch.setattr(
        supervisor, "enforce_broker_order_conflict_halts", _scripted
    )
    monkeypatch.setattr(supervisor, "list_services", lambda **_kwargs: [])

    class _Scheduler:
        async def sync_services(self, _services) -> None:
            return None

    monkeypatch.setattr(
        supervisor.asyncio, "sleep", _cancel_sleep_after(threshold + 4)
    )

    loop = supervisor.sync_services_loop(_Scheduler(), interval_seconds=0)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(loop)

    errors = [
        record
        for record in caplog.records
        if record.levelno == logging.ERROR
        and getattr(record, "data", {}).get("alert")
        == "live_broker_order_id_conflict_enforce_failed"
    ]
    # threshold failures, one success, one fresh failure: the fresh outage
    # alerts on its first tick, so ERROR count is threshold + 1.
    assert len(errors) == threshold + 1


def test_sync_loop_logs_a_reasserted_halt_at_info(monkeypatch, caplog) -> None:
    """The enforcement's ERROR is the page; the loop's re-halt record is the
    journal line that says which deployments went back to PAUSED this tick -
    it must stay at INFO so it is visible at the usual production level."""
    import live_runner.daemon_supervisor as supervisor

    monkeypatch.setattr(
        supervisor,
        "enforce_broker_order_conflict_halts",
        lambda: [{"deployment_id": "dep-1"}],
    )
    monkeypatch.setattr(supervisor, "list_services", lambda **_kwargs: [])

    class _Scheduler:
        async def sync_services(self, _services) -> None:
            return None

    monkeypatch.setattr(supervisor.asyncio, "sleep", _cancel_sleep_after(1))

    loop = supervisor.sync_services_loop(_Scheduler(), interval_seconds=0)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(loop)

    rehalts = [
        record
        for record in caplog.records
        if record.levelno == logging.INFO and "Re-halted" in record.getMessage()
    ]
    assert rehalts, "a re-asserted halt must leave an INFO journal record"


def test_enforcement_runs_before_the_service_sync(monkeypatch) -> None:
    """The re-halt is first in the tick and in its own ``try``: a service
    sync that hangs or fails must never delay or skip it - that ordering is
    the fail-closed property, so pin it with an event sequence."""
    import live_runner.daemon_supervisor as supervisor

    order: list[str] = []

    def _enforce() -> list[dict]:
        order.append("enforce")
        return []

    class _Scheduler:
        async def sync_services(self, _services) -> None:
            order.append("sync")

    monkeypatch.setattr(
        supervisor, "enforce_broker_order_conflict_halts", _enforce
    )
    monkeypatch.setattr(supervisor, "list_services", lambda **_kwargs: [])
    monkeypatch.setattr(supervisor.asyncio, "sleep", _cancel_sleep_after(1))

    loop = supervisor.sync_services_loop(_Scheduler(), interval_seconds=0)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(loop)

    assert order[:2] == ["enforce", "sync"]


def test_conflict_enforcement_bounds_stay_within_the_tick_budget() -> None:
    """The timeout and the alert threshold are safety bounds, not tuning
    knobs: the enforcement is a couple of SQL statements, so the bound must
    stay far below the tick interval, and the threshold must page on the
    first failures rather than never."""
    import live_runner.daemon_supervisor as supervisor

    # Pinned, not just bounded: the value is the paging contract - 3 ticks is
    # ~3 minutes of failures before the single escalation. Drift to 1 pages
    # on a transient blip; drift to 999 silences a real outage for hours.
    assert supervisor.CONFLICT_ENFORCE_ALERT_THRESHOLD == 3
    # Strictly below the tick interval: at equality an abandoned enforcement
    # thread can still be in flight when the next tick starts a second pass.
    assert (
        0
        < supervisor.CONFLICT_ENFORCE_TIMEOUT_SECONDS
        < supervisor.SERVICE_SYNC_INTERVAL_SECONDS
    )


def test_cancelling_the_loop_during_enforcement_propagates(
    monkeypatch,
) -> None:
    """A shutdown landing while the enforcement ``to_thread`` call is in
    flight must stay a cancellation: ``CancelledError`` propagates out of
    ``_run_conflict_halt_enforcement`` and out of the loop - it is never
    reported as an enforcement failure."""
    import threading

    import live_runner.daemon_supervisor as supervisor

    release = threading.Event()
    started = threading.Event()

    def _hang() -> list[dict]:
        started.set()
        release.wait(30)
        return []

    monkeypatch.setattr(
        supervisor, "enforce_broker_order_conflict_halts", _hang
    )
    # Long enough that the timeout cannot fire first; the cancel is the only
    # thing that ends the wait.
    monkeypatch.setattr(supervisor, "CONFLICT_ENFORCE_TIMEOUT_SECONDS", 30.0)
    monkeypatch.setattr(supervisor, "list_services", lambda **_kwargs: [])

    class _Scheduler:
        async def sync_services(self, _services) -> None:
            return None

    async def _drive() -> None:
        task = asyncio.create_task(
            supervisor.sync_services_loop(_Scheduler(), interval_seconds=0)
        )
        while not started.is_set():
            await asyncio.sleep(0.01)
        task.cancel()
        release.set()
        # If a regression swallowed the cancellation the task would keep
        # looping; bound the await so that fails instead of hanging.
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(asyncio.shield(task), timeout=10)

    asyncio.run(_drive())
