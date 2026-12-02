"""Characterization tests for the cTrader broker-side close scan.

These pin the *current* behaviour of ``CTraderLiveAdapter.reconcile_executions``
- specifically the broker-side position-close reconciliation block that is
being extracted into ``live_runner.reconciliation.ctrader_scan`` - so the move
is provably behaviour-identical.

The adapter binds the asyncio reactor during ``_load_openapi_types``, so each
scenario runs in a ``sandboxed_env`` subprocess (the shared
``FakeCTraderBroker`` transport stands in for the real client). Results are
returned as JSON and asserted here.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Any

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


def _single(work_root: Path, name: str) -> dict[str, Any]:
    return _run(work_root, name)[name]


def _assert_ok(result: dict[str, Any]) -> dict[str, Any]:
    assert result.get("ok") is True, json.dumps(result, indent=2, default=str)[:8000]
    return result


def test_old_close_beyond_seven_days_is_booked(tmp_path: Path) -> None:
    """The scan floor follows the oldest open ledger lot: a close ~10 days old
    is still fetched (windows reach back past the flat 7-day cap) and booked,
    netting the ledger back to zero."""
    result = _assert_ok(_single(tmp_path, "old_close_beyond_seven_days"))
    assert result["recovered"] >= 1
    assert result["ledger"] == 0.0
    assert result["covered"] is True
    assert result["flags"] == []


def test_deal_on_window_boundary_booked_exactly_once(tmp_path: Path) -> None:
    """A close deal stamped exactly on a 7-day window edge is returned by both
    abutting windows but produces exactly one booking (dedupe)."""
    result = _assert_ok(_single(tmp_path, "boundary_deal"))
    assert result["recovered"] >= 1
    assert result["ledger"] == 0.0
    assert result["windows_hit"], "boundary timestamp fell outside every window"
    assert result["flags"] == []
    # The deal list is queried through ``now`` and the cursor claims coverage
    # through the same instant: an off-by-one on either side shows up here.
    assert max(w[1] for w in result["windows"]) == result["frozen_now_ms"]
    assert result["state"]["top_ms"] == result["frozen_now_ms"]


def test_cursor_resume_after_restart(tmp_path: Path) -> None:
    """When every deal-list read fails, the cursor persists the uncovered
    ranges; a fresh adapter instance (restart) picks them up and books the
    close."""
    result = _assert_ok(_single(tmp_path, "cursor_resume_after_restart"))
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


def test_rejected_order_makes_parent_ambiguous(tmp_path: Path) -> None:
    """Characterization of the #538 bug: a REJECTED order on the position
    still counts as an opening-order candidate (status is never checked).

    The rejected order carries a SECOND persisted signal's ``clientOrderId``,
    so today the position resolves two distinct parent signals: the close is
    flagged ``ambiguous_parent`` and not booked (``recovered == 1`` is the
    entry fill alone, ``ledger == 1.0`` the unoffset entry). Once order
    status is checked the close books to the real opener - update this test
    then."""
    result = _assert_ok(_single(tmp_path, "order_rejected_opener"))
    assert result["recovered"] == 1
    assert result["executions"] == 1
    assert result["ledger"] == 1.0
    assert "ambiguous_parent" in result["flags"], json.dumps(result, indent=2, default=str)


def test_redelivered_close_is_skipped(tmp_path: Path) -> None:
    """Re-running reconcile over the same deal list does not double-book: the
    dedupe key check short-circuits and recovered drops to zero."""
    result = _assert_ok(_single(tmp_path, "redelivered_close_skipped"))
    assert result["first"] >= 1
    assert result["second"] == 0
    assert result["execs_after_first"] == result["execs_after_second"]
    assert result["ledger"] == 0.0


def test_unattributable_close_is_flagged(tmp_path: Path) -> None:
    """A close whose position names no opening order of ours is flagged with
    the ``no_opening_order`` cause and books nothing."""
    result = _assert_ok(_single(tmp_path, "unattributable_close_flagged"))
    assert result["recovered"] == 0
    assert result["ledger"] == 0.0
    causes = [f["cause"] for f in result["flags"]]
    assert "no_opening_order" in causes


def test_empty_deal_page_advances_cursor(tmp_path: Path) -> None:
    """An empty deal-list page still advances the persisted scan cursor to the
    covered top and flags nothing."""
    result = _assert_ok(_single(tmp_path, "empty_page"))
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
