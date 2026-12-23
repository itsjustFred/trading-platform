"""A reconciliation pass that crashes as a whole must page (#304).

While every pass crashes, drift between ledger and broker is not looked for at
all, so silence would read as "no drift".
"""

from __future__ import annotations

import asyncio
import logging

import pytest

from live_runner.broker_reconciliation import (
    BrokerReconciliationManager,
    run_broker_reconciliation_loop,
)

MARKER = "broker_reconciliation_iteration_failed"
# Written out, not imported: a longer gap would leave a loop that keeps crashing
# unnoticed for longer, so changing it must fail here.
ONE_HOUR = 3600.0


@pytest.mark.parametrize("crash_in", ["deployments", "pass"])
def test_a_crashing_pass_pages_once_per_gap_and_keeps_looping(
    caplog, monkeypatch, tmp_path, crash_in
):
    caplog.set_level(logging.WARNING)
    clock = [0.0]
    manager = BrokerReconciliationManager(
        report_path=tmp_path / "report.json", monotonic=lambda: clock[0]
    )
    waits: list[float] = []

    async def wait(interval, *_):
        waits.append(interval)
        if len(waits) == 1:
            clock[0] = ONE_HOUR - 1
        elif len(waits) == 2:
            clock[0] = ONE_HOUR
        else:
            raise asyncio.CancelledError

    monkeypatch.setattr(manager, "wait_for_next_pass", wait)

    def deployments():
        if crash_in == "deployments":
            raise RuntimeError("store unreadable")
        return []

    async def crashing_pass(*_):
        raise RuntimeError("store unreadable")

    monkeypatch.setattr(manager, "reconcile_once", crashing_pass)

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(run_broker_reconciliation_loop({}, deployments, manager=manager))

    failed = [r for r in caplog.records if "iteration failed" in r.getMessage()]
    assert [r.data.get("alert") for r in failed] == [MARKER, None, MARKER]
    assert {r.levelno for r in failed} == {logging.WARNING}
    assert failed[0].data["error"] == "store unreadable"
