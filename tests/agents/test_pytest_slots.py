"""The machine-wide queue local pytest runs share (scripts/agents/pytest_slots.py)."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from scripts.agents import pytest_slots
from tests import conftest
from tests.conftest import sandboxed_env

ROOT = Path(__file__).resolve().parents[2]

if pytest_slots.fcntl is None:
    pytest.skip("the slots need flock", allow_module_level=True)

#: Another process, because a run never queues behind itself or its own parents.
_HOLD = """
import sys
from pathlib import Path
from scripts.agents import pytest_slots
held = pytest_slots.acquire(int(sys.argv[1]), environ={"TP_TEST_SLOTS": sys.argv[2]}, directory=Path(sys.argv[3]))
print(len(held), flush=True)
sys.stdin.read()
"""


class _Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds


@pytest.fixture
def other_run(tmp_path: Path):
    """Start other test runs that hold slots until they are stopped."""
    started = []

    def start(workers: int, total: int) -> tuple[subprocess.Popen[str], int]:
        process = subprocess.Popen(
            [sys.executable, "-c", _HOLD, str(workers), str(total), str(tmp_path)],
            cwd=ROOT,
            env=sandboxed_env(PYTHONPATH=str(ROOT)),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
        )
        started.append(process)
        assert process.stdout is not None
        return process, int(process.stdout.readline())

    yield start
    for process in started:
        process.kill()
        process.communicate()


def _acquire(tmp_path: Path, workers: int, total: int, clock: _Clock, wait: int = 5) -> list[int]:
    return pytest_slots.acquire(
        workers,
        environ={"TP_TEST_SLOTS": str(total), "TP_TEST_SLOT_WAIT": str(wait)},
        directory=tmp_path,
        sleep=clock.sleep,
        clock=clock,
    )


def test_a_wide_run_leaves_a_core_for_a_serial_one(tmp_path: Path, other_run) -> None:
    _, held = other_run(8, 4)
    assert held == 3
    clock = _Clock()
    slots = _acquire(tmp_path, 1, 4, clock)
    pytest_slots.release(slots)
    assert (len(slots), clock.now) == (1, 0.0)


def test_a_run_without_room_waits_and_says_so_then_starts_anyway(
    tmp_path: Path, other_run, capsys
) -> None:
    other_run(3, 4)
    clock = _Clock()
    assert _acquire(tmp_path, 2, 4, clock) == []
    assert clock.now == 5.0
    err = capsys.readouterr().err
    assert err.count("waiting for 2 of 4 cores") == 1
    assert "starting anyway" in err


def test_a_waiting_run_holds_nothing(tmp_path: Path, other_run) -> None:
    """Otherwise two wide runs could each keep the slot the other one needs."""
    other_run(3, 4)
    seen = []

    class Probe(_Clock):
        def sleep(self, seconds: float) -> None:
            super().sleep(seconds)
            fd = pytest_slots._try_lock(tmp_path / "slot-3")
            seen.append(fd is not None)
            if fd is not None:
                os.close(fd)

    _acquire(tmp_path, 2, 4, Probe())
    assert seen
    assert all(seen)


def test_a_killed_run_frees_its_cores(tmp_path: Path, other_run) -> None:
    process, _ = other_run(3, 4)
    process.kill()
    process.wait(timeout=30)
    clock = _Clock()
    slots = _acquire(tmp_path, 3, 4, clock)
    pytest_slots.release(slots)
    assert (len(slots), clock.now) == (3, 0.0)


def test_a_run_started_by_a_test_does_not_wait_for_its_parent(tmp_path: Path, monkeypatch) -> None:
    mine = _acquire(tmp_path, 1, 1, _Clock())
    assert len(mine) == 1
    try:
        monkeypatch.setattr(pytest_slots.os, "getpid", lambda: -1)
        monkeypatch.setattr(pytest_slots, "_ancestors", lambda: {-1, os.getppid(), _pid_of(tmp_path)})
        clock = _Clock()
        assert _acquire(tmp_path, 1, 1, clock) == []
        assert clock.now == 0.0
    finally:
        pytest_slots.release(mine)


def _pid_of(directory: Path) -> int:
    return int((directory / "slot-0").read_text(encoding="utf-8"))


def test_the_ancestors_include_the_parent_process() -> None:
    ancestors = pytest_slots._ancestors()
    assert os.getpid() in ancestors
    assert os.getppid() in ancestors


@pytest.mark.parametrize("environ", [{"CI": "true"}, {"TP_TEST_SLOTS": "0"}])
def test_the_limit_is_off(environ: dict[str, str], tmp_path: Path) -> None:
    assert pytest_slots.acquire(4, environ=environ, directory=tmp_path / "unused") == []
    assert not (tmp_path / "unused").exists()


@pytest.mark.parametrize("value", ["many", "-1", "nan", "inf"])
def test_a_wrong_setting_is_refused(value: str) -> None:
    with pytest.raises(ValueError, match="TP_TEST_SLOTS"):
        pytest_slots.slot_count({"TP_TEST_SLOTS": value})


@pytest.mark.parametrize(("workers", "total", "needed"), [(1, 1, 1), (4, 1, 1), (4, 4, 3), (2, 4, 2)])
def test_slots_needed(workers: int, total: int, needed: int) -> None:
    assert pytest_slots.slots_needed(workers, total) == needed


def test_without_a_setting_a_run_waits_fifteen_minutes(tmp_path: Path, other_run) -> None:
    other_run(3, 4)
    clock = _Clock()
    slots = pytest_slots.acquire(
        2, environ={"TP_TEST_SLOTS": "4"}, directory=tmp_path, sleep=clock.sleep, clock=clock
    )
    assert (slots, clock.now) == ([], 900.0)


def test_an_unusable_slot_directory_does_not_stop_the_run(tmp_path: Path, capsys) -> None:
    (tmp_path / "slots").write_text("a file, not a directory", encoding="utf-8")
    clock = _Clock()
    assert _acquire(tmp_path / "slots", 1, 4, clock) == []
    assert clock.now == 0.0
    assert "cannot use" in capsys.readouterr().err


@pytest.mark.parametrize(("settings", "niced"), [({"TP_TEST_SLOTS": "4"}, [10]), ({"CI": "true"}, [])])
def test_a_run_that_got_no_slot_still_yields_to_the_daemon(
    settings: dict[str, str], niced: list[int], monkeypatch
) -> None:
    calls: list[int] = []
    monkeypatch.setattr(conftest, "_CHILD_PROCESS", False)
    monkeypatch.setattr(conftest, "_TEST_SLOTS", [])
    monkeypatch.setattr(conftest, "_TEST_SLOT_SETTINGS", settings)
    monkeypatch.setattr(conftest.os, "nice", calls.append)
    monkeypatch.setattr(pytest_slots, "acquire", lambda workers, *, environ: [])
    conftest._wait_for_test_slots(SimpleNamespace(option=SimpleNamespace(collectonly=False)))
    assert calls == niced
