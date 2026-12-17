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
        if self.fail_reads_after_close and self._closes_sent:
            raise RuntimeError("reconcile unavailable")
        for position_id in list(self._reads_since_close):
            self._reads_since_close[position_id] += 1
            action = self.script[position_id]
            if self._reads_since_close[position_id] > action[1]:
                self.volumes.pop(position_id, None)
                del self._reads_since_close[position_id]
        return [
            SimpleNamespace(
                positionId=position_id,
                price=1.085,
                tradeData=SimpleNamespace(symbolId=1, volume=volume, tradeSide=0),
            )
            for position_id, volume in self.volumes.items()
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
    adapter._symbol_name_to_id = {"EURUSD": 1}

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
    assert any("position:10" in label for label in outcome.failed)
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
    assert any("position:10" in label and "2000" in label for label in outcome.failed)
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


def test_the_default_settle_window_is_ten_seconds() -> None:
    assert ctrader_module._CLOSE_CONFIRM_SETTLE_SECONDS == 10.0
