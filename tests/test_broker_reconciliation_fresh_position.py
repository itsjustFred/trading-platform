"""A seconds-old broker position is re-checked before it pages (#662).

The pass can see a new position before its fill is booked. The page for that
``position_without_ledger_lot`` is held for about a minute from the broker's
open time; everything else, the entry halt included, behaves as before. Both
clocks are injected, so nothing here sleeps.
"""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from live_runner.broker_reconciliation import (
    FRESH_POSITION_CLOCK_SKEW_SECONDS,
    FRESH_POSITION_GRACE_SECONDS,
    BrokerReconciliationManager,
    run_broker_reconciliation_loop,
)
from live_runner.control_state import set_live_deployment_entries_halt
from tests.test_broker_reconciliation import (
    ACCOUNT_ID,
    DEPLOYMENT_ID,
    FakeHedgedAdapter,
    _deployment,
    _entry_signal,
    _seed_db,
)

PAGE_ALERT = "broker_reconciliation_position_mismatch"
START = datetime(2026, 1, 5, 13, 31, 16, tzinfo=timezone.utc)


class Clock:
    """Wall and monotonic time that only move when a test moves them."""

    def __init__(self) -> None:
        self.elapsed = 0.0
        self.wall_step = 0.0

    def wall(self) -> datetime:
        return START + timedelta(seconds=self.elapsed + self.wall_step)

    def monotonic(self) -> float:
        return 1000.0 + self.elapsed

    def open_ms(self, *, age: float) -> int:
        """The broker open time of a position that is ``age`` seconds old now."""
        return int((self.wall() - timedelta(seconds=age)).timestamp() * 1000)

    async def sleep(self, seconds: float) -> None:
        self.elapsed += seconds


class Harness:
    def __init__(self, tmp_path: Path, adapter: FakeHedgedAdapter) -> None:
        self.clock = Clock()
        self.adapter = adapter
        self.halted: list[str] = []
        self.tmp_path = tmp_path
        self.manager = self.new_manager()

    def new_manager(self) -> BrokerReconciliationManager:
        async def halt(deployment_id: str, detail: dict) -> None:
            self.halted.append(deployment_id)
            set_live_deployment_entries_halt(deployment_id, detail)

        return BrokerReconciliationManager(
            report_path=self.tmp_path / "report.json",
            halt_entries=halt,
            clock=self.clock.wall,
            monotonic=self.clock.monotonic,
            sleep=self.clock.sleep,
        )

    def scheduled_pass(self):
        reports = asyncio.run(
            self.manager.reconcile_once([_deployment()], {ACCOUNT_ID: self.adapter})
        )
        return reports[ACCOUNT_ID]

    def run_recheck(self) -> float:
        """Advance to the one-off follow-up pass and run it; returns the wait."""
        delay = self.manager.next_recheck_delay()
        assert delay is not None
        self.clock.elapsed += delay
        asyncio.run(
            self.manager.recheck_fresh_positions(
                [_deployment()], {ACCOUNT_ID: self.adapter}
            )
        )
        return delay

    def position(self, position_id: int = 101, *, age: float | None, **extra: Any) -> dict:
        row: dict[str, Any] = {
            "symbol": "AAPL",
            "qty": 10.0,
            "position_id": position_id,
            **extra,
        }
        if age is not None:
            row["open_ms"] = self.clock.open_ms(age=age)
        return row


@pytest.fixture
def harness(isolated_db, tmp_path, caplog) -> Harness:
    database, _engine, _data_dir = isolated_db
    _seed_db(database)
    caplog.set_level(logging.INFO)
    return Harness(tmp_path, FakeHedgedAdapter(stops_supported=False))


def _book(position_id: int = 101) -> None:
    _entry_signal(
        DEPLOYMENT_ID, qty=10.0, broker_order_id=f"ord-{position_id}", position_id=position_id
    )


def _pages(caplog) -> list[logging.LogRecord]:
    return [
        record
        for record in caplog.records
        if getattr(record, "data", {}).get("alert") == PAGE_ALERT
    ]


def _paged_positions(record: logging.LogRecord) -> list[tuple[str, int]]:
    return [
        (finding["kind"], finding["detail"]["broker_position_id"])
        for finding in record.data["findings"]
    ]


def test_grace_is_about_one_minute() -> None:
    assert FRESH_POSITION_GRACE_SECONDS == 60.0
    assert 0 < FRESH_POSITION_CLOCK_SKEW_SECONDS <= 10.0


def test_fresh_position_that_gets_booked_never_pages(harness, caplog) -> None:
    harness.adapter.positions = [harness.position(age=1.0)]

    report = harness.scheduled_pass()

    assert _pages(caplog) == []
    # Only the page waits: the served report carries the finding at once.
    assert report.ok is False
    assert [f.kind for f in report.position_findings] == ["position_without_ledger_lot"]
    held = [r for r in caplog.records if "re-checking before paging" in r.getMessage()]
    assert len(held) == 1
    assert held[0].levelno <= logging.WARNING
    assert "alert" not in held[0].data

    _book()
    harness.run_recheck()

    assert _pages(caplog) == []
    assert harness.manager.next_recheck_delay() is None


def test_fresh_position_still_unbooked_pages_once_after_about_a_minute(
    harness, caplog
) -> None:
    harness.adapter.positions = [harness.position(age=1.0)]
    harness.scheduled_pass()

    delay = harness.run_recheck()

    assert 55.0 <= delay <= 62.0
    # 59 s of the grace are left; the follow-up lands after them, not on the edge.
    assert delay > FRESH_POSITION_GRACE_SECONDS - 1.0
    (page,) = _pages(caplog)
    assert page.levelno == logging.ERROR
    assert _paged_positions(page) == [("position_without_ledger_lot", 101)]
    assert harness.manager.next_recheck_delay() is None

    # The next regular pass sees the set it already paged.
    harness.clock.elapsed = 300.0
    harness.scheduled_pass()
    assert len(_pages(caplog)) == 1


@pytest.mark.parametrize("age", [FRESH_POSITION_GRACE_SECONDS, 3600.0])
def test_old_position_pages_at_once(harness, caplog, age) -> None:
    harness.adapter.positions = [harness.position(age=age)]

    harness.scheduled_pass()

    assert len(_pages(caplog)) == 1
    assert harness.manager.next_recheck_delay() is None


@pytest.mark.parametrize(
    "open_ms", ["missing", None, "soon", float("nan"), float("inf"), True, 0, -1]
)
def test_unusable_open_time_pages_at_once(harness, caplog, open_ms) -> None:
    extra = {} if open_ms == "missing" else {"open_ms": open_ms}
    harness.adapter.positions = [harness.position(age=None, **extra)]

    harness.scheduled_pass()

    assert len(_pages(caplog)) == 1
    assert harness.manager.next_recheck_delay() is None


@pytest.mark.parametrize(
    ("ahead", "pages"),
    [(FRESH_POSITION_CLOCK_SKEW_SECONDS - 1.0, 0), (FRESH_POSITION_CLOCK_SKEW_SECONDS + 1.0, 1)],
)
def test_future_open_time_is_fresh_only_within_the_clock_skew(
    harness, caplog, ahead, pages
) -> None:
    harness.adapter.positions = [harness.position(age=-ahead)]

    harness.scheduled_pass()

    assert len(_pages(caplog)) == pages
    if not pages:
        assert harness.run_recheck() <= FRESH_POSITION_GRACE_SECONDS + 2.0
        assert len(_pages(caplog)) == 1


def test_position_row_without_an_id_is_not_held(harness, caplog) -> None:
    row = harness.position(age=1.0)
    del row["position_id"]
    harness.adapter.positions = [row]

    harness.scheduled_pass()

    assert len(_pages(caplog)) == 1


def test_other_findings_page_at_once_and_the_held_one_joins_later(
    harness, caplog
) -> None:
    _entry_signal(DEPLOYMENT_ID, qty=10.0, broker_order_id="ord-a", position_id=999)
    harness.adapter.positions = [harness.position(age=1.0)]

    harness.scheduled_pass()

    (first,) = _pages(caplog)
    assert _paged_positions(first) == [("position_lot_missing", 999)]

    delay = harness.run_recheck()

    assert delay <= 62.0
    _first, second = _pages(caplog)
    assert _paged_positions(second) == [
        ("position_lot_missing", 999),
        ("position_without_ledger_lot", 101),
    ]


@pytest.mark.parametrize(("opened_after", "read_seconds"), [(0.5, 0.0), (2.0, 3.0)])
def test_a_second_position_that_ripens_during_the_follow_up_pages(
    harness, caplog, monkeypatch, opened_after, read_seconds
) -> None:
    """The follow-up for a booked position must not swallow its neighbour's page."""
    harness.adapter.positions = [
        harness.position(101, age=3.0),
        harness.position(102, age=3.0 - opened_after),
    ]
    harness.scheduled_pass()
    _book(101)
    read = harness.adapter.get_positions

    async def slow_read() -> list[dict]:
        await harness.clock.sleep(read_seconds)
        return await read()

    monkeypatch.setattr(harness.adapter, "get_positions", slow_read)

    harness.run_recheck()
    if harness.manager.next_recheck_delay() is not None:
        harness.run_recheck()

    (page,) = _pages(caplog)
    assert _paged_positions(page) == [("position_without_ledger_lot", 102)]
    assert harness.clock.elapsed <= 65.0


def test_follow_up_that_reads_the_position_without_its_id_pages(harness, caplog) -> None:
    """An anonymous row is no proof that the held position was booked or closed."""
    harness.adapter.positions = [harness.position(age=1.0)]
    harness.scheduled_pass()
    harness.adapter.positions = [harness.position(None, age=1.0)]

    harness.run_recheck()

    assert len(_pages(caplog)) == 1


def test_follow_up_does_not_repeat_the_page_of_an_older_position(harness, caplog) -> None:
    harness.adapter.positions = [
        harness.position(101, age=3600.0),
        harness.position(102, age=1.0),
    ]
    harness.scheduled_pass()
    assert len(_pages(caplog)) == 1
    _book(102)

    harness.run_recheck()

    assert len(_pages(caplog)) == 1


def test_follow_up_waits_for_the_page_window(harness, caplog) -> None:
    """A page just went out for another finding and the held position matures
    inside the per-account page window: the follow-up moves to the window edge
    rather than owing the page to the next regular pass."""
    _entry_signal(DEPLOYMENT_ID, qty=10.0, broker_order_id="ord-a", position_id=999)
    harness.adapter.positions = [harness.position(age=40.0)]
    harness.scheduled_pass()

    delay = harness.run_recheck()

    assert 60.0 <= delay <= 62.0
    assert len(_pages(caplog)) == 2


def test_the_grace_does_not_restart_on_later_passes(harness, caplog) -> None:
    harness.adapter.positions = [harness.position(age=1.0)]
    harness.scheduled_pass()

    # Regular passes before the follow-up is due (a 30 s interval) keep the
    # original deadline, and a wall clock stepping back cannot keep the
    # position fresh for them.
    harness.clock.elapsed = 30.0
    harness.clock.wall_step = -30.0
    harness.scheduled_pass()
    assert _pages(caplog) == []
    assert harness.manager.next_recheck_delay() <= 32.0

    harness.clock.elapsed = 61.5
    harness.clock.wall_step = -61.5
    harness.scheduled_pass()
    assert len(_pages(caplog)) == 1
    assert harness.manager.next_recheck_delay() is None


def test_a_daemon_restart_does_not_extend_the_grace(harness, caplog) -> None:
    harness.adapter.positions = [harness.position(age=1.0)]
    harness.scheduled_pass()

    harness.clock.elapsed = 50.0
    harness.manager = harness.new_manager()
    harness.scheduled_pass()

    assert _pages(caplog) == []
    assert harness.run_recheck() <= 12.0
    assert len(_pages(caplog)) == 1


@pytest.mark.parametrize("broken", ["positions_error", "account_type", "no_adapter"])
def test_follow_up_that_cannot_verify_pages_the_held_finding(
    harness, caplog, broken
) -> None:
    harness.adapter.positions = [harness.position(age=1.0)]
    harness.scheduled_pass()

    if broken == "positions_error":
        harness.adapter.positions_error = RuntimeError("broker down")
    elif broken == "account_type":
        harness.adapter._account_type = None
    delay = harness.manager.next_recheck_delay()
    harness.clock.elapsed += delay
    adapters = {} if broken == "no_adapter" else {ACCOUNT_ID: harness.adapter}
    asyncio.run(harness.manager.recheck_fresh_positions([_deployment()], adapters))

    (page,) = _pages(caplog)
    assert ("position_without_ledger_lot", 101) in [
        (f["kind"], f["detail"].get("broker_position_id")) for f in page.data["findings"]
    ]
    assert harness.manager.next_recheck_delay() is None


def test_a_held_position_that_closed_is_forgotten_on_an_unverified_book(harness, caplog) -> None:
    """A follow-up that ran to its end answers for the held position, also when it could
    check none of the account's lots and the book reads as unverified (#631)."""
    _entry_signal(DEPLOYMENT_ID, qty=10.0, broker_order_id="ord-old", position_id=None)
    old = harness.position(101, age=600.0)
    harness.adapter.positions = [old, harness.position(102, age=1.0, qty=7.0)]
    report = harness.scheduled_pass()
    assert report.position_check_verified is False
    assert harness.manager.next_recheck_delay() is not None

    harness.adapter.positions = [old]
    caplog.clear()
    harness.run_recheck()

    logged = [
        finding["detail"].get("broker_position_id")
        for record in caplog.records
        for finding in getattr(record, "data", {}).get("findings", [])
    ]
    assert 101 in logged
    assert 102 not in logged


def test_follow_up_leaves_the_streak_and_the_entry_halt_alone(harness) -> None:
    """The fresh position is also net drift. The net floor counts it exactly as
    before: one streak step per regular pass, a halt on the second, and the
    follow-up neither advances nor releases it."""
    harness.adapter.positions = [harness.position(age=1.0)]

    first = harness.scheduled_pass()
    assert first.consecutive_mismatches == 1
    harness.run_recheck()
    assert harness.halted == []
    assert harness.manager._streaks[ACCOUNT_ID] == 1

    harness.clock.elapsed = 300.0
    second = harness.scheduled_pass()
    assert second.consecutive_mismatches == 2
    assert harness.halted == [DEPLOYMENT_ID]


def test_a_disabled_account_drops_its_held_position(harness, caplog) -> None:
    harness.adapter.positions = [harness.position(age=1.0)]
    harness.scheduled_pass()

    disabled = _deployment(settings={"broker_reconciliation_enabled": "false"})
    asyncio.run(
        harness.manager.reconcile_once([disabled], {ACCOUNT_ID: harness.adapter})
    )

    assert harness.manager.next_recheck_delay() is None
    assert _pages(caplog) == []


def test_loop_runs_one_follow_up_and_keeps_the_regular_schedule(
    harness, caplog
) -> None:
    harness.adapter.positions = [harness.position(age=1.0)]
    waits: list[float] = []
    pages_after_wait: list[int] = []

    async def sleep(seconds: float) -> None:
        waits.append(seconds)
        pages_after_wait.append(len(_pages(caplog)))
        if len(waits) == 3:
            raise asyncio.CancelledError
        harness.clock.elapsed += seconds

    harness.manager._sleep = sleep
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(
            run_broker_reconciliation_loop(
                {ACCOUNT_ID: harness.adapter},
                lambda: [_deployment()],
                manager=harness.manager,
            )
        )

    follow_up, rest, next_interval = waits
    assert 55.0 <= follow_up <= 62.0
    assert follow_up + rest == pytest.approx(300.0)
    assert next_interval == pytest.approx(300.0)
    assert pages_after_wait == [0, 1, 1]
