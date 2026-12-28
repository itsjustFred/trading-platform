"""Characterization tests for the cTrader broker-side close scan.

These pin the *current* behaviour of ``CTraderLiveAdapter.reconcile_executions``
- specifically the broker-side position-close reconciliation block that is
being extracted into ``live_runner.reconciliation.ctrader_scan`` - so the move
is provably behaviour-identical.

The adapter binds the asyncio reactor during ``_load_openapi_types``, so the
scenarios run in a ``sandboxed_env`` subprocess (the shared
``FakeCTraderBroker`` transport stands in for the real client). One module-scoped
child imports the adapter once and runs every scenario in its own fork
(``scenario_payloads``), each with its own directory and throwaway SQLite ledger.
Results are returned as JSON and asserted here.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from tests.conftest import sandboxed_env

REPO_ROOT = Path(__file__).resolve().parents[2]


def _run(work_root: Path, *scenario_names: str) -> dict[str, Any]:
    env = sandboxed_env(PYTHONPATH=str(REPO_ROOT))
    cmd = [
        sys.executable,
        # ``-P`` keeps the script's own directory (tests/fakes, home of the
        # ``ctrader`` fake) off sys.path so ``import ctrader`` still resolves
        # the real open-api package; the repo root comes from PYTHONPATH.
        "-P",
        str(REPO_ROOT / "tests" / "fakes" / "ctrader_reconcile_harness.py"),
        str(work_root),
        *scenario_names,
    ]
    proc = subprocess.run(  # noqa: S603 - fixed argv, no shell
        cmd,
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=300,
    )
    assert proc.returncode == 0, f"harness failed:\nstdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
    payload = json.loads(proc.stdout.strip().splitlines()[-1])
    return payload


@pytest.fixture(scope="module")
def scenario_payloads(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Any]:
    """Every scenario's payload, from one harness child.

    The child forks once per scenario after its imports, so scenarios share
    neither files nor process state. A child that dies fails this fixture, so
    every test reports its stderr rather than hanging or silently skipping.
    """
    work_root = tmp_path_factory.mktemp("ctrader_reconcile")
    payloads = _run(work_root)
    assert payloads, "the harness returned no scenario payloads"
    return payloads


def _single(payloads: dict[str, Any], name: str) -> dict[str, Any]:
    return payloads[name]


def _assert_ok(result: dict[str, Any]) -> dict[str, Any]:
    assert result.get("ok") is True, json.dumps(result, indent=2, default=str)[:8000]
    return result


def test_no_two_scenarios_share_a_process(scenario_payloads: dict[str, Any]) -> None:
    """State one scenario leaves behind (database globals, daemon runtime, a
    reactor on a closed loop) must not be able to make another one pass."""
    pids = [payload["pid"] for payload in scenario_payloads.values()]
    assert len(pids) > 1
    assert len(set(pids)) == len(pids)


def test_old_close_beyond_seven_days_is_booked(scenario_payloads: dict[str, Any]) -> None:
    """The scan floor follows the oldest open ledger lot: a close ~10 days old
    is still fetched (windows reach back past the flat 7-day cap) and booked,
    netting the ledger back to zero."""
    result = _assert_ok(_single(scenario_payloads, "old_close_beyond_seven_days"))
    assert result["recovered"] >= 1
    assert result["ledger"] == 0.0
    assert result["covered"] is True
    assert result["flags"] == []


def test_deal_on_window_boundary_booked_exactly_once(scenario_payloads: dict[str, Any]) -> None:
    """A close deal stamped exactly on a 7-day window edge is returned by both
    abutting windows but produces exactly one booking (dedupe)."""
    result = _assert_ok(_single(scenario_payloads, "boundary_deal"))
    assert result["recovered"] >= 1
    assert result["ledger"] == 0.0
    assert result["windows_hit"], "boundary timestamp fell outside every window"
    assert result["flags"] == []
    # The deal list is queried through ``now`` and the cursor claims coverage
    # through the same instant: an off-by-one on either side shows up here.
    assert max(w[1] for w in result["windows"]) == result["frozen_now_ms"]
    assert result["state"]["top_ms"] == result["frozen_now_ms"]


def test_cursor_resume_after_restart(scenario_payloads: dict[str, Any]) -> None:
    """When every deal-list read fails, the cursor persists the uncovered
    ranges; a fresh adapter instance (restart) picks them up and books the
    close."""
    result = _assert_ok(_single(scenario_payloads, "cursor_resume_after_restart"))
    # Pass 1 books the entry fill via the per-signal pass but the close scan
    # fails every window, leaving the ledger open and the cursor pending.
    assert result["recovered1"] >= 0
    assert result["ledger_after_pass1"] == 1.0
    assert result["pending1"], "failed pass left no pending ranges"
    assert result["top_ms1"] == result["pass1_now_ms"]
    assert result["recovered2"] >= 1
    assert result["top_ms2"] == result["pass2_now_ms"]
    assert result["ledger"] == 0.0
    assert result["flags"] == []


def test_rejected_order_is_not_a_parent_candidate(scenario_payloads: dict[str, Any]) -> None:
    """#538: a REJECTED order on the position must not count as an
    opening-order candidate.

    The rejected order carries a SECOND persisted signal's ``clientOrderId``;
    skipped, the position resolves exactly one parent - the real FILLED
    opener - so the close books to it (``recovered == 2`` is entry fill plus
    close, ``ledger == 0.0`` the fully offset book, no flags). Before the
    fix the rejected order produced two distinct parents, the close was
    flagged ``ambiguous_parent`` and not booked (``recovered == 1``,
    ``ledger == 1.0``)."""
    result = _assert_ok(_single(scenario_payloads, "order_rejected_opener"))
    assert result["recovered"] == 2
    assert result["executions"] == 2
    assert result["ledger"] == 0.0
    assert result["flags"] == []
    # The close must be attributed to the REAL opener's signal, pinned via
    # the spy on ``_resolve_position_parent_signal`` - not merely "some"
    # booking.
    parent_results = [
        call["result"] for call in result["calls"] if call["fn"] == "parent"
    ]
    assert parent_results, "parent resolution was never invoked"
    assert all(
        resolved == [result["signal_id"], "ok"] for resolved in parent_results
    ), json.dumps(result["calls"], indent=2, default=str)


def _assert_only_opener_flagged_no_opening_order(result: dict[str, Any]) -> None:
    assert result["ok"] is True, json.dumps(result, indent=2, default=str)[:8000]
    assert result["recovered"] == 0
    assert result["executions"] == 0
    assert result["ledger"] == 0.0
    causes = [f["cause"] for f in result["flags"]]
    assert "no_opening_order" in causes, json.dumps(result, indent=2, default=str)
    # The skipped order must not even reach candidacy: parent resolution
    # reports no opening order at all.
    parent_results = [c["result"] for c in result["parent_calls"]]
    assert parent_results, "parent resolution was never invoked"
    assert all(
        resolved == [None, "no_opening_order"] for resolved in parent_results
    ), json.dumps(result["parent_calls"], indent=2, default=str)


def _assert_parent_resolved_to(result: dict[str, Any], signal_id: str) -> None:
    """The injected order still counts as an opener candidate: parent
    resolution returns its signal with ``"ok"``."""
    parent_results = [c["result"] for c in result["parent_calls"]]
    assert parent_results, "parent resolution was never invoked"
    assert all(
        resolved == [signal_id, "ok"] for resolved in parent_results
    ), json.dumps(result["parent_calls"], indent=2, default=str)


def test_rejected_only_opener_is_not_a_parent(scenario_payloads: dict[str, Any]) -> None:
    """#538: when the position's ONLY non-closing order is REJECTED, nothing
    ever opened it for our signal - the close flags ``no_opening_order``
    and books nothing. Before the fix the rejected order counted as the
    opener and the close was attributed to a signal whose order never
    filled (the ledger then refused it: ``record_refused``)."""
    _assert_only_opener_flagged_no_opening_order(
        _single(scenario_payloads, "rejected_only_opener")
    )


def test_expired_only_opener_is_not_a_parent(scenario_payloads: dict[str, Any]) -> None:
    """#538: an EXPIRED order with zero executed volume provably never
    filled, so it is skipped like REJECTED - ``no_opening_order``, nothing
    booked."""
    _assert_only_opener_flagged_no_opening_order(
        _single(scenario_payloads, "expired_only_opener")
    )


def test_cancelled_only_opener_is_not_a_parent(scenario_payloads: dict[str, Any]) -> None:
    """#538: a CANCELLED order with zero executed volume provably never
    filled, so it is skipped like REJECTED - ``no_opening_order``, nothing
    booked."""
    _assert_only_opener_flagged_no_opening_order(
        _single(scenario_payloads, "cancelled_only_opener")
    )


def test_partially_filled_cancelled_opener_still_counts(scenario_payloads: dict[str, Any]) -> None:
    """#538 boundary: a CANCELLED order with ``executedVolume > 0`` DID open
    volume before being cancelled, so it remains a parent candidate - the
    close is still attributed to its signal (the ledger then refuses it
    with ``record_refused`` because that signal has no fills, which is the
    attribution reaching the booking path). Only provably-unfilled orders
    are skipped."""
    result = _assert_ok(_single(scenario_payloads, "cancelled_partial_opener"))
    _assert_parent_resolved_to(result, result["signal_id"])
    causes = [f["cause"] for f in result["flags"]]
    assert "record_refused" in causes, json.dumps(result, indent=2, default=str)
    assert result["recovered"] == 0
    assert result["executions"] == 0
    assert result["ledger"] == 0.0


def _assert_still_candidate_but_unbookable(result: dict[str, Any]) -> None:
    """Shared tail for the stay-candidate scenarios: parent resolution
    returns the injected order's signal, the close reaches the booking
    path and the ledger refuses it (the signal has no fills) - nothing is
    booked and nothing else flags."""
    _assert_parent_resolved_to(result, result["signal_id"])
    causes = [f["cause"] for f in result["flags"]]
    assert "record_refused" in causes, json.dumps(result, indent=2, default=str)
    assert result["recovered"] == 0
    assert result["executions"] == 0
    assert result["ledger"] == 0.0


def test_working_accepted_opener_still_counts(scenario_payloads: dict[str, Any]) -> None:
    """#538 B1: an ACCEPTED (non-terminal) order is never skipped, even at
    zero executedVolume - it may still fill. Dropping the
    ``status not in terminal_statuses`` guard would skip it and turn this
    red."""
    _assert_still_candidate_but_unbookable(
        _assert_ok(_single(scenario_payloads, "accepted_only_opener"))
    )


def test_filled_opener_with_unset_volume_still_counts(scenario_payloads: dict[str, Any]) -> None:
    """#538 B1: a FILLED order whose payload omits ``executedVolume`` (the
    proto2 field reads as 0) is NOT skipped - non-terminal statuses are
    never candidates for the never-filled skip, however the volume field
    happens to serialize."""
    _assert_still_candidate_but_unbookable(
        _assert_ok(_single(scenario_payloads, "filled_zero_volume_opener"))
    )


def test_redelivered_close_is_skipped(scenario_payloads: dict[str, Any]) -> None:
    """Re-running reconcile over the same deal list does not double-book: the
    dedupe key check short-circuits and recovered drops to zero."""
    result = _assert_ok(_single(scenario_payloads, "redelivered_close_skipped"))
    assert result["first"] >= 1
    assert result["second"] == 0
    assert result["execs_after_first"] == result["execs_after_second"]
    assert result["ledger"] == 0.0


def test_unattributable_close_is_flagged(scenario_payloads: dict[str, Any]) -> None:
    """A close whose position names no opening order of ours is flagged with
    the ``no_opening_order`` cause and books nothing."""
    result = _assert_ok(_single(scenario_payloads, "unattributable_close_flagged"))
    assert result["recovered"] == 0
    assert result["ledger"] == 0.0
    causes = [f["cause"] for f in result["flags"]]
    assert "no_opening_order" in causes


def test_empty_deal_page_advances_cursor(scenario_payloads: dict[str, Any]) -> None:
    """An empty deal-list page still advances the persisted scan cursor to the
    covered top and flags nothing."""
    result = _assert_ok(_single(scenario_payloads, "empty_page"))
    assert result["recovered"] == 0
    assert result["executions"] == 0
    assert result["flags"] == []
    state = result["state"]
    assert state.get("top_ms", 0) > 0
    assert state.get("pending") == []
    assert result["windows"], "no deal-list windows were requested"
    # ``time.time`` was frozen for the pass, so the persisted cursor top and
    # the newest deal-list ``toTimestamp`` are both exactly ``frozen_now_ms``:
    # a range end sent one ms short, or a cursor advanced one ms past the
    # scan, fails here.
    assert state["top_ms"] == result["frozen_now_ms"]
    assert max(w[1] for w in result["windows"]) == result["frozen_now_ms"]


def _status_enum() -> Any:
    """The real ``ProtoOAOrderStatus`` enum, loaded the way the adapter
    loads it (first use imports the open-api package)."""
    from tests.fakes import ctrader as fakes_mod
    from tests.fakes.ctrader import _ensure_types

    _ensure_types()
    return fakes_mod._mm.ProtoOAOrderStatus


def _status_int(name: str) -> int:
    return int(getattr(_status_enum(), name))


def _never_filled(order: Any, enum: Any) -> bool:
    """Probe the #538 skip directly: ``enum`` stands in for the adapter's
    ``_ProtoOAOrderStatus`` (``None`` = the proto classes failed to load)."""
    from live_runner.reconciliation.ctrader_scan import CTraderBrokerCloseScan

    values = CTraderBrokerCloseScan._terminal_order_status_values(
        SimpleNamespace(_ProtoOAOrderStatus=enum)
    )
    return CTraderBrokerCloseScan._position_order_never_filled(order, values)


def test_unloadable_status_enum_fails_closed() -> None:
    """#538: ``_ProtoOAOrderStatus`` being ``None`` (proto classes failed to
    load) must keep every order a candidate - the pre-#538 behaviour -
    not skip them all."""
    rejected = SimpleNamespace(
        orderStatus=_status_int("ORDER_STATUS_REJECTED"), executedVolume=0
    )
    assert not _never_filled(rejected, None)


def test_missing_enum_member_fails_closed() -> None:
    """#538: a proto revision that drops a member must fail closed for that
    status only - the surviving names still skip."""

    class _TwoMemberEnum:
        ORDER_STATUS_REJECTED = _status_int("ORDER_STATUS_REJECTED")
        ORDER_STATUS_EXPIRED = _status_int("ORDER_STATUS_EXPIRED")

    cancelled = SimpleNamespace(
        orderStatus=_status_int("ORDER_STATUS_CANCELLED"), executedVolume=0
    )
    rejected = SimpleNamespace(
        orderStatus=_status_int("ORDER_STATUS_REJECTED"), executedVolume=0
    )
    assert not _never_filled(cancelled, _TwoMemberEnum)
    assert _never_filled(rejected, _TwoMemberEnum)


def test_unparseable_order_status_fails_closed() -> None:
    """#538: a status ``int()`` cannot parse keeps the order a candidate
    rather than skipping it."""
    order = SimpleNamespace(orderStatus="garbage", executedVolume=0)
    assert not _never_filled(order, _status_enum())


def test_unparseable_executed_volume_fails_closed() -> None:
    """#538: a volume ``int()`` cannot parse keeps the order a candidate
    rather than skipping it."""
    order = SimpleNamespace(
        orderStatus=_status_int("ORDER_STATUS_REJECTED"), executedVolume="garbage"
    )
    assert not _never_filled(order, _status_enum())


def test_scoped_stop_soak_shared_hedged_account(scenario_payloads: dict[str, Any]) -> None:
    """#422/#573 end-to-end on the soak shape: deployments A and B on the
    SAME symbol of one hedged account, a real ``CTraderLiveAdapter`` on the
    fake transport and real signal rows for both.

    Stopping A must name only A's own broker objects: exactly one
    ``ClosePositionReq`` for A's position id, exactly one ``CancelOrderReq``
    for A's working LIMIT, B's position and LIMIT untouched, and the manual
    position (no opening orders) blocking the stamp.
    """
    result = _assert_ok(_single(scenario_payloads, "scoped_stop_soak"))
    assert result["close_ids"] == [500001]
    assert result["cancel_ids"] == [910001]
    # A's position flattened; B's position and the manual position remain.
    assert result["positions_after"] == [500002, 500003]
    # A's LIMIT cancelled (status 5 = ORDER_STATUS_CANCELLED); B's still works.
    assert result["order_status"] == {"910001": 5, "920001": 1}
    # The manual position blocks the stamp: nothing enforced, nothing ledgered.
    assert result["stamped"] == []
    assert result["ledger"] == []


def test_scoped_stop_soak_clean_stamps_a(scenario_payloads: dict[str, Any]) -> None:
    """The positive twin: same shared-hedged book minus the manual position,
    so attribution is clean - A's position closes, A's LIMIT cancels, B's
    position and LIMIT are untouched, and A is stamped enforced."""
    result = _assert_ok(_single(scenario_payloads, "scoped_stop_soak_clean"))
    assert result["close_ids"] == [500001]
    assert result["cancel_ids"] == [910001]
    # A's position flattened; only B's remains.
    assert result["positions_after"] == [500002]
    assert result["order_status"] == {"910001": 5, "920001": 1}
    assert result["stamped"] == ["11111111-1111-1111-1111-111111111111"]
    assert result["ledger"] == ["11111111-1111-1111-1111-111111111111"]
