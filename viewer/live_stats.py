"""Live account statistics: realised PnL and commission attribution."""

from __future__ import annotations

import math
from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import Any

# Module-level name binding on purpose: tests monkeypatch
# ``live_stats.load_live_account_stats_inputs``; inlining the call through
# the ledger store would silently detach the seam.
from live_runner.ledger.store import (
    BROKER_CLOSE_SIGNAL_SOURCE,
    _reduction_target_signal_id,  # noqa: PLC2701
    is_exit_only_signal_metadata,
    load_live_account_stats_inputs,
)
from shared.broker_facts import find_broker_facts
from shared.logging import get_logger
from shared.models import execution_price_is_usable, usable_pip_value
from viewer.utils import known_commission, safe_float, serialize_live_timestamp

# Residual position size below this threshold is treated as flat. Broker
# fills and aggregated quantities are floats; exact-zero equality (S1244)
# leaves dust positions open and pollutes the average price of the next fill.
# 1e-6 also absorbs the float error of closing fills that overshoot by dust.
LIVE_POSITION_FLAT_THRESHOLD = 1e-6

logger = get_logger("viewer")


@dataclass(frozen=True)
class FillRealizedPnl:
    """What one fill's closing part realized (#799).

    ``realized_pnl`` is account currency, or ``None`` when the fill closed
    nothing (an opening or adding fill) or when the closing part's money is
    unknown.  ``missing_reason`` is ``"pip_value"`` when a closing part
    cannot be turned into money, and ``"price"`` from an unpriced fill onwards
    on its symbol, so a caller can tell "nothing closed" (no reason) from
    "unknown".
    ``outcome`` is the sign of the closed round trip (``"win"`` / ``"loss"`` /
    ``"breakeven"``), or ``None`` when no close happened or its sign is
    unknown; a missing pip value cannot flip the sign, so the win/loss counts
    stay measurable while the money is unknown (#784).
    """

    realized_pnl: float | None
    missing_reason: str | None = None
    outcome: str | None = None


@dataclass(frozen=True)
class RealizedLivePnl:
    """The realized-PnL walk's result (#784).

    ``total_pnl`` is account currency when every closing fill carried a usable
    ``pip_value`` (or the account does not require one); it is ``None`` when a
    required value is missing, because a partially-scaled sum would be a wrong
    number that looks complete. ``__iter__`` keeps the historical
    ``total_pnl, wins, losses = ...`` unpack working.  ``fill_realized`` maps
    ``id(row)`` to what that fill realized (#799), so the trades payload reuses
    this walk; a row without an entry closed nothing.
    """

    total_pnl: float | None
    wins: int
    losses: int
    pip_value_missing_count: int = 0
    fill_realized: dict[int, FillRealizedPnl] = field(default_factory=dict)

    def __iter__(self) -> Iterator[float | int | None]:
        yield self.total_pnl
        yield self.wins
        yield self.losses


_BookKey = tuple[str, str]


def _in_execution_order(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return sorted(
        rows,
        key=lambda row: (
            serialize_live_timestamp(row.get("execution_timestamp"))[1],
            # Stable tie-break matching the loader's ``ORDER BY timestamp, id``:
            # equal timestamps keep execution-id order instead of falling back
            # to whatever order the caller handed us.
            str(row.get("execution_id") or ""),
        ),
    )


def _fill_direction(row: dict[str, Any]) -> int:
    """``+1`` for a buy, ``-1`` for a sell, ``0`` for anything else."""
    action = str(row.get("action") or "").strip().lower()
    return {"buy": 1, "sell": -1}.get(action, 0)


def _row_metadata(row: dict[str, Any]) -> dict[str, Any]:
    metadata = row.get("signal_metadata")
    return metadata if isinstance(metadata, dict) else {}


def _position_ids_by_signal(rows: list[dict[str, Any]]) -> dict[str, int]:
    """The broker position of each signal, where the ledger names exactly one.

    A close that names its entry (``exit_target_signal_id`` / ``parent_signal_id``)
    tells the entry's position too, so a fill stored without an id still finds it.
    """
    seen: dict[str, set[int]] = {}
    for row in rows:
        position_id = row.get("broker_position_id")
        if position_id is None:
            continue
        for signal_id in (
            str(row.get("signal_id") or ""),
            _reduction_target_signal_id(_row_metadata(row)),
        ):
            if signal_id:
                seen.setdefault(signal_id, set()).add(int(position_id))
    return {signal: next(iter(ids)) for signal, ids in seen.items() if len(ids) == 1}


def _known_position_id(row: dict[str, Any], by_signal: dict[str, int]) -> int | None:
    position_id = (
        row.get("broker_position_id")
        or by_signal.get(str(row.get("signal_id") or ""))
        or by_signal.get(_reduction_target_signal_id(_row_metadata(row)))
    )
    return None if position_id is None else int(position_id)


def _position_books(
    ordered_rows: list[dict[str, Any]], *, per_deployment: bool
) -> list[_BookKey]:
    """The position each of ``ordered_rows`` moves (#799).

    An account that cannot hedge has one position per symbol, whoever traded it.
    On one that can (``per_deployment``), the broker's position id of the fill
    decides: a deployment can hold several lots of a symbol, and on a netted
    account several deployments share one position. Fills without a known id (stored
    before it was recorded) are netted per deployment and symbol, and an untargeted
    close of a position the ledger saw no opening fill for reduces that remainder.
    """
    if not per_deployment:
        return [("", _row_symbol(row)) for row in ordered_rows]
    by_signal = _position_ids_by_signal(ordered_rows)
    without_id: dict[_BookKey, float] = {}
    book_of_position: dict[int, _BookKey] = {}
    books: list[_BookKey] = []
    for row in ordered_rows:
        delta = _fill_direction(row) * abs(safe_float(row.get("filled_qty"), 0.0))
        fallback = (f"deployment:{row.get('deployment_id') or ''}", _row_symbol(row))
        position_id = _known_position_id(row, by_signal)
        if position_id is None:
            book = fallback
        elif position_id in book_of_position:
            book = book_of_position[position_id]
        else:
            remainder = without_id.get(fallback, 0.0)
            reduces_remainder = (
                _is_close(row)
                and abs(remainder) >= LIVE_POSITION_FLAT_THRESHOLD
                and remainder * delta < 0
            )
            own_book = (f"position:{position_id}", _row_symbol(row))
            book = fallback if reduces_remainder else own_book
            book_of_position[position_id] = book
        if book == fallback:
            without_id[fallback] = without_id.get(fallback, 0.0) + delta
        books.append(book)
    return books


def _row_symbol(row: dict[str, Any]) -> str:
    return str(row.get("symbol") or "UNKNOWN").upper()


def _is_close(row: dict[str, Any]) -> bool:
    return str(
        row.get("source") or ""
    ) == BROKER_CLOSE_SIGNAL_SOURCE or is_exit_only_signal_metadata(_row_metadata(row))


def _iter_live_position_fills(
    rows: list[dict[str, Any]],
    *,
    per_deployment: bool,
) -> Iterator[tuple[_BookKey, float, float, float, dict[str, Any]]]:
    """Position-moving fills in execution order: ``(book, direction, qty, price, row)``.

    The shared preamble of the realised-PnL walk and the closed-round-trip
    commission walk (#149): buy/sell rows with a usable quantity and price,
    sorted by the serialized execution timestamp, keyed by ``_position_books``, and
    direction ``+1`` for buys / ``-1`` for sells. Both walks must keep closing
    the same quantities — change them together.
    """
    ordered_rows = _in_execution_order(rows)
    books = _position_books(ordered_rows, per_deployment=per_deployment)
    for row, book in zip(ordered_rows, books, strict=True):
        direction = _fill_direction(row)
        quantity = abs(safe_float(row.get("filled_qty"), 0.0))
        price = safe_float(row.get("actual_price"), 0.0)
        if not direction or quantity <= 0.0 or price <= 0.0:
            continue
        yield book, float(direction), quantity, price, row


def _unknown_after_unpriced_fills(
    rows: list[dict[str, Any]],
    *,
    per_deployment: bool,
) -> dict[int, FillRealizedPnl]:
    """Mark an unpriced fill and every later fill of its position as unknown (#799).

    Such a fill still moved the position, so what any later fill closes, and at
    which average, is unknown - including a fill the walk took for an opening.
    """
    unknown: dict[int, FillRealizedPnl] = {}
    tainted: set[_BookKey] = set()
    ordered = _in_execution_order(rows)
    books = _position_books(ordered, per_deployment=per_deployment)
    for row, book in zip(ordered, books, strict=True):
        if _is_unpriced_fill(row):
            tainted.add(book)
        if book in tainted:
            unknown[id(row)] = FillRealizedPnl(None, "price")
    return unknown


def calculate_realized_live_pnl(
    rows: list[dict[str, Any]],
    *,
    pip_value_required: bool,
    per_deployment: bool = False,
) -> RealizedLivePnl:
    """Realized PnL in account currency, plus closed-round-trip win/loss counts.

    ``filled_qty`` is in each broker's own quantity units: for cTrader one unit
    is ``volume_per_qty`` base units (a 0.01-lot step), so ``(price - avg) *
    qty`` is neither account currency nor contract size - the stored per-fill
    ``pip_value`` (the ``LivePipValue.value`` the risk engine sizes with)
    carries both the contract size and the quote->account conversion, and the
    CLOSING fill's value scales its realized slice (#784). When
    ``pip_value_required`` (a cTrader account) a closing fill without a usable
    stored value makes ``total_pnl`` ``None`` - unknown, never a wrong number -
    while the win/loss counts still report: a positive pip value can never
    flip a round trip's sign. Brokers whose qty unit is already account
    currency per 1.0 price move (Alpaca shares in a USD account) pass
    ``pip_value_required=False`` and keep the pre-#784 numbers, stored value
    or not.

    ``per_deployment`` is for accounts that can hedge
    (``deployment_books_for_broker``): a fill then moves its own broker position, or
    its deployment's when no position id is known (``_position_books``). Otherwise
    all fills of a symbol share the account's one position.
    """
    positions: dict[_BookKey, dict[str, float]] = {}
    total_pnl = 0.0
    pnl_known = True
    pip_value_missing_count = 0
    wins = 0
    losses = 0
    fill_realized: dict[int, FillRealizedPnl] = {}

    for book, direction, quantity, price, row in _iter_live_position_fills(
        rows, per_deployment=per_deployment
    ):
        delta = quantity * direction
        state = positions.setdefault(book, {"qty": 0.0, "avg": 0.0})
        current_qty = state["qty"]
        current_avg = state["avg"]

        if abs(current_qty) < LIVE_POSITION_FLAT_THRESHOLD:
            state["qty"] = delta
            state["avg"] = price
            continue

        if current_qty * delta > 0:
            combined_qty = abs(current_qty) + abs(delta)
            if combined_qty > 0:
                state["avg"] = (
                    (abs(current_qty) * current_avg) + (abs(delta) * price)
                ) / combined_qty
            state["qty"] = current_qty + delta
            continue

        closed_qty = min(abs(current_qty), abs(delta))
        if closed_qty > 0:
            side_sign = 1.0 if current_qty > 0 else -1.0
            realized_units = (price - current_avg) * closed_qty * side_sign
            pip_value = usable_pip_value(row.get("pip_value"))
            if pip_value is None:
                pip_value_missing_count += 1
                if pip_value_required:
                    pnl_known = False
                scale = 1.0
            else:
                scale = pip_value
            realized = realized_units * scale
            total_pnl += realized
            outcome = "breakeven"
            if realized > 0:
                wins += 1
                outcome = "win"
            elif realized < 0:
                losses += 1
                outcome = "loss"
            if pip_value is None and pip_value_required:
                # A positive pip value cannot flip the sign, so the outcome stays.
                fill_realized[id(row)] = FillRealizedPnl(None, "pip_value", outcome)
            else:
                fill_realized[id(row)] = FillRealizedPnl(realized, None, outcome)

        new_qty = current_qty + delta
        if abs(new_qty) < LIVE_POSITION_FLAT_THRESHOLD:
            state["qty"] = 0.0
            state["avg"] = 0.0
        elif current_qty * new_qty > 0:
            state["qty"] = new_qty
        else:
            state["qty"] = new_qty
            state["avg"] = price

    fill_realized.update(
        _unknown_after_unpriced_fills(rows, per_deployment=per_deployment)
    )

    return RealizedLivePnl(
        total_pnl=total_pnl if pnl_known else None,
        wins=wins,
        losses=losses,
        pip_value_missing_count=(
            pip_value_missing_count if pip_value_required else 0
        ),
        fill_realized=fill_realized,
    )


def _live_commission_totals(
    rows: list[dict[str, Any]],
) -> tuple[float | None, int, int]:
    """The summed commission of ``rows``, how many are unknown, how many corrupt.

    An unknown (NULL or unreadable) commission is "the broker has not told us
    yet" - Alpaca posts crypto fees end of day (#124). Netting it as zero
    would overstate net PnL, so one unknown row makes the total unknown rather
    than a smaller number that looks complete. A stored value that fails
    ``known_commission`` validation is corrupt data, not an unreported fee -
    the third count lets the reason say so instead of blaming the broker.
    """
    total = 0.0
    unknown = 0
    corrupt = 0
    for row in rows:
        raw = row.get("commission")
        commission = known_commission(raw)
        if commission is None:
            unknown += 1
            # The ledger already reads a corrupt value as None and flags it
            # (#646); a raw non-None value is the same case from other rows.
            if raw is not None or row.get("commission_corrupt") is True:
                corrupt += 1
            continue
        total += commission
    return (None if unknown else total), unknown, corrupt


def closed_round_trip_commission(
    rows: list[dict[str, Any]], *, per_deployment: bool = False
) -> float | None:
    """Commission attributable to CLOSED round trips only (#149).

    ``net_pnl`` is realised PnL of closed trades minus the fees of exactly
    those trades, so commissions are attributed per round trip on the SAME
    average-cost basis as ``calculate_realized_live_pnl`` (pass the same
    ``per_deployment``). Per position a pool tracks the open position's
    signed quantity, the total commission paid to build it (``fee_pool``)
    and whether any pooled fee is unknown.
    A same-direction fill adds its whole commission to the pool — that
    exposure is still open, so its fee stays unrealised. An opposing fill
    releases the pool's pro-rata share for the closed quantity
    (``fee_pool * closed / |qty|``, the average fee rate of the open
    position — the same share average-cost PnL realises on a partial
    close) plus its own commission on the closed quantity only. A
    reversal's opening remainder starts a new pool carrying just the
    remainder's share of the fill's fee, so its fee is netted only if that
    position later closes. A NULL commission inside the pool taints any
    close of that exposure, so one unknown fee makes the result ``None``;
    a NULL fee on exposure still open at the end is simply not netted yet.

    Returns the summed commission of the closed round trips, or ``None``
    when any fee touching a closed round trip is unknown (NULL commission —
    the broker has not reported it yet, e.g. an unposted Alpaca ``CFEE``).
    """
    state: dict[_BookKey, dict[str, Any]] = {}
    closed_fees = 0.0
    fees_known = True
    for book, direction, quantity, _price, row in _iter_live_position_fills(
        rows, per_deployment=per_deployment
    ):
        fee = known_commission(row.get("commission"))
        rate = None if fee is None else fee / quantity
        delta = quantity * direction
        st = state.setdefault(
            book, {"qty": 0.0, "fee_pool": 0.0, "fee_unknown": False}
        )
        current = float(st["qty"])
        if abs(current) < LIVE_POSITION_FLAT_THRESHOLD:
            # Flat (or dust): the whole fill opens fresh exposure; any
            # residual pool belongs to a position the PnL walk already
            # treats as closed, so it is replaced, not released.
            st["qty"] = delta
            st["fee_pool"] = 0.0 if fee is None else fee
            st["fee_unknown"] = fee is None
            continue
        if current * delta > 0:
            # Same direction: the fill only adds to the open position, so
            # its fee stays unrealised until that exposure closes.
            st["qty"] = current + delta
            st["fee_pool"] = float(st["fee_pool"]) + (0.0 if fee is None else fee)
            st["fee_unknown"] = bool(st["fee_unknown"]) or fee is None
            continue

        closed_qty = min(abs(current), quantity)
        released = float(st["fee_pool"]) * (closed_qty / abs(current))
        if st["fee_unknown"]:
            fees_known = False
        else:
            closed_fees += released
        if rate is None:
            fees_known = False
        else:
            closed_fees += rate * closed_qty

        new_qty = current + delta
        if abs(new_qty) < LIVE_POSITION_FLAT_THRESHOLD:
            st["qty"] = 0.0
            st["fee_pool"] = 0.0
            st["fee_unknown"] = False
        elif current * new_qty > 0:
            # Partial close: the remaining exposure keeps the un-released
            # share of the pool (and its unknown flag).
            st["qty"] = new_qty
            st["fee_pool"] = float(st["fee_pool"]) - released
        else:
            # Reversal: the remainder is a fresh position opened by this
            # fill, so its pool carries only the remainder's share of the
            # fill's fee and its own unknown flag.
            st["qty"] = new_qty
            st["fee_pool"] = 0.0 if rate is None else rate * (quantity - closed_qty)
            st["fee_unknown"] = rate is None

    return None if not fees_known else closed_fees


def _is_unpriced_fill(row: dict[str, Any]) -> bool:
    """A buy/sell fill with real quantity at an unusable price, or unreadable size."""
    action = str(row.get("action") or "").strip().lower()
    if action not in ("buy", "sell"):
        return False
    qty_raw = row.get("filled_qty")
    if qty_raw is None:
        return False
    qty = safe_float(qty_raw, 0.0)
    # A quantity that cannot be read as a finite number is corrupt, not
    # zero: safe_float would fold it to 0.0 and the fill would slip
    # through the quantity gate uncounted while still having moved the
    # position. A bool is corrupt data too, not 1.0/0.0 — the same rule
    # known_commission and _optional_float apply (G22). Count either as
    # unpriced so pnl_complete fails closed.
    if isinstance(qty_raw, bool) or not math.isfinite(
        safe_float(qty_raw, float("nan"))
    ):
        return True
    if abs(qty) <= 0.0:
        return False
    return not execution_price_is_usable(
        row.get("actual_price"), row.get("actual_price_observed")
    )


def _live_unpriced_fill_count(rows: list[dict[str, Any]]) -> int:
    """How many buy/sell fills carry real quantity at an unusable price (#124, review of #143).

    Such a fill (stored at 0.0 with `sent_bad`, `absent` or `derived_unavailable`, served as
    `actual_price: None`) still moved the position. `calculate_realized_live_pnl` cannot price
    it, so every realized number after it is unknown rather than a smaller real number.
    """
    return sum(1 for row in rows if _is_unpriced_fill(row))


def _live_missing_reasons(
    *,
    pnl_complete: bool,
    price_unknown_count: int,
    net_pnl: float | None,
    total_commission: float | None,
    commission_unknown_count: int,
    commission_corrupt_count: int = 0,
    closed_commission_known: bool = True,
    total_trades: int = 0,
    has_balances: bool = True,
    pip_value_complete: bool = True,
    pip_value_missing_count: int = 0,
) -> dict[str, str]:
    """Why each null stat in the live stats payload is missing (G22)."""
    reasons: dict[str, str] = {}
    if not pnl_complete:
        reasons.update(
            _live_price_incomplete_reasons(price_unknown_count)
        )
    if not pip_value_complete:
        _add_pip_value_reasons(
            reasons, pip_value_missing_count, closed_commission_known
        )
    if net_pnl is None and "net_pnl" not in reasons:
        price_reason = reasons.get("total_pnl")
        if price_reason and not closed_commission_known:
            # Both legs are unknown: name the commission cause too, or the
            # corrupt-fee signal is reported as only an unpriced fill.
            reasons["net_pnl"] = (
                f"{price_reason}; the commission of a closed round trip is unknown"
            )
        else:
            reasons["net_pnl"] = price_reason or (
                "the commission of a closed round trip is unknown"
            )
    if total_commission is None:
        reasons["total_commission"] = _unknown_commission_reason(
            commission_unknown_count, commission_corrupt_count
        )
    if total_trades == 0 and "win_rate" not in reasons:
        reasons["win_rate"] = "no closed round trips to measure"
    if not has_balances:
        for key in (
            "current_balance",
            "current_equity",
            "max_drawdown",
            "max_drawdown_pct",
        ):
            reasons[key] = "no balance snapshots recorded yet"
    return reasons


def _unknown_commission_reason(unknown_count: int, corrupt_count: int) -> str:
    reason = f"commission is unknown for {unknown_count} execution(s)"
    if corrupt_count:
        reason += f" ({corrupt_count} stored value(s) rejected as unreadable)"
    return reason


def _add_pip_value_reasons(
    reasons: dict[str, str], missing_count: int, closed_commission_known: bool
) -> None:
    """Explain the money figures a missing pip value nulls (#784).

    The win/loss counts stay measured, so only the currency fields get it; a
    price cause already in ``reasons`` is kept, and net PnL names it too.
    """
    pip_reason = (
        f"{missing_count} closing fill(s) have no stored pip "
        "value, so the account-currency P&L they realize is unknown"
    )
    price_reason = reasons.get("total_pnl")
    for key in ("total_pnl", "net_pnl"):
        cause = price_reason
        text = f"{cause}; {pip_reason}" if cause else pip_reason
        if key == "net_pnl" and not closed_commission_known:
            text += "; the commission of a closed round trip is unknown"
        reasons[key] = text


def _live_price_incomplete_reasons(price_unknown_count: int) -> dict[str, str]:
    """The reason an unpriced fill makes each realized stat incomplete."""
    price_reason = (
        f"{price_unknown_count} fill(s) have an unknown price, so every "
        "realized figure after them is incomplete"
    )
    return dict.fromkeys(
        (
            "total_pnl",
            "total_trades",
            "winning_trades",
            "losing_trades",
            "win_rate",
        ),
        price_reason,
    )


def pip_value_required_for_broker(broker: str | None) -> bool:
    """Whether ``broker``'s money figures need a stored ``pip_value`` (#784).

    Fails closed: an unknown broker requires one.
    """
    facts = find_broker_facts(str(broker or "").strip().lower())
    return facts is None or facts.fills_need_pip_value


def deployment_books_for_broker(broker: str | None) -> bool:
    """Whether ``broker``'s fills are kept apart per position, else per deployment (#799).

    An unknown broker is treated like one that can hedge, as it is for the pip
    value: its money figures then need a stored value, too.
    """
    facts = find_broker_facts(str(broker or "").strip().lower())
    return facts is None or facts.accounts_can_hedge


def get_live_account_broker(account_id: str) -> str | None:
    """The registered broker name for ``account_id``, or None if unreadable."""
    try:
        # Lazy: avoids a module-level cycle through the live_runner package.
        from live_runner.accounts_store import get_live_account

        account = get_live_account(str(account_id))
    except Exception:  # except-kind: stats-display
        logger.warning(
            "Account lookup failed; live money figures need stored pip values",
            exc_info=True,
        )
        return None
    return None if account is None else account.broker


def _live_account_stats_payload_from_inputs(
    account_id: str,
    balances: list[Any],
    execution_rows: list[dict[str, Any]],
    *,
    pip_value_required: bool,
    per_deployment: bool = False,
) -> dict[str, Any]:
    realized = calculate_realized_live_pnl(
        execution_rows,
        pip_value_required=pip_value_required,
        per_deployment=per_deployment,
    )
    total_pnl_realized = realized.total_pnl
    wins = realized.wins
    losses = realized.losses
    pip_value_missing_count = realized.pip_value_missing_count
    pip_value_complete = pip_value_missing_count == 0
    # A fill at an unknown price makes realized PnL unknown, like an unknown fee makes net PnL
    # unknown: never a 0.0 price.
    price_unknown_count = _live_unpriced_fill_count(execution_rows)
    pnl_complete = price_unknown_count == 0
    # Also None when a close lacks a required pip value (#784): the money is
    # then unknown even though the counts still report.
    gross_pnl = total_pnl_realized if pnl_complete else None
    # `total_pnl` is gross (price PnL of closed round trips). Net PnL (#149)
    # subtracts only the commissions attributable to those SAME closed
    # round trips — entry fees released at the open position's average fee
    # rate plus each exit fill's fee on the closed quantity — never the
    # fees of positions still open. US equity regulatory fees on sales (SEC fee /
    # FINRA TAF) are deliberately NOT modelled: they are fractions of a
    # cent to a few cents per sale (TAF capped per trade), Alpaca does not
    # break them out per execution, and net PnL therefore slightly
    # overstates the true net on equity round trips by those small amounts.
    closed_commission = closed_round_trip_commission(
        execution_rows, per_deployment=per_deployment
    )
    # `total_commission`/`commission_unknown_count` still describe ALL
    # executions (open legs included) for transparency; they no longer
    # gate `net_pnl`, whose completeness is `closed_commission is not None`.
    (
        total_commission,
        commission_unknown_count,
        commission_corrupt_count,
    ) = _live_commission_totals(execution_rows)
    net_pnl = (
        round(gross_pnl - closed_commission, 2)
        if closed_commission is not None and gross_pnl is not None
        else None
    )
    # Win rate denominators are closed round trips (a win or a loss), never raw
    # execution rows: partial fills would otherwise deflate the ratio.
    total_trades = wins + losses
    win_rate = (wins / total_trades * 100.0) if total_trades else 0.0
    # Zero closed round trips is a measured count but an unmeasured ratio:
    # publish null, not the 0.0 the empty division would give.
    win_rate_value = round(win_rate, 2) if total_trades else None
    # The counts come from the same walk as `total_pnl`, so they are just as incomplete when a
    # fill's price is unknown: report them as unknown, never as a measured win or loss.
    win_loss_fields: dict[str, Any] = (
        {
            "total_trades": total_trades,
            "winning_trades": wins,
            "losing_trades": losses,
            "win_rate": win_rate_value,
        }
        if pnl_complete
        else {
            "total_trades": None,
            "winning_trades": None,
            "losing_trades": None,
            "win_rate": None,
        }
    )

    max_drawdown = 0.0
    max_drawdown_pct = 0.0
    peak_balance = 0.0
    current_balance = 0.0
    current_equity = 0.0
    for record in balances:
        balance_value = float(record.balance)
        equity_value = float(record.equity)
        current_balance = balance_value
        current_equity = equity_value
        peak_balance = max(peak_balance, balance_value)
        if peak_balance > 0:
            max_drawdown = max(max_drawdown, peak_balance - balance_value)
            drawdown = ((peak_balance - balance_value) / peak_balance) * 100.0
            max_drawdown_pct = max(max_drawdown_pct, drawdown)

    # Every null stat carries its reason so the client can show "unknown,
    # because …" instead of a bare dash or, worse, a coerced zero (G22).
    missing_reasons = _live_missing_reasons(
        pnl_complete=pnl_complete,
        price_unknown_count=price_unknown_count,
        net_pnl=net_pnl,
        total_commission=total_commission,
        commission_unknown_count=commission_unknown_count,
        commission_corrupt_count=commission_corrupt_count,
        closed_commission_known=closed_commission is not None,
        total_trades=total_trades,
        has_balances=bool(balances),
        pip_value_complete=pip_value_complete,
        pip_value_missing_count=pip_value_missing_count,
    )

    return {
        "account_id": account_id,
        **win_loss_fields,
        "missing_reasons": missing_reasons,
        "total_pnl": round(gross_pnl, 2) if gross_pnl is not None else None,
        "pnl_complete": pnl_complete,
        "price_unknown_count": price_unknown_count,
        # #784: whether every closing fill carried the pip value its money
        # figures need. False means the currency stats are unknown, not zero.
        "pip_value_complete": pip_value_complete,
        "pip_value_missing_count": pip_value_missing_count,
        "total_commission": (
            round(total_commission, 2) if total_commission is not None else None
        ),
        "commission_unknown_count": commission_unknown_count,
        # Corrupt stored values are still published as unknown; the count
        # stays visible so the dedup-capped warning log is not the only
        # signal that a writer is producing them (G22).
        "commission_corrupt_count": commission_corrupt_count,
        "net_pnl": net_pnl,
        # Complete means the closed-round-trip basis is fully known: every
        # fee touching a CLOSED trade is priced. An unknown fee on a
        # still-open position does not block it (it is not netted anyway);
        # `commission_unknown_count` still reports it.
        "net_pnl_complete": net_pnl is not None,
        # No balance snapshots means equity/drawdown were never measured —
        # publish null, not the 0.0 the empty walk would fabricate (G22).
        "max_drawdown": round(max_drawdown, 2) if balances else None,
        "max_drawdown_pct": round(max_drawdown_pct, 2) if balances else None,
        "current_balance": round(current_balance, 2) if balances else None,
        "current_equity": round(current_equity, 2) if balances else None,
    }


def live_account_stats_payload(account_id: str) -> dict[str, Any]:
    balances, execution_rows = load_live_account_stats_inputs(account_id)
    broker = get_live_account_broker(account_id)
    return _live_account_stats_payload_from_inputs(
        account_id,
        balances,
        execution_rows,
        pip_value_required=pip_value_required_for_broker(broker),
        per_deployment=deployment_books_for_broker(broker),
    )


__all__ = [
    "FillRealizedPnl",
    "LIVE_POSITION_FLAT_THRESHOLD",
    "calculate_realized_live_pnl",
    "closed_round_trip_commission",
    "deployment_books_for_broker",
    "live_account_stats_payload",
]
