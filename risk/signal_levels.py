"""The SL/TP level aliases of signal metadata, in one place.

Signal metadata is an UNTRUSTED publisher payload: a stop or a take profit may
arrive under any of several alias spellings, and which one a publisher used
depends on the producer. This module is the single answer to three questions
the live path kept answering in a copy per caller:

* which spellings exist (:data:`SL_METADATA_KEYS`, :data:`TP_METADATA_KEYS` —
  one ordered tuple per level, canonical spelling first);
* which one wins (:func:`resolve_signal_level` — the first alias the payload
  actually carries, never the payload's insertion order);
* how readable a present value must be: ``shared.money.parse_money``, always.

Callers on the money path: ``risk.live.resolve_live_levels`` (sizing and the
levels the broker order carries), the Alpaca adapter's
``_resolve_broker_sl_tp``/``_round_bracket_levels_in_place`` and the cTrader
adapter's ``_build_new_order_request``.

Strictness used to be a parameter here (``LevelParsing``): the adapters parsed
``ANY_FLOAT`` and a boolean level reached the broker as the price ``1.0``. The
maintainer decided on 2026-11-29 that a boolean is never a valid price level,
so the lenient mode is gone — there is exactly one parsing, and it is the money
parser: a boolean, a non-numeric value and a non-finite number all raise,
because a crude ``float()`` is how a malformed broker field used to degrade
into ``0.0`` (issue #280).

Error messages here are operator-visible — they surface as a refused order —
so the text is ``"<key>: <money reason>"`` (``"stop_loss: unreadable money
value: True"``), the shape ``risk.live`` already raised.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Final

from shared.money import parse_money

#: Stop-loss aliases of signal metadata, most canonical first.
#:
#: ``resolved_stop_loss`` is last on purpose: the risk engine stamps it after
#: sizing resolved a fallback stop (ATR/percent), so it names the stop the
#: position was actually sized on. A publisher that sets it directly is
#: answering a question the platform answers itself, but reading it keeps the
#: broker order's stop identical to the one sizing used.
SL_METADATA_KEYS: Final[tuple[str, ...]] = (
    "stop_loss",
    "sl_price",
    "stop_price",
    "resolved_stop_loss",
)

#: Take-profit aliases of signal metadata, most canonical first.
TP_METADATA_KEYS: Final[tuple[str, ...]] = ("take_profit", "tp_price")


@dataclass(frozen=True)
class SignalLevel:
    """One resolved level: its price, and the alias key it was read from.

    ``price`` is ``None`` exactly when the payload carries none of the level's
    aliases with a value — the resolver never invents a level — and ``key`` is
    ``None`` in that case too, so an absent level and a level read from a key
    are distinguishable without inspecting the payload again.
    """

    price: float | None = None
    key: str | None = None


def _parse_present_level(key: str, value: Any) -> float:
    """Read a present value as the level *key* carries, or name the key and raise.

    A value that cannot be read is an error, never a skip: the next alias must
    not silently take over, and "the payload is unreadable" must not collapse
    into "the payload has no level" (an unparseable SL must never mean no stop).
    ``parse_money`` refuses booleans, non-numeric values and non-finite numbers.
    """
    try:
        return parse_money(value)
    except ValueError as exc:
        raise ValueError(f"{key}: {exc}") from exc


def resolve_signal_level(
    metadata: Mapping[str, Any] | None,
    keys: Sequence[str],
) -> SignalLevel:
    """Resolve one level from signal metadata under one alias allowlist.

    ``keys`` is one ordered alias tuple of this module; the first key the
    payload carries with a non-``None`` value decides, so precedence never
    depends on the payload's key order. A later alias is read only when the
    earlier one is absent, and a present but unreadable value raises rather
    than letting the later one through.

    Returns a :class:`SignalLevel`: the price (``None`` when no alias carried a
    value) and the key it was read from, so a caller can report which alias a
    level actually came from. A present value is held to
    ``shared.money.parse_money`` — a boolean, a non-numeric value and a
    non-finite number all raise ``ValueError`` naming the key.

    What a caller does with an absent level is its policy: the risk engine may
    resolve a fallback stop, the daemon and both adapters refuse the order.
    """
    if metadata is None:
        return SignalLevel(None, None)
    for key in keys:
        if key not in metadata:
            continue
        value = metadata.get(key)
        if value is None:
            continue
        return SignalLevel(_parse_present_level(key, value), key)
    return SignalLevel(None, None)
