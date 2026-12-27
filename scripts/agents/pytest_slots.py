"""Machine-wide limit on how many CPU cores local pytest runs use together.

Several agent sessions share one 4-core machine with the live daemon. Each session
sizes its own test run sensibly, but nobody sees the sum: 17 delegates with ``-n 4``
reached a load average of 117, runs were killed or timed out, and every one of them
had to be repeated. So the runs queue for cores instead.

``tests/conftest.py`` calls :func:`acquire` once per top-level run. The machine has one
slot per core, each a ``flock``-ed file, so a killed run frees its slots by itself. A
run takes one slot per xdist worker, but never the last one: a long wide run always
leaves room for a short serial one. A run that finds no room says so and waits, and
after ``TP_TEST_SLOT_WAIT`` seconds (default 900) it starts anyway, because a late
result is better than none.

``TP_TEST_SLOTS=0`` turns the limit off, another number replaces the core count. CI
runners are not shared, so nothing is limited there.
"""

from __future__ import annotations

import contextlib
import os
import sys
import tempfile
import time
from collections.abc import Callable, Mapping
from pathlib import Path

try:
    import fcntl
except ImportError:  # Windows: only the MT5 backtests run there
    fcntl = None  # type: ignore[assignment]

SLOTS_ENV_VAR = "TP_TEST_SLOTS"
WAIT_ENV_VAR = "TP_TEST_SLOT_WAIT"
DEFAULT_WAIT_SECONDS = 900.0
POLL_SECONDS = 1.0


def _number(environ: Mapping[str, str], name: str, default: float) -> float:
    raw = environ.get(name, "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        value = -1.0
    if not 0 <= value < float("inf"):
        raise ValueError(f"{name} must be a number of at least 0, got {raw!r}")
    return value


def slot_count(environ: Mapping[str, str]) -> int:
    """How many slots this machine has; 0 means the limit is off."""
    if fcntl is None or environ.get("CI"):
        return 0
    return int(_number(environ, SLOTS_ENV_VAR, os.cpu_count() or 1))


def slots_needed(workers: int, total: int) -> int:
    """One slot per worker, leaving one free for a serial run beside a wide one."""
    return max(1, min(workers, total - 1))


def _ancestors() -> set[int]:
    """This process and its parents, from ``/proc`` (just this process without it)."""
    pids = {os.getpid()}
    pid = os.getppid()
    while pid > 1 and pid not in pids:
        pids.add(pid)
        try:
            stat = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="replace")
        except OSError:
            break
        # The command name may contain spaces and parentheses; the parent is after it.
        pid = int(stat.rpartition(")")[2].split()[1])
    return pids


def _try_lock(path: Path) -> int | None:
    assert fcntl is not None
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        os.close(fd)
        return None
    os.ftruncate(fd, 0)
    os.write(fd, str(os.getpid()).encode())
    return fd


def _holders(paths: list[Path]) -> set[int]:
    holders = set()
    for path in paths:
        with contextlib.suppress(OSError, ValueError):
            holders.add(int(path.read_text(encoding="utf-8")))
    return holders


def release(slots: list[int]) -> None:
    for fd in slots:
        os.close(fd)


def _take(paths: list[Path], needed: int) -> list[int]:
    """Lock ``needed`` slots now, or none of them."""
    held: list[int] = []
    for path in paths:
        fd = _try_lock(path)
        if fd is not None:
            held.append(fd)
        if len(held) == needed:
            return held
    release(held)
    return []


def acquire(
    workers: int,
    *,
    environ: Mapping[str, str] = os.environ,
    directory: Path | None = None,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> list[int]:
    """Wait for free cores and return the held slots; they last as long as the process.

    All slots are taken together or not at all, so two waiting runs cannot block each
    other with half of what they need.
    """
    total = slot_count(environ)
    if total == 0:
        return []
    wait_seconds = _number(environ, WAIT_ENV_VAR, DEFAULT_WAIT_SECONDS)
    if directory is None:
        directory = Path(tempfile.gettempdir()) / f"tp-test-slots-{os.getuid()}"
    try:
        directory.mkdir(mode=0o700, exist_ok=True)
        return _wait(directory, slots_needed(workers, total), total, wait_seconds, sleep, clock)
    except OSError as exc:  # the queue is a courtesy, so it must never stop a test run
        print(f"test slots: cannot use {directory}, not queuing: {exc}", file=sys.stderr, flush=True)
        return []


def _wait(
    directory: Path,
    needed: int,
    total: int,
    wait_seconds: float,
    sleep: Callable[[float], None],
    clock: Callable[[], float],
) -> list[int]:
    paths = [directory / f"slot-{number}" for number in range(total)]
    started = clock()
    announced = False
    while True:
        held = _take(paths, needed)
        if held:
            return held
        # A test that starts pytest itself would wait for the slot of its own parent.
        if _holders(paths) & (_ancestors() - {os.getpid()}):
            return []
        if clock() - started >= wait_seconds:
            print(
                f"test slots: still busy after {wait_seconds:.0f} s, starting anyway",
                file=sys.stderr,
                flush=True,
            )
            return []
        if not announced:
            announced = True
            print(
                f"test slots: waiting for {needed} of {total} cores, other test runs hold "
                f"them ({SLOTS_ENV_VAR}=0 turns this off)",
                file=sys.stderr,
                flush=True,
            )
        sleep(POLL_SECONDS)
