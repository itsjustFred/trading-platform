"""Worker processes that measure a study's window runs ahead of time.

The study (``runner.optimizer`` or ``runner.walkforward``) decides which runs it
needs, in which order, and what follows from them; it does so alone and in one
thread. A worker only fills in a run's outcome early. An outcome that is
missing, late or failed is measured by the study itself, so workers change when
a run happens and never its result.

A run is any object that pickles and has a ``measure()`` method.

A worker is a fresh interpreter (``python -m runner.window_workers``) that talks
pickle over its own pipes. The viewer starts studies from a thread, where a
``fork`` could copy a lock another thread holds.
"""

from __future__ import annotations

import logging
import os
import pickle
import subprocess
import sys
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import IO, Any, Protocol

from shared import constants, loaded_code

logger = logging.getLogger(__name__)

REPOSITORY_ROOT = Path(__file__).resolve().parent.parent
_IMPORTED_AT = time.time()

#: Workers give way to everything else on the machine, the live daemon first.
WORKER_NICENESS = 10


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
        self._closed = False
        self._pending: dict[str, Future[MeasuredRun | None]] = {}
        self._unfinished = 0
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

    def take(self, key: str) -> MeasuredRun | None:
        """The answer for a submitted run, waiting for it; ``None`` without one.

        A run no worker has begun is withdrawn: the caller, who needs it now,
        is free to measure it at once.
        """
        pending = self._pending.pop(key, None)
        if pending is None:
            return None
        if pending.cancel():
            with self._lock:
                self._unfinished -= 1
            return None
        return pending.result()

    def close(self) -> None:
        """Stop every process; runs still going are abandoned."""
        with self._lock:
            self._closed = True
            workers = list(self._workers)
        for worker in workers:
            worker.stop()
        self._threads.shutdown(wait=True, cancel_futures=True)


def open_workers(count: int) -> WindowWorkers | None:
    """``count`` worker processes, or ``None`` to run everything here."""
    if count <= 1:
        return None
    if code_changed_since_start():
        logger.warning(
            "Runs stay in one process: platform code on disk is newer than the "
            "code this process runs. Restart it to use workers."
        )
        return None
    return WindowWorkers(count)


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


def main() -> None:
    # Strategy code may print: keep the answers on a descriptor of their own.
    answers = os.fdopen(os.dup(sys.stdout.fileno()), "wb")
    os.dup2(sys.stderr.fileno(), sys.stdout.fileno())
    os.nice(WORKER_NICENESS)
    requests = sys.stdin.buffer
    log_level = pickle.load(requests)  # noqa: S301 - the parent's pipe

    from runner import optimizer  # noqa: F401 - the slow part of the start

    # What this process runs, for the code identity a grid cell is saved with.
    # Taken before "ready": the study then checks that no file changed meanwhile.
    loaded_code.install()

    recorder = _Recorder()
    logging.basicConfig(handlers=[recorder], level=log_level, force=True)
    pickle.dump("ready", answers)
    answers.flush()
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
