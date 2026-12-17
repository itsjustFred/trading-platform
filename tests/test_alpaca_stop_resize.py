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
from live_runner.base_adapter import ProtectiveStop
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
        order_type="stop",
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


def test_a_structural_quote_gap_defers_the_resize_and_warns_once(
    monkeypatch, caplog
) -> None:
    """Crypto: the quote the checks need never comes, so the operator is told once."""
    client, adapter, _audits, _entry_id, stop = _oversized_bracket(monkeypatch)

    async def _quote(_symbol):
        return 0.0, 0.0, "get_quote is stock-only"

    monkeypatch.setattr(adapter, "_heal_usable_quote", _quote)
    monkeypatch.setattr(adapter, "_heal_quote_gap_is_structural", lambda _symbol: True)
    # An earlier aged-replace warning for the same order must not swallow it.
    adapter._heal_replace_quote_warned.add("bracket-stop-1")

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


def test_an_unknown_replace_purpose_is_refused(monkeypatch) -> None:
    """Neither log level may be inherited silently by a purpose nobody handled."""
    client, adapter, _audits, _entry_id, _stop = _oversized_bracket(monkeypatch)

    with pytest.raises(ValueError, match="unknown protective-stop replace purpose"):
        asyncio.run(
            adapter._replace_expiring_stop(
                client, _SYMBOL, (_HELD, "sell"), [], purpose="reprice"
            )
        )
