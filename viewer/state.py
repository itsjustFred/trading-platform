"""In-process viewer state: caches, locks, flags and the live-stream broker.

Moved out of ``viewer/main.py`` (improvement-run proposal S07). Everything
here is process-global mutable state that used to be a ``viewer.main``
module global; ``viewer.main`` reaches it through ``_viewer_state.<name>``.

Rebound scalars (the hydration, prewarm, migration and legacy-hook flags)
must be read and written as ``_viewer_state._X`` attribute access — a
plain ``from viewer.state import _X`` would freeze the value at import
time, and ``viewer.main`` no longer carries these names.
Tests that rebind these names patch ``viewer.state`` directly.

The live-stream broker resolves its collaborators
(``_queue_live_ws_message``, ``_live_ws_error_detail``) lazily through
``viewer.http_helpers`` so monkeypatching that module keeps propagating.
"""

from __future__ import annotations

import asyncio
import concurrent.futures.thread
import json
import sys
import threading
import time
import weakref
from collections.abc import Awaitable, Callable
from contextlib import suppress
from dataclasses import dataclass, field
from typing import Any

from shared.logging import redact_text, redact_value


def _helpers() -> Any:
    """``viewer.http_helpers`` resolved lazily — it imports this module.

    Must return the live module on every call so monkeypatches on
    ``viewer.http_helpers`` keep propagating into this module.
    """
    import viewer.http_helpers

    return viewer.http_helpers


_JSON_MIGRATION_STATUS_LOCK = threading.Lock()
_JSON_MIGRATION_STATUS = "pending"


class _DaemonThreadPoolExecutor(concurrent.futures.ThreadPoolExecutor):
    """``ThreadPoolExecutor`` whose workers do not pin interpreter shutdown.

    ``concurrent.futures.ThreadPoolExecutor`` hardcodes non-daemon workers and,
    in ``_adjust_thread_count``, registers each one in the module-level
    ``_threads_queues`` map. Two independent joins then wait on those workers:

    * ``threading._shutdown`` joins every **non-daemon** thread via
      ``_shutdown_locks``, and
    * ``concurrent.futures.thread._python_exit`` walks ``_threads_queues`` and
      calls ``t.join()`` on every entry — *regardless of the daemon flag*.

    So neither mechanism alone is sufficient, and both deviations below are
    load-bearing:

    1. ``daemon=True`` keeps the worker out of ``threading._shutdown``'s
       non-daemon join.
    2. This override deliberately **does not** populate ``_threads_queues``, so
       ``_python_exit`` never sees the worker. ``daemon`` alone would not be
       enough — ``_python_exit`` joins daemon and non-daemon entries alike.

    **Do not "restore" the missing ``_threads_queues[t] = self._work_queue``
    line.** Copying it back from CPython would re-arm ``_python_exit`` and
    re-introduce the very interpreter-exit hang this class exists to remove.

    Startup prewarms fan out into blocking database scans; a worker that is cut
    off at teardown is the intended trade-off — shutdown must never wait on
    them.

    The override mirrors CPython's private ``ThreadPoolExecutor`` internals
    (``_worker``, ``_idle_semaphore``, ``_threads`` and the weakref callback)
    and is validated against CPython 3.12, the interpreter this project pins
    (``requires-python``, the CI matrix and ``sonar.python.version`` all set
    3.12). ``_adjust_thread_count`` therefore fails fast on any other minor
    version rather than silently mis-mirroring the internals; widen the guard
    only after re-checking the upstream source against the new interpreter.
    """

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        if sys.version_info[:2] != (3, 12):
            raise RuntimeError(
                "_DaemonThreadPoolExecutor mirrors CPython 3.12 private "
                "ThreadPoolExecutor internals; revalidate against "
                f"{sys.version_info.major}.{sys.version_info.minor} before use"
            )
        super().__init__(*args, **kwargs)

    def _adjust_thread_count(self) -> None:
        if self._idle_semaphore.acquire(timeout=0):
            return

        def weakref_cb(_, q=self._work_queue):
            q.put(None)

        num_threads = len(self._threads)
        if num_threads < self._max_workers:
            thread_name = "%s_%d" % (self._thread_name_prefix or self, num_threads)
            thread = threading.Thread(
                name=thread_name,
                target=concurrent.futures.thread._worker,
                args=(
                    weakref.ref(self, weakref_cb),
                    self._work_queue,
                    self._initializer,
                    self._initargs,
                ),
                daemon=True,
            )
            thread.start()
            self._threads.add(thread)


# Dedicated daemon-thread pool for fire-and-forget startup cache prewarms.
# Daemon threading (see above) keeps the event loop's default-executor join and
# the interpreter-exit thread join from waiting on in-flight blocking scans.
_BACKGROUND_PREWARM_EXECUTOR = _DaemonThreadPoolExecutor(
    max_workers=4, thread_name_prefix="viewer-prewarm"
)


_DATA_VIEWS_CACHE_LOCK = threading.RLock()
_DATA_VIEWS_CACHE: dict[str, Any] = {
    "key": None,
    "overview_categories": [],
    "category_symbols": {},
    "symbols_payload": {"symbols": [], "categories": {}},
}
_DATA_VIEWS_PREWARM_DONE = False
# Held while the index is built, so parallel checks wait for one build.
_DATA_AVAILABILITY_LOCK = threading.Lock()
# A new "generation" drops the index; it is set without the lock.
_DATA_AVAILABILITY_CACHE: dict[str, Any] = {"generation": object(), "key": None, "index": {}}
_LIVE_ACCOUNTS_CACHE_LOCK = threading.RLock()
_LIVE_ACCOUNTS_CACHE: dict[str, Any] = {"expires_at": 0.0, "payload": [], "provider_marker": None}
_LIVE_ACCOUNTS_CACHE_TTL_SECONDS = 30.0
_STRATEGIES_CACHE_LOCK = threading.RLock()
_STRATEGIES_CACHE: dict[str, Any] = {"expires_at": 0.0, "payload": []}
_STRATEGIES_CACHE_TTL_SECONDS = 60.0
_LIVE_WS_QUEUE_MAX_SIZE = 64
_BACKTEST_META_CACHE_LOCK = threading.RLock()
_BACKTEST_META_CACHE: dict[str, dict[str, Any]] = {}
_BACKTEST_META_CACHE_SOURCE_MTIME_NS = 0
_BACKTEST_EQUITY_PREVIEW_CACHE_LOCK = threading.RLock()
_BACKTEST_EQUITY_PREVIEW_CACHE: dict[tuple[str, int], list[float]] = {}
# What the cached previews were read from: revision of the curve and metadata row.
_BACKTEST_EQUITY_PREVIEW_SOURCES: dict[str, tuple[tuple[Any, ...], dict[str, Any]]] = {}
_PORTFOLIO_META_CACHE_LOCK = threading.RLock()
_PORTFOLIO_META_CACHE: dict[str, dict[str, Any]] = {}
_PORTFOLIO_META_CACHE_WARMED = False
_TASK_CACHE_HYDRATION_LOCK = threading.RLock()
_TASK_CACHE_HYDRATED = False
_TASK_STATUS_WEIGHTS: dict[str, float] = {
    "queued": 5.0,
    "starting": 10.0,
    "running": 50.0,
    "paused": 50.0,
    "completed": 100.0,
    "failed": 100.0,
    "cancelled": 100.0,
    "interrupted": 100.0,
    "partial": 100.0,
    "skipped": 100.0,
    "manual_required": 100.0,
    "cleanup_pending": 100.0,
    "cleanup_exhausted": 100.0,
}


@dataclass
class _LiveStreamTopicState:
    topic: str
    fetch_payload: Callable[[], Awaitable[dict[str, Any]]]
    poll_seconds: float
    subscribers: set[asyncio.Queue[dict[str, Any]]] = field(default_factory=set)
    last_signature: str | None = None
    last_payload: dict[str, Any] | None = None
    producer_task: asyncio.Task[None] | None = None


def _stable_payload_signature(payload: Any) -> str:
    try:
        safe_payload = redact_value(payload)
        return json.dumps(safe_payload, sort_keys=True, default=str, separators=(",", ":"))
    except Exception:
        return redact_text(repr(payload))


class _LiveStreamBroker:
    def __init__(self) -> None:
        self._topics: dict[str, _LiveStreamTopicState] = {}
        self._lock = asyncio.Lock()

    async def subscribe(
        self,
        *,
        topic: str,
        fetch_payload: Callable[[], Awaitable[dict[str, Any]]],
        poll_seconds: float,
        seed_payload: dict[str, Any] | None = None,
    ) -> asyncio.Queue[dict[str, Any]]:
        queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=_LIVE_WS_QUEUE_MAX_SIZE)
        async with self._lock:
            state = self._topics.get(topic)
            if state is None:
                state = _LiveStreamTopicState(
                    topic=topic,
                    fetch_payload=fetch_payload,
                    poll_seconds=poll_seconds,
                )
                self._topics[topic] = state
            else:
                state.fetch_payload = fetch_payload
                state.poll_seconds = poll_seconds

            if seed_payload is not None and state.last_signature is None:
                state.last_payload = seed_payload
                state.last_signature = _stable_payload_signature(seed_payload)

            state.subscribers.add(queue)
            if state.producer_task is None or state.producer_task.done():
                state.producer_task = asyncio.create_task(
                    self._run_topic(state),
                    name=f"ws-live-topic-{topic}",
                )
        return queue

    async def unsubscribe(self, topic: str, queue: asyncio.Queue[dict[str, Any]]) -> None:
        producer_task: asyncio.Task[None] | None = None
        async with self._lock:
            state = self._topics.get(topic)
            if state is None:
                return
            state.subscribers.discard(queue)
            if state.subscribers:
                return
            producer_task = state.producer_task
            state.producer_task = None
            self._topics.pop(topic, None)
        if producer_task is not None and not producer_task.done():
            producer_task.cancel()
            with suppress(asyncio.CancelledError):
                await producer_task

    async def _broadcast(
        self,
        state: _LiveStreamTopicState,
        payload: dict[str, Any],
    ) -> None:
        subscribers = tuple(state.subscribers)
        for queue in subscribers:
            await _helpers()._queue_live_ws_message(queue, payload)

    async def _run_topic(self, state: _LiveStreamTopicState) -> None:
        while True:
            await asyncio.sleep(max(0.1, state.poll_seconds))
            try:
                payload = await state.fetch_payload()
            except Exception as exc:
                await self._broadcast(
                    state,
                    {
                        "type": "error",
                        "topic": state.topic,
                        "error": _helpers()._live_ws_error_detail(exc),
                        "ts": time.time(),
                    },
                )
                continue

            signature = _stable_payload_signature(payload)
            is_initial = state.last_signature is None
            if signature == state.last_signature:
                continue
            state.last_signature = signature
            state.last_payload = payload
            if is_initial:
                continue
            await self._broadcast(
                state,
                {
                    "type": "update",
                    "topic": state.topic,
                    "data": payload,
                    "ts": time.time(),
                },
            )

    async def shutdown(self) -> None:
        states: list[_LiveStreamTopicState]
        async with self._lock:
            states = list(self._topics.values())
            self._topics.clear()
        for state in states:
            task = state.producer_task
            if task is not None and not task.done():
                task.cancel()
                with suppress(asyncio.CancelledError):
                    await task


_LIVE_STREAM_BROKER = _LiveStreamBroker()


_COALESCED_CLEANUP_PENDING: set[str] = set()
_COALESCED_CLEANUP_ORDER: list[str] = []
_COALESCED_CLEANUP_ATTEMPTS: dict[str, int] = {}
_COALESCED_CLEANUP_EXHAUSTED: set[str] = set()
_COALESCED_CLEANUP_MAX_ENTRIES = 1024
_COALESCED_CLEANUP_MAX_ATTEMPTS = 5
_COALESCED_CLEANUP_STATE_LOCK = threading.RLock()


_LEGACY_HOOKS_INSTALLED = False
