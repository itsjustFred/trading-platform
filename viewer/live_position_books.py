"""Which position each live fill moved, for the round-trip walks (#799).

On an account that cannot hedge there is one position per symbol, whoever traded it.
On one that can, the broker's position id of the fill decides: a deployment can hold
several lots of a symbol, and on a netted account several deployments share one
position. Not every stored fill has an id (older rows, broker-side closes, fills
delivered without a deal), so this module finds the position from what the ledger does
know, and says so when it cannot: a close never counts as an opening.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field
from itertools import groupby
from typing import Any

from live_runner.ledger.store import (
    BROKER_CLOSE_SIGNAL_SOURCE,
    _reduction_target_signal_id,  # noqa: PLC2701
    is_exit_only_signal_metadata,
)
from viewer.utils import safe_float, serialize_live_timestamp

# Residual position size below this threshold is treated as flat. Broker
# fills and aggregated quantities are floats; exact-zero equality (S1244)
# leaves dust positions open and pollutes the average price of the next fill.
# 1e-6 also absorbs the float error of closing fills that overshoot by dust.
LIVE_POSITION_FLAT_THRESHOLD = 1e-6

BookKey = tuple[str, str]


@dataclass(frozen=True)
class PositionBooks:
    """One entry per fill: the position it moved, and whether that is certain.

    ``uncertain`` holds the indexes of the fills whose round trip cannot be told: a
    close that found no matching open quantity, and what follows it in the same book.
    """

    keys: list[BookKey]
    uncertain: set[int] = field(default_factory=set)
    #: The books another book's fill put in doubt, maybe after their own last fill. On a
    #: netted account only a fill of the book itself can, so there it stays empty.
    uncertain_books: set[BookKey] = field(default_factory=set)


def fill_direction(row: dict[str, Any]) -> int:
    """``+1`` for a buy, ``-1`` for a sell, ``0`` for anything else."""
    action = str(row.get("action") or "").strip().lower()
    return {"buy": 1, "sell": -1}.get(action, 0)


def assign_position_books(
    ordered_rows: list[dict[str, Any]], *, per_deployment: bool
) -> PositionBooks:
    """The position each of ``ordered_rows`` (execution order) moves."""
    if not per_deployment:
        netted = [("", _symbol(row)) for row in ordered_rows]
        return PositionBooks(netted, _exits_without_opening(ordered_rows, netted))
    assigner = _BookAssigner(_entry_positions(ordered_rows))
    keys: list[BookKey] = []
    uncertain: set[int] = set()
    for index, row in enumerate(ordered_rows):
        book = assigner.assign(row)
        keys.append(book)
        if book in assigner.uncertain:
            uncertain.add(index)
    return PositionBooks(keys, uncertain, assigner.uncertain)


def _exits_without_opening(
    ordered_rows: list[dict[str, Any]], keys: list[BookKey]
) -> set[int]:
    """The fills of a netted symbol from an exit on that closes more than was open (#903).

    An exit is sized by its deployment's own quantity and never opens anything, so an
    opening is missing in the ledger. The exit counts as covered if the account's
    position *or* the deployment's own quantity covers it: next to another deployment's
    short, selling an own long makes the account's position grow.

    The doubt does not end. The missing opening can be larger than the exit, and the
    ledger never states what the broker still holds, so reading flat proves nothing.
    """
    uncertain: set[int] = set()
    in_doubt: set[BookKey] = set()
    #: Open quantity per account position (owner ``None``) and per deployment in it.
    held: dict[tuple[BookKey, str | None], float] = {}

    def moment(index: int) -> float:
        return serialize_live_timestamp(ordered_rows[index].get("execution_timestamp"))[1]

    # Fills of one timestamp have no known order, so they are judged together.
    for _, group in groupby(range(len(ordered_rows)), key=moment):
        fills: dict[BookKey, list[int]] = {}
        for index in group:
            fills.setdefault(keys[index], []).append(index)
        for book, indexes in fills.items():
            if book not in in_doubt:
                moves = [_Move.of(ordered_rows[index]) for index in indexes]
                first = _first_uncovered_exit(moves, book, held)
                if first is None:
                    for move in moves:
                        for owner in (None, move.owner):
                            held[book, owner] = (
                                held.get((book, owner), 0.0) + move.side * move.quantity
                            )
                    continue
                in_doubt.add(book)
                indexes = indexes[first:]
            uncertain.update(indexes)
    return uncertain


@dataclass(frozen=True)
class _Move:
    """What one fill did to its position; ``side`` is ``+1`` for a buy."""

    owner: str
    side: int
    quantity: float
    closes: bool

    @classmethod
    def of(cls, row: dict[str, Any]) -> _Move:
        return cls(
            owner=str(row.get("deployment_id") or ""),
            side=fill_direction(row),
            quantity=abs(safe_float(row.get("filled_qty"), 0.0)),
            closes=_is_close(row),
        )


def _first_uncovered_exit(
    moves: list[_Move], book: BookKey, held: dict[tuple[BookKey, str | None], float]
) -> int | None:
    """The first exit among the fills of one moment that no order of them can explain."""
    for index, exit_ in enumerate(moves):
        if not exit_.closes or not exit_.side:
            continue
        excess = min(
            _excess(moves, exit_.side, held.get((book, None), 0.0)),
            _excess(
                [move for move in moves if move.owner == exit_.owner],
                exit_.side,
                held.get((book, exit_.owner), 0.0),
            ),
        )
        # Sums of many float quantities also err relative to their size.
        if excess >= max(LIVE_POSITION_FLAT_THRESHOLD, exit_.quantity * 1e-9):
            return index
    return None


def _excess(moves: list[_Move], side: int, held: float) -> float:
    """How much the exits on ``side`` close beyond ``held`` and what ``moves`` opened.

    Opposite orders first cover an open position on ``side``, as far as no exit does.
    """
    closed = sum(move.quantity for move in moves if move.closes and move.side == side)
    opposite = [move for move in moves if move.side == -side]
    ordered = sum(move.quantity for move in opposite if not move.closes)
    covered = sum(move.quantity for move in opposite if move.closes)
    opened = max(0.0, ordered - max(0.0, side * held - covered))
    return closed - opened - max(0.0, -side * held)


def _symbol(row: dict[str, Any]) -> str:
    return str(row.get("symbol") or "UNKNOWN").upper()


def _metadata(row: dict[str, Any]) -> dict[str, Any]:
    metadata = row.get("signal_metadata")
    return metadata if isinstance(metadata, dict) else {}


def _is_close(row: dict[str, Any]) -> bool:
    return str(
        row.get("source") or ""
    ) == BROKER_CLOSE_SIGNAL_SOURCE or is_exit_only_signal_metadata(_metadata(row))


def _entry_positions(rows: list[dict[str, Any]]) -> dict[str, str]:
    """The position of each signal the ledger can tell it for.

    A close that names its entry tells the entry's position too. An entry named by a
    close without any id on either side is a position of its own.
    """
    ids: dict[str, set[int]] = {}
    named: set[str] = set()
    for row in rows:
        target = _reduction_target_signal_id(_metadata(row))
        if target:
            named.add(target)
        position_id = row.get("broker_position_id")
        if position_id is not None:
            for signal_id in (str(row.get("signal_id") or ""), target):
                ids.setdefault(signal_id, set()).add(int(position_id))
    positions = {signal_id: f"entry:{signal_id}" for signal_id in named - ids.keys()}
    positions.update(
        {
            signal_id: _broker_position(next(iter(found)))
            for signal_id, found in ids.items()
            if signal_id and len(found) == 1
        }
    )
    return positions


def _broker_position(position_id: int) -> str:
    return f"position:{position_id}"


class _BookAssigner:
    """Follows the open quantity per book while the fills are assigned."""

    def __init__(self, entry_positions: dict[str, str]) -> None:
        self._entry_positions = entry_positions
        self._open: dict[BookKey, float] = {}
        self._book_of: dict[BookKey, BookKey] = {}
        #: Books per ``(deployment, symbol)``, to find the position an unnamed close hit.
        self._books_of_group: dict[BookKey, set[BookKey]] = {}
        #: The books of fills no position is known for, one per deployment and symbol.
        self._remainders: set[BookKey] = set()
        self.uncertain: set[BookKey] = set()

    def assign(self, row: dict[str, Any]) -> BookKey:
        group = (f"deployment:{row.get('deployment_id') or ''}", _symbol(row))
        delta = fill_direction(row) * abs(safe_float(row.get("filled_qty"), 0.0))
        closes = _is_close(row)
        position = self._position(row)
        if position is None:
            book = self._book_without_position(group, delta, closes=closes)
        else:
            book = self._book_of_position(
                (position, group[1]), group, delta, closes=closes
            )
        self._books_of_group.setdefault(group, set()).add(book)
        self._move(book, delta, closes=closes)
        return book

    def _position(self, row: dict[str, Any]) -> str | None:
        position_id = row.get("broker_position_id")
        if position_id is not None:
            return _broker_position(int(position_id))
        return self._entry_positions.get(
            str(row.get("signal_id") or "")
        ) or self._entry_positions.get(_reduction_target_signal_id(_metadata(row)))

    def _reduces(self, book: BookKey, delta: float) -> bool:
        is_open = self._open.get(book, 0.0)
        return abs(is_open) >= LIVE_POSITION_FLAT_THRESHOLD and is_open * delta < 0

    def _book_without_position(
        self, group: BookKey, delta: float, *, closes: bool
    ) -> BookKey:
        self._remainders.add(group)
        if closes and not self._reduces(group, delta):
            candidates = [
                book
                for book in self._books_of_group.get(group, set())
                if self._reduces(book, delta)
            ]
            if len(candidates) == 1:
                return candidates[0]
        elif not closes:
            self._mark_netting_doubt(group, delta, self._book_of.values())
        return group

    def _book_of_position(
        self, own_book: BookKey, group: BookKey, delta: float, *, closes: bool
    ) -> BookKey:
        if own_book not in self._book_of:
            if closes and self._reduces(group, delta) and group in self._remainders:
                self._book_of[own_book] = group
            else:
                self._mark_netting_doubt(own_book, delta, self._remainders)
                self._book_of[own_book] = own_book
        return self._book_of[own_book]

    def _mark_netting_doubt(
        self, book: BookKey, delta: float, others: Iterable[BookKey]
    ) -> None:
        """A fill opposite to an open position, one of them without a position id.

        It closed that position on a netted account and opened next to it on a hedged
        one; the ledger does not say which.
        """
        opposite = {
            other
            for other in others
            if other[1] == book[1] and other != book and self._reduces(other, delta)
        }
        if opposite:
            self.uncertain |= opposite | {book}

    def _move(self, book: BookKey, delta: float, *, closes: bool) -> None:
        after = self._open.get(book, 0.0) + delta
        if closes and after * delta > 0 and abs(after) >= LIVE_POSITION_FLAT_THRESHOLD:
            # More closed than was open: the opening fill is in another book or missing.
            self.uncertain |= {book} | {
                other
                for other in self._remainders
                if other[1] == book[1] and self._reduces(other, delta)
            }
            after = 0.0
        self._open[book] = after
