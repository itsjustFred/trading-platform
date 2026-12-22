"""Issue #258: an Alpaca protective stop that covers more than the position holds
is resized to the held quantity by cancel and re-place.

Alpaca refuses a quantity change on a bracket or OCO leg (paper probe
2026-12-14, ``42210000 qty cannot be changed for advanced orders``), so the
resize cannot be a replace carrying ``qty``. It goes through the aged-stop
replacement of the protective-stop maintenance instead: a durable cancel
intent, the cancel, a wait for the whole protection group to leave the book,
a re-read of the position and one ``oco`` order (stop and take-profit at their
recorded levels) over the quantity actually held. A crash after the cancel
leaves a cancel the next maintenance pass recognises as its own and heals.
"""

from __future__ import annotations

import asyncio
import logging
from uuid import uuid4

import pytest

import live_runner.alpaca_adapter as alpaca_module
from live_runner.base_adapter import (
    PROTECTIVE_STOP_QTY_TOLERANCE,
    ProtectiveStop,
    protective_stop_is_oversized,
)
from tests.test_alpaca_adapter import (
    _alert_reasons,
    _class_text,
    _FakeOrder,
    _FakePosition,
    _FakeTradingClient,
    _patch_heal_ledger,
    _tif_text,
)

_SYMBOL = "NVDA"
_ENTRY_QTY = 135.0
_TP_FILLED = 35.0
_HELD = _ENTRY_QTY - _TP_FILLED


def _oversized_bracket(
    monkeypatch,
    *,
    held: float = _HELD,
    ledger_qty: float | None = None,
    market_state: str = "open",
    submit_error: Exception | None = None,
    stop_type: str = "stop",
    cancel_settles: bool = True,
):
    """A filled bracket whose take-profit leg filled 35 of 135 shares.

    The stop leg still covers the entry's 135 shares while 100 are held: the
    shape #258 is about (a partially filled protection leg). The ledger books
    the take-profit fill, so it matches the broker unless told otherwise.
    """
    entry_id = str(uuid4())
    stop_leg = _FakeOrder(
        "bracket-stop-1",
        "",
        "sell",
        order_type=stop_type,
        order_class="bracket",
        qty=_ENTRY_QTY,
        stop_price=141.0,
        status="held",
    )
    tp_leg = _FakeOrder(
        "bracket-tp-1",
        _SYMBOL,
        "sell",
        order_type="limit",
        order_class="bracket",
        qty=_ENTRY_QTY,
        limit_price=160.0,
        status="partially_filled",
    )
    tp_leg.filled_qty = _TP_FILLED
    parent = _FakeOrder(
        "bracket-parent-1",
        _SYMBOL,
        "buy",
        order_type="market",
        order_class="bracket",
        qty=_ENTRY_QTY,
        status="filled",
        legs=[tp_leg, stop_leg],
        client_order_id=entry_id,
    )
    client = _FakeTradingClient(
        positions=[_FakePosition(_SYMBOL, held)],
        parents=[parent],
        orders=[tp_leg],
        submit_error=submit_error,
        cancel_settles=cancel_settles,
    )
    audits, adapter = _patch_heal_ledger(
        monkeypatch,
        ledger_qty=held if ledger_qty is None else ledger_qty,
        entry_signal_id=entry_id,
        market_state=market_state,
    )
    adapter._trading_client = client
    stop = ProtectiveStop(
        order_id="bracket-stop-1",
        symbol=_SYMBOL,
        side="sell",
        stop_price=141.0,
        qty=_ENTRY_QTY,
    )
    return client, adapter, audits, entry_id, stop


def _resize(adapter, stop: ProtectiveStop) -> bool:
    return asyncio.run(adapter.resize_protective_stop(stop))


def test_an_oversized_bracket_stop_is_resized_to_the_held_quantity_as_one_oco(
    monkeypatch, caplog
) -> None:
    client, adapter, audits, entry_id, stop = _oversized_bracket(monkeypatch)

    with caplog.at_level(logging.INFO):
        assert _resize(adapter, stop) is True

    # Cancel-then-place: Alpaca refuses a qty replace on an advanced order.
    assert client.cancelled == ["bracket-stop-1"]
    assert len(client.submitted) == 1
    request = client.submitted[0]
    assert _class_text(request) == "oco"
    assert _tif_text(request) == "gtc"
    assert float(request.qty) == pytest.approx(_HELD)
    assert float(request.stop_loss.stop_price) == pytest.approx(141.0)
    assert float(request.take_profit.limit_price) == pytest.approx(160.0)
    # The new protection stays attributed to the entry it protects.
    assert str(request.client_order_id).startswith(f"{entry_id}-reprotect-")
    assert any(
        row.get("detail", {}).get("outcome") == "oco_resized_to_position"
        for row in audits
    )
    # A routine resize is not an alert: no ERROR, and no ``data.alert`` marker
    # (which the ops alert sink would page on whatever the level).
    assert not [record for record in caplog.records if record.levelno >= logging.ERROR]
    assert not [
        record
        for record in caplog.records
        if (getattr(record, "data", None) or {}).get("alert")
    ]


def test_the_resize_cancel_is_durable_before_it_is_sent(monkeypatch) -> None:
    """A crash after the cancel must leave a cancel the maintenance heals.

    The intent row is what lets the next process read the canceled stop as
    this adapter's own replace cancel (healed at the recorded level) instead
    of an operator cancel (alerted, never healed).
    """
    client, adapter, audits, _entry_id, stop = _oversized_bracket(monkeypatch)
    intents_at_cancel: list[int] = []
    real_cancel = client.cancel_order_by_id

    def _cancel(order_id):
        intents_at_cancel.append(
            sum(
                1
                for row in audits
                if row.get("action") == alpaca_module._EXPIRED_STOP_REPLACE_CANCEL_ACTION
                and row.get("target_id") == "bracket-stop-1"
            )
        )
        return real_cancel(order_id)

    client.cancel_order_by_id = _cancel

    assert _resize(adapter, stop) is True
    assert intents_at_cancel == [1]
    assert "bracket-stop-1" in adapter._heal_replaced_order_ids


def test_a_stop_that_matches_the_position_is_not_touched(monkeypatch) -> None:
    client, adapter, _audits, _entry_id, stop = _oversized_bracket(
        monkeypatch, held=_ENTRY_QTY
    )

    assert _resize(adapter, stop) is False
    assert client.cancelled == []
    assert client.submitted == []


def test_a_stop_that_left_the_book_is_not_touched(monkeypatch) -> None:
    client, adapter, _audits, _entry_id, stop = _oversized_bracket(monkeypatch)
    gone = ProtectiveStop(
        order_id="no-such-stop",
        symbol=stop.symbol,
        side=stop.side,
        stop_price=stop.stop_price,
        qty=stop.qty,
    )

    assert _resize(adapter, gone) is False
    assert client.cancelled == []
    assert client.submitted == []


def test_the_resize_waits_for_an_open_session(monkeypatch) -> None:
    """Never cancel a stop while the venue is closed: the old stop stays in force."""
    client, adapter, _audits, _entry_id, stop = _oversized_bracket(
        monkeypatch, market_state="closed"
    )

    assert _resize(adapter, stop) is False
    assert client.cancelled == []
    assert client.submitted == []


def test_the_resize_refuses_when_the_ledger_does_not_match_the_broker(
    monkeypatch,
) -> None:
    """The heal's ledger proof applies: an unexplained position is not resized."""
    client, adapter, audits, _entry_id, stop = _oversized_bracket(
        monkeypatch, ledger_qty=_ENTRY_QTY
    )

    assert _resize(adapter, stop) is False
    assert client.cancelled == []
    assert client.submitted == []
    assert "ledger_mismatch" in _alert_reasons(audits)


def test_a_failed_resize_placement_puts_a_stop_back(monkeypatch) -> None:
    """Once the cancel landed, a refused OCO must not leave the position naked."""
    client, adapter, audits, _entry_id, stop = _oversized_bracket(
        monkeypatch, submit_error=RuntimeError("403 insufficient qty")
    )
    restored: list[tuple[str, float]] = []

    async def _restore_stop(_client, symbol, stop_price):
        restored.append((symbol, stop_price))
        return True

    monkeypatch.setattr(adapter, "_restore_stop", _restore_stop)

    assert _resize(adapter, stop) is False
    assert client.cancelled == ["bracket-stop-1"]
    assert restored == [(_SYMBOL, 141.0)]
    assert "place_failed" in _alert_reasons(audits)


def test_a_stop_on_the_wrong_side_of_the_position_is_not_touched(monkeypatch) -> None:
    """A buy stop never protects a long: it is not this position's stop to resize."""
    client, adapter, _audits, _entry_id, stop = _oversized_bracket(monkeypatch)
    wrong_side = ProtectiveStop(
        order_id=stop.order_id,
        symbol=stop.symbol,
        side="buy",
        stop_price=stop.stop_price,
        qty=stop.qty,
    )

    assert _resize(adapter, wrong_side) is False
    assert client.cancelled == []
    assert client.submitted == []


def test_a_busy_account_lock_skips_the_resize(monkeypatch, caplog) -> None:
    """A submit section holding the account lock is waited out, then skipped."""
    client, adapter, _audits, _entry_id, stop = _oversized_bracket(monkeypatch)
    monkeypatch.setattr(alpaca_module, "_EXPIRED_STOP_HEAL_LOCK_TIMEOUT_SECONDS", 0.05)

    async def _scenario() -> bool:
        async with alpaca_module.account_order_placement(
            adapter.order_placement_account_id
        ):
            return await adapter.resize_protective_stop(stop)

    with caplog.at_level(logging.WARNING):
        assert asyncio.run(_scenario()) is False

    assert client.cancelled == []
    assert client.submitted == []
    assert any("lock stayed busy" in record.getMessage() for record in caplog.records)


def _stub_restore(monkeypatch, adapter) -> list[tuple[str, float]]:
    restored: list[tuple[str, float]] = []

    async def _restore_stop(_client, symbol, stop_price, **_kwargs):
        restored.append((symbol, stop_price))
        return True

    monkeypatch.setattr(adapter, "_restore_stop", _restore_stop)
    return restored


def test_a_replacement_rejected_on_arrival_puts_a_stop_back(monkeypatch) -> None:
    """An accepted call answered with a terminal order is no protection."""
    client, adapter, audits, _entry_id, stop = _oversized_bracket(monkeypatch)
    restored = _stub_restore(monkeypatch, adapter)
    submitted: list[object] = []

    def _submit(order_data):
        submitted.append(order_data)
        return _FakeOrder("rejected-1", _SYMBOL, "sell", qty=_HELD, status="rejected")

    client.submit_order = _submit

    assert _resize(adapter, stop) is False
    assert len(submitted) == 1
    assert restored == [(_SYMBOL, 141.0)]
    assert "place_failed" in _alert_reasons(audits)


def test_a_replacement_done_for_day_on_arrival_counts_as_placed(monkeypatch) -> None:
    """#763: the order rests until the next session, so it is protection.

    Restoring the old stop beside it would reserve the position twice.
    """
    client, adapter, audits, _entry_id, stop = _oversized_bracket(monkeypatch)
    restored = _stub_restore(monkeypatch, adapter)

    def _submit(order_data):
        return _FakeOrder("resting-1", _SYMBOL, "sell", qty=_HELD, status="done_for_day")

    client.submit_order = _submit

    assert _resize(adapter, stop) is True
    assert restored == []
    assert "place_failed" not in _alert_reasons(audits)


def test_an_unbuildable_replacement_puts_a_stop_back(monkeypatch) -> None:
    """A standalone stop-limit whose limit nobody can read cannot be rebuilt.

    The cancel has already landed by then, so the position must not be left
    without any stop.
    """
    entry_id = str(uuid4())
    stop_limit = _FakeOrder(
        "standalone-sl-1",
        _SYMBOL,
        "sell",
        order_type="stop_limit",
        qty=_ENTRY_QTY,
        stop_price=141.0,
        status="new",
    )
    stop_limit.limit_price = None
    client = _FakeTradingClient(
        positions=[_FakePosition(_SYMBOL, _HELD)], orders=[stop_limit]
    )
    audits, adapter = _patch_heal_ledger(
        monkeypatch, ledger_qty=_HELD, entry_signal_id=entry_id
    )
    adapter._trading_client = client
    restored = _stub_restore(monkeypatch, adapter)

    stop = ProtectiveStop(
        order_id="standalone-sl-1",
        symbol=_SYMBOL,
        side="sell",
        stop_price=141.0,
        qty=_ENTRY_QTY,
    )
    assert _resize(adapter, stop) is False
    assert client.cancelled == ["standalone-sl-1"]
    assert client.submitted == []
    assert restored == [(_SYMBOL, 141.0)]
    assert "unusable_stop_level" in _alert_reasons(audits)


def test_the_resize_defers_while_the_stop_is_through_the_market(monkeypatch) -> None:
    """A stop at or above the bid would fill on arrival: the old stop stays."""
    client, adapter, _audits, _entry_id, stop = _oversized_bracket(monkeypatch)

    async def _quote(_symbol):
        return 140.0, 140.5, None

    monkeypatch.setattr(adapter, "_heal_usable_quote", _quote)

    assert _resize(adapter, stop) is False
    assert client.cancelled == []
    assert client.submitted == []


_CRYPTO = "BTCUSD"


class _CryptoClient(_FakeTradingClient):
    """Alpaca takes ``stop_limit`` but no plain ``stop`` order for crypto."""

    refuse: Exception | None = None
    lose_response = False

    def __init__(self, **kwargs) -> None:
        super().__init__(**kwargs)
        #: Every order sent, refused ones included.
        self.sent: list[str] = []

    def submit_order(self, order_data):
        self.sent.append(type(order_data).__name__)
        if type(order_data).__name__ == "StopOrderRequest":
            raise RuntimeError("422: invalid order type for crypto order")
        if self.refuse is not None:
            raise self.refuse
        order = super().submit_order(order_data)
        # The shared double books it as a plain limit order without its ids.
        booked = self.orders[-1]
        booked.order_type = "stop_limit"
        booked.stop_price = float(order_data.stop_price)
        booked.limit_price = float(order_data.limit_price)
        booked.client_order_id = order_data.client_order_id
        if self.lose_response:
            raise TimeoutError("read timed out")
        return order


def _crypto_stop(
    monkeypatch,
    *,
    order_type: str = "stop_limit",
    limit_price: float | None = 89_000.0,
    **ledger,
):
    """A stop-limit over 1.35 BTC while 0.5 are held, and no quote feed."""
    entry_id = str(uuid4())
    order = _FakeOrder(
        "crypto-stop-1",
        _CRYPTO,
        "sell",
        order_type=order_type,
        qty=1.35,
        stop_price=90_000.0,
        limit_price=limit_price,
        client_order_id=f"{entry_id}-reprotect-{uuid4()}",
    )
    client = _CryptoClient(positions=[_FakePosition(_CRYPTO, 0.5)], orders=[order])
    audits, adapter = _patch_heal_ledger(
        monkeypatch, ledger_qty=0.5, entry_signal_id=entry_id, symbol=_CRYPTO, **ledger
    )
    adapter._trading_client = client

    async def _quote(_symbol):
        raise RuntimeError("get_quote is stock-only")

    monkeypatch.setattr(adapter, "get_quote", _quote)
    stop = ProtectiveStop(
        order_id=order.id, symbol=_CRYPTO, side="sell", stop_price=90_000.0, qty=1.35
    )
    return client, adapter, audits, stop


def _assert_same_stop_over_the_held_quantity(request) -> None:
    assert type(request).__name__ == "StopLimitOrderRequest"
    assert float(request.qty) == 0.5
    assert float(request.stop_price) == 90_000.0
    assert float(request.limit_price) == 89_000.0
    assert _tif_text(request) == "gtc"


def test_a_crypto_stop_is_resized_without_a_quote(monkeypatch, caplog) -> None:
    """#764: only the quantity changes, so there is no price to check."""
    client, adapter, audits, stop = _crypto_stop(monkeypatch)

    with caplog.at_level(logging.INFO):
        assert _resize(adapter, stop) is True

    assert client.cancelled == ["crypto-stop-1"]
    assert len(client.submitted) == 1
    _assert_same_stop_over_the_held_quantity(client.submitted[0])
    assert [row["detail"].get("outcome") for row in audits][-1] == "stop_resized_to_position"
    assert not [record for record in caplog.records if record.levelno >= logging.WARNING]


def test_a_stock_stop_is_not_resized_without_a_quote(monkeypatch) -> None:
    client, adapter, _audits, _entry_id, stop = _oversized_bracket(monkeypatch)

    async def _quote(_symbol):
        raise RuntimeError("feed down")

    monkeypatch.setattr(adapter, "get_quote", _quote)

    assert _resize(adapter, stop) is False
    assert client.cancelled == []
    assert client.submitted == []


def test_a_crypto_resize_keeps_every_other_check(monkeypatch) -> None:
    """A closed or unknown session, and a usable quote through the stop, still defer."""
    client, adapter, _audits, stop = _crypto_stop(monkeypatch, market_state="unknown")
    assert _resize(adapter, stop) is False

    monkeypatch.setattr(adapter, "_heal_market_state", lambda _symbol: "open")

    async def _quote(_symbol):
        return 89_500.0, 89_501.0, None

    monkeypatch.setattr(adapter, "_heal_usable_quote", _quote)
    assert _resize(adapter, stop) is False
    assert client.cancelled == []


def test_an_aged_crypto_replacement_still_needs_a_quote(monkeypatch) -> None:
    client, adapter, _audits, _stop = _crypto_stop(monkeypatch)

    async def _replace() -> bool:
        return await adapter._replace_expiring_stop(
            client, _CRYPTO, (0.5, "sell"), [(None, client.orders[0])]
        )

    assert asyncio.run(_replace()) is False
    assert client.cancelled == []


@pytest.mark.parametrize(
    "order_type", ["stop_limit", "stop"], ids=["unreadable_limit", "plain_stop"]
)
def test_a_crypto_stop_that_cannot_be_reproduced_is_left_and_warned_once(
    monkeypatch, caplog, order_type
) -> None:
    """Alpaca takes only ``stop_limit`` for crypto: without a limit price the
    replacement would be refused after the old stop is gone."""
    client, adapter, _audits, stop = _crypto_stop(
        monkeypatch, order_type=order_type, limit_price=None
    )
    # An earlier aged-replace warning for the same order must not swallow it.
    adapter._heal_replace_quote_warned.add("crypto-stop-1")

    with caplog.at_level(logging.INFO):
        assert _resize(adapter, stop) is False
        assert _resize(adapter, stop) is False

    assert client.cancelled == []
    assert client.submitted == []
    warnings = [
        record
        for record in caplog.records
        if record.levelno == logging.WARNING and "resized by hand" in record.getMessage()
    ]
    assert len(warnings) == 1


def test_a_refused_crypto_replacement_alerts_and_is_healed(monkeypatch, caplog) -> None:
    """Nothing is sold; the next maintenance pass puts the stop-limit back."""
    client, adapter, audits, stop = _crypto_stop(monkeypatch)
    old = client.orders[0]
    client.refuse = RuntimeError("422: stop price must be less than current price")

    with caplog.at_level(logging.INFO):
        assert _resize(adapter, stop) is False

    assert client.submitted == []
    assert "place_failed" in _alert_reasons(audits)
    assert any(record.levelno == logging.CRITICAL for record in caplog.records)

    client.refuse = None
    client.parents.append(old)
    _maintain(adapter)
    assert len(client.submitted) == 1
    _assert_same_stop_over_the_held_quantity(client.submitted[0])


def test_a_crypto_replacement_with_an_unknown_outcome_gets_no_second_stop(
    monkeypatch,
) -> None:
    client, adapter, audits, stop = _crypto_stop(monkeypatch)
    old = client.orders[0]
    client.lose_response = True

    assert _resize(adapter, stop) is False
    assert "place_failed" in _alert_reasons(audits)

    # The maintenance pass sees the old stop as lost and the accepted one resting.
    client.lose_response = False
    client.parents.append(old)
    _maintain(adapter)
    assert client.sent == ["StopLimitOrderRequest"]

    # Without the accepted order the same pass does place one, so it was looking.
    client.orders.clear()
    _maintain(adapter)
    assert client.sent == ["StopLimitOrderRequest"] * 2


def test_an_unknown_replace_purpose_is_refused(monkeypatch) -> None:
    """Neither log level may be inherited silently by a purpose nobody handled."""
    client, adapter, _audits, _entry_id, _stop = _oversized_bracket(monkeypatch)

    async def _replace() -> bool:
        return await adapter._replace_expiring_stop(
            client, _SYMBOL, (_HELD, "sell"), [], purpose="reprice"
        )

    replace = _replace()
    with pytest.raises(ValueError, match="unknown protective-stop replace purpose"):
        asyncio.run(replace)


def test_an_unreadable_stop_quantity_skips_the_resize_with_a_warning(
    monkeypatch, caplog
) -> None:
    """A qty the broker sent but nobody can read is not "no over-coverage".

    The resize refuses (the caller retries on the next bar), but the skip is
    logged with the raw value - a silent False would leave the operator no
    trace of why the oversized stop was never corrected.
    """
    client, adapter, _audits, _entry_id, stop = _oversized_bracket(monkeypatch)
    stop_leg = next(
        leg for leg in client.parents[0].legs if leg.id == "bracket-stop-1"
    )
    stop_leg.qty = "abc"  # type: ignore[assignment]

    with caplog.at_level(logging.WARNING):
        assert _resize(adapter, stop) is False

    assert client.cancelled == []
    assert client.submitted == []
    assert any(
        record.levelno == logging.WARNING and "unreadable" in record.getMessage()
        for record in caplog.records
    )


def test_the_resize_refuses_when_the_position_is_gone(monkeypatch) -> None:
    """Flat (or unreadable-as-flat) at resize time: nothing to protect."""
    client, adapter, _audits, _entry_id, stop = _oversized_bracket(monkeypatch)
    client.positions = []

    assert _resize(adapter, stop) is False
    assert client.cancelled == []
    assert client.submitted == []


def test_the_resize_never_reaches_the_cancel_on_a_flat_position(monkeypatch) -> None:
    """A zero quantity has no direction, so a buy stop passes the side check.

    Only the flat guard keeps the stop from being cancelled then (#762).
    """
    client, adapter, _audits, _entry_id, stop = _oversized_bracket(monkeypatch)
    replaced: list[object] = []

    async def _flat(_symbol):
        return 0.0

    async def _replace(*args, **_kwargs):
        replaced.append(args)
        return True

    monkeypatch.setattr(adapter, "_symbol_position_qty", _flat)
    monkeypatch.setattr(adapter, "_replace_expiring_stop", _replace)
    buy_stop = ProtectiveStop(
        order_id=stop.order_id,
        symbol=stop.symbol,
        side="buy",
        stop_price=stop.stop_price,
        qty=stop.qty,
    )

    assert _resize(adapter, buy_stop) is False
    assert replaced == []
    assert client.cancelled == []
    assert client.submitted == []


def test_the_resize_candidate_rejects_a_non_stop_order(monkeypatch) -> None:
    """The id match is not enough: only a stop or stop-limit may be resized.

    A take-profit-shaped order that happens to carry the stop's id must not
    be cancelled and re-placed as protection.
    """
    client, adapter, _audits, _entry_id, stop = _oversized_bracket(
        monkeypatch, stop_type="limit"
    )

    assert _resize(adapter, stop) is False
    assert client.cancelled == []
    assert client.submitted == []


def test_the_resize_waits_for_the_cancel_to_settle(monkeypatch) -> None:
    """A cancel still ``pending_cancel`` keeps reserving the quantity.

    Re-placing before it settles would be refused by the broker (or orphan
    the replacement), so the resize gives up and alerts instead.
    """
    client, adapter, audits, _entry_id, stop = _oversized_bracket(
        monkeypatch, cancel_settles=False
    )

    assert _resize(adapter, stop) is False
    assert client.cancelled == ["bracket-stop-1"]
    assert client.submitted == []
    assert "replace_cancel_pending" in _alert_reasons(audits)


def test_the_resize_replaces_over_the_position_reread_after_the_cancel(
    monkeypatch,
) -> None:
    """The position can move while the cancel settles; the replacement must
    cover the quantity held *then*, not the one read before the cancel."""
    client, adapter, _audits, _entry_id, stop = _oversized_bracket(monkeypatch)
    new_held = _HELD - 10.0
    real_get_all_positions = client.get_all_positions

    def _positions():
        if client.cancelled:
            return [_FakePosition(_SYMBOL, new_held)]
        return real_get_all_positions()

    client.get_all_positions = _positions  # type: ignore[method-assign]

    assert _resize(adapter, stop) is True
    assert len(client.submitted) == 1
    assert float(client.submitted[0].qty) == pytest.approx(new_held)


def test_a_position_that_flipped_during_the_cancel_gets_no_stop_at_the_old_level(
    monkeypatch,
) -> None:
    """The long's stop level is through the market for a short: it would fill at once."""
    client, adapter, audits, _entry_id, stop = _oversized_bracket(monkeypatch)
    restored = _stub_restore(monkeypatch, adapter)
    real_get_all_positions = client.get_all_positions

    def _positions():
        if client.cancelled:
            return [_FakePosition(_SYMBOL, -50.0)]
        return real_get_all_positions()

    client.get_all_positions = _positions  # type: ignore[method-assign]

    assert _resize(adapter, stop) is False
    assert client.submitted == []
    assert restored == []
    assert "replace_position_flipped" in _alert_reasons(audits)


def test_the_resize_refuses_when_the_stop_left_the_book_after_the_context_check(
    monkeypatch,
) -> None:
    """The candidate must still rest in the fresh working book.

    A stop canceled or filled between the listing that found it and the
    context read is not there to protect anything: replacing it would
    re-place protection for an order that no longer exists.
    """
    client, adapter, _audits, _entry_id, stop = _oversized_bracket(monkeypatch)
    real_working_book = adapter._working_book_on_symbol
    reads = {"count": 0}

    async def _book_missing_the_stop_once(client_arg, symbol):
        reads["count"] += 1
        book = await real_working_book(client_arg, symbol)
        if reads["count"] > 1:
            return book
        return [
            order
            for order in book
            if getattr(order, "id", None) != "bracket-stop-1"
        ]

    monkeypatch.setattr(adapter, "_working_book_on_symbol", _book_missing_the_stop_once)

    assert _resize(adapter, stop) is False
    assert client.cancelled == []
    assert client.submitted == []


def _oversized_oco(monkeypatch, *, cancel_settles: bool = True):
    """A working OCO whose take-profit (the parent itself) filled 40 of 100.

    The broker lists its ``held`` stop leg only nested under the parent, so the
    double must not hand the leg out in a flat listing.
    """
    entry_id = str(uuid4())
    stop_leg = _FakeOrder(
        "oco-stop-1",
        _SYMBOL,
        "sell",
        order_type="stop",
        order_class="oco",
        qty=100.0,
        stop_price=141.0,
        status="held",
    )
    parent = _FakeOrder(
        "oco-tp-1",
        _SYMBOL,
        "sell",
        order_type="limit",
        order_class="oco",
        qty=100.0,
        limit_price=160.0,
        status="partially_filled",
        legs=[stop_leg],
        client_order_id=f"{entry_id}-reprotect-bracket-stop-1",
    )
    parent.filled_qty = 40.0
    client = _FakeTradingClient(
        positions=[_FakePosition(_SYMBOL, 60.0)],
        orders=[parent],
        cancel_settles=cancel_settles,
        faithful_leg_nesting=True,
    )
    audits, adapter = _patch_heal_ledger(
        monkeypatch, ledger_qty=60.0, entry_signal_id=entry_id, market_state="open"
    )
    adapter._trading_client = client
    stop = ProtectiveStop(
        order_id="oco-stop-1",
        symbol=_SYMBOL,
        side="sell",
        stop_price=141.0,
        qty=100.0,
    )
    return client, adapter, audits, stop, parent, stop_leg


def test_an_oversized_oco_stop_is_resized_as_one_oco(monkeypatch) -> None:
    """The resize itself places an OCO, so the next partial take-profit fill
    leaves exactly this shape."""
    client, adapter, audits, stop, _parent, _leg = _oversized_oco(monkeypatch)

    assert _resize(adapter, stop) is True

    assert client.cancelled == ["oco-stop-1"]
    assert len(client.submitted) == 1
    request = client.submitted[0]
    assert _class_text(request) == "oco"
    assert float(request.qty) == pytest.approx(60.0)
    assert float(request.stop_loss.stop_price) == pytest.approx(141.0)
    assert float(request.take_profit.limit_price) == pytest.approx(160.0)
    assert audits[-1]["detail"]["outcome"] == "oco_resized_to_position"
    assert _alert_reasons(audits) == [""]


def test_an_oco_stop_that_left_the_book_is_not_touched(monkeypatch, caplog) -> None:
    """The leg is gone by the time the book is read again: nothing is cancelled."""
    client, adapter, _audits, stop, _parent, stop_leg = _oversized_oco(monkeypatch)
    real_context = adapter._verify_heal_context

    async def _context_then_gone(*args, **kwargs):
        result = await real_context(*args, **kwargs)
        stop_leg.status = "canceled"
        return result

    monkeypatch.setattr(adapter, "_verify_heal_context", _context_then_gone)

    with caplog.at_level(logging.INFO):
        assert _resize(adapter, stop) is False
    assert client.cancelled == []
    assert client.submitted == []
    assert "left the working book" in caplog.text


def test_an_oco_replacement_waits_for_the_hidden_stop_leg(monkeypatch) -> None:
    """The parent has left the flat listing, its leg has not settled yet: a
    replacement now would cover the position twice."""
    client, adapter, audits, stop, _parent, stop_leg = _oversized_oco(monkeypatch)

    async def _no_sleep(_seconds):
        return None

    monkeypatch.setattr(alpaca_module.asyncio, "sleep", _no_sleep)
    real_book = adapter._working_book_on_symbol

    async def _book_without_the_parent(client_arg, symbol):
        book = await real_book(client_arg, symbol)
        return [] if client.cancelled else book

    monkeypatch.setattr(adapter, "_working_book_on_symbol", _book_without_the_parent)
    client.cancel_settles = False

    assert _resize(adapter, stop) is False
    assert client.cancelled == ["oco-stop-1"]
    assert stop_leg.status == "pending_cancel"
    assert client.submitted == []
    assert "replace_cancel_pending" in _alert_reasons(audits)


def test_an_unreadable_oco_lookup_alerts_and_cancels_nothing(monkeypatch) -> None:
    """The lookup is a second broker read; its failure must not escape the
    maintenance pass, which still has other symbols to protect."""
    client, adapter, audits, stop, _parent, _leg = _oversized_oco(monkeypatch)

    async def _fail(*_args, **_kwargs):
        raise ConnectionError("broker read failed")

    monkeypatch.setattr(adapter, "_oco_leg_rests", _fail)

    assert _resize(adapter, stop) is False
    assert client.cancelled == []
    assert client.submitted == []
    assert _alert_reasons(audits) == ["working_book_unreadable"]


@pytest.mark.parametrize(
    ("stop_qty", "held", "oversized"),
    [
        (None, 0.0, False),
        (PROTECTIVE_STOP_QTY_TOLERANCE, 0.0, False),
        (2 * PROTECTIVE_STOP_QTY_TOLERANCE, 0.0, True),
        # Literal quantities, so a changed tolerance fails here: one step of
        # Alpaca's 9-decimal quantities is over-coverage, float noise is not.
        (0.000143383, 0.000143382, True),
        (100.000000001, 100.0, True),
        (0.1 + 0.2, 0.3, False),
        (100.0, -100.0, False),
        (135.0, -100.0, True),
    ],
)
def test_a_stop_is_oversized_only_beyond_the_float_tolerance(stop_qty, held, oversized):
    assert protective_stop_is_oversized(stop_qty, held) is oversized


def test_alpaca_declares_the_resize_the_trailing_loop_asks_for():
    """Without the claim the loop only reports an oversized stop."""
    adapter = object.__new__(alpaca_module.AlpacaLiveAdapter)
    assert adapter.supports_protective_stop_resize is True


# -- What the maintenance pass sees after a resize -----------------------------


def _maintain(adapter) -> None:
    asyncio.run(adapter.maintain_protective_stops(force=True))


@pytest.mark.parametrize("restarted", [False, True])
def test_the_maintenance_pass_sees_the_oco_a_resize_placed(monkeypatch, restarted) -> None:
    """The resize's own cancel reads as a lost stop on the next pass.

    The replacement's stop leg is ``held`` under its take-profit parent and
    missing from the flat listing. Overlooking it submits a second stop over
    the full position.
    """
    client, adapter, audits, _entry_id, stop = _oversized_bracket(monkeypatch)
    client.faithful_leg_nesting = True
    assert _resize(adapter, stop) is True
    if restarted:
        adapter._heal_replaced_order_ids.clear()

        async def _persisted():
            return frozenset({"bracket-stop-1"})

        monkeypatch.setattr(adapter, "_persisted_replace_cancel_ids", _persisted)

    for _ in range(3):
        _maintain(adapter)

    assert len(client.submitted) == 1
    assert _alert_reasons(audits) == [""]


def test_a_lost_stop_is_still_healed_once_the_oco_is_gone(monkeypatch) -> None:
    """Counter-check: a dead leg under a dead OCO protects nothing."""
    client, adapter, _audits, _entry_id, stop = _oversized_bracket(monkeypatch)
    client.faithful_leg_nesting = True
    assert _resize(adapter, stop) is True
    client.orders = [order for order in client.orders if order.order_class != "oco"]

    _maintain(adapter)

    assert len(client.submitted) == 2
    assert float(client.submitted[1].stop_price) == pytest.approx(141.0)


def test_an_old_resize_does_not_alert_as_an_operator_cancel(monkeypatch) -> None:
    """The proof that a cancel was ours expires after a week, the position may
    live longer. The ``oco`` still protects it, so there is nothing to report."""
    client, adapter, audits, _entry_id, stop = _oversized_bracket(monkeypatch)
    client.faithful_leg_nesting = True
    assert _resize(adapter, stop) is True
    adapter._heal_replaced_order_ids.clear()

    async def _expired():
        return frozenset()

    monkeypatch.setattr(adapter, "_persisted_replace_cancel_ids", _expired)

    _maintain(adapter)
    assert len(client.submitted) == 1
    assert "canceled_stop_unproven" not in _alert_reasons(audits)

    # Without the ``oco`` the canceled stop is worth the alert.
    client.orders = [order for order in client.orders if order.order_class != "oco"]
    _maintain(adapter)
    assert "canceled_stop_unproven" in _alert_reasons(audits)


@pytest.mark.parametrize("case", ["dead leg", "other symbol"])
def test_only_a_live_oco_leg_on_the_symbol_counts_as_protection(monkeypatch, case) -> None:
    """The nested listing also shows legs that protect nothing here.

    A canceled leg can stay nested under a take-profit that still rests, and
    another symbol's leg may carry no symbol of its own.
    """
    client, adapter, _audits, _entry_id, stop = _oversized_bracket(monkeypatch)
    client.faithful_leg_nesting = True
    assert _resize(adapter, stop) is True
    replacement = client.orders[-1]
    if case == "dead leg":
        replacement.legs[0].status = "canceled"
    else:
        replacement.symbol = "AAPL"
        replacement.legs[0].symbol = ""

    _maintain(adapter)

    assert len(client.submitted) == 2
    assert float(client.submitted[1].stop_price) == pytest.approx(141.0)


def test_an_unreadable_nested_listing_heals_nothing(monkeypatch) -> None:
    client, adapter, audits, _entry_id, stop = _oversized_bracket(monkeypatch)
    assert _resize(adapter, stop) is True
    real_list = adapter._list_open_orders

    async def _list(client_arg, *, nested=False):
        if nested:
            raise RuntimeError("503")
        return await real_list(client_arg, nested=nested)

    monkeypatch.setattr(adapter, "_list_open_orders", _list)

    _maintain(adapter)

    assert len(client.submitted) == 1
    assert "working_book_unreadable" in _alert_reasons(audits)


@pytest.mark.parametrize("leg_status", ["done_for_day", "held"])
def test_a_done_for_day_replacement_gets_no_second_stop(monkeypatch, leg_status) -> None:
    """#763: it resumes with the next session and still reserves the shares."""
    client, adapter, _audits, _entry_id, stop = _oversized_bracket(monkeypatch)
    client.faithful_leg_nesting = True
    assert _resize(adapter, stop) is True
    replacement = client.orders[-1]
    replacement.status = "done_for_day"
    replacement.legs[0].status = leg_status

    _maintain(adapter)
    assert len(client.submitted) == 1

    # Once the broker ends it, nothing protects the position any more.
    replacement.status = "expired"
    replacement.legs[0].status = "canceled"
    _maintain(adapter)
    assert len(client.submitted) == 2


def test_a_done_for_day_stop_that_covers_too_little_does_not_block_the_heal(
    monkeypatch,
) -> None:
    client, adapter, _audits, _entry_id, stop = _oversized_bracket(monkeypatch)
    client.orders = [
        _FakeOrder(
            "small-stop",
            _SYMBOL,
            "sell",
            order_type="stop",
            qty=10.0,
            stop_price=120.0,
            status="done_for_day",
        )
    ]
    client.parents[0].legs[0].status = "canceled"
    client.parents[0].legs[1].status = "canceled"
    adapter._heal_replaced_order_ids.add(stop.order_id)

    _maintain(adapter)

    assert len(client.submitted) == 1


def test_the_resize_outlasts_a_cancel_that_settles_slowly(monkeypatch) -> None:
    """Giving up early leaves the position without stop and take-profit."""
    client, adapter, audits, _entry_id, stop = _oversized_bracket(
        monkeypatch, cancel_settles=False
    )
    waits: list[float] = []

    async def _sleep(seconds):
        waits.append(seconds)
        if len(waits) == 12:
            for leg in client.parents[0].legs:
                leg.status = "canceled"
            client.orders = []

    monkeypatch.setattr(alpaca_module.asyncio, "sleep", _sleep)

    assert _resize(adapter, stop) is True
    assert sum(waits) == pytest.approx(6.0)
    assert _class_text(client.submitted[0]) == "oco"
    assert "replace_cancel_pending" not in _alert_reasons(audits)


def test_a_heal_after_an_unfinished_resize_reports_the_lost_take_profit(
    monkeypatch,
) -> None:
    """The heal re-places the stop only, so the exit target is gone for good."""
    client, adapter, audits, _entry_id, stop = _oversized_bracket(
        monkeypatch, cancel_settles=False
    )

    async def _no_sleep(_seconds):
        return None

    monkeypatch.setattr(alpaca_module.asyncio, "sleep", _no_sleep)
    assert _resize(adapter, stop) is False
    for leg in client.parents[0].legs:
        leg.status = "canceled"
    client.orders = []

    _maintain(adapter)

    assert len(client.submitted) == 1
    assert float(client.submitted[0].stop_price) == pytest.approx(141.0)
    dropped = [
        row["detail"]
        for row in audits
        if (row.get("detail") or {}).get("reason") == "take_profit_dropped"
    ]
    assert [detail["take_profit_price"] for detail in dropped] == [160.0]


@pytest.mark.parametrize("held", [99.5, 100.00000005])
def test_a_fractional_position_is_not_resized(monkeypatch, caplog, held) -> None:
    """GTC and OCO orders refuse fractions: a cancel would leave no stop at all."""
    client, adapter, _audits, _entry_id, stop = _oversized_bracket(monkeypatch, held=held)

    with caplog.at_level(logging.WARNING):
        assert _resize(adapter, stop) is False

    assert client.cancelled == []
    assert client.submitted == []
    assert "fractional" in caplog.text
