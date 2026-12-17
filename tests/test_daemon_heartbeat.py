"""The daemon heartbeat and its staleness checker (#304).

A dead or hung daemon cannot page about itself, so the daemon touches a file from
its event loop (``shared/heartbeat.py``) and a systemd timer runs
``scripts/ops/check_daemon_heartbeat.py``. Pinned here: the atomic writer, the
write loop's survival of a failing disk, that the daemon really starts it, and the
checker's once-per-episode paging with recovery. The sink backend is injected; no
test reaches the network.
"""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
from typing import Any

import pytest

from scripts.ops import check_daemon_heartbeat as checker
from shared import heartbeat

NOW = 1_800_000_000.0


class _Backend:
    def __init__(self, *, fail: bool = False) -> None:
        self.sent: list[dict[str, Any]] = []
        self.fail = fail

    def send(self, alert: Any) -> None:
        if self.fail:
            raise RuntimeError("webhook down")
        self.sent.append(dict(alert))


def _beat(path: Path, *, age: float) -> None:
    """A heartbeat file whose mtime is ``age`` seconds before ``NOW``."""
    heartbeat.write_heartbeat(path, now=NOW - age)
    os.utime(path, (NOW - age, NOW - age))


@pytest.fixture
def env(tmp_path: Path) -> dict[str, str]:
    return {
        heartbeat.HEARTBEAT_PATH_ENV: str(tmp_path / "beat"),
        heartbeat.HEARTBEAT_STATE_PATH_ENV: str(tmp_path / "state.json"),
        heartbeat.HEARTBEAT_STALE_ENV: "300",
    }


def _check(env: dict[str, str], backend: _Backend, *, now: float = NOW) -> int:
    return checker.main([], env=env, now=now, backend=backend)


# ── the writer ───────────────────────────────────────────────────────────────


def test_write_heartbeat_is_atomic_and_leaves_no_temp_file(tmp_path: Path):
    path = tmp_path / "nested" / "beat"

    heartbeat.write_heartbeat(path, now=123.0)
    heartbeat.write_heartbeat(path, now=456.0)

    assert json.loads(path.read_text()) == {"pid": os.getpid(), "written_at": 456.0}
    assert [p.name for p in path.parent.iterdir()] == ["beat"]


def test_a_failed_replace_leaves_the_previous_beat_and_no_temp_file(tmp_path, monkeypatch):
    path = tmp_path / "beat"
    heartbeat.write_heartbeat(path, now=1.0)

    def boom(*_a: Any, **_k: Any) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(heartbeat.os, "replace", boom)
    with pytest.raises(OSError):
        heartbeat.write_heartbeat(path, now=2.0)

    assert json.loads(path.read_text())["written_at"] == 1.0
    assert [p.name for p in tmp_path.iterdir()] == ["beat"]


def test_path_and_cadence_are_configurable_with_safe_defaults(tmp_path, monkeypatch):
    from shared import constants

    monkeypatch.setattr(constants, "DATA_DIR", tmp_path)
    assert heartbeat.heartbeat_path({}) == tmp_path / "daemon.heartbeat"
    assert heartbeat.heartbeat_state_path({}) == tmp_path / "daemon.heartbeat.alert-state.json"
    assert heartbeat.heartbeat_path({heartbeat.HEARTBEAT_PATH_ENV: "/run/x/beat"}) == Path(
        "/run/x/beat"
    )
    assert heartbeat.heartbeat_interval_seconds({}) == 30.0
    assert heartbeat.heartbeat_stale_seconds({}) == 300.0
    assert heartbeat.heartbeat_stale_seconds({heartbeat.HEARTBEAT_STALE_ENV: "90"}) == 90.0
    # An unusable threshold must not turn the watchdog off or make it page always.
    for bad in ("0", "-5", "nan", "inf", "soon", ""):
        assert heartbeat.heartbeat_stale_seconds({heartbeat.HEARTBEAT_STALE_ENV: bad}) == 300.0
        assert heartbeat.heartbeat_interval_seconds(
            {heartbeat.HEARTBEAT_INTERVAL_ENV: bad}
        ) == 30.0


def test_a_tiny_configured_interval_is_floored_not_a_hot_loop():
    for tiny in ("0.001", "0.5", "1e-9"):
        assert heartbeat.heartbeat_interval_seconds(
            {heartbeat.HEARTBEAT_INTERVAL_ENV: tiny}
        ) == heartbeat.MIN_INTERVAL_SECONDS
    assert heartbeat.heartbeat_interval_seconds(
        {heartbeat.HEARTBEAT_INTERVAL_ENV: "45"}
    ) == 45.0


def test_an_unreadable_file_is_not_reported_as_missing(tmp_path: Path):
    if os.geteuid() == 0:
        pytest.skip("root bypasses directory permissions")
    locked = tmp_path / "locked"
    locked.mkdir()
    path = locked / "beat"
    _beat(path, age=1.0)
    locked.chmod(0)
    try:
        with pytest.raises(PermissionError):
            heartbeat.heartbeat_age_seconds(path, now=NOW)
    finally:
        locked.chmod(0o700)


def test_the_age_is_the_file_mtime_and_never_negative(tmp_path: Path):
    path = tmp_path / "beat"
    assert heartbeat.heartbeat_age_seconds(path, now=NOW) is None
    _beat(path, age=42.0)
    assert heartbeat.heartbeat_age_seconds(path, now=NOW) == pytest.approx(42.0)
    os.utime(path, (NOW + 500, NOW + 500))  # clock skew: mtime in the future
    assert heartbeat.heartbeat_age_seconds(path, now=NOW) == 0.0


# ── the daemon-side loop ─────────────────────────────────────────────────────


def test_the_loop_beats_repeatedly_and_stops_on_cancel(tmp_path: Path):
    path = tmp_path / "beat"
    stamps: list[float] = []

    async def scenario() -> None:
        task = asyncio.create_task(heartbeat.run_heartbeat_loop(path, 0.01))
        for _ in range(200):
            await asyncio.sleep(0.01)
            if path.exists():
                stamps.append(path.stat().st_mtime_ns)
            if len(set(stamps)) >= 3:
                break
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(scenario())

    assert len(set(stamps)) >= 3


def test_a_failing_write_never_kills_the_loop_and_logs_one_warning(tmp_path, monkeypatch, caplog):
    path = tmp_path / "beat"
    real_write = heartbeat.write_heartbeat
    attempts = {"n": 0}

    def flaky(target: Path | None = None, **kwargs: Any) -> Path:
        attempts["n"] += 1
        if attempts["n"] <= 3:
            raise OSError("read-only filesystem")
        return real_write(target, **kwargs)

    monkeypatch.setattr(heartbeat, "write_heartbeat", flaky)

    async def scenario() -> None:
        task = asyncio.create_task(heartbeat.run_heartbeat_loop(path, 0.01))
        for _ in range(300):
            await asyncio.sleep(0.01)
            if path.exists():
                break
        assert not task.done(), "a write failure must never end the supervised loop"
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    with caplog.at_level("INFO"):
        asyncio.run(scenario())

    assert path.exists()
    failures = [r for r in caplog.records if "heartbeat write failed" in r.getMessage()]
    assert len(failures) == 1  # once per streak, not once per tick
    assert any("write recovered" in r.getMessage() for r in caplog.records)


def test_the_daemon_starts_the_heartbeat_and_keeps_it_out_of_the_supervised_loops():
    """``_run_daemon_locked`` starts the loop and stops it only after the shutdown cleanup.

    Structural half; the behavioural half (the file really appears during a daemon run)
    is pinned in ``tests/test_live_daemon_shutdown.py`` next to the loop roster. The loop
    is not one of ``loop_tasks``: those end the daemon when one of them ends, and the
    cleanup cancels them before the drain - the beat must outlive that. The drain
    continuity itself is behavioural, in ``tests/test_live_daemon_shutdown.py``.
    """
    import inspect

    import live_runner.daemon as daemon

    source = inspect.getsource(daemon._run_daemon_locked)
    assert "run_heartbeat_loop()" in source
    assert 'name="daemon-heartbeat"' in source
    assert "heartbeat_task," not in source.split("loop_tasks = (", 1)[1].split(")", 1)[0]
    assert source.index("await shutdown_cleanup(") < source.index("stop_heartbeat(heartbeat_task)")


# ── stopping the daemon-side loop ────────────────────────────────────────────


def test_stop_heartbeat_ends_the_task():
    async def scenario() -> bool:
        task = asyncio.create_task(heartbeat.run_heartbeat_loop(None, 0.01))
        await asyncio.sleep(0.02)
        await heartbeat.stop_heartbeat(task)
        return task.done()

    assert asyncio.run(scenario())


def test_stop_heartbeat_does_not_swallow_the_callers_cancellation():
    """The stop runs in the daemon's ``finally``: a cancel aimed at it must propagate."""

    async def scenario() -> str:
        started = asyncio.Event()

        async def stubborn() -> None:
            # Ignores the first cancel, so ``stop_heartbeat`` is still waiting on it
            # when the caller itself is cancelled.
            while True:
                try:
                    started.set()
                    await asyncio.sleep(10)
                except asyncio.CancelledError:
                    await asyncio.sleep(10)

        task = asyncio.create_task(stubborn())
        await started.wait()
        stopper = asyncio.create_task(heartbeat.stop_heartbeat(task, timeout=30))
        await asyncio.sleep(0.05)
        stopper.cancel()
        try:
            await stopper
        except asyncio.CancelledError:
            outcome = "cancelled"
        else:
            outcome = "swallowed"
        task.cancel()
        return outcome

    assert asyncio.run(scenario()) == "cancelled"


def test_stop_heartbeat_gives_up_on_a_task_that_ignores_cancellation():
    async def scenario() -> float:
        release = False

        async def stubborn() -> None:
            while not release:
                try:
                    await asyncio.sleep(0.02)
                except asyncio.CancelledError:
                    pass

        task = asyncio.create_task(stubborn())
        await asyncio.sleep(0)
        started = asyncio.get_running_loop().time()
        await heartbeat.stop_heartbeat(task, timeout=0.1)
        elapsed = asyncio.get_running_loop().time() - started
        assert not task.done()
        release = True  # let the stubborn task end so ``asyncio.run`` can close
        await task
        return elapsed

    assert asyncio.run(scenario()) < 2.0


# ── the checker ──────────────────────────────────────────────────────────────


def test_a_fresh_heartbeat_pages_nobody(env):
    backend = _Backend()
    _beat(Path(env[heartbeat.HEARTBEAT_PATH_ENV]), age=10)

    assert _check(env, backend) == checker.EXIT_OK

    assert backend.sent == []
    assert not Path(env[heartbeat.HEARTBEAT_STATE_PATH_ENV]).exists()


def test_a_stale_heartbeat_pages_once_per_episode(env):
    backend = _Backend()
    beat = Path(env[heartbeat.HEARTBEAT_PATH_ENV])
    _beat(beat, age=301)

    for minute in range(5):
        assert _check(env, backend, now=NOW + 60 * minute) == checker.EXIT_OK

    assert len(backend.sent) == 1
    alert = backend.sent[0]
    assert alert["alert"] == "daemon_heartbeat_stale"
    assert alert["level"] == "CRITICAL"
    assert alert["data"]["threshold_seconds"] == 300.0
    assert alert["data"]["age_seconds"] == pytest.approx(301.0)
    assert alert["data"]["last_pid"] == os.getpid()
    assert json.loads(Path(env[heartbeat.HEARTBEAT_STATE_PATH_ENV]).read_text())["state"] == "stale"


def test_the_threshold_boundary_is_inclusive_of_the_threshold(env):
    backend = _Backend()
    beat = Path(env[heartbeat.HEARTBEAT_PATH_ENV])

    _beat(beat, age=300)  # exactly at the threshold is not yet stale
    _check(env, backend)
    assert backend.sent == []

    _beat(beat, age=300.5)
    _check(env, backend)
    assert len(backend.sent) == 1


def test_the_threshold_is_configurable(env):
    backend = _Backend()
    env[heartbeat.HEARTBEAT_STALE_ENV] = "30"
    _beat(Path(env[heartbeat.HEARTBEAT_PATH_ENV]), age=45)

    _check(env, backend)

    assert backend.sent[0]["data"]["threshold_seconds"] == 30.0


def test_an_unreadable_heartbeat_pages_as_unreadable_not_missing(env, monkeypatch):
    backend = _Backend()

    def denied(path: Path, *, now: float | None = None) -> float | None:
        raise PermissionError("denied")

    monkeypatch.setattr(checker, "heartbeat_age_seconds", denied)

    assert _check(env, backend) == checker.EXIT_OK

    assert [alert["alert"] for alert in backend.sent] == ["daemon_heartbeat_stale"]
    message = backend.sent[0]["message"]
    assert "cannot be read" in message and "PermissionError" in message
    assert "does not exist" not in message


def test_a_missing_heartbeat_file_is_stale(env):
    backend = _Backend()

    _check(env, backend)

    assert len(backend.sent) == 1
    assert backend.sent[0]["alert"] == "daemon_heartbeat_stale"
    assert backend.sent[0]["data"]["age_seconds"] is None
    assert "does not exist" in backend.sent[0]["message"]


def test_recovery_pages_once_and_a_new_stale_episode_pages_again(env):
    backend = _Backend()
    beat = Path(env[heartbeat.HEARTBEAT_PATH_ENV])

    _beat(beat, age=600)
    _check(env, backend)  # episode 1 starts
    _beat(beat, age=5)
    _check(env, backend)  # recovery
    _check(env, backend)  # still healthy: silent
    _beat(beat, age=900)
    _check(env, backend)  # episode 2

    assert [a["alert"] for a in backend.sent] == [
        "daemon_heartbeat_stale",
        "daemon_heartbeat_recovered",
        "daemon_heartbeat_stale",
    ]
    assert backend.sent[1]["level"] == "INFO"


def test_an_undeliverable_page_is_retried_until_it_lands(env):
    beat = Path(env[heartbeat.HEARTBEAT_PATH_ENV])
    state = Path(env[heartbeat.HEARTBEAT_STATE_PATH_ENV])
    _beat(beat, age=600)

    assert _check(env, _Backend(fail=True)) == checker.EXIT_FAILED
    assert not state.exists(), "state must not record a page nobody received"

    delivered = _Backend()
    assert _check(env, delivered) == checker.EXIT_OK
    assert len(delivered.sent) == 1
    assert _check(env, delivered) == checker.EXIT_OK
    assert len(delivered.sent) == 1


def test_an_undeliverable_recovery_is_retried(env):
    beat = Path(env[heartbeat.HEARTBEAT_PATH_ENV])
    _beat(beat, age=600)
    _check(env, _Backend())
    _beat(beat, age=1)

    assert _check(env, _Backend(fail=True)) == checker.EXIT_FAILED
    late = _Backend()
    assert _check(env, late) == checker.EXIT_OK

    assert [a["alert"] for a in late.sent] == ["daemon_heartbeat_recovered"]


def test_a_corrupt_state_file_reads_as_ok_so_a_stale_daemon_still_pages(env):
    Path(env[heartbeat.HEARTBEAT_STATE_PATH_ENV]).write_text("{not json")
    backend = _Backend()
    _beat(Path(env[heartbeat.HEARTBEAT_PATH_ENV]), age=900)

    _check(env, backend)

    assert len(backend.sent) == 1


def test_disabled_alerting_still_records_the_episode(env, capsys):
    """No webhook: nothing to send, but the checker must not log every minute forever."""
    _beat(Path(env[heartbeat.HEARTBEAT_PATH_ENV]), age=900)

    assert checker.main([], env=env, now=NOW) == checker.EXIT_OK
    assert checker.main([], env=env, now=NOW + 60) == checker.EXIT_OK

    assert capsys.readouterr().out.count("heartbeat is stale") == 1


def test_an_unwritable_state_file_is_a_loud_failure(env, monkeypatch):
    backend = _Backend()
    _beat(Path(env[heartbeat.HEARTBEAT_PATH_ENV]), age=900)

    def boom(*_a: Any, **_k: Any) -> None:
        raise OSError("read-only")

    monkeypatch.setattr(checker, "atomic_write_text", boom)

    assert _check(env, backend) == checker.EXIT_FAILED
