"""The Alpaca adapter's constants and bounds, pinned through their own paths (#628).

Each constant here is a guard or a bound ``live_runner.alpaca_adapter`` leans on
and nothing measured: an order status that stops being "accounted for" or
"working", a lookup that gives up one attempt early, a listing that stops a page
short of its cap, a REST request without a timeout bound, a quote the heal still
trusts a minute past its freshness window, a stop price rounded on the wrong
tick. Every test drives the adapter's own path and asserts the *behaviour* the
bound buys - the state ``get_order_state`` reports, how many lookups the heal
paid, how many pages the listing walked, the timeout the session was handed, the
decision a quote age produced, the price the rounding produced - so editing the
constant alone turns one of them red.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest

from live_runner import alpaca_adapter as alpaca_module
from live_runner.alpaca_adapter import (
    _ALPACA_HELD_LEG_LOOKUP_LIMIT,
    AlpacaLiveAdapter,
)
from live_runner.base_adapter import (
    ORDER_STATE_FILLED,
    ORDER_STATE_TERMINAL,
    ORDER_STATE_WORKING,
    ProtectiveStop,
)
from tests.fakes.alpaca import FakeAlpacaTradingClient, fake_alpaca_transport
from tests.test_alpaca_adapter import _adapter, _FakeOrder, _FakeTradingClient


class _EnumValue:
    """An alpaca-py enum-shaped status value."""

    def __init__(self, value: str) -> None:
        self.value = value


def _client(order: _FakeOrder) -> _FakeTradingClient:
    """A fake broker whose book holds exactly `order`."""
    return _FakeTradingClient(orders=[order])


# ── _ALPACA_ACCOUNTED_ORDER_STATUSES (#303 reconciliation) ──────────────────


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        # A leg the broker removed for the session, and one it stopped, are
        # accounted for: reconciliation must not report them as missing orders.
        ("done_for_day", ORDER_STATE_TERMINAL),
        ("stopped", ORDER_STATE_TERMINAL),
        # The rest of the accounted set reads the same way, so the boundary is
        # pinned in both directions.
        ("canceled", ORDER_STATE_TERMINAL),
        ("expired", ORDER_STATE_TERMINAL),
        ("rejected", ORDER_STATE_TERMINAL),
        ("suspended", ORDER_STATE_TERMINAL),
        ("replaced", ORDER_STATE_TERMINAL),
        # An order that executed is a fill, not a dead order: a caller may
        # never resubmit one, so the state is distinguished here.
        ("filled", ORDER_STATE_FILLED),
    ],
)
def test_order_state_reads_the_accounted_statuses(status: str, expected: str) -> None:
    """``get_order_state`` reports an accounted-for order as ended, not unknown.

    ``None`` fails closed and keeps the reconciler's missing-order finding, so
    a status that drops out of ``_ALPACA_ACCOUNTED_ORDER_STATUSES`` silently
    turns a settled leg into a live mismatch.
    """
    adapter = _adapter(_client(_FakeOrder("order-1", "AAPL", "sell", status=status)))

    assert asyncio.run(adapter.get_order_state("order-1")) == expected


def test_order_state_reads_an_enum_valued_done_for_day_as_terminal() -> None:
    """alpaca-py hands statuses back as enums, not strings."""
    adapter = _adapter(
        _client(
            _FakeOrder(
                "order-1",
                "AAPL",
                "sell",
                # The enum shape the broker's own client returns.
                status=_EnumValue("done_for_day"),
            )
        )
    )

    assert asyncio.run(adapter.get_order_state("order-1")) == ORDER_STATE_TERMINAL


def test_order_state_reports_an_unaccounted_status_as_unknown() -> None:
    """A status neither set claims stays ``None``: the finding is kept."""
    adapter = _adapter(_client(_FakeOrder("order-1", "AAPL", "sell", status="calculated")))

    assert asyncio.run(adapter.get_order_state("order-1")) is None


# ── _ALPACA_WORKING_ORDER_STATUSES ───────────────────────────────────────────


@pytest.mark.parametrize(
    "status",
    [
        # A cancel the broker accepted can still fill in a cancel/fill race, so
        # a live cancel must read as working, never as unknown.
        "pending_cancel",
        "new",
        "partially_filled",
        "pending_replace",
        "pending_new",
        "pending_review",
        "accepted",
        "accepted_for_bidding",
        "held",
    ],
)
def test_order_state_reads_the_working_statuses(status: str) -> None:
    """``get_order_state`` reports a still-working order as working.

    ``None`` here would drop a live order out of the working book: a cancel
    sweep would call it gone and a reconcile would call it missing.
    """
    adapter = _adapter(_client(_FakeOrder("order-1", "AAPL", "sell", status=status)))

    assert asyncio.run(adapter.get_order_state("order-1")) == ORDER_STATE_WORKING


# ── _HEAL_CLOSE_LOOKUP_ATTEMPTS / _HEAL_CLOSE_LOOKUP_RETRY_SECONDS ───────────


def test_heal_close_lookup_spends_every_attempt_before_alerting(monkeypatch) -> None:
    """A lost close submit is looked up the full bound before it alerts.

    A just-accepted order can read absent for a moment while the broker's
    client-order-id index catches up; one attempt fewer turns a live market
    close into a ``heal_close_outcome_unknown`` ERROR. The recorded interval is
    the pause that makes the retry worth paying - (attempts - 1) of them, none
    after the last.
    """
    sleeps: list[float] = []
    audits: list[dict[str, Any]] = []
    lookups: list[str] = []

    async def _record_sleep(seconds: float) -> None:
        sleeps.append(seconds)

    # The heal path awaits ``asyncio.sleep`` directly (it takes no injected
    # sleep), so the interval is recorded on the module's own ``asyncio``
    # reference for the duration of the test.
    monkeypatch.setattr(alpaca_module.asyncio, "sleep", _record_sleep)
    monkeypatch.setattr(
        alpaca_module,
        "record_live_control_audit",
        lambda **kwargs: audits.append(kwargs) or {},
    )

    def _never_answers(client_order_id: str) -> None:
        lookups.append(client_order_id)
        raise RuntimeError(f"404: no order with client_order_id {client_order_id}")

    client = _FakeTradingClient(submit_error=RuntimeError("response lost after accept"))
    client.get_order_by_client_id = _never_answers  # type: ignore[method-assign]
    adapter = _adapter(client)
    adapter.account_id = "heal-test-account"

    asyncio.run(
        adapter._heal_close_at_market(
            client, "NVDA", (135.0, "buy"), "entry-signal-1", 150.0, "pin"
        )
    )

    assert len(lookups) == 3
    assert sleeps == [0.5, 0.5]
    assert len(audits) == 1
    assert audits[0]["detail"]["reason"] == "heal_close_outcome_unknown"
    assert audits[0]["detail"]["lookup_state"] == "unknown"
    # No close was invented: the submit never proved it landed.
    assert client.submitted == []


# ── _ALPACA_ORDER_LOOKUP_MAX_PAGES ───────────────────────────────────────────


def test_status_all_listing_stops_at_the_page_bound() -> None:
    """The ``status=all`` walk refuses rather than reads a truncated history.

    A held stop leg or a ``-reprotect`` order read as absent is the #174/#350
    failure mode, so a book that keeps answering with full, advancing pages is
    failed closed at the page cap: the walk stops there, and the refusal names
    the bound it stopped at.
    """
    client = _FakeTradingClient()
    adapter = _adapter(client)
    pages: list[object] = []

    def _endless_book(filter=None):  # noqa: A002 - mirrors alpaca-py
        pages.append(filter)
        page = len(pages)
        oldest = datetime(2026, 1, 1, tzinfo=timezone.utc) - timedelta(seconds=1_000 * page)
        return [
            _FakeOrder(
                id=f"ord-{page}-{index}",
                symbol="AAPL",
                side="buy",
                order_type="limit",
                status="filled",
                qty=1.0,
                submitted_at=oldest + timedelta(microseconds=index),
            )
            for index in range(_ALPACA_HELD_LEG_LOOKUP_LIMIT)
        ]

    client.get_orders = _endless_book  # type: ignore[method-assign]

    with pytest.raises(RuntimeError, match="exceeds 25 pages"):
        asyncio.run(adapter._list_orders_status_all(client))

    assert len(pages) == 25


# ── ALPACA_HTTP_TIMEOUT_SECONDS ──────────────────────────────────────────────


def test_every_rest_request_carries_the_http_timeout_bound() -> None:
    """``connect`` hands the REST session a per-request timeout bound.

    alpaca-py exposes no timeout knob, and without one a hung socket keeps its
    executor thread forever - which is how a reconciliation read used to leak
    workers. The wrapper is installed once at connect and defaults the timeout
    of every request that does not carry its own, so the bound a hung socket is
    cut at is the adapter's.
    """
    calls: list[dict[str, Any]] = []

    class _RecordingSession:
        def request(self, method: str, url: str, **kwargs: Any) -> str:
            calls.append(kwargs)
            return "ok"

    client = FakeAlpacaTradingClient()
    client._session = _RecordingSession()  # type: ignore[attr-defined]

    with fake_alpaca_transport(client):
        adapter = AlpacaLiveAdapter(
            api_key="key", secret_key="secret", paper=True, account_id="acc"
        )
        asyncio.run(adapter.connect())
        assert adapter._trading_client is client
        asyncio.run(adapter.disconnect())

    assert client._session.request("GET", "https://example.invalid/orders") == "ok"
    assert calls == [{"timeout": 30.0}]
    # An explicit timeout survives: the wrapper only defaults the missing one.
    assert client._session.request("GET", "https://example.invalid/orders", timeout=5.0)
    assert calls[-1] == {"timeout": 5.0}


# ── _HEAL_QUOTE_MAX_AGE_SECONDS ──────────────────────────────────────────────


@pytest.mark.parametrize(
    ("age_seconds", "expected"),
    [
        # A quote the freshness bound still trusts: the through-market close
        # decision is made (bid 149 < stop 150 on an open venue).
        (0.0, "close"),
        (59.5, "close"),
        # Past the bound the heal refuses to guess: it fails closed to placing
        # the recorded stop instead of closing on a quote it cannot trust.
        (60.5, "place"),
        (120.0, "place"),
    ],
)
def test_heal_quote_freshness_bound_gates_the_close(age_seconds: float, expected: str) -> None:
    """A quote older than the bound is not a usable market read.

    Only this decision is quote-gated - the stop itself still goes in - so the
    bound is what stands between a stale feed and a market close priced off it.
    """
    adapter = _adapter(_FakeTradingClient())
    adapter.account_id = "heal-test-account"

    async def _quote(_symbol: str):
        return alpaca_module.LiveQuote(
            bid=149.0,
            ask=149.5,
            timestamp=datetime.now(timezone.utc) - timedelta(seconds=age_seconds),
        )

    adapter.get_quote = _quote  # type: ignore[method-assign]
    adapter._heal_market_state = lambda _symbol: "open"  # type: ignore[method-assign]

    decision = asyncio.run(
        adapter._heal_price_decision("NVDA", "sell", 150.0, leg_order_ids=["leg-1"])
    )

    assert decision == expected


# ── _ALPACA_TICK_AT_OR_ABOVE_ONE / _ALPACA_TICK_BELOW_ONE ────────────────────


@pytest.mark.parametrize(
    ("side", "price", "expected"),
    [
        # At or above $1 the tick is a cent: a stop priced between ticks lands
        # on the cent never tighter than the computed stop (a buy stop rounds
        # up, a sell stop rounds down).
        ("buy", 100.005, 100.01),
        ("sell", 100.005, 100.00),
        ("sell", 100.001, 100.00),
        # The float-noise rule first (101.96999999999998 is 101.97), then the
        # tick.
        ("buy", 101.96999999999998, 101.97),
        # The $1 boundary itself is on the cent tick: 1.004 must not stay
        # sub-penny, or the broker rejects the amend.
        ("buy", 1.004, 1.01),
        ("sell", 1.004, 1.00),
        # Below $1 the tick is $0.0001: four decimals, away from the market.
        ("buy", 0.12345, 0.1235),
        ("sell", 0.12345, 0.1234),
        # Already on the tick: unchanged.
        ("buy", 100.50, 100.50),
    ],
)
def test_round_stop_price_snaps_to_the_tick_for_the_price(
    side: str, price: float, expected: float
) -> None:
    """A stop price the broker would reject is rounded onto its tick.

    Alpaca refuses sub-penny prices (two decimals at or above $1, four below),
    so an amend carrying a price between ticks is an HTTP 422 - the protective
    stop is not replaced and the position keeps the expired one.
    """
    adapter = AlpacaLiveAdapter(api_key="key", secret_key="secret", paper=True)
    stop = ProtectiveStop(order_id="stop-1", symbol="AAPL", side=side, stop_price=price)

    rounded = adapter.round_stop_price(stop, price)

    assert rounded == pytest.approx(expected)
