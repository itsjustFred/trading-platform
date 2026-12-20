"""Daemon liveness file: the heartbeat the systemd watchdog timer reads (#304).

A dead or hung daemon cannot page about itself. The live daemon therefore
touches one small file at a modest cadence from its own event loop, and a
separate oneshot unit (``scripts/ops/check_daemon_heartbeat.py``, run by
``trading-daemon-heartbeat.timer``) alerts when the file goes stale. Because the
writer is a task on the daemon's event loop, a loop blocked in a synchronous
call stops beating exactly like a dead process does.

What this deliberately is not: it never changes a trading decision. The loop
swallows every write failure (logged once per failure streak), is not shared
with any broker or database path, and owns no state besides the file.

The file is replaced atomically (temp file in the same directory, then
``os.replace``), so a reader never sees a torn write. Staleness is judged from
the file's mtime - the filesystem's clock, not a timestamp the daemon claims -
and the JSON body (pid, wall-clock time) is only there for the operator.

Configuration (all optional, read from the process environment, i.e. the
systemd ``EnvironmentFile`` shared by the daemon and the checker):

- ``DAEMON_HEARTBEAT_PATH``: the file; default ``<DATA_DIR>/daemon.heartbeat``.
- ``DAEMON_HEARTBEAT_INTERVAL_SECONDS``: write cadence; default 30, floor 1.
- ``DAEMON_HEARTBEAT_STALE_SECONDS``: age past which the checker alerts;
  default 300. Keep it several intervals wide, or a single slow tick pages.
- ``DAEMON_HEARTBEAT_STATE_PATH``: the checker's once-per-episode state file;
  default ``<DATA_DIR>/daemon.heartbeat.alert-state.json``.
"""

from __future__ import annotations

import asyncio
import json
import os
import time
from collections.abc import Mapping
from pathlib import Path

HEARTBEAT_PATH_ENV = "DAEMON_HEARTBEAT_PATH"
HEARTBEAT_INTERVAL_ENV = "DAEMON_HEARTBEAT_INTERVAL_SECONDS"
HEARTBEAT_STALE_ENV = "DAEMON_HEARTBEAT_STALE_SECONDS"
HEARTBEAT_STATE_PATH_ENV = "DAEMON_HEARTBEAT_STATE_PATH"

DEFAULT_HEARTBEAT_FILENAME = "daemon.heartbeat"
DEFAULT_STATE_FILENAME = "daemon.heartbeat.alert-state.json"
DEFAULT_INTERVAL_SECONDS = 30.0
DEFAULT_STALE_SECONDS = 300.0


#: Floor for the write cadence: a typo such as ``0.001`` must not turn the beat into a
#: hot loop of file writes on the daemon's event loop.
MIN_INTERVAL_SECONDS = 1.0


def _positive_float(raw: str | None, default: float) -> float:
    """A positive, finite float from the environment; anything else is ``default``.

    An unusable value must not silently disable the watchdog (``0`` or ``nan``
    as a threshold would alert always or never), so it falls back to the default.
    """
    try:
        value = float(str(raw).strip())
    except (TypeError, ValueError):
        return default
    return value if value > 0 and value != float("inf") else default


def _data_dir() -> Path:
    # Read at call time: ``shared.constants.set_data_dir`` swaps it for test isolation.
    from shared import constants

    return Path(constants.DATA_DIR)


def _configured_path(env: Mapping[str, str], key: str, default_name: str) -> Path:
    raw = str(env.get(key) or "").strip()
    if raw:
        return Path(raw).expanduser()
    return _data_dir() / default_name


def heartbeat_path(env: Mapping[str, str] | None = None) -> Path:
    return _configured_path(
        env if env is not None else os.environ, HEARTBEAT_PATH_ENV, DEFAULT_HEARTBEAT_FILENAME
    )


def heartbeat_state_path(env: Mapping[str, str] | None = None) -> Path:
    return _configured_path(
        env if env is not None else os.environ, HEARTBEAT_STATE_PATH_ENV, DEFAULT_STATE_FILENAME
    )


def heartbeat_interval_seconds(env: Mapping[str, str] | None = None) -> float:
    values = env if env is not None else os.environ
    return max(
        MIN_INTERVAL_SECONDS,
        _positive_float(values.get(HEARTBEAT_INTERVAL_ENV), DEFAULT_INTERVAL_SECONDS),
    )


def heartbeat_stale_seconds(env: Mapping[str, str] | None = None) -> float:
    values = env if env is not None else os.environ
    return _positive_float(values.get(HEARTBEAT_STALE_ENV), DEFAULT_STALE_SECONDS)


def atomic_write_text(path: Path, text: str) -> None:
    """Write ``text`` to ``path`` so a reader sees the old or the new file, never a torn one."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    try:
        tmp.write_text(text, encoding="utf-8")
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def write_heartbeat(path: Path | None = None, *, now: float | None = None) -> Path:
    """Atomically write the heartbeat file and return its path."""
    target = path if path is not None else heartbeat_path()
    stamp = time.time() if now is None else now
    atomic_write_text(target, json.dumps({"pid": os.getpid(), "written_at": stamp}))
    return target


def read_heartbeat_pid(path: Path) -> int | None:
    """The pid recorded in the heartbeat body, or ``None`` when absent or unreadable."""
    try:
        pid = json.loads(path.read_text(encoding="utf-8")).get("pid")
    except (OSError, ValueError, AttributeError):
        return None
    return pid if isinstance(pid, int) and not isinstance(pid, bool) else None


def heartbeat_age_seconds(path: Path, *, now: float | None = None) -> float | None:
    """Seconds since the file's mtime, or ``None`` when it does not exist.

    Never negative: an mtime in the future (clock skew) reads as age 0, i.e.
    fresh - a skewed clock must not page by itself. Only "no such file" maps to
    ``None``; any other ``OSError`` (permissions, I/O) propagates so the caller
    can say the file is unreadable rather than missing.
    """
    try:
        mtime = path.stat().st_mtime
    except (FileNotFoundError, NotADirectoryError):
        return None
    return max(0.0, (time.time() if now is None else now) - mtime)


async def run_heartbeat_loop(
    path: Path | None = None, interval: float | None = None
) -> None:
    """Touch the heartbeat file every ``interval`` seconds until cancelled.

    Never raises: a write failure (full disk, permissions) is logged at WARNING
    once per failure streak and the loop keeps going, because the loop is
    supervised by the daemon and a crash here would take the daemon down for a
    monitoring fault. The failure is not lost - the file goes stale and the
    checker pages.
    """
    from shared.logging import get_logger

    logger = get_logger("daemon-heartbeat")
    target = path if path is not None else heartbeat_path()
    period = interval if interval is not None else heartbeat_interval_seconds()
    failing = False
    while True:
        try:
            write_heartbeat(target)
        except Exception as exc:  # the monitor must never fail the monitored
            if not failing:
                failing = True
                logger.warning(
                    "Daemon heartbeat write failed; the watchdog pages when the file "
                    "goes stale",
                    extra={"data": {"error": repr(exc)}},
                )
        else:
            if failing:
                failing = False
                logger.info("Daemon heartbeat write recovered")
        await asyncio.sleep(period)


#: How long the daemon waits for a cancelled heartbeat task to finish.
STOP_TIMEOUT_SECONDS = 5.0


async def stop_heartbeat(
    task: asyncio.Task[None], *, timeout: float = STOP_TIMEOUT_SECONDS
) -> None:
    """Cancel the heartbeat task and wait (bounded) for it to end.

    Used from the daemon's ``finally``. Two properties matter there:

    - It never swallows the *caller's* cancellation. The usual
      ``with suppress(CancelledError): await task`` also eats a cancel aimed at
      the awaiting coroutine, so a daemon cancelled during shutdown would carry on
      as if nothing happened. ``asyncio.wait`` does not raise the child's
      ``CancelledError`` and lets the caller's through.
    - It cannot wedge shutdown. A task that ignored the cancel would otherwise
      hold the daemon's exit forever; the wait gives up after ``timeout`` and
      leaves the (daemon-owned, file-only) task behind.
    """
    task.cancel()
    await asyncio.wait({task}, timeout=timeout)
