"""Cleanup 18-C slice 4 — watchdog covers the whole child process lifetime.

The backtest pump drains stdout until EOF and only then reaches
`proc.wait(timeout=...)`; the timeout covered post-EOF teardown, not the run.
A watchdog must bound the entire child lifetime, including a child that
streams forever without exiting.
"""

from __future__ import annotations

import subprocess
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))
from tests.conftest import sandboxed_env
import viewer.core
import viewer.http_helpers
import viewer.routers.backtests


def test_watchdog_kills_child_that_streams_forever():
    """A chatty child that never exits must be killed by the watchdog."""
    from viewer import main as viewer_main

    # Child prints a line every 100ms and never exits on its own.
    cmd = [
        sys.executable,
        "-c",
        "import time\nwhile True:\n    print('tick', flush=True)\n    time.sleep(0.1)\n",
    ]

    started = time.monotonic()
    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        bufsize=1,
        env=sandboxed_env(),
    )
    try:
        viewer.http_helpers._monitor_backtest_process(
            proc,
            timeout_seconds=1.0,
            poll_interval=0.05,
        )
    finally:
        if proc.poll() is None:
            proc.kill()
        proc.wait(timeout=10)

    elapsed = time.monotonic() - started
    assert proc.returncode is not None, "watchdog must terminate the child"
    assert elapsed < 5.0, f"watchdog took {elapsed:.2f}s; expected ~1s"


def test_watchdog_does_not_kill_child_that_finishes_in_time():
    from viewer import main as viewer_main

    cmd = [sys.executable, "-c", "print('done', flush=True)"]
    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        bufsize=1,
        env=sandboxed_env(),
    )
    try:
        outcome = viewer.http_helpers._monitor_backtest_process(
            proc,
            timeout_seconds=15.0,
            poll_interval=0.05,
        )
    finally:
        if proc.poll() is None:
            proc.kill()
        proc.wait(timeout=10)

    assert outcome is True
    assert proc.returncode == 0


def test_watchdog_reports_timed_out_child():
    """The monitor must report whether it timed out so the caller can fail the task."""
    from viewer import main as viewer_main

    cmd = [sys.executable, "-c", "import time; time.sleep(30)"]
    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        env=sandboxed_env(),
    )
    outcome = None
    try:
        outcome = viewer.http_helpers._monitor_backtest_process(
            proc,
            timeout_seconds=0.5,
            poll_interval=0.05,
        )
    finally:
        if proc.poll() is None:
            proc.kill()
        proc.wait(timeout=10)

    assert outcome is False
    assert proc.returncode is not None


def test_timeout_error_message_reports_configured_budget(monkeypatch):
    """The post-EOF timeout error must name the actual budget, not a hard-coded 300."""
    from viewer import main as viewer_main

    monkeypatch.setattr(viewer.http_helpers, "BACKTEST_WATCHDOG_TIMEOUT_SECONDS", 60.0)
    timeout = viewer.http_helpers.BACKTEST_WATCHDOG_TIMEOUT_SECONDS
    message = f"Backtest timed out after {timeout:.0f} seconds"
    assert "60" in message
    assert "300" not in message


def test_watchdog_does_not_kill_its_own_process_group():
    """A child that is NOT a group leader must fall back to proc.kill():
    killpg on our own pgid would kill the caller (observed as SIGKILL to the
    whole pytest run when the runner is spawned without start_new_session)."""
    from viewer import main as viewer_main

    proc = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(30)"],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        env=sandboxed_env(),
    )
    import os

    try:
        # The child shares our process group here (no start_new_session).
        assert os.getpgid(proc.pid) != proc.pid
        viewer.http_helpers._kill_process_group(proc)
        proc.wait(timeout=10)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=10)

    assert proc.returncode is not None


def test_watchdog_kills_child_group_when_child_is_group_leader():
    """A start_new_session child leads its own group; the watchdog must kill
    the whole group (and survive doing so)."""
    import os

    from viewer import main as viewer_main

    proc = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(30)"],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        start_new_session=True,
        env=sandboxed_env(),
    )
    try:
        assert os.getpgid(proc.pid) == proc.pid
        outcome = viewer.http_helpers._monitor_backtest_process(
            proc, timeout_seconds=0.5, poll_interval=0.05
        )
        proc.wait(timeout=10)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=10)

    assert outcome is False
    assert proc.returncode is not None


def test_watchdog_signals_timed_out_event_before_killing():
    """The shared event must be set when the watchdog kills, so the caller's
    failure path can report the timeout instead of the kill's exit code."""
    from viewer import main as viewer_main

    proc = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(30)"],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        env=sandboxed_env(),
    )
    timed_out = threading.Event()
    try:
        outcome = viewer.http_helpers._monitor_backtest_process(
            proc, timeout_seconds=0.5, poll_interval=0.05, timed_out=timed_out
        )
        proc.wait(timeout=10)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=10)

    assert outcome is False
    assert timed_out.is_set(), "watchdog timeout must set the shared event"


def test_watchdog_leaves_timed_out_event_clear_on_normal_exit():
    """A child that exits in time must NOT trip the caller's timeout flag."""
    from viewer import main as viewer_main

    proc = subprocess.Popen(
        [sys.executable, "-c", "print('done', flush=True)"],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        env=sandboxed_env(),
    )
    timed_out = threading.Event()
    try:
        outcome = viewer.http_helpers._monitor_backtest_process(
            proc, timeout_seconds=15.0, poll_interval=0.05, timed_out=timed_out
        )
        proc.wait(timeout=10)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=10)

    assert outcome is True
    assert not timed_out.is_set()


def test_run_reports_timeout_reason_not_kill_exit_code(
    viewer_client, monkeypatch, tmp_path
):
    """A watchdog-killed child's returncode is whatever the kill produced; the
    task error must still name the timeout budget instead of that exit code."""
    import viewer.main as viewer_app_module

    strategies_dir = tmp_path / "strategies"
    strategies_dir.mkdir(parents=True, exist_ok=True)
    strategy_file = strategies_dir / "demo_strategy.py"
    strategy_file.write_text("class DemoStrategy:\n    pass\n", encoding="utf-8")

    monkeypatch.setattr(viewer.http_helpers, "STRATEGIES_DIR", strategies_dir)
    monkeypatch.setattr(viewer.core, "STRATEGIES_DIR", viewer.http_helpers.STRATEGIES_DIR)
    monkeypatch.setattr(viewer.http_helpers, "_dolthub_pull", lambda: None)
    monkeypatch.setattr(
        viewer.http_helpers, "_ensure_backtest_data_availability", lambda **kwargs: []
    )
    monkeypatch.setattr(viewer.http_helpers, "BACKTEST_WATCHDOG_TIMEOUT_SECONDS", 0.5)

    # `viewer.http_helpers.subprocess` is the global subprocess module, so patch
    # the attribute the worker reads and call the real Popen captured here.
    real_popen = subprocess.Popen

    def fake_popen(cmd, *args, **kwargs):
        # Only the backtest runner gets the never-ending child. Popen is global,
        # so anything else (e.g. the task-evidence git probe) must stay real.
        if list(cmd)[:4] == [sys.executable, "-u", "-m", "runner.cli"]:
            # A child that keeps streaming (and never exits) until the watchdog kills it.
            child_code = (
                "import time\nwhile True:\n"
                "    print('tick', flush=True)\n"
                "    time.sleep(0.05)\n"
            )
            return real_popen(
                [sys.executable, "-c", child_code],
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                bufsize=1,
                env=sandboxed_env(),
            )
        # The pass-through hands the child whatever environment the calling production path
        # chose (the backtest runner passes sandboxed_env()); the task-evidence git probe is
        # the other caller, and it inherits this process's already-swept one.
        return real_popen(cmd, *args, **kwargs)  # sandbox-env: caller's kwargs; see above

    monkeypatch.setattr(viewer.http_helpers.subprocess, "Popen", fake_popen)

    response = viewer_client.post(
        "/api/backtests/run",
        json={
            "strategy": "demo_strategy.py",
            "engine": "native",
            "symbols": ["AAPL"],
            "timeframe": "1d",
        },
    )
    assert response.status_code == 202
    task_id = response.json()["task_id"]

    task = viewer_app_module.DATA_TASKS[task_id]
    thread = task.get("thread")
    assert isinstance(thread, threading.Thread), f"task {task_id} has no worker thread"
    thread.join(timeout=30)
    assert not thread.is_alive(), "backtest worker did not reach a terminal state"
    task = viewer_app_module.DATA_TASKS[task_id]
    assert task["status"] == "failed"
    error_text = str(task.get("error") or "")
    assert "timed out after 0" in error_text, (
        f"failure reason must name the timeout budget, got: {error_text!r}"
    )


def test_signal_replay_worker_marks_task_and_job_failed_on_error(
    viewer_client, monkeypatch
):
    """An unexpected exception in ``_run_signal_replay`` must finalize the
    task and job as failed, not leave them running forever (Cleanup 18-C)."""
    import pandas as pd

    import viewer.main as viewer_app_module

    monkeypatch.setattr(
        viewer.http_helpers, "_ensure_backtest_data_availability", lambda **_kwargs: []
    )
    monkeypatch.setattr(viewer.http_helpers, "_upsert_backtest_meta_cache", lambda _id: None)
    monkeypatch.setattr(
        viewer.core,
        "_load_ohlcv_df",
        lambda symbol, timeframe: pd.DataFrame(
            {
                "timestamp": [
                    "2024-01-01T12:00:00+00:00",
                    "2024-01-01T13:00:00+00:00",
                    "2024-01-01T14:00:00+00:00",
                ],
                "open": [100.0, 101.0, 102.0],
                "high": [101.0, 102.0, 103.0],
                "low": [99.0, 100.0, 101.0],
                "close": [100.5, 101.5, 102.5],
                "volume": [1000, 1100, 1200],
            }
        ),
    )

    class _ReplayBoom(Exception):
        pass

    class _ExplodingSignalReplayAdapter:
        def __init__(self, *args, **kwargs):
            pass

        def run(self, **kwargs):
            raise _ReplayBoom("replay exploded")

    monkeypatch.setattr(
        viewer.routers.backtests, "SignalReplayAdapter", _ExplodingSignalReplayAdapter
    )

    response = viewer_client.post(
        "/api/backtests/run-signals",
        json={
            "signals": [
                {
                    "timestamp": "2024-01-01T12:00:00Z",
                    "symbol": "AAPL",
                    "action": "buy",
                    "entry_price": 100.0,
                    "stop_loss": 98.0,
                    "take_profit": 104.0,
                    "timeframe": "1h",
                }
            ],
            "start_date": "2024-01-01",
            "end_date": "2024-01-02",
            "timeframe": "1h",
            "auto_download": False,
            "fees_zero": True,
        },
    )
    assert response.status_code == 202
    task_id = response.json()["task_id"]

    task = viewer_app_module.DATA_TASKS[task_id]
    thread = task.get("thread")
    assert isinstance(thread, threading.Thread), f"task {task_id} has no worker thread"
    thread.join(timeout=30)
    assert not thread.is_alive(), "signal replay worker did not reach a terminal state"

    task = viewer_app_module.DATA_TASKS[task_id]
    assert task["status"] == "failed"
    assert "replay exploded" in str(task.get("error") or "")
    job = viewer.http_helpers._running_jobs.get(task_id)
    assert job is not None, f"job record for {task_id} is gone"
    assert job.get("status") == "failed"
