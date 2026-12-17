"""#627: a cTrader close counts as done only once the broker confirms it.

``ORDER_ACCEPTED`` on a ``ClosePositionReq`` is an acknowledgement, not a
fill: the broker may reject the close afterwards, or fill it only partly
(same ``positionId``, smaller volume). All three STOPPED sweeps share one
confirmation step, so each scenario runs against each sweep:

* ``close_all_positions`` - the lone-deployment sweep,
* ``close_positions`` - the hedged scoped sweep,
* ``flatten_symbols`` - the netted scoped sweep (#590).

The broker here is scripted per position: what the close does once accepted
(fills, is rejected, fills partly, fills only after some reads) is the test's
choice, and the confirmation reads the position book exactly as production
does. The settle window and poll interval are monkeypatched to be tiny, so no
test sleeps.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable
from types import SimpleNamespace
from typing import Any

import pytest

from live_runner import ctrader_adapter as ctrader_module
from live_runner.base_adapter import ControlOutcome
from live_runner.ctrader_adapter import CTraderLiveAdapter

SWEEPS = ("close_all_positions", "close_positions", "flatten_symbols")


class _ScriptedBroker:
    """A position book whose closes behave as scripted per position id."""

    def __init__(self, volumes: dict[int, int]) -> None:
        self.volumes = dict(volumes)
        self.close_requests: list[tuple[int, int]] = []
        #: position id -> what the accepted close does:
        #: ``"fill"`` removes it, ``"reject"`` leaves it untouched,
        #: ``("partial", remaining)`` shrinks it, ``("fill_after", n)``
        #: removes it once ``n`` position reads have happened since the close.
        self.script: dict[int, Any] = {}
        self._reads_since_close: dict[int, int] = {}
        self.fail_reads_after_close = False
        self._closes_sent = 0
        self.reads = 0
        #: position id -> symbol id (default 1, EURUSD)
        self.symbol_ids: dict[int, int] = {}
        #: A stale read: from this read number on, ``ghosts`` are listed again
        #: although their close was already confirmed gone.
        self.ghosts: dict[int, int] = {}
        self.ghosts_from_read: int | None = None
        #: A mutated confirmation loop that never stops must fail the test,
        #: not hang it: past this many reads the broker raises (which the
        #: adapter reports as an unreadable confirmation).
        self.max_reads = 10_000

    def on_close(self, position_id: int, volume: int) -> None:
        self.close_requests.append((position_id, volume))
        self._closes_sent += 1
        action = self.script.get(position_id, "fill")
        if action == "fill":
            self.volumes.pop(position_id, None)
        elif isinstance(action, tuple) and action[0] == "partial":
            self.volumes[position_id] = action[1]
        elif isinstance(action, tuple) and action[0] == "fill_after":
            self._reads_since_close[position_id] = 0

    def read(self) -> list[Any]:
        self.reads += 1
        if self.reads > self.max_reads:
            raise AssertionError("the confirmation loop did not stop")
        if self.fail_reads_after_close and self._closes_sent:
            raise RuntimeError("reconcile unavailable")
        for position_id in list(self._reads_since_close):
            self._reads_since_close[position_id] += 1
            action = self.script[position_id]
            if self._reads_since_close[position_id] > action[1]:
                self.volumes.pop(position_id, None)
                del self._reads_since_close[position_id]
        listed = dict(self.volumes)
        if self.ghosts_from_read is not None and self.reads >= self.ghosts_from_read:
            listed.update(self.ghosts)
        return [
            SimpleNamespace(
                positionId=position_id,
                price=1.085,
                tradeData=SimpleNamespace(
                    symbolId=self.symbol_ids.get(position_id, 1),
                    volume=volume,
                    tradeSide=0,
                ),
            )
            for position_id, volume in listed.items()
        ]


def _adapter(
    broker: _ScriptedBroker, monkeypatch: pytest.MonkeyPatch
) -> CTraderLiveAdapter:
    adapter = CTraderLiveAdapter(
        app_id="app", app_secret="secret", access_token="token", account_id="46736452"
    )
    adapter._connected = True
    adapter._authenticated = True
    adapter._ProtoOATradeSide = SimpleNamespace(SELL=1)
    adapter._ProtoOAClosePositionReq = SimpleNamespace
    adapter._symbol_name_to_id = {"EURUSD": 1, "GBPUSD": 2}

    async def _fetch_open_positions() -> list[Any]:
        return broker.read()

    async def _send(request: Any, **_kwargs: Any) -> Any:
        broker.on_close(request.positionId, request.volume)
        return SimpleNamespace()  # ORDER_ACCEPTED: nothing in it says "filled"

    async def _no_orders(_wanted: Any) -> ControlOutcome:
        return ControlOutcome()

    async def _none_working(_wanted: Any) -> list[str]:
        return []

    adapter._fetch_open_positions = _fetch_open_positions  # type: ignore[method-assign]
    adapter._send_request_with_refresh_retry = _send  # type: ignore[method-assign]
    adapter._cancel_working_detached_orders = _no_orders  # type: ignore[method-assign]
    adapter._still_working_wanted_orders = _none_working  # type: ignore[method-assign]
    return adapter


def _settle(
    monkeypatch: pytest.MonkeyPatch, *, window: float, poll: float = 0.0
) -> None:
    monkeypatch.setattr(ctrader_module, "_CLOSE_CONFIRM_SETTLE_SECONDS", window)
    monkeypatch.setattr(ctrader_module, "_CLOSE_CONFIRM_POLL_SECONDS", poll)


def _confirm_labels(labels: tuple[str, ...]) -> tuple[str, ...]:
    """The labels the close confirmation produced.

    ``flatten_symbols`` additionally names a symbol its post-close re-read
    still finds open (``EURUSD:still-open:...``); those are not under test.
    """
    return tuple(label for label in labels if label.startswith("position:"))


def _run_sweep(adapter: CTraderLiveAdapter, sweep: str, ids: list[int]) -> ControlOutcome:
    runners: dict[str, Callable[[], Any]] = {
        "close_all_positions": adapter.close_all_positions,
        "close_positions": lambda: adapter.close_positions(ids),
        "flatten_symbols": lambda: adapter.flatten_symbols(["EURUSD"]),
    }
    return asyncio.run(runners[sweep]())


@pytest.mark.parametrize("sweep", SWEEPS)
def test_a_close_the_broker_fills_counts_as_closed(
    sweep: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    broker = _ScriptedBroker({10: 5000})
    adapter = _adapter(broker, monkeypatch)
    _settle(monkeypatch, window=1.0)

    outcome = _run_sweep(adapter, sweep, [10])

    assert broker.close_requests == [(10, 5000)]
    assert outcome.completed == 1
    assert outcome.complete


@pytest.mark.parametrize("sweep", SWEEPS)
def test_a_fill_that_lands_inside_the_settle_window_counts_as_closed(
    sweep: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    broker = _ScriptedBroker({10: 5000})
    broker.script[10] = ("fill_after", 3)
    adapter = _adapter(broker, monkeypatch)
    _settle(monkeypatch, window=1e9)  # the loop ends on confirmation, not the clock

    outcome = _run_sweep(adapter, sweep, [10])

    assert outcome.completed == 1
    assert outcome.complete


@pytest.mark.parametrize("sweep", SWEEPS)
def test_an_accepted_then_rejected_close_is_not_closed(
    sweep: str, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    broker = _ScriptedBroker({10: 5000})
    broker.script[10] = "reject"
    adapter = _adapter(broker, monkeypatch)
    _settle(monkeypatch, window=0.0)

    with caplog.at_level(logging.ERROR, logger=ctrader_module.logger.name):
        outcome = _run_sweep(adapter, sweep, [10])

    assert outcome.completed == 0
    assert not outcome.complete
    assert _confirm_labels(outcome.failed) == ("position:10:close-not-confirmed",)
    assert any(
        r.levelno == logging.ERROR and "10" in r.getMessage() for r in caplog.records
    )


@pytest.mark.parametrize("sweep", SWEEPS)
def test_a_partly_filled_close_reports_the_remaining_volume(
    sweep: str, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    broker = _ScriptedBroker({10: 5000})
    broker.script[10] = ("partial", 2000)
    adapter = _adapter(broker, monkeypatch)
    _settle(monkeypatch, window=0.0)

    with caplog.at_level(logging.ERROR, logger=ctrader_module.logger.name):
        outcome = _run_sweep(adapter, sweep, [10])

    assert outcome.completed == 0
    assert not outcome.complete
    assert _confirm_labels(outcome.failed) == (
        "position:10:close-partial:remaining=2000",
    )
    assert any(
        r.levelno == logging.ERROR and "2000" in r.getMessage() for r in caplog.records
    )


@pytest.mark.parametrize("sweep", SWEEPS)
def test_a_close_with_no_fill_inside_the_window_is_not_closed(
    sweep: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The fill lands only after the window ends: too late to count."""
    broker = _ScriptedBroker({10: 5000})
    broker.script[10] = ("fill_after", 1000)
    adapter = _adapter(broker, monkeypatch)
    _settle(monkeypatch, window=0.0)

    outcome = _run_sweep(adapter, sweep, [10])

    assert outcome.completed == 0
    assert not outcome.complete


@pytest.mark.parametrize("sweep", SWEEPS)
def test_only_the_unconfirmed_position_is_reported_when_siblings_fill(
    sweep: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    broker = _ScriptedBroker({10: 5000, 11: 6000, 12: 7000})
    broker.script[11] = "reject"
    adapter = _adapter(broker, monkeypatch)
    _settle(monkeypatch, window=0.0)

    outcome = _run_sweep(adapter, sweep, [10, 11, 12])

    assert outcome.completed == 2
    assert [label for label in outcome.failed if "position:11" in label]
    assert not [label for label in outcome.failed if "position:10" in label]
    assert not outcome.complete


@pytest.mark.parametrize("sweep", SWEEPS)
def test_an_unreadable_confirmation_is_not_closed(
    sweep: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fail closed: a book that cannot be read after the close proves nothing."""
    broker = _ScriptedBroker({10: 5000})
    broker.fail_reads_after_close = True
    adapter = _adapter(broker, monkeypatch)
    _settle(monkeypatch, window=0.0)

    outcome = _run_sweep(adapter, sweep, [10])

    assert outcome.completed == 0
    assert not outcome.complete
    assert _confirm_labels(outcome.unknown) == (
        "position:10:close-confirm-unreadable",
    )


def test_the_default_settle_window_is_ten_seconds() -> None:
    assert ctrader_module._CLOSE_CONFIRM_SETTLE_SECONDS == 10.0


# ── #740 mutation round: boundaries, buckets, logs, labels ─────────────────


class _FakeClock:
    """A deterministic ``time.monotonic`` / ``asyncio.sleep`` for the adapter module.

    Only the adapter module's own ``time`` and ``asyncio`` names are replaced
    (never the real modules, which the event loop itself uses). ``sleep``
    advances the clock instead of waiting, so the real settle window and poll
    interval can be exercised without any real time passing.
    """

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.now = 1000.0
        self.sleeps: list[float] = []
        clock = self

        class _Time:
            def __getattr__(self, name: str) -> Any:
                return getattr(time, name)

            @staticmethod
            def monotonic() -> float:
                return clock.now

        class _Asyncio:
            def __getattr__(self, name: str) -> Any:
                return getattr(asyncio, name)

            @staticmethod
            async def sleep(delay: float) -> None:
                clock.sleeps.append(delay)
                clock.now += delay

        monkeypatch.setattr(ctrader_module, "time", _Time())
        monkeypatch.setattr(ctrader_module, "asyncio", _Asyncio())


@pytest.mark.parametrize("sweep", SWEEPS)
def test_a_close_is_judged_at_the_deadline_with_one_read_and_no_sleep(
    sweep: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A frozen clock sits exactly on the deadline: ``now >= deadline``.

    With a zero window the confirmation reads once and stops - a loop that
    needed ``now > deadline`` would keep polling (and the broker guard fails
    it) instead of reporting the unconfirmed close.
    """
    broker = _ScriptedBroker({10: 5000})
    broker.script[10] = "reject"
    broker.max_reads = 6
    adapter = _adapter(broker, monkeypatch)
    _settle(monkeypatch, window=0.0)
    clock = _FakeClock(monkeypatch)

    outcome = _run_sweep(adapter, sweep, [10])

    assert _confirm_labels(outcome.failed) == ("position:10:close-not-confirmed",)
    assert not _confirm_labels(outcome.unknown)
    assert clock.sleeps == []


@pytest.mark.parametrize("sweep", SWEEPS)
def test_a_fill_seen_by_the_first_confirmation_read_ends_the_wait(
    sweep: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    broker = _ScriptedBroker({10: 5000})
    adapter = _adapter(broker, monkeypatch)
    clock = _FakeClock(monkeypatch)

    outcome = _run_sweep(adapter, sweep, [10])

    assert outcome.completed == 1
    assert outcome.complete
    assert clock.sleeps == []


@pytest.mark.parametrize("sweep", SWEEPS)
def test_the_default_window_counts_a_fill_before_ten_seconds(
    sweep: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Default constants: the 19th confirmation read lands at t=9.0 s."""
    broker = _ScriptedBroker({10: 5000})
    broker.script[10] = ("fill_after", 18)
    adapter = _adapter(broker, monkeypatch)
    clock = _FakeClock(monkeypatch)

    outcome = _run_sweep(adapter, sweep, [10])

    assert outcome.completed == 1
    assert outcome.complete
    assert clock.sleeps
    assert set(clock.sleeps) == {ctrader_module._CLOSE_CONFIRM_POLL_SECONDS}


@pytest.mark.parametrize("sweep", SWEEPS)
def test_the_default_window_ends_at_ten_seconds(
    sweep: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Default constants: the read at t=10.0 s is the last one.

    The 22nd read would land at t=10.5 s; a window that is longer, shorter or
    exclusive of its own deadline changes the answer.
    """
    broker = _ScriptedBroker({10: 5000})
    broker.script[10] = ("fill_after", 21)
    adapter = _adapter(broker, monkeypatch)
    clock = _FakeClock(monkeypatch)

    outcome = _run_sweep(adapter, sweep, [10])

    assert outcome.completed == 0
    assert _confirm_labels(outcome.failed) == ("position:10:close-not-confirmed",)
    assert clock.now - 1000.0 == 10.0


@pytest.mark.parametrize("sweep", SWEEPS)
def test_a_volume_that_did_not_shrink_is_not_a_partial_fill(
    sweep: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Remaining == requested is an unconfirmed close, and so is a larger one.

    On a netted account a sibling's entry can grow the position while the
    close is pending; that is not a partial fill of ours.
    """
    for remaining in (5000, 8000):
        broker = _ScriptedBroker({10: 5000})
        broker.script[10] = ("partial", remaining)
        adapter = _adapter(broker, monkeypatch)
        _settle(monkeypatch, window=0.0)

        outcome = _run_sweep(adapter, sweep, [10])

        assert _confirm_labels(outcome.failed) == (
            "position:10:close-not-confirmed",
        ), remaining


@pytest.mark.parametrize("sweep", ("close_all_positions", "flatten_symbols"))
def test_unconfirmed_closes_are_reported_in_position_id_order(
    sweep: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    broker = _ScriptedBroker({12: 7000, 10: 5000, 11: 6000})
    for position_id in (10, 11, 12):
        broker.script[position_id] = "reject"
    adapter = _adapter(broker, monkeypatch)
    _settle(monkeypatch, window=0.0)

    outcome = _run_sweep(adapter, sweep, [10, 11, 12])

    assert _confirm_labels(outcome.failed) == (
        "position:10:close-not-confirmed",
        "position:11:close-not-confirmed",
        "position:12:close-not-confirmed",
    )


@pytest.mark.parametrize("sweep", ("close_all_positions", "flatten_symbols"))
def test_unreadable_confirmations_are_reported_in_position_id_order(
    sweep: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    broker = _ScriptedBroker({12: 7000, 10: 5000, 11: 6000})
    broker.fail_reads_after_close = True
    adapter = _adapter(broker, monkeypatch)
    _settle(monkeypatch, window=0.0)

    outcome = _run_sweep(adapter, sweep, [10, 11, 12])

    assert _confirm_labels(outcome.unknown) == (
        "position:10:close-confirm-unreadable",
        "position:11:close-confirm-unreadable",
        "position:12:close-confirm-unreadable",
    )


@pytest.mark.parametrize("sweep", SWEEPS)
def test_an_unreadable_confirmation_is_logged_at_error_per_position(
    sweep: str, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    broker = _ScriptedBroker({10: 5000, 11: 6000})
    broker.fail_reads_after_close = True
    adapter = _adapter(broker, monkeypatch)
    _settle(monkeypatch, window=0.0)

    with caplog.at_level(logging.DEBUG, logger=ctrader_module.logger.name):
        _run_sweep(adapter, sweep, [10, 11])

    errors = [
        r
        for r in caplog.records
        if r.levelno == logging.ERROR and "could not be confirmed" in r.getMessage()
    ]
    assert sorted(r.data["position_id"] for r in errors) == [10, 11]  # type: ignore[attr-defined]
    assert all(
        r.data["account_id"] == adapter.account_config_id  # type: ignore[attr-defined]
        for r in errors
    )


@pytest.mark.parametrize("sweep", SWEEPS)
def test_an_unconfirmed_close_logs_its_volumes_as_structured_data(
    sweep: str, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    broker = _ScriptedBroker({10: 5000})
    broker.script[10] = ("partial", 2000)
    adapter = _adapter(broker, monkeypatch)
    _settle(monkeypatch, window=0.0)

    with caplog.at_level(logging.DEBUG, logger=ctrader_module.logger.name):
        _run_sweep(adapter, sweep, [10])

    [record] = [
        r
        for r in caplog.records
        if r.levelno == logging.ERROR and "did not confirm" in r.getMessage()
    ]
    assert record.data == {  # type: ignore[attr-defined]
        "account_id": adapter.account_config_id,
        "position_id": 10,
        "requested_volume": 5000,
        "remaining_volume": 2000,
    }


def test_confirming_no_accepted_closes_reads_and_sleeps_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    broker = _ScriptedBroker({10: 5000})
    adapter = _adapter(broker, monkeypatch)
    clock = _FakeClock(monkeypatch)

    result = asyncio.run(adapter._confirm_closes({}))

    assert result == (set(), [], [])
    assert broker.reads == 0
    assert clock.sleeps == []


@pytest.mark.parametrize("sweep", SWEEPS)
def test_a_close_that_is_never_sent_is_not_confirmed_against_the_book(
    sweep: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every close refused: nothing is awaited, so the book is not re-read."""
    broker = _ScriptedBroker({10: 5000})
    adapter = _adapter(broker, monkeypatch)

    async def _refuse(_position: Any) -> tuple[str, str]:
        return "failed", "position:10"

    adapter._close_position_proto = _refuse  # type: ignore[method-assign]
    clock = _FakeClock(monkeypatch)
    reads_before = broker.reads

    outcome = _run_sweep(adapter, sweep, [10])

    assert outcome.completed == 0
    assert "position:10" in outcome.failed
    assert clock.sleeps == []
    # close_positions / flatten_symbols read the book for their own pre-close
    # snapshot and post-close rebuild, never for a confirmation.
    assert broker.reads - reads_before <= 3


@pytest.mark.parametrize("sweep", SWEEPS)
def test_each_unsuccessful_close_bucket_lands_in_its_own_outcome_field(
    sweep: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    broker = _ScriptedBroker({10: 5000, 11: 6000, 12: 7000, 13: 8000})
    adapter = _adapter(broker, monkeypatch)
    _settle(monkeypatch, window=0.0)
    buckets = {
        10: ("unidentified", "position:10:volume"),
        11: ("failed", "position:11"),
        12: ("unknown", "position:12"),
    }
    real = adapter._close_position_proto

    async def _scripted(position: Any) -> tuple[str, str]:
        if position.positionId in buckets:
            return buckets[position.positionId]
        return await real(position)

    adapter._close_position_proto = _scripted  # type: ignore[method-assign]

    outcome = _run_sweep(adapter, sweep, [10, 11, 12, 13])

    assert outcome.completed == 1  # only 13 was sent and confirmed
    assert "position:10:volume" in outcome.unidentified
    assert "position:11" in outcome.failed
    assert "position:12" in outcome.unknown
    assert not outcome.complete


@pytest.mark.parametrize("sweep", SWEEPS)
def test_an_accepted_close_that_cannot_be_tracked_is_reported_not_dropped(
    sweep: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Defensive: ``accepted`` for a position whose volume cannot be read.

    ``_close_position_proto`` never does this today, but a position that is
    accepted yet untracked must not vanish from the outcome - that would read
    as a complete sweep over exposure nobody confirmed.
    """
    broker = _ScriptedBroker({10: 5000})
    adapter = _adapter(broker, monkeypatch)
    _settle(monkeypatch, window=0.0)

    async def _accepted(_position: Any) -> tuple[str, str]:
        return "accepted", "10"

    adapter._close_position_proto = _accepted  # type: ignore[method-assign]
    adapter._position_volume = lambda _position: None  # type: ignore[method-assign]

    outcome = _run_sweep(adapter, sweep, [10])

    assert outcome.completed == 0
    assert "position:10:close-untracked" in outcome.unidentified
    assert not outcome.complete


def _pos(position_id: Any, volume: Any) -> Any:
    return SimpleNamespace(
        positionId=position_id,
        tradeData=None if volume is None else SimpleNamespace(volume=volume),
    )


@pytest.mark.parametrize(
    ("position", "label"),
    [
        (_pos("bad", 5000), "position:'bad'"),
        (_pos(0, 5000), "position:0"),
        (_pos(10, "bad"), "position:10:volume"),
        (_pos(10, 0), "position:10:volume"),
        (_pos(10, None), "position:10:volume"),
    ],
)
def test_a_position_with_an_unreadable_id_or_volume_is_never_sent_a_close(
    position: Any, label: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    broker = _ScriptedBroker({})
    adapter = _adapter(broker, monkeypatch)

    bucket, got = asyncio.run(adapter._close_position_proto(position))

    assert (bucket, got) == ("unidentified", label)
    assert broker.close_requests == []


@pytest.mark.parametrize("sweep", SWEEPS)
def test_an_unreadable_volume_is_reported_unidentified_by_every_sweep(
    sweep: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    broker = _ScriptedBroker({10: 5000})
    adapter = _adapter(broker, monkeypatch)
    _settle(monkeypatch, window=0.0)
    real_read = broker.read

    def _read() -> list[Any]:
        rows = real_read()
        for row in rows:
            row.tradeData.volume = "junk"
        return rows

    broker.read = _read  # type: ignore[method-assign]

    outcome = _run_sweep(adapter, sweep, [10])

    assert "position:10:volume" in outcome.unidentified
    assert outcome.completed == 0
    assert broker.close_requests == []


# ── #740 mutation round 2: the post-close book rebuild ─────────────────────


@pytest.mark.parametrize("sweep", ("close_positions", "flatten_symbols"))
def test_the_scoped_sweeps_rebuild_the_book_maps_after_confirming_the_closes(
    sweep: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The stale pre-sweep maps are replaced by the post-close book.

    Closed 10 drops out (map and orders cache), the foreign GBPUSD position
    11 survives, and 12 - advertised by the stale maps but absent from the
    fresh read - is gone from the maps while its orders-cache entry stays
    (only this sweep's own closes are evicted).
    """
    broker = _ScriptedBroker({10: 5000, 11: 6000})
    broker.symbol_ids = {11: 2}
    adapter = _adapter(broker, monkeypatch)
    _settle(monkeypatch, window=0.0)
    adapter._position_ids_by_symbol = {"EURUSD": (10, 12), "GBPUSD": (11,)}
    adapter._position_volumes = {10: 5000, 11: 6000, 12: 7000}
    adapter._position_open_ms = {10: 1, 11: 2, 12: 3}
    for position_id in (10, 11, 12):
        adapter._position_orders_cache[position_id] = (0.0, object(), 1, None)

    outcome = _run_sweep(adapter, sweep, [10])

    assert outcome.completed == 1
    assert outcome.complete
    assert adapter._position_ids_by_symbol == {"GBPUSD": (11,)}
    assert adapter._position_volumes == {11: 6000}
    assert set(adapter._position_orders_cache) == {11, 12}


@pytest.mark.parametrize("sweep", ("close_positions", "flatten_symbols"))
def test_a_confirmed_close_is_not_resurrected_by_a_stale_rebuild_read(
    sweep: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The rebuild skips ids this sweep confirmed closed.

    The confirmation read saw position 10 gone; a later, lagging read lists
    it again. Rebuilding from that row would pin exits to a dead id, and make
    ``flatten_symbols`` report a symbol the broker already flattened.
    """
    broker = _ScriptedBroker({10: 5000})
    broker.ghosts = {10: 5000}
    # read 1 pre-close, read 2 the confirmation, read 3 the rebuild
    broker.ghosts_from_read = 3
    adapter = _adapter(broker, monkeypatch)
    _settle(monkeypatch, window=0.0)

    outcome = _run_sweep(adapter, sweep, [10])

    assert outcome.completed == 1
    assert outcome.complete
    assert adapter._position_ids_by_symbol == {}
    assert adapter._position_volumes == {}
