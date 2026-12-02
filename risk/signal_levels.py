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

import re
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


# ── unknown SL/TP-shaped keys (N08) ──────────────────────────────────────────
#
# The allowlist above is closed: a publisher that spells a level ``sl``,
# ``stopLoss`` or ``take_profit_price`` gets NO level resolved — the entry
# used to be submitted with no bracket at all, silently. The maintainer
# decided on 2026-12-02 that such an entry is refused and the operator
# alerted. :func:`unknown_level_keys` is the single matcher that decides
# which metadata keys count as "SL/TP-shaped but not allowlisted".

#: Level phrases of the normalised key space: a match requires the phrase to
#: be delimited by ``_`` or the string boundary, so ``slippage`` and ``tp1``
#: never match ``sl``/``tp``. ``stop`` alone covers ``stop_loss``,
#: ``stop_price`` and ``stop_loss_price``; the compound spellings are listed
#: for the fused forms (``stoploss``, ``takeprofit``) a camelCase or
#: underscore split cannot produce.
_LEVEL_PHRASE_RE: Final = re.compile(
    r"(?:^|_)(?:sl|tp|stop|stoploss|stop_loss|take_profit|takeprofit|"
    r"profit_target|target_price)(?:_|$)"
)

#: camelCase / PascalCase word boundaries, split BEFORE lowercasing so
#: ``stopLoss`` normalises to ``stop_loss`` and ``SLPrice`` to ``sl_price``.
_CAMEL_BOUNDARY_RE: Final = re.compile(
    r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])"
)

#: Normalised tokens that mark a key as a NON-level concept even though it
#: contains a level phrase: sizing hints (``sizing_stop``,
#: ``sizing_sl_price``, ``stop_distance`` — the internal strategy runner's
#: engine sizing fields), provenance and policy metadata (``stop_source``,
#: ``internal_stop_source``, ``fallback_stop_allowed``,
#: ``enforce_stop_direction``, ``take_profit_policy``), adapter/trailing
#: configuration (``trailing_sl_config``, ``sl_multiplier``) and gate
#: settings (``entry_deviation_sl_fraction`` and its ``max_`` form). Every
#: token of the normalised key is checked, so a qualifier anywhere in the
#: key suppresses the match. The list is the minimal set the repo's own
#: signal metadata needs — a level-shaped key outside it is refused, which
#: is the fail-closed side.
_NON_LEVEL_QUALIFIER_TOKENS: Final[frozenset[str]] = frozenset({
    "allowed",
    "config",
    "direction",
    "distance",
    "fraction",
    "multiplier",
    "policy",
    "sizing",
    "source",
})


def _normalise_level_key(key: str) -> str:
    """Normalise a metadata key for level-shape matching.

    camelCase boundaries become ``_`` first (``stopLoss`` -> ``stop_Loss``),
    then every run of non-alphanumerics becomes a single ``_`` (``stop-loss``
    and ``stop loss`` -> ``stop_loss``), then lowercase. The result is the
    token space :data:`_LEVEL_PHRASE_RE` and
    :data:`_NON_LEVEL_QUALIFIER_TOKENS` speak.
    """
    spaced = _CAMEL_BOUNDARY_RE.sub("_", key.strip())
    return re.sub(r"_+", "_", re.sub(r"[^0-9A-Za-z]+", "_", spaced)).strip("_").lower()


def _is_level_shaped_key(key: str) -> bool:
    """Whether a RAW metadata key is SL/TP-shaped but not allowlisted.

    The allowlist exemption is the exact raw spelling: ``stop_loss`` is the
    canonical key the resolver reads, while ``Stop_Loss``, ``stop-loss`` and
    ``stopLoss`` normalise to the same shape but are spellings the resolver
    never reads — they are exactly what this check exists to refuse.
    """
    if key in SL_METADATA_KEYS or key in TP_METADATA_KEYS:
        return False
    normalised = _normalise_level_key(key)
    if not normalised or not _LEVEL_PHRASE_RE.search(normalised):
        return False
    return frozenset(normalised.split("_")).isdisjoint(
        _NON_LEVEL_QUALIFIER_TOKENS
    )


def unknown_level_keys(metadata: Mapping[str, Any] | None) -> tuple[str, ...]:
    """The SL/TP-shaped metadata keys that are NOT in the alias allowlist.

    Signal metadata is an untrusted publisher payload, and the resolver only
    ever reads :data:`SL_METADATA_KEYS` / :data:`TP_METADATA_KEYS` verbatim.
    Any other SL/TP-shaped spelling is silently ignored — the entry would be
    submitted with no bracket — so the live entry gate refuses such entries
    (maintainer decision 2026-12-02, improvement run N08).

    A key counts as SL/TP-shaped when, after normalising ``-`` and camelCase
    to ``_`` and lowercasing, it contains a level phrase
    (:data:`_LEVEL_PHRASE_RE`) as a whole-token match and carries no
    non-level qualifier token (:data:`_NON_LEVEL_QUALIFIER_TOKENS`). Only
    TOP-LEVEL keys are examined — a nested mapping is a value, not a key.

    Returns the offending raw keys, sorted, so the refusal reason and the
    operator alert name exactly what the publisher sent. ``None``/empty
    metadata returns ``()``.
    """
    if not metadata:
        return ()
    return tuple(
        sorted(
            key
            for key in metadata
            if isinstance(key, str) and _is_level_shaped_key(key)
        )
    )


class UnknownSignalLevelKeysError(ValueError):
    """An entry carried SL/TP-shaped metadata keys outside the allowlist.

    Raised by the live entry gate (``live_runner.entry_gate``) before any
    broker read; the daemon records it like every other pre-submission
    refusal (stage ``prepare``) and the operator sees the ERROR log line the
    gate wrote. ``keys`` carries the raw offending spellings so callers can
    report them without re-parsing the message.
    """

    def __init__(self, keys: Sequence[str]) -> None:
        self.keys: tuple[str, ...] = tuple(keys)
        super().__init__(
            "signal metadata carries SL/TP-shaped keys outside the alias "
            f"allowlist: {', '.join(repr(key) for key in self.keys)}; only "
            f"{', '.join(SL_METADATA_KEYS)} / {', '.join(TP_METADATA_KEYS)} "
            "are read"
        )
