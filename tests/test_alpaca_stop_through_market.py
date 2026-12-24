"""Issue #770: a recorded stop that cannot go back because the market is through it.

An exit releases the position's bracket before it is submitted. When the exit is then
refused, or the process dies in between, the recorded stop is put back. Alpaca refuses a
stop the market has already moved through (``42210000 stop price must be less than current
price``), so the position stayed open and unprotected (Sentry TRADING-PLATFORM-2W/2X: NVDA,
stop 128.67, market 128.16). Maintainer decision 2026-12-22: close at market during the
regular session, and alert.

The tests run the real exit, recovery and maintenance paths against the shared broker fake
and a real (isolated) ledger database, so the fill booking and the persisted marker are the
production ones.
"""

from __future__ import annotations

import asyncio
import json
import logging
import types
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from typing import Any
from uuid import UUID, uuid4

import pytest
from alpaca.common.exceptions import APIError
from alpaca.trading.enums import OrderClass, OrderSide, OrderStatus, OrderType

import live_runner.alpaca_adapter as alpaca_module
from live_runner.alpaca_adapter import AlpacaLiveAdapter
from live_runner.base_adapter import EXIT_REPROTECTION_METADATA_KEY
from live_runner.refused_stops import (
    RefusedStop,
    add_refused_stop,
    exit_shortfall,
    marker_levels_are_single,
    parse_refused_stops,
    reduce_closed_stops,
    refusal_says_through_market,
    stop_is_through_market,
)
from shared.models import LiveExecution, LiveSignal
from tests.builders import make_live_signal
from tests.conftest import seed_live_deployments
from tests.fakes.alpaca import (
    FakeAlpacaOrder,
    FakeAlpacaPositionRow,
    FakeAlpacaTradeUpdate,
    FakeAlpacaTradingClient,
)

ACCOUNT = "fixture-account"
DEP = "11111111-1111-4111-8111-aaaaaaaaaaaa"
OTHER_DEP = "22222222-2222-4222-8222-bbbbbbbbbbbb"
SYMBOL = "NVDA"
QTY = 379.0
STOP = 128.67
TARGET = 140.0
MARKET = 128.16
#: Entries precede every order; recent, or the maintenance pass would replace the
#: re-placed protection as nearing Alpaca's 90-day cancel.
T0 = datetime.now(timezone.utc) - timedelta(minutes=30)


def _api_error(code: int, message: str, status_code: int) -> APIError:
    http_error = types.SimpleNamespace(
        response=types.SimpleNamespace(status_code=status_code), request=None
    )
    return APIError(json.dumps({"code": code, "message": message}), http_error=http_error)


def _text(raw: Any) -> str:
    return str(getattr(raw, "value", raw) or "").lower()


class _Broker(FakeAlpacaTradingClient):
    """The shared fake plus the two submit rules this issue is about."""

    def __init__(self, **kwargs: Any) -> None:
        # A close may never flip the position; a fake that allowed shorting would
        # hide it, one that refuses it would mask it as a refusal. Both sides are
        # asserted on the position instead.
        kwargs.setdefault("allow_shorting", True)
        super().__init__(**kwargs)
        self.refuse_market: list[Exception] = []
        #: Accept the next market order, then lose the response.
        self.lose_market_response = False
        self.stop_refusals = 0
        self.stop_refusal_text: str | None = None

    def submit_order(self, order_data: Any = None) -> FakeAlpacaOrder:
        coid = str(getattr(order_data, "client_order_id", "") or "")
        if coid and any(order.client_order_id == coid for order in self.book()):
            raise _api_error(42210000, "client_order_id must be unique", 422)
        if _text(getattr(order_data, "type", "")) == "market":
            if self.refuse_market:
                raise self.refuse_market.pop(0)
            order = super().submit_order(order_data)
            if self.lose_market_response:
                self.lose_market_response = False
                raise TimeoutError("read timed out")
            return order
        stop_loss = getattr(order_data, "stop_loss", None)
        stop = getattr(order_data, "stop_price", None) or getattr(stop_loss, "stop_price", None)
        if stop is not None:
            selling = _text(order_data.side) == "sell"
            mark = self._mark_price(SYMBOL)
            if (selling and stop >= mark) or (not selling and stop <= mark):
                self.stop_refusals += 1
                raise _api_error(
                    42210000,
                    self.stop_refusal_text
                    or f"stop price must be {'less' if selling else 'greater'} "
                    "than current price",
                    422,
                )
        return super().submit_order(order_data)

    @property
    def market_orders(self) -> list[FakeAlpacaOrder]:
        return [o for o in self.submissions if _text(o.order_type) == "market"]

    @property
    def resting(self) -> list[FakeAlpacaOrder]:
        gone = {"filled", "canceled", "expired", "rejected", "replaced"}
        return [o for o in self.orders if _text(o.status) not in gone]


class _World:
    """One account: ledger, broker, quote and session, plus restartable adapters."""

    def __init__(self, database: Any, monkeypatch: pytest.MonkeyPatch, *, long: bool) -> None:
        self.database = database
        self.monkeypatch = monkeypatch
        self.long = long
        self.stop = STOP
        self.target = TARGET if long else 120.0
        self.quote_error: Exception | None = None
        self.quote_age = 0.0
        self.session = "open"
        self.sign = 1.0 if long else -1.0
        self.entry_side = OrderSide.BUY if long else OrderSide.SELL
        self.exit_side = OrderSide.SELL if long else OrderSide.BUY
        self.entry_id = self.persist_entry(DEP, QTY)
        self.broker = _Broker(
            positions=[FakeAlpacaPositionRow(SYMBOL, self.sign * QTY, avg_entry_price=130.0)],
            # The market is on the safe side until a test moves it.
            mark_prices={SYMBOL: 130.0 if long else 127.0},
        )
        self.broker.now = T0 + timedelta(minutes=20)
        self.adapter = self.new_adapter()

    def persist_entry(self, deployment_id: str, qty: float) -> str:
        order_id = str(uuid4())
        signal_id, created = self.database.save_live_signal(
            make_live_signal(
                deployment_id=deployment_id,
                symbol=SYMBOL,
                action="buy" if self.long else "sell",
                theoretical_price=130.0,
                timestamp=T0,
                metadata={"broker_order_id": order_id},
            )
        )
        assert created
        assert self.database.save_live_execution(
            LiveExecution(
                signal_id=UUID(signal_id),
                actual_price=130.0,
                actual_price_observed="observed",
                filled_qty=qty,
                commission=0.0,
                timestamp=T0,
                broker_order_id=order_id,
                dedupe_key=f"alpaca:order:{order_id}:fill:cum:{qty:.8f}",
            )
        )
        return signal_id

    def new_adapter(self) -> AlpacaLiveAdapter:
        """A fresh process: nothing in memory survives, the database does."""
        adapter = AlpacaLiveAdapter(api_key="k", secret_key="s", paper=True, account_id=ACCOUNT)
        adapter._connected = True
        adapter._trading_client = self.broker

        async def _quote(_symbol: str):
            if self.quote_error is not None:
                raise self.quote_error
            mark = self.broker._mark_price(SYMBOL)
            return alpaca_module.LiveQuote(
                bid=mark,
                ask=mark,
                timestamp=datetime.now(timezone.utc) - timedelta(seconds=self.quote_age),
            )

        self.monkeypatch.setattr(adapter, "get_quote", _quote)
        self.monkeypatch.setattr(adapter, "_heal_market_state", lambda _symbol: self.session)
        self.adapter = adapter
        return adapter

    def rest_bracket(self, qty: float = QTY) -> None:
        """The filled entry's bracket: the target rests, the stop leg is ``held``."""
        parent = FakeAlpacaOrder(
            id=str(uuid4()),
            client_order_id=self.entry_id,
            symbol=SYMBOL,
            side=self.entry_side,
            order_class=OrderClass.BRACKET,
            qty=qty,
            status=OrderStatus.FILLED,
            filled_qty=qty,
            filled_avg_price=130.0,
            filled_at=self.broker.now,
            submitted_at=self.broker.now,
        )
        for order_type, status, levels in (
            (OrderType.STOP, OrderStatus.HELD, {"stop_price": self.stop}),
            (OrderType.LIMIT, OrderStatus.NEW, {"limit_price": self.target}),
        ):
            parent.legs.append(
                FakeAlpacaOrder(
                    id=str(uuid4()),
                    client_order_id=str(uuid4()),
                    symbol=SYMBOL,
                    side=self.exit_side,
                    order_type=order_type,
                    order_class=OrderClass.BRACKET,
                    qty=qty,
                    status=status,
                    submitted_at=self.broker.now,
                    parent_order_id=parent.id,
                    **levels,
                )
            )
        self.broker.orders.append(parent)
        self._cancel_the_pair_together(parent)

    def _cancel_the_pair_together(self, parent: FakeAlpacaOrder) -> None:
        real_cancel = self.broker._cancel

        def _cancel(order_id: str) -> None:
            real_cancel(order_id)
            if any(leg.id == order_id for leg in parent.legs):
                for leg in parent.legs:
                    if _text(leg.status) not in {"filled", "canceled"}:
                        leg.status = OrderStatus.CANCELED

        self.broker._cancel = _cancel  # type: ignore[method-assign]

    def exit_signal(self, qty: float = QTY) -> LiveSignal:
        return make_live_signal(
            deployment_id=DEP,
            symbol=SYMBOL,
            action="sell" if self.long else "buy",
            theoretical_price=MARKET,
            timestamp=T0 + timedelta(minutes=10),
            metadata={
                "exit_only": True,
                "risk_sizing_mode": "exit_only",
                "signal_intent": "exit",
                "qty": qty,
                "explicit_qty": qty,
            },
        )

    def persist_marker(self, *, qty: float = QTY, **marker: Any) -> str:
        """What a crash between the release and the restore leaves behind."""
        side = "sell" if self.long else "buy"
        signal = self.exit_signal(qty)
        metadata = dict(signal.metadata or {})
        metadata[EXIT_REPROTECTION_METADATA_KEY] = {
            "side": side,
            "stop_price": self.stop,
            "stop_limit_price": None,
            "take_profit_price": self.target,
            "position_qty": qty,
            "exit_qty": qty,
            "reprotect_qty": 0.0,
            "entry_signal_id": self.entry_id,
            "protection": [
                {
                    "kind": "stop",
                    "order_type": "stop",
                    "stop_price": self.stop,
                    "limit_price": None,
                    "qty": qty,
                },
                {
                    "kind": "tp",
                    "order_type": "limit",
                    "stop_price": None,
                    "limit_price": self.target,
                    "qty": qty,
                },
            ],
            **marker,
        }
        signal_id, created = self.database.save_live_signal(
            signal.model_copy(update={"metadata": metadata})
        )
        assert created
        return signal_id

    def move_through_the_stop(self) -> None:
        self.broker.set_mark_price(SYMBOL, MARKET if self.long else 129.20)

    def move_back(self) -> None:
        self.broker.set_mark_price(SYMBOL, 130.0 if self.long else 127.0)

    def refused_exit(self, qty: float = QTY, error: Exception | None = None) -> str:
        """An exit the broker refuses after its protection was released."""
        self.rest_bracket()
        self.move_through_the_stop()
        self.broker.refuse_market.append(
            error or _api_error(40310000, "trade denied due to pattern day trading", 403)
        )
        signal = self.exit_signal(qty)
        with pytest.raises((APIError, TimeoutError)):
            asyncio.run(self.adapter.submit_order(signal, qty=qty))
        return str(signal.id)

    def restart(self) -> None:
        self.new_adapter()
        asyncio.run(self.adapter._run_exit_reprotection_recovery())

    def tick(self) -> None:
        """One pass of the daemon's protective-stop maintenance loop."""
        asyncio.run(self.adapter.maintain_protective_stops())

    @property
    def position(self) -> float:
        return self.broker.position(SYMBOL)

    @property
    def ledger(self) -> float:
        return self.database.get_live_deployment_net_filled_qty(DEP, SYMBOL)

    def marker(self) -> dict[str, Any] | None:
        rows = self.database.list_pending_exit_reprotections(ACCOUNT)
        return rows[0]["marker"] if rows else None


@pytest.fixture(autouse=True)
def _no_broker_settle_waits(monkeypatch):
    """The bounded re-reads keep their attempts; only the pause between them goes."""
    monkeypatch.setattr(alpaca_module, "_EXIT_MARKER_REREAD_INTERVAL_SECONDS", 0.0)
    monkeypatch.setattr(alpaca_module, "_HEAL_CLOSE_LOOKUP_RETRY_SECONDS", 0.0)


@pytest.fixture
def world(isolated_db, monkeypatch):
    database = isolated_db[0]
    seed_live_deployments(database, [DEP, OTHER_DEP])
    return _World(database, monkeypatch, long=True)


@pytest.fixture
def short_world(isolated_db, monkeypatch):
    database = isolated_db[0]
    seed_live_deployments(database, [DEP, OTHER_DEP])
    return _World(database, monkeypatch, long=False)


def _pages(caplog) -> list[logging.LogRecord]:
    return [
        r
        for r in caplog.records
        if r.levelno >= logging.ERROR or (getattr(r, "data", None) or {}).get("alert")
    ]


def _close_alerts(caplog) -> list[dict[str, Any]]:
    return [
        r.data
        for r in caplog.records
        if r.levelno == logging.CRITICAL
        and (getattr(r, "data", None) or {}).get("alert") == "stop_through_market_close"
        and r.data.get("reason") == "closing_at_market"
    ]


def _alert_reasons(caplog) -> list[str]:
    return [
        str(r.data.get("reason"))
        for r in caplog.records
        if (getattr(r, "data", None) or {}).get("alert") == "stop_through_market_close"
    ]


def _fill(world: _World) -> list[FakeAlpacaTradeUpdate]:
    return world.broker.advance(5.0)


# ── the reported case ────────────────────────────────────────────────────────


def test_a_refused_exit_with_the_market_through_the_stop_closes_at_market(
    world, caplog
) -> None:
    with caplog.at_level(logging.INFO):
        world.refused_exit()
        assert len(world.broker.market_orders) == 1
        close = world.broker.market_orders[0]
        assert float(close.qty) == QTY
        assert _text(close.side) == "sell"
        assert _text(close.time_in_force) == "day"
        assert close.client_order_id.startswith(f"{world.entry_id}-reprotect-close-")
        # Submitted is not proven: the record stays until the fill is.
        assert world.marker() is not None

        _fill(world)
        world.tick()

    assert world.position == 0.0
    assert world.ledger == pytest.approx(0.0)
    assert world.marker() is None
    alerts = _close_alerts(caplog)
    assert len(alerts) == 1
    assert alerts[0]["symbol"] == SYMBOL
    assert alerts[0]["qty"] == QTY
    assert alerts[0]["stop_prices"] == [STOP]
    assert alerts[0]["bid"] == MARKET
    assert alerts[0]["ask"] == MARKET


def test_restart_recovery_closes_when_the_recorded_stop_is_refused(world, caplog) -> None:
    world.persist_marker()
    world.move_through_the_stop()
    world.broker.fill_seconds = 0.0

    with caplog.at_level(logging.INFO):
        world.restart()

    assert [float(o.qty) for o in world.broker.market_orders] == [QTY]
    assert world.position == 0.0
    assert world.ledger == pytest.approx(0.0)
    assert world.marker() is None
    assert len(_close_alerts(caplog)) == 1


@pytest.mark.parametrize("path", ["refused_exit", "restart"])
def test_a_short_position_is_bought_back(short_world, caplog, path) -> None:
    world = short_world
    if path == "refused_exit":
        world.refused_exit()
    else:
        world.persist_marker()
        world.move_through_the_stop()
        world.restart()
    _fill(world)
    world.tick()

    assert [_text(o.side) for o in world.broker.market_orders] == ["buy"]
    assert world.position == 0.0
    assert world.ledger == pytest.approx(0.0)
    assert world.marker() is None


# ── no close without proof ───────────────────────────────────────────────────


def test_a_market_that_recovered_gets_its_stop_back_and_no_close(world) -> None:
    world.session = "closed"
    world.refused_exit()
    assert world.broker.market_orders == []
    assert world.marker() is not None

    world.move_back()
    world.session = "open"
    world.tick()

    assert world.broker.market_orders == []
    assert world.position == QTY
    (oco,) = [o for o in world.broker.resting if _text(o.order_class) == "oco"]
    assert float(oco.qty) == QTY
    assert float(oco.limit_price) == TARGET
    assert float(oco.legs[0].stop_price) == STOP
    assert world.marker() is None


@pytest.mark.parametrize("problem", ["missing", "stale"])
def test_without_a_usable_quote_nothing_is_sold(world, caplog, problem) -> None:
    """The broker's refusal does not name the reason, and no quote proves it."""
    world.broker.stop_refusal_text = "order rejected"
    if problem == "missing":
        world.quote_error = ValueError("no quote")
    else:
        world.quote_age = 3600.0

    with caplog.at_level(logging.INFO):
        world.refused_exit()
        for _ in range(3):
            world.tick()
    assert world.broker.market_orders == []
    assert world.position == QTY
    assert world.marker() is not None
    assert any("UNPROTECTED" in r.getMessage() or "unprotected" in r.getMessage()
               for r in _pages(caplog))

    # The quote comes back and the condition still holds.
    world.quote_error = None
    world.quote_age = 0.0
    world.tick()
    assert [float(o.qty) for o in world.broker.market_orders] == [QTY]


def test_the_brokers_explicit_refusal_is_proof_without_a_quote(world, caplog) -> None:
    world.quote_error = ValueError("no quote")
    world.refused_exit()
    (alert,) = _close_alerts(caplog)
    assert alert["bid"] is None
    assert [float(o.qty) for o in world.broker.market_orders] == [QTY]


def test_a_fresh_quote_on_the_safe_side_overrules_the_refusal(world) -> None:
    """A refusal and a quote that disagree prove nothing: do not sell."""
    world.rest_bracket()
    world.move_through_the_stop()

    async def _safe_quote(_symbol: str):
        return alpaca_module.LiveQuote(
            bid=STOP + 0.5, ask=STOP + 0.6, timestamp=datetime.now(timezone.utc)
        )

    world.monkeypatch.setattr(world.adapter, "get_quote", _safe_quote)
    world.broker.refuse_market.append(_api_error(40310000, "denied", 403))
    with pytest.raises(APIError):
        asyncio.run(world.adapter.submit_order(world.exit_signal(), qty=QTY))

    assert world.broker.market_orders == []
    assert world.marker() is not None


def test_a_closed_session_waits_for_the_open_without_paging_each_pass(world, caplog) -> None:
    world.persist_marker()
    world.move_through_the_stop()
    world.session = "closed"
    with caplog.at_level(logging.INFO):
        world.restart()
        first = len(_pages(caplog))
        assert first >= 1
        for _ in range(5):
            world.adapter._expired_stop_heal_last_run = float("-inf")
            world.tick()
        assert len(_pages(caplog)) == first
    assert world.broker.market_orders == []

    world.session = "open"
    world.tick()

    assert [float(o.qty) for o in world.broker.market_orders] == [QTY]
    _fill(world)
    world.tick()
    assert world.position == 0.0
    assert world.marker() is None


# ── how much is closed ───────────────────────────────────────────────────────


def test_only_the_remaining_position_is_closed(world) -> None:
    """A manual sale shrank the position after the marker was written."""
    world.persist_marker()
    world.move_through_the_stop()
    world.broker.positions[SYMBOL].qty = 100.0
    world.restart()
    _fill(world)
    world.tick()

    assert [float(o.qty) for o in world.broker.market_orders] == [100.0]
    assert world.position == 0.0


def test_the_remainder_of_a_partial_exit_is_closed_once_the_exit_is_done(world) -> None:
    """The exit went through; the stop for what is left was refused."""
    world.rest_bracket()
    world.move_through_the_stop()
    signal = world.exit_signal(79.0)
    asyncio.run(world.adapter.submit_order(signal, qty=79.0))
    assert [float(o.qty) for o in world.broker.market_orders] == [79.0]

    # The exit has not filled: nothing may be sold beside it.
    world.tick()
    assert len(world.broker.market_orders) == 1

    for update in _fill(world):
        asyncio.run(world.adapter._on_trade_update(update))
    world.tick()
    assert [float(o.qty) for o in world.broker.market_orders] == [79.0, 300.0]
    _fill(world)
    world.tick()
    assert world.position == 0.0
    assert world.ledger == pytest.approx(0.0)


def _partial_exit_dies(world: _World, *, filled: float) -> None:
    """A 79-share exit ends short; the stop for the planned 300 was refused."""
    world.rest_bracket()
    world.move_through_the_stop()
    asyncio.run(world.adapter.submit_order(world.exit_signal(79.0), qty=79.0))
    (exit_order,) = world.broker.market_orders
    exit_order.status = OrderStatus.CANCELED
    exit_order.filled_qty = filled
    exit_order.canceled_at = world.broker.now
    world.broker.positions[SYMBOL].qty = (QTY - filled) * (1 if world.long else -1)


@pytest.mark.parametrize("filled", [0.0, 20.0])
@pytest.mark.parametrize("restart", [False, True])
@pytest.mark.parametrize("fixture", ["world", "short_world"])
def test_a_recovered_market_covers_what_an_exit_left_unsold(
    request, fixture, filled, restart
) -> None:
    world = request.getfixturevalue(fixture)
    _partial_exit_dies(world, filled=filled)
    world.move_back()
    if restart:
        world.restart()
    world.tick()

    stops = [o for o in world.broker.resting if o.stop_price or o.legs]
    assert sum(float(o.qty) for o in stops) == QTY - filled
    assert len(world.broker.market_orders) == 1
    assert world.marker() is None

    world.restart()
    world.tick()
    assert [o for o in world.broker.resting if o.stop_price or o.legs] == stops


def test_the_retry_of_a_refused_stop_survives_a_used_up_order_id(world, monkeypatch) -> None:
    """Alpaca never takes a client order id twice, also not after its order died."""
    world.persist_marker(refused_stops=[{"stop_price": STOP, "qty": QTY}])
    world.move_back()
    world.new_adapter()
    real_submit = world.broker.submit_order
    first: list[str] = []

    def _dead_on_arrival(order_data: Any = None):
        order = real_submit(order_data)
        for item in (order, *order.legs):
            item.status = OrderStatus.CANCELED
        first.append(str(order.client_order_id))
        return order

    monkeypatch.setattr(world.broker, "submit_order", _dead_on_arrival)
    world.tick()
    monkeypatch.setattr(world.broker, "submit_order", real_submit)
    world.tick()

    (order,) = world.broker.resting
    assert float(order.qty) == QTY
    assert str(order.client_order_id) != first[0]


def _exit_dies_after_its_stop_went_back(world: _World) -> None:
    """The stop for the planned 300 works; then the 79-share exit dies unfilled."""
    world.rest_bracket()
    asyncio.run(world.adapter.submit_order(world.exit_signal(79.0), qty=79.0))
    (exit_order,) = world.broker.market_orders
    exit_order.status = OrderStatus.CANCELED
    exit_order.canceled_at = world.broker.now
    assert (world.marker() or {}).get("protection"), "a real marker lists its candidates"


@pytest.mark.parametrize("fixture", ["world", "short_world"])
def test_a_real_exits_unsold_shares_are_topped_up_on_connect(request, fixture) -> None:
    """#832, with the marker ``submit_order`` writes."""
    world = request.getfixturevalue(fixture)
    _exit_dies_after_its_stop_went_back(world)
    world.restart()
    assert sorted(float(o.qty) for o in world.broker.resting) == [79.0, 300.0]
    assert world.marker() is None

    world.restart()
    assert sorted(float(o.qty) for o in world.broker.resting) == [79.0, 300.0]


def test_the_top_up_leaves_bare_shares_the_exit_does_not_explain(world, caplog) -> None:
    _exit_dies_after_its_stop_went_back(world)
    world.broker.positions[SYMBOL].qty = QTY + 50.0
    world.restart()
    assert [float(o.qty) for o in world.broker.resting] == [300.0]
    assert world.marker() is not None
    assert "left only 79 shares unsold" in caplog.text


def test_the_top_up_waits_when_the_exits_fill_cannot_be_read(world, monkeypatch) -> None:
    _exit_dies_after_its_stop_went_back(world)
    world.new_adapter()

    async def _unknown(*_args: Any) -> tuple[None, float]:
        return None, 0.0

    monkeypatch.setattr(world.adapter, "_marker_exit_outcome", _unknown)
    asyncio.run(world.adapter._run_exit_reprotection_recovery())
    assert [float(o.qty) for o in world.broker.resting] == [300.0]
    assert world.marker() is not None


@pytest.mark.parametrize(
    ("levels", "single"),
    [
        ({"stop_price": 190.0, "take_profit_price": 210.0}, True),
        ({"stop_price": 190.0}, False),
        ({"take_profit_price": 210.0}, False),
    ],
)
def test_a_level_missing_for_a_recorded_kind_is_ambiguous(levels, single) -> None:
    protection = [{"kind": "stop"}, {"kind": "tp"}]
    assert marker_levels_are_single({**levels, "protection": protection}) is single
    assert not marker_levels_are_single({**levels, "protection": [{"kind": None}]})


def test_the_market_close_takes_what_an_exit_left_unsold(world) -> None:
    _partial_exit_dies(world, filled=0.0)
    world.tick()
    assert [float(o.qty) for o in world.broker.market_orders] == [79.0, QTY]
    _fill(world)
    world.tick()
    world.tick()
    assert world.position == 0.0
    assert world.marker() is None
    assert len(world.broker.market_orders) == 2


def test_bare_shares_beside_an_exit_are_not_its_shortfall() -> None:
    """The symbol holds 50 more shares that never had a stop."""
    marker = {
        "position_qty": 429.0,
        "exit_qty": 79.0,
        "protection": [{"kind": "stop", "qty": 379.0}, {"kind": "tp", "qty": 379.0}],
    }
    planned = [RefusedStop(128.67, None, None, 300.0)]
    assert exit_shortfall(marker, planned, exit_filled=79.0) == 0.0
    assert exit_shortfall(marker, planned, exit_filled=20.0) == 59.0
    whole = [RefusedStop(128.67, None, None, 379.0)]
    assert exit_shortfall({**marker, "exit_qty": 379.0}, whole, exit_filled=0.0) == 0.0
    assert exit_shortfall({**marker, "protection": []}, planned, exit_filled=20.0) == 59.0


def test_a_shortfall_at_another_level_stays_its_own_stop() -> None:
    stop = RefusedStop(128.67, None, 140.0, 300.0)
    assert add_refused_stop([stop], stop._replace(qty=79.0)) == [stop._replace(qty=379.0)]
    other = RefusedStop(127.0, None, 140.0, 79.0)
    assert add_refused_stop([stop], other) == [stop, other]


def test_a_shortfall_without_one_stop_level_pages(world, caplog) -> None:
    world.persist_marker(
        stop_price=None,
        exit_qty=79.0,
        refused_stops=[{"stop_price": STOP, "qty": 300.0}],
    )
    world.move_back()
    world.restart()
    assert "exit_shortfall_without_level" in _alert_reasons(caplog)


def test_an_order_that_holds_the_refused_stop_back_is_reported(world, caplog) -> None:
    """A resting stop entry on the reducing side can stay for days."""
    world.persist_marker(refused_stops=[{"stop_price": STOP, "qty": QTY}])
    world.move_through_the_stop()
    entry = FakeAlpacaOrder(
        id="resting-entry",
        client_order_id=str(uuid4()),
        symbol=SYMBOL,
        side=OrderSide.SELL,
        order_type=OrderType.STOP,
        order_class=OrderClass.BRACKET,
        qty=10.0,
        stop_price=100.0,
        status=OrderStatus.NEW,
        submitted_at=world.broker.now,
    )
    entry.legs.append(
        FakeAlpacaOrder(
            id="resting-entry-stop",
            client_order_id=str(uuid4()),
            symbol=SYMBOL,
            side=OrderSide.BUY,
            order_type=OrderType.STOP,
            order_class=OrderClass.BRACKET,
            qty=10.0,
            stop_price=110.0,
            status=OrderStatus.HELD,
            submitted_at=world.broker.now,
            parent_order_id=entry.id,
        )
    )
    world.broker.orders.append(entry)
    world.restart()
    world.tick()
    assert _alert_reasons(caplog).count("blocked_by_other_order") == 1
    assert world.broker.market_orders == []


def test_another_deployments_shares_are_not_sold(world, caplog) -> None:
    world.persist_entry(OTHER_DEP, 50.0)
    world.broker.positions[SYMBOL].qty = QTY + 50.0
    world.persist_marker(qty=QTY + 50.0)
    world.move_through_the_stop()
    world.restart()
    _fill(world)
    world.tick()
    world.tick()

    assert [float(o.qty) for o in world.broker.market_orders] == [QTY]
    assert world.position == 50.0


def test_shares_a_working_stop_still_covers_are_not_sold(world) -> None:
    """A scale-in brought its own stop: only the uncovered shares go."""
    world.persist_entry(DEP, 100.0)
    world.broker.positions[SYMBOL].qty = QTY + 100.0
    world.persist_marker()
    world.session = "closed"
    world.move_through_the_stop()
    world.restart()
    world.broker.orders.append(
        FakeAlpacaOrder(
            id=str(uuid4()),
            client_order_id=str(uuid4()),
            symbol=SYMBOL,
            side=OrderSide.SELL,
            order_type=OrderType.STOP,
            qty=100.0,
            stop_price=120.0,
            status=OrderStatus.NEW,
            submitted_at=world.broker.now,
        )
    )
    world.session = "open"
    world.tick()
    _fill(world)
    world.tick()

    assert [float(o.qty) for o in world.broker.market_orders] == [QTY]
    assert world.position == 100.0


def _tranche(stop_price: float, qty: float) -> dict[str, Any]:
    return {
        "kind": "stop",
        "order_type": "stop",
        "stop_price": stop_price,
        "limit_price": None,
        "qty": qty,
    }


def test_only_the_pyramided_tranche_the_market_passed_is_closed(world) -> None:
    """Two entries, two stops: 128.67 is through the market, 120 is not."""
    world.persist_marker(
        stop_price=None,
        take_profit_price=None,
        protection=[_tranche(STOP, 200.0), _tranche(120.0, 179.0)],
    )
    world.move_through_the_stop()
    world.restart()
    _fill(world)
    world.tick()

    assert [float(o.qty) for o in world.broker.market_orders] == [200.0]
    assert world.position == 179.0
    (stop,) = world.broker.resting
    assert (float(stop.stop_price), float(stop.qty)) == (120.0, 179.0)
    assert world.marker() is None


def test_a_stop_accepted_and_dead_on_arrival_is_not_protection(world) -> None:
    """The broker took the call and answered with a rejected order."""
    world.persist_marker()
    world.move_through_the_stop()
    real_submit = world.broker.submit_order

    def _reject_stops(order_data: Any = None):
        if _text(getattr(order_data, "type", "")) == "market":
            return real_submit(order_data)
        return types.SimpleNamespace(id=str(uuid4()), symbol=SYMBOL, status="rejected")

    world.broker.submit_order = _reject_stops
    world.restart()
    assert [float(o.qty) for o in world.broker.market_orders] == [QTY]
    assert world.marker() is not None


def test_a_stop_with_an_unknown_outcome_blocks_the_close_in_that_pass(world) -> None:
    """The restore timed out: that stop may be working, so nothing is sold beside it."""
    world.persist_marker()
    world.move_through_the_stop()
    real_submit = world.broker.submit_order

    def _time_out_stops(order_data: Any = None):
        if _text(getattr(order_data, "type", "")) == "market":
            return real_submit(order_data)
        raise TimeoutError("read timed out")

    world.broker.submit_order = _time_out_stops
    asyncio.run(world.adapter._recover_exit_reprotections())
    assert world.broker.market_orders == []
    assert world.marker() is not None


def test_one_stop_with_an_unknown_outcome_blocks_the_close_of_another(world) -> None:
    """On a retry, 128.67 is to be closed while the 120 stop times out."""
    world.persist_marker(
        stop_price=None,
        take_profit_price=None,
        protection=[_tranche(STOP, 200.0), _tranche(120.0, 179.0)],
    )
    world.move_through_the_stop()
    real_submit = world.broker.submit_order

    def _time_out_the_lower_stop(order_data: Any = None):
        if getattr(order_data, "stop_price", None) == 120.0:
            raise TimeoutError("read timed out")
        return real_submit(order_data)

    world.broker.submit_order = _time_out_the_lower_stop
    world.restart()
    world.tick()
    assert world.broker.market_orders == []
    assert world.marker() is not None

    world.broker.submit_order = real_submit
    world.tick()
    assert [float(o.qty) for o in world.broker.market_orders] == [200.0]


def test_an_exit_that_cannot_be_looked_up_blocks_the_close(world) -> None:
    """Not knowing whether the exit still works is not proof that it is gone."""
    signal_id = world.persist_marker()
    world.move_through_the_stop()
    real_lookup = world.broker.get_order_by_client_id

    def _lookup(client_id: str):
        if client_id == signal_id:
            raise _api_error(50010000, "internal server error", 500)
        return real_lookup(client_id)

    world.broker.get_order_by_client_id = _lookup
    world.restart()
    world.tick()
    assert world.broker.market_orders == []
    assert world.marker() is not None

    world.broker.get_order_by_client_id = real_lookup
    world.tick()
    assert [float(o.qty) for o in world.broker.market_orders] == [QTY]


def test_a_working_exit_is_never_doubled(world) -> None:
    world.persist_marker()
    world.move_through_the_stop()
    world.broker.orders.append(
        FakeAlpacaOrder(
            id=str(uuid4()),
            client_order_id="manual-close",
            symbol=SYMBOL,
            side=OrderSide.SELL,
            order_type=OrderType.MARKET,
            qty=QTY,
            status=OrderStatus.NEW,
            submitted_at=world.broker.now + timedelta(hours=1),
        )
    )
    world.restart()
    world.tick()

    assert world.broker.market_orders == []


def test_an_exit_with_an_unknown_outcome_blocks_the_close(world) -> None:
    """The exit timed out after the broker took it: it is still working."""
    world.rest_bracket()
    world.move_through_the_stop()
    world.broker.lose_market_response = True
    with pytest.raises(TimeoutError):
        asyncio.run(world.adapter.submit_order(world.exit_signal(), qty=QTY))
    world.tick()

    assert len(world.broker.market_orders) == 1
    _fill(world)
    world.tick()
    assert len(world.broker.market_orders) == 1
    assert world.position == 0.0
    assert world.marker() is None


# ── idempotency ──────────────────────────────────────────────────────────────


def test_restarts_and_passes_between_submit_and_proof_send_no_second_order(
    world, caplog
) -> None:
    world.refused_exit()
    assert len(world.broker.market_orders) == 1
    for _ in range(2):
        world.restart()
        world.tick()
    assert len(world.broker.market_orders) == 1
    assert len(_close_alerts(caplog)) == 1

    _fill(world)
    world.restart()
    assert len(world.broker.market_orders) == 1
    assert world.position == 0.0
    assert world.ledger == pytest.approx(0.0)
    assert world.marker() is None
    assert len(_close_alerts(caplog)) == 1


def test_a_crash_before_the_submit_reuses_the_recorded_order_id(world) -> None:
    """The intent was recorded, the order never left: one order, same id."""
    world.persist_marker()
    world.move_through_the_stop()
    real_submit = world.broker.submit_order
    seen: list[str] = []

    def _crash(order_data: Any = None):
        if _text(getattr(order_data, "type", "")) == "market":
            seen.append(order_data.client_order_id)
            raise asyncio.CancelledError
        return real_submit(order_data)

    world.broker.submit_order = _crash
    with pytest.raises(asyncio.CancelledError):
        world.restart()
    world.broker.submit_order = real_submit
    world.restart()

    assert [o.client_order_id for o in world.broker.market_orders] == seen


def test_a_lost_submit_response_is_resolved_by_lookup(world, caplog) -> None:
    world.persist_marker()
    world.move_through_the_stop()
    world.broker.lose_market_response = True
    world.restart()
    world.tick()
    _fill(world)
    world.tick()

    assert len(world.broker.market_orders) == 1
    assert world.position == 0.0
    assert world.marker() is None
    assert len(_close_alerts(caplog)) == 1


def test_the_streams_fill_and_the_proof_book_the_close_once(world) -> None:
    world.refused_exit()
    updates = _fill(world)
    for update in updates:
        asyncio.run(world.adapter._on_trade_update(update))
    assert world.ledger == pytest.approx(0.0)
    world.tick()
    for update in updates:
        asyncio.run(world.adapter._on_trade_update(update))
    assert world.ledger == pytest.approx(0.0)


# ── a close that fails ───────────────────────────────────────────────────────


def test_a_refused_close_alerts_once_and_is_retried(world, caplog) -> None:
    world.persist_marker()
    world.move_through_the_stop()
    world.broker.refuse_market.extend(
        _api_error(40310000, "account is restricted", 403) for _ in range(4)
    )
    with caplog.at_level(logging.INFO):
        world.restart()
        assert _alert_reasons(caplog).count("close_refused") == 1
        paged = len(_pages(caplog))
        world.tick()
        world.tick()
        assert len(_pages(caplog)) == paged
    assert world.broker.market_orders == []
    assert world.marker() is not None
    assert _close_alerts(caplog) == []

    world.broker.refuse_market.clear()
    world.tick()
    _fill(world)
    world.tick()
    assert world.position == 0.0
    assert world.marker() is None


def test_a_close_that_dies_partly_filled_is_finished_with_a_new_order(world, caplog) -> None:
    world.refused_exit()
    (first,) = world.broker.market_orders
    first.status = OrderStatus.CANCELED
    first.filled_qty = 79.0
    first.filled_avg_price = MARKET
    first.filled_at = world.broker.now
    world.broker.positions[SYMBOL].qty = 300.0

    world.tick()
    world.tick()
    _fill(world)
    world.tick()

    assert [float(o.qty) for o in world.broker.market_orders] == [QTY, 300.0]
    assert len({o.client_order_id for o in world.broker.market_orders}) == 2
    assert "close_failed" in _alert_reasons(caplog)
    assert world.position == 0.0
    assert world.ledger == pytest.approx(0.0)


def test_a_filled_close_without_a_quantity_is_reported_as_not_booked(world, caplog) -> None:
    """The shares are gone, so nothing more is sold, but the ledger still shows them."""
    world.refused_exit()
    (close,) = world.broker.market_orders
    _fill(world)
    real_by_id = world.broker.get_order_by_id
    real_by_client_id = world.broker.get_order_by_client_id

    def _without_qty(order):
        return replace(order, filled_qty=None) if order.id == close.id else order

    world.broker.get_order_by_id = lambda *a, **k: _without_qty(real_by_id(*a, **k))
    world.broker.get_order_by_client_id = lambda cid: _without_qty(real_by_client_id(cid))
    world.tick()
    world.tick()

    assert len(world.broker.market_orders) == 1
    assert world.marker() is None
    assert world.ledger == QTY
    assert _alert_reasons(caplog).count("close_not_booked") == 1


def test_a_close_that_stays_unfilled_is_reported_once(world, caplog) -> None:
    world.refused_exit()
    world.monkeypatch.setattr(alpaca_module, "_CLOSE_UNPROVEN_ALERT_SECONDS", 0.0)
    for _ in range(3):
        world.tick()
    assert _alert_reasons(caplog).count("close_unproven") == 1
    assert world.marker() is not None
    assert len(world.broker.market_orders) == 1


# ── the release that never finished ──────────────────────────────────────────


def test_an_exit_refused_on_a_pending_cancel_is_restored_without_a_restart(
    world, caplog
) -> None:
    """The first half of the report: the cancel lands after the exit gave up."""
    world.rest_bracket()
    world.move_through_the_stop()
    world.broker.cancel_settles = False
    world.monkeypatch.setattr(alpaca_module, "_CANCEL_CONFIRM_INTERVAL_SECONDS", 0.0)
    legs = world.broker.orders[0].legs
    world.monkeypatch.setattr(
        world.broker,
        "_cancel",
        lambda order_id: [setattr(leg, "status", OrderStatus.PENDING_CANCEL) for leg in legs],
    )
    with pytest.raises(RuntimeError, match="still working after cancel"):
        asyncio.run(world.adapter.submit_order(world.exit_signal(), qty=QTY))
    # Still working at the broker: neither restored nor closed beside it, and the
    # record survives a restart in this state too.
    world.tick()
    world.restart()
    assert world.broker.market_orders == []
    assert world.marker() is not None

    for leg in legs:
        leg.status = OrderStatus.CANCELED
    world.tick()
    _fill(world)
    world.tick()
    assert [float(o.qty) for o in world.broker.market_orders] == [QTY]
    assert world.position == 0.0
    assert world.marker() is None


# ── the two proofs ───────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("side", "stop", "bid", "ask", "through"),
    [
        ("sell", 128.67, 128.16, 128.18, True),
        ("sell", 128.67, 128.67, 128.70, True),
        ("sell", 128.67, 128.68, 128.70, False),
        ("buy", 128.67, 129.10, 129.20, True),
        ("buy", 128.67, 128.60, 128.67, True),
        # The bid says nothing about a buy stop, the ask nothing about a sell stop.
        ("buy", 128.67, 128.60, 128.66, False),
        ("sell", 128.67, 128.70, 128.60, False),
    ],
)
def test_through_the_market_uses_the_side_the_stop_triggers_on(
    side, stop, bid, ask, through
) -> None:
    assert stop_is_through_market(side, stop, bid=bid, ask=ask) is through


@pytest.mark.parametrize(
    ("side", "message", "proof"),
    [
        ("sell", "stop price must be less than current price", True),
        ("buy", "stop price must be greater than current price", True),
        ("buy", "stop price must be less than current price", False),
        ("sell", "insufficient qty available for order", False),
        ("sell", "client_order_id must be unique", False),
    ],
)
def test_only_the_brokers_through_market_refusal_is_proof(side, message, proof) -> None:
    error = _api_error(42210000, message, 422)
    assert refusal_says_through_market(error, side) is proof


@pytest.mark.parametrize(
    "rows",
    [
        None,
        "x",
        [None],
        [{"stop_price": 128.67}],
        [{"stop_price": 128.67, "qty": 1.0}, {"stop_price": float("nan"), "qty": 1.0}],
        [{"stop_price": 128.67, "qty": 10**400}],
    ],
)
def test_an_unreadable_record_is_not_acted_on(rows) -> None:
    assert parse_refused_stops({"refused_stops": rows}) == []


@pytest.mark.parametrize(
    ("status", "refused"), [(422, True), (403, True), (500, False), (503, False)]
)
def test_a_server_error_is_not_a_refusal(status, refused) -> None:
    """After a 5xx the order may be working, so nothing may be sold beside it."""
    assert alpaca_module._broker_refused_order(_api_error(1, "x", status)) is refused


def test_a_stop_over_no_shares_is_unreadable() -> None:
    assert parse_refused_stops({"refused_stops": [{"stop_price": 1.0, "qty": 0.0}]}) == []


def test_a_residual_of_one_quantity_step_stays_owed() -> None:
    """Alpaca counts in steps of 1e-9, so one step is still an open position."""
    stop = RefusedStop(128.67, None, None, 3e-9, closing=True)
    (owed,) = reduce_closed_stops([stop], 2e-9)
    assert owed.qty == pytest.approx(1e-9)
    assert reduce_closed_stops([stop], 3e-9) == []


def test_the_marker_update_never_revives_a_spent_marker(world) -> None:
    store = world.database
    signal_id = world.persist_marker()
    updated = store.update_exit_reprotection_marker(signal_id, {"a": 1, "side": None})
    assert updated["a"] == 1
    assert "side" not in updated
    # An unrelated empty field is not dropped with it.
    assert "stop_limit_price" in updated
    assert world.marker() == updated

    assert store.clear_live_signal_metadata_key(signal_id, EXIT_REPROTECTION_METADATA_KEY)
    assert store.update_exit_reprotection_marker(signal_id, {"a": 2}) is None
    assert store.update_exit_reprotection_marker(str(uuid4()), {"a": 2}) is None
    assert world.marker() is None
