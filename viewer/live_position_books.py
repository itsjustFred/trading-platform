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
from typing import Any

from live_runner.ledger.store import (
    BROKER_CLOSE_SIGNAL_SOURCE,
    _reduction_target_signal_id,  # noqa: PLC2701
    is_exit_only_signal_metadata,
)
from viewer.utils import safe_float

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
    #: The books in doubt at the end, also where the doubt came after their last fill.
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
        return PositionBooks([("", _symbol(row)) for row in ordered_rows])
    assigner = _BookAssigner(_entry_positions(ordered_rows))
    keys: list[BookKey] = []
    uncertain: set[int] = set()
    for index, row in enumerate(ordered_rows):
        book = assigner.assign(row)
        keys.append(book)
        if book in assigner.uncertain:
            uncertain.add(index)
    return PositionBooks(keys, uncertain, assigner.uncertain)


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
