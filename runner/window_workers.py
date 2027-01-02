"""Worker processes for everything that needs several backtests.

The caller (a grid, the matrix, a job set, a walk-forward run; "the study"
below) decides which runs it needs, in which order, and what follows from them.
A worker only fills in a run's outcome early. An outcome that is missing, late
or failed is measured by the study itself, so workers change when a run happens
and never its result.

:func:`open_pool` is the entry point. Nothing starts a worker unless asked to:
``--max-workers`` is 1 by default, :func:`workers_arg` reads it.

A run is any object that pickles and has a ``measure()`` method.

A worker is a fresh interpreter (``python -m runner.window_workers``) that talks
pickle over its own pipes. A study may be started from a thread, where a
``fork`` could copy a lock another thread holds.
"""

from __future__ import annotations

import itertools
import logging
import os
import pickle
import subprocess
import sys
import threading
import time
from collections.abc import Iterator, Sequence
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from pathlib import Path
from typing import IO, Any, Protocol

from shared import constants, loaded_code, ohlcv_store

logger = logging.getLogger(__name__)

REPOSITORY_ROOT = Path(__file__).resolve().parent.parent
_IMPORTED_AT = time.time()

#: Workers give way to everything else on the machine, the live daemon first.
WORKER_NICENESS = 10

#: Free memory to have for every run at the same time. Several years of
#: 1-minute bars need about this much.
MEMORY_PER_RUN = 2_500_000_000
MAX_RUNS_AT_ONCE = 64
MAX_WORKERS_ARG_HELP = (
    "Advanced: backtests at the same time, each in its own process. 'auto' is one "
    "per processor core, as far as the free memory allows. Default: 1 (off)"
)


class Measurable(Protocol):
    """A window run: everything it depends on, and how to measure it."""

    def measure(self) -> Any: ...


@dataclass(frozen=True)
class MeasuredRun:
    """A worker's answer: the pickled outcome and what the run left behind."""

    outcome: bytes
    routing: dict[str, Any]
    #: ``(logger name, level, message)`` of everything the run logged.
    logs: list[tuple[str, int, str]]

    def relay_logs(self) -> None:
        """Log in this process what the run logged in the worker."""
        for name, level, message in self.logs:
            logging.getLogger(name).log(level, "%s", message)


def code_changed_since_start() -> bool:
    """Whether a platform module this process runs was edited on disk.

    A worker imports the files as they are now. A viewer that has been up
    since before a deployment runs older code, and a study must not mix both.
    """
    for module in list(sys.modules.values()):
        origin = getattr(module, "__file__", None)
        if not isinstance(origin, str) or not origin.endswith(".py"):
            continue
        path = Path(origin)
        if not path.is_relative_to(REPOSITORY_ROOT) or "site-packages" in path.parts:
            continue
        try:
            if path.stat().st_mtime > _IMPORTED_AT:
                return True
        except OSError:
            return True
    return False


def _worker_environment() -> dict[str, str]:
    """This process's environment, with this checkout and its data pinned."""
    inherited = os.environ.get("PYTHONPATH")
    return {
        **os.environ,
        "PYTHONPATH": os.pathsep.join(
            [str(REPOSITORY_ROOT), *([inherited] if inherited else [])]
        ),
        "DATA_DIR": str(constants.DATA_DIR),
    }


class _Worker:
    """One worker process, driven by one thread of :class:`WindowWorkers`."""

    def __init__(self) -> None:
        self._process = subprocess.Popen(
            # -P: the current directory must not decide which checkout runs.
            [sys.executable, "-P", "-m", "runner.window_workers"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            env=_worker_environment(),
        )

    def _pipes(self) -> tuple[IO[bytes], IO[bytes]]:
        stdin, stdout = self._process.stdin, self._process.stdout
        if stdin is None or stdout is None:
            raise OSError("window worker has no pipes")
        return stdin, stdout

    def wait_until_ready(self, log_level: int) -> None:
        stdin, stdout = self._pipes()
        pickle.dump(log_level, stdin)
        stdin.flush()
        if pickle.load(stdout) != "ready":  # noqa: S301 - our own child's pipe
            raise OSError("window worker did not start")

    def measure(self, run: Measurable) -> MeasuredRun | None:
        stdin, stdout = self._pipes()
        pickle.dump(run, stdin)
        stdin.flush()
        answer: MeasuredRun | None = pickle.load(stdout)  # noqa: S301 - our own child's pipe
        return answer

    def stop(self) -> None:
        self._process.kill()
        self._process.wait()


class WindowWorkers:
    """Up to ``count`` processes measuring runs a study will probably need."""

    def __init__(self, count: int) -> None:
        self._lock = threading.Lock()
        self._workers: list[_Worker] = []
        self._idle: list[_Worker] = []
        self._ready = 0
        self._unfinished = 0
        self._closed = False
        self._pending: dict[str, Future[MeasuredRun | None]] = {}
        self._threads = ThreadPoolExecutor(count, thread_name_prefix="window-worker")
        for _ in range(count):
            self._threads.submit(self._start_one)

    def _start_one(self) -> None:
        try:
            with self._lock:
                if self._closed:
                    return
                worker = _Worker()
                self._workers.append(worker)
            worker.wait_until_ready(logging.getLogger().getEffectiveLevel())
            # An edit between the check in ``open_workers`` and the worker's
            # imports: it would run newer code than the study.
            if code_changed_since_start():
                worker.stop()
                raise OSError("platform code changed on disk while it started")
        except Exception as exc:  # noqa: BLE001  # except-kind: best-effort - the study runs without it
            if not self._closed:
                logger.warning("Window worker did not start: %s: %s", type(exc).__name__, exc)
            return
        with self._lock:
            self._idle.append(worker)
            self._ready += 1

    def free(self, queued: int = 0) -> int:
        """How many runs can be submitted now, with ``queued`` waiting per worker."""
        with self._lock:
            return self._ready * (1 + queued) - self._unfinished

    def knows(self, key: str) -> bool:
        return key in self._pending

    def submit(self, key: str, run: Measurable) -> None:
        with self._lock:
            self._unfinished += 1
        self._pending[key] = self._threads.submit(self._measure, run)

    def _measure(self, run: Measurable) -> MeasuredRun | None:
        try:
            with self._lock:
                # Empty only after a worker died: there is a thread per worker.
                worker = self._idle.pop() if self._idle else None
            if worker is None:
                return None
            answer = worker.measure(run)
            with self._lock:
                self._idle.append(worker)
            return answer
        except Exception as exc:  # noqa: BLE001  # except-kind: best-effort - the study measures the run itself
            with self._lock:
                self._ready -= 1
            if not self._closed:
                logger.warning("Window worker stopped: %s: %s", type(exc).__name__, exc)
            return None
        finally:
            with self._lock:
                self._unfinished -= 1

    def withdraw(self, key: str) -> bool:
        """Take back a submitted run; ``False`` once a worker has begun it."""
        if not self._pending[key].cancel():
            return False
        del self._pending[key]
        with self._lock:
            self._unfinished -= 1
        return True

    def take(self, key: str) -> MeasuredRun | None:
        """The answer for a submitted run, waiting for it; ``None`` without one."""
        pending = self._pending.pop(key, None)
        return None if pending is None else pending.result()

    def close(self) -> None:
        """Stop every process; runs still going are abandoned."""
        with self._lock:
            self._closed = True
            workers = list(self._workers)
        for worker in workers:
            worker.stop()
        self._threads.shutdown(wait=True, cancel_futures=True)


def open_workers(count: int) -> WindowWorkers | None:
    """``count`` worker processes beside this one, or ``None`` for none."""
    if count < 1:
        return None
    if code_changed_since_start():
        logger.warning(
            "Runs stay in one process: platform code on disk is newer than the "
            "code this process runs. Restart it to use workers."
        )
        return None
    return WindowWorkers(count)


def _available_memory() -> int:
    """Bytes this machine can still hand out without swapping."""
    for line in Path("/proc/meminfo").read_text(encoding="ascii").splitlines():
        if line.startswith("MemAvailable:"):
            return int(line.split()[1]) * 1024
    raise OSError("no MemAvailable in /proc/meminfo")


def room_for_runs() -> int:
    """How many backtests this machine has room for at the same time.

    One per processor core, and no more than fit into the memory that is free
    right now.
    """
    try:
        fitting = _available_memory() // MEMORY_PER_RUN
    except OSError:
        return 1  # not Linux: the free memory is unknown
    return max(1, min(len(os.sched_getaffinity(0)), fitting, MAX_RUNS_AT_ONCE))


def workers_arg(text: str) -> int:
    """The value of ``--max-workers``: a number, or ``auto`` for what has room."""
    return room_for_runs() if text == "auto" else int(text)


def check_runs_at_once(value: Any) -> int:
    """``value`` as a number of runs at the same time, or ``ValueError``."""
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= MAX_RUNS_AT_ONCE:
        raise ValueError(f"max_workers must be an int from 1 to {MAX_RUNS_AT_ONCE}, got {value!r}")
    return value


class PendingRun:
    """A run handed to a :class:`RunPool`."""

    def __init__(self, pool: RunPool, run: Measurable) -> None:
        self._pool = pool
        self._run = run
        self._key = pool.submit(run)

    def outcome(self) -> Any:
        """What ``run.measure()`` returns, or the error it raises.

        A run no worker has begun is measured here at once, unless another
        thread is already measuring one here.
        """
        pool = self._pool
        if self._key is not None and pool.here.acquire(blocking=False):
            try:
                if pool.withdraw(self._key):
                    return self._run.measure()
            finally:
                pool.here.release()
        answer = pool.answer(self._key)
        if answer is None:
            with pool.here:
                return self._run.measure()
        return pool.outcome_of(answer)

    def outcome_if_begun(self) -> Any | None:
        """The outcome if a worker has begun the run; it never runs here."""
        if self._key is None or self._pool.withdraw(self._key):
            return None
        answer = self._pool.answer(self._key)
        return None if answer is None else self._pool.outcome_of(answer)


class RunPool:
    """Measures runs in worker processes and in this process.

    Several threads may share a pool. This process measures one run at a time.
    """

    def __init__(self, workers: WindowWorkers | None) -> None:
        self._workers = workers
        self._keys = itertools.count()
        self.here = threading.Lock()

    def start(self, runs: Sequence[Measurable]) -> list[PendingRun]:
        """Hand over ``runs``; the workers take them in this order."""
        return [PendingRun(self, run) for run in runs]

    def submit(self, run: Measurable) -> str | None:
        if self._workers is None:
            return None
        if type(run).__module__ == "__main__":
            # A worker's __main__ is this module, so it could not load the run.
            raise TypeError(f"{type(run).__name__} must be defined in an imported module")
        key = str(next(self._keys))
        self._workers.submit(key, run)
        return key

    def withdraw(self, key: str) -> bool:
        return self._workers is not None and self._workers.withdraw(key)

    def answer(self, key: str | None) -> MeasuredRun | None:
        return None if self._workers is None or key is None else self._workers.take(key)

    @staticmethod
    def outcome_of(answer: MeasuredRun) -> Any:
        from runner.job_trials import replay_routing

        answer.relay_logs()
        replay_routing(answer.routing)
        return pickle.loads(answer.outcome)  # noqa: S301 - from our own worker


@contextmanager
def open_pool(at_once: int, runs: int) -> Iterator[RunPool]:
    """A pool that measures up to ``at_once`` of ``runs`` runs at the same time.

    This process measures one of them, so it starts one worker fewer.
    """
    workers = open_workers(min(at_once, runs) - 1)
    try:
        yield RunPool(workers)
    finally:
        if workers is not None:
            workers.close()


class _Recorder(logging.Handler):
    """Keeps what a run logs, for the study's process to log."""

    def __init__(self) -> None:
        super().__init__()
        self.records: list[tuple[str, int, str]] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append((record.name, record.levelno, record.getMessage()))


def _answer(run: Measurable, recorder: _Recorder) -> MeasuredRun | None:
    """Measure ``run``; ``None`` when the study has to do it itself.

    A run that raises is one, so its error, traceback and log lines come from
    the study's own process, as without workers.
    """
    from runner import job_trials

    recorder.records = []
    try:
        with job_trials.routing_ledger(), job_trials.routing_delta() as routing:
            outcome = run.measure()
    except Exception:  # noqa: BLE001  # except-kind: best-effort - the study runs it itself
        return None
    logs: list[tuple[str, int, str]] = []
    for name, level, message in recorder.records:
        if name == job_trials.__name__:
            if level >= logging.ERROR:
                return None  # a routing bug is logged with its traceback
            continue  # the study's own ledger logs a fallback once per study
        logs.append((name, level, message))
    return MeasuredRun(pickle.dumps(outcome), dict(routing), logs)


def _give_way() -> None:
    """Put the live daemon and everything else on this machine first."""
    os.nice(WORKER_NICENESS)
    # When memory runs out, Linux ends the process with the highest score. A lost
    # worker costs one repeated backtest.
    score = Path("/proc/self/oom_score_adj")
    with suppress(OSError):
        raised = int(score.read_text(encoding="ascii")) + 500
        score.write_text(str(min(1000, raised)), encoding="ascii")


def main() -> None:
    # Strategy code may print: keep the answers on a descriptor of their own.
    answers = os.fdopen(os.dup(sys.stdout.fileno()), "wb")
    os.dup2(sys.stderr.fileno(), sys.stdout.fileno())
    _give_way()
    requests = sys.stdin.buffer
    log_level = pickle.load(requests)  # noqa: S301 - the parent's pipe

    from runner import (  # noqa: F401 - the slow part of the start
        backtest_grid,
        optimizer,
        walkforward,
    )

    # What this process runs, for the code identity a grid cell is saved with.
    # Taken before "ready": the study then checks that no file changed meanwhile.
    loaded_code.install()

    recorder = _Recorder()
    logging.basicConfig(handlers=[recorder], level=log_level, force=True)
    pickle.dump("ready", answers)
    answers.flush()
    with ohlcv_store.frames_kept():
        while True:
            try:
                run = pickle.load(requests)  # noqa: S301 - the parent's pipe
            except EOFError:
                return  # the study ended, or its process did
            pickle.dump(_answer(run, recorder), answers)
            answers.flush()


if __name__ == "__main__":
    # ``MeasuredRun`` must pickle as runner.window_workers, not as __main__.
    from runner.window_workers import main as run_worker

    run_worker()
