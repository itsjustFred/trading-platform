"""SL/TP level resolution from signal metadata: one allowlist, one parsing.

Proposal G19 (improvement run W08) unified the accepted SL/TP alias keys and
the "first present value" resolver into ``risk.signal_levels``; the
maintainer decision of 2026-11-29 (improvement run N03) closed the strictness
question the module was created with: a boolean is never a valid price level,
so every copy parses with ``shared.money.parse_money`` and there is no lenient
mode left to pin.

This file pins the behaviour of every caller over a table of alias keys x
values:

* ``risk.live.resolve_live_levels`` (sizing and the daemon's levels),
* ``live_runner.alpaca_adapter.AlpacaLiveAdapter._resolve_broker_sl_tp``
  plus ``_round_bracket_levels_in_place``,
* ``live_runner.ctrader_adapter.CTraderLiveAdapter._build_new_order_request``.

A present but unreadable value — non-numeric, boolean, non-finite — raises
``"<key>: unreadable money value: <value>"`` in every copy; an absent level
resolves to ``None`` and each caller's own guard decides what that means.

The lower half of this file pins the shared resolver itself: one allowlist per
level, one resolution order, one result type.
"""

from __future__ import annotations

import ast
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import numpy as np
import pandas as pd
import pytest

from live_runner import alpaca_adapter as alpaca_module
from live_runner.ctrader_adapter import CTraderLiveAdapter
from risk.live import resolve_live_levels
from risk.signal_levels import (
    SL_METADATA_KEYS,
    TP_METADATA_KEYS,
    SignalLevel,
    UnknownSignalLevelKeysError,
    resolve_signal_level,
    unknown_level_keys,
)
from shared.models import LiveSignal

REPO_ROOT = Path(__file__).resolve().parents[1]

#: Every spelling a boolean level can arrive as: the Python bool, the numpy
#: scalar, bool-dtype arrays and pandas' nullable boolean array — all of
#: which ``float()`` would read as ``1.0``/``0.0`` without the guard.
BOOLEAN_LEVEL_VALUES = [
    True,
    False,
    np.bool_(True),
    np.bool_(False),
    np.array(True),
    pd.array([True], dtype="boolean"),
]

# ── the allowlist, exercised rather than imported ─────────────────────────────

STOP_ALIASES = ("stop_loss", "sl_price", "stop_price", "resolved_stop_loss")
TAKE_ALIASES = ("take_profit", "tp_price")

# Outcomes used by the tables below.
ACCEPT = "accept"  # resolves to the value as a float
REFUSE = "refuse"  # raises ValueError
ABSENT = "absent"  # resolves to None (the strict copy only)

#: (value, strict copy, alpaca copy, cTrader copy) for ONE stop alias, the
#: other level being a valid take profit. Every copy now parses money-strict:
#: a boolean, a non-finite number and a non-numeric value are all refused.
STOP_VALUE_TABLE: list[tuple[Any, str, str, str]] = [
    (95.0, ACCEPT, ACCEPT, ACCEPT),
    ("95.0", ACCEPT, ACCEPT, ACCEPT),
    (" 95.0 ", ACCEPT, ACCEPT, ACCEPT),
    (95, ACCEPT, ACCEPT, ACCEPT),
    (Decimal("95.0"), ACCEPT, ACCEPT, ACCEPT),
    # A boolean is never a price (maintainer decision 2026-11-29): True must
    # not coerce to 1.0 and False must not read as 0.0. ``np.bool_`` is the
    # same boolean arriving from a pandas cell.
    (True, REFUSE, REFUSE, REFUSE),
    (False, REFUSE, REFUSE, REFUSE),
    (np.bool_(True), REFUSE, REFUSE, REFUSE),
    (np.bool_(False), REFUSE, REFUSE, REFUSE),
    (np.array(True), REFUSE, REFUSE, REFUSE),
    (pd.array([True], dtype="boolean"), REFUSE, REFUSE, REFUSE),
    (float("nan"), REFUSE, REFUSE, REFUSE),
    ("nan", REFUSE, REFUSE, REFUSE),
    (float("inf"), REFUSE, REFUSE, REFUSE),
    ("inf", REFUSE, REFUSE, REFUSE),
    (-5.0, REFUSE, REFUSE, REFUSE),
    (0.0, REFUSE, REFUSE, REFUSE),
    ("not-a-price", REFUSE, REFUSE, REFUSE),
    ({"bad": 1}, REFUSE, REFUSE, REFUSE),
    (None, ABSENT, REFUSE, REFUSE),
]

#: The same table for ONE take-profit alias, the other level being a valid
#: stop.
TAKE_VALUE_TABLE: list[tuple[Any, str, str, str]] = [
    (95.0, ACCEPT, ACCEPT, ACCEPT),
    ("95.0", ACCEPT, ACCEPT, ACCEPT),
    (" 95.0 ", ACCEPT, ACCEPT, ACCEPT),
    (95, ACCEPT, ACCEPT, ACCEPT),
    (Decimal("95.0"), ACCEPT, ACCEPT, ACCEPT),
    (True, REFUSE, REFUSE, REFUSE),
    (False, REFUSE, REFUSE, REFUSE),
    (np.bool_(True), REFUSE, REFUSE, REFUSE),
    (np.bool_(False), REFUSE, REFUSE, REFUSE),
    (np.array(True), REFUSE, REFUSE, REFUSE),
    (pd.array([True], dtype="boolean"), REFUSE, REFUSE, REFUSE),
    (float("nan"), REFUSE, REFUSE, REFUSE),
    ("nan", REFUSE, REFUSE, REFUSE),
    (float("inf"), REFUSE, REFUSE, REFUSE),
    ("inf", REFUSE, REFUSE, REFUSE),
    (-5.0, REFUSE, REFUSE, REFUSE),
    (0.0, REFUSE, REFUSE, REFUSE),
    ("not-a-price", REFUSE, REFUSE, REFUSE),
    ({"bad": 1}, REFUSE, REFUSE, REFUSE),
    (None, ABSENT, REFUSE, REFUSE),
]


#: cTrader refuses a symbol with no cached and no fallback scale.
CTRADER_SYMBOL = "EURUSD"


def _signal(
    metadata: dict[str, Any], *, action: str, price: float, symbol: str = "AAPL"
) -> LiveSignal:
    return LiveSignal(
        deployment_id="dep-1",
        symbol=symbol,
        action=action,
        theoretical_price=price,
        timestamp=datetime.now(timezone.utc),
        metadata=metadata,
    )


def _strict(metadata: dict[str, Any], *, action: str = "buy", price: float = 100.0):
    """The strict copy: ``risk.live.resolve_live_levels`` -> (entry, stop, take)."""
    return resolve_live_levels(_signal(metadata, action=action, price=price))


def _alpaca(metadata: dict[str, Any]):
    """The lenient Alpaca copy: ``_resolve_broker_sl_tp`` -> (stop, take)."""
    adapter = alpaca_module.AlpacaLiveAdapter(api_key="k", secret_key="s", paper=True)
    return adapter._resolve_broker_sl_tp(
        _signal(metadata, action="buy", price=100.0)
    )


def _ctrader_adapter() -> CTraderLiveAdapter:
    """A detached cTrader adapter with the proto stubs the request builder needs."""
    adapter = CTraderLiveAdapter(
        app_id="app", app_secret="secret", access_token="token", account_id="123"
    )

    class _NewOrderReq:
        def __init__(self) -> None:
            self.ctidTraderAccountId = 0
            self.symbolId = 0
            self.orderType = 0
            self.tradeSide = 0
            self.volume = 0
            self.timeInForce = 0
            self.clientOrderId = ""
            self.stopLoss = 0
            self.takeProfit = 0

        def HasField(self, name: str) -> bool:
            # Proto-presence double: relativeStopLoss/relativeTakeProfit are
            # absent from __init__ so presence tracks assignment.
            return name in self.__dict__

    adapter._ProtoOANewOrderReq = _NewOrderReq
    adapter._ProtoOAOrderType = SimpleNamespace(MARKET=1)
    adapter._ProtoOATradeSide = SimpleNamespace(BUY=1, SELL=2)
    adapter._ProtoOATimeInForce = SimpleNamespace(IMMEDIATE_OR_CANCEL=1)
    return adapter


def _ctrader(metadata: dict[str, Any], *, action: str = "buy"):
    """The lenient cTrader copy: ``_build_new_order_request`` -> relative levels.

    The relative distances are 1/100000 price units away from
    ``theoretical_price`` (100.0), so the effective levels are read back off
    them: a coerced ``True`` stop is 99.0 away from the reference, not 5.0.
    """
    adapter = _ctrader_adapter()
    signal = _signal(
        {"qty": 1.0, **metadata}, action=action, price=100.0, symbol=CTRADER_SYMBOL
    )
    # The builder takes the volume the submit path resolves once and hands it
    # down; this file is about the SL/TP levels, so the volume is the one the
    # signal itself resolves to.
    request = adapter._build_new_order_request(
        signal, symbol_id=7, volume=adapter._resolve_order_volume(signal)
    )
    reference = 100.0
    scale = 100_000
    # cTrader sends distances, not prices: a BUY's stop is below its reference
    # and its take profit above, a SELL's the other way round.
    outward = 1.0 if action == "buy" else -1.0
    stop_level = reference - outward * request.relativeStopLoss / scale
    take_field = vars(request).get("relativeTakeProfit")
    take_level = None if take_field is None else reference + outward * take_field / scale
    return stop_level, take_level


def _outcome_of_read(level: Any, expected: str, value: Any) -> None:
    """Assert one read outcome: accepted, coerced, refused or absent."""
    if expected is REFUSE:
        with pytest.raises(ValueError):
            level()
        return
    if expected is ABSENT:
        assert level() is None
        return
    resolved = level()
    assert resolved == pytest.approx(float(value)), (
        f"expected {value!r} to resolve to {float(value)!r}, got {resolved!r}"
    )


@pytest.mark.parametrize("alias", STOP_ALIASES)
@pytest.mark.parametrize(
    "value,strict,alpaca,ctrader",
    STOP_VALUE_TABLE,
    ids=[row[0].__class__.__name__ + ":" + str(row[0])[:12] for row in STOP_VALUE_TABLE],
)
def test_every_stop_alias_resolves_the_same_way_in_every_copy(
    alias: str, value: Any, strict: str, alpaca: str, ctrader: str
) -> None:
    """Characterization: alias x value table, one row per copy (G19 step 2)."""
    metadata = {alias: value, "take_profit": 105.0}

    def _strict_stop():
        return _strict(metadata)[1]

    def _alpaca_stop():
        return _alpaca(metadata)[0]

    def _ctrader_stop():
        return _ctrader(metadata)[0]

    _outcome_of_read(_strict_stop, strict, value)
    _outcome_of_read(_alpaca_stop, alpaca, value)
    _outcome_of_read(_ctrader_stop, ctrader, value)


@pytest.mark.parametrize("alias", TAKE_ALIASES)
@pytest.mark.parametrize(
    "value,strict,alpaca,ctrader",
    TAKE_VALUE_TABLE,
    ids=[row[0].__class__.__name__ + ":" + str(row[0])[:12] for row in TAKE_VALUE_TABLE],
)
def test_every_take_profit_alias_resolves_the_same_way_in_every_copy(
    alias: str, value: Any, strict: str, alpaca: str, ctrader: str
) -> None:
    """Characterization for the take-profit aliases; the stop stays valid."""
    # SELL: every acceptable take profit sits BELOW the reference price.
    metadata = {"stop_loss": 105.0, alias: value}

    def _strict_take():
        return _strict(metadata, action="sell")[2]

    def _alpaca_take():
        return _alpaca(metadata)[1]

    def _ctrader_take():
        return _ctrader(metadata, action="sell")[1]

    _outcome_of_read(_strict_take, strict, value)
    _outcome_of_read(_alpaca_take, alpaca, value)
    _outcome_of_read(_ctrader_take, ctrader, value)


# ── precedence: the allowlist order decides, never the payload's key order ────


def test_first_present_alias_wins_in_every_copy() -> None:
    """`stop_loss` beats `sl_price` regardless of dict insertion order."""
    for metadata in (
        {"stop_loss": 90.0, "sl_price": 95.0, "take_profit": 105.0},
        {"sl_price": 95.0, "stop_loss": 90.0, "take_profit": 105.0},
    ):
        assert _strict(metadata)[1] == pytest.approx(90.0)
        assert _alpaca(metadata)[0] == pytest.approx(90.0)
        assert _ctrader(metadata)[0] == pytest.approx(90.0)


def test_an_absent_alias_falls_through_to_the_next_one() -> None:
    metadata = {"stop_loss": None, "sl_price": 95.0, "take_profit": 105.0}
    assert _strict(metadata)[1] == pytest.approx(95.0)
    assert _alpaca(metadata)[0] == pytest.approx(95.0)
    assert _ctrader(metadata)[0] == pytest.approx(95.0)


def test_a_broken_first_alias_does_not_fall_through() -> None:
    """A present but unreadable alias is an error, not a skip: the later alias
    must never silently take over (an unparseable SL must never mean "no SL")."""
    metadata = {"stop_loss": "not-a-price", "sl_price": 95.0, "take_profit": 105.0}
    for read in (
        lambda: _strict(metadata),
        lambda: _alpaca(metadata),
        lambda: _ctrader(metadata),
    ):
        with pytest.raises(ValueError):
            read()


def test_an_alias_outside_the_allowlist_is_never_read() -> None:
    """`stoploss`/`sl`/`tp1_price` are not in any allowlist: they resolve to
    "no level", so the copy's own guard refuses the order (fail closed)."""
    for extra in ({"stoploss": 95.0}, {"sl": 95.0}, {"stop": 95.0}):
        metadata = {**extra, "take_profit": 105.0}
        assert _strict(metadata)[1] is None
        with pytest.raises(ValueError, match="without stop_loss"):
            _alpaca(metadata)
        with pytest.raises(ValueError, match="without stop_loss"):
            _ctrader(metadata)


# ── the two operator-visible differences, pinned as maintainer decisions ─────


def test_strict_copy_names_the_key_in_the_money_error() -> None:
    for alias in STOP_ALIASES + TAKE_ALIASES:
        metadata = {alias: "not-a-price"}
        if alias in STOP_ALIASES:
            metadata["take_profit"] = 105.0
        with pytest.raises(ValueError, match=f"{alias}: unreadable money value: 'not-a-price'"):
            _strict(metadata)
    # Non-finite values get the money parser's own reason, still naming the key.
    with pytest.raises(ValueError, match="stop_loss: non-finite money value: nan"):
        _strict({"stop_loss": float("nan"), "take_profit": 105.0})


def test_adapters_name_the_key_in_the_money_error() -> None:
    """Every copy raises the money parser's text, naming the alias it read."""
    for alias in STOP_ALIASES + TAKE_ALIASES:
        metadata = {alias: "not-a-price"}
        if alias in STOP_ALIASES:
            metadata["take_profit"] = 105.0
        else:
            metadata["stop_loss"] = 95.0
        expected = f"{alias}: unreadable money value: 'not-a-price'"
        with pytest.raises(ValueError, match=expected):
            _alpaca(metadata)
        with pytest.raises(ValueError, match=expected):
            _ctrader(metadata, action="buy" if alias in STOP_ALIASES else "sell")


@pytest.mark.parametrize("value", BOOLEAN_LEVEL_VALUES)
def test_adapters_refuse_a_boolean_level(value) -> None:
    """A boolean is never a price (maintainer decision 2026-11-29, N03).

    Before the switch both adapters coerced ``True`` to the price ``1.0`` —
    a stop or take profit the signal never asked for. The order is now
    refused before it reaches the broker, with the money parser naming the
    alias.
    """
    for alias in STOP_ALIASES:
        metadata = {alias: value, "take_profit": 105.0}
        with pytest.raises(ValueError, match=f"{alias}: unreadable money value"):
            _alpaca(metadata)
        with pytest.raises(ValueError, match=f"{alias}: unreadable money value"):
            _ctrader(metadata)
    for alias in TAKE_ALIASES:
        metadata = {"stop_loss": 95.0, alias: value}
        with pytest.raises(ValueError, match=f"{alias}: unreadable money value"):
            _alpaca(metadata)
        with pytest.raises(ValueError, match=f"{alias}: unreadable money value"):
            _ctrader(metadata, action="sell")



# ── the shared resolver: risk.signal_levels ───────────────────────────────────


def test_the_allowlist_is_one_ordered_tuple_per_level() -> None:
    """One definition, canonical spelling first, one tuple per level."""
    assert SL_METADATA_KEYS == (
        "stop_loss",
        "sl_price",
        "stop_price",
        "resolved_stop_loss",
    )
    assert TP_METADATA_KEYS == ("take_profit", "tp_price")
    # A stop alias must never resolve a take profit and vice versa.
    assert not set(SL_METADATA_KEYS) & set(TP_METADATA_KEYS)


LEVEL_KEYS = ((SL_METADATA_KEYS, STOP_ALIASES), (TP_METADATA_KEYS, TAKE_ALIASES))


@pytest.mark.parametrize(
    "keys,aliases", LEVEL_KEYS, ids=[aliases[0] for _, aliases in LEVEL_KEYS]
)
@pytest.mark.parametrize("alias", STOP_ALIASES + TAKE_ALIASES)
def test_the_resolver_names_the_key_a_level_came_from(alias, keys, aliases) -> None:
    """The result names the alias that carried the level, not just its price."""
    resolved = resolve_signal_level({alias: 95.0}, keys)

    if alias in aliases:
        assert resolved == SignalLevel(price=95.0, key=alias)
    else:
        # An alias of the OTHER level is not a level of this tuple.
        assert resolved == SignalLevel(None, None)


def test_absent_metadata_resolves_to_an_absent_level() -> None:
    for metadata in (None, {}, {key: None for key in SL_METADATA_KEYS}):
        assert resolve_signal_level(metadata, SL_METADATA_KEYS) == SignalLevel(None, None)


def test_an_alias_outside_the_allowlist_resolves_to_an_absent_level() -> None:
    """`stoploss`/`sl`/`tp1_price`/`sizing_sl_price` are in neither tuple: the
    payload carries no level and the caller's guard decides what to do."""
    for alias in ("stoploss", "stop", "sl", "tp1_price", "sizing_sl_price"):
        assert resolve_signal_level({alias: 95.0}, SL_METADATA_KEYS) == SignalLevel(
            None, None
        )


def test_the_first_alias_the_payload_carries_wins() -> None:
    """Precedence comes from the allowlist order, never from key insertion."""
    for published in (
        {"sl_price": 95.0, "stop_loss": 90.0},
        {"stop_loss": 90.0, "sl_price": 95.0},
    ):
        resolved = resolve_signal_level(published, SL_METADATA_KEYS)
        assert resolved == SignalLevel(price=90.0, key="stop_loss")


def test_an_absent_alias_falls_through_to_the_next_spelling() -> None:
    resolved = resolve_signal_level(
        {"stop_loss": None, "sl_price": 95.0}, SL_METADATA_KEYS
    )
    assert resolved == SignalLevel(price=95.0, key="sl_price")


def test_a_present_but_unreadable_alias_never_falls_through() -> None:
    """An unparseable value is an error, not a skip onto the next alias."""
    with pytest.raises(ValueError):
        resolve_signal_level(
            {"stop_loss": "not-a-price", "sl_price": 95.0}, SL_METADATA_KEYS
        )


def test_money_parsing_refuses_a_boolean_and_a_non_finite_number() -> None:
    """`True` is not a price and `nan` poisons every comparison downstream.

    A negative or zero price resolves: whether a level is legal depends on the
    side of the trade, so that check belongs to the caller (the strict copy's
    ``resolve_live_levels``, the adapters' own guards), not to the allowlist.
    """
    for value in (*BOOLEAN_LEVEL_VALUES, float("nan"), float("inf"), "nan"):
        with pytest.raises(ValueError, match="stop_loss: "):
            resolve_signal_level({"stop_loss": value}, SL_METADATA_KEYS)


def test_the_operator_visible_error_text_is_the_money_parsers() -> None:
    """One parsing remains, so one error text: ``"<key>: <money reason>"``."""
    with pytest.raises(ValueError) as excinfo:
        resolve_signal_level({"stop_loss": "abc"}, SL_METADATA_KEYS)
    assert str(excinfo.value) == "stop_loss: unreadable money value: 'abc'"


@pytest.mark.parametrize("alias", STOP_ALIASES + TAKE_ALIASES)
def test_the_error_names_the_alias_that_could_not_be_read(alias) -> None:
    with pytest.raises(ValueError, match=alias):
        resolve_signal_level({alias: "abc"}, SL_METADATA_KEYS + TP_METADATA_KEYS)


ALIAS_UNIVERSE = frozenset((*SL_METADATA_KEYS, *TP_METADATA_KEYS))

#: Alias vocabularies that stay outside the shared module, each with the number
#: of vocabularies it may keep and the reason it is a different domain: a scrub
#: list names keys to REMOVE and a leg plan names broker order fields - neither
#: resolves a level from signal metadata.
#:
#: The COUNT is the guard that the pre-mortem asked for: an exempt file may keep
#: exactly this many vocabularies, so a second copy added inside one of them
#: fails here instead of drifting silently. A file whose count drops to zero
#: fails too, so the declaration cannot rot.
@dataclass(frozen=True)
class _AliasVocabulary:
    allowed_sites: int
    reason: str


EXEMPT_ALIAS_VOCABULARIES = {
    "live_runner/daemon.py": _AliasVocabulary(
        2,
        "the exit-path scrub lists: the SL/TP keys an exit must not carry and "
        "the canonical pair a parsed exit pops before sizing; neither resolves "
        "a level, both only remove or overwrite keys",
    ),
    "live_runner/alpaca_adapter.py": _AliasVocabulary(
        1,
        "the partial-exit re-protection plan: canonical level names against "
        "broker order leg fields, not signal metadata aliases",
    ),
}


def _alias_vocabulary_counts() -> dict[str, int]:
    """``package/file.py`` -> number of literals spelling out two or more aliases.

    Matched on the AST, not on the text: a renamed or reformatted copy of the
    list still carries its aliases, while a single use of one alias (a field
    name, one key read, one popped key) is not a vocabulary and never matches.
    """
    counts: dict[str, int] = {}
    for package in ("risk", "live_runner"):
        for path in sorted((REPO_ROOT / package).rglob("*.py")):
            if path.name in {"signal_levels.py", "test_signal_levels_resolver.py"}:
                continue
            tree = ast.parse(path.read_text(encoding="utf-8"))
            found = 0
            for node in ast.walk(tree):
                if not isinstance(node, (ast.Tuple, ast.List, ast.Set)):
                    continue
                aliases = {
                    element.value
                    for element in node.elts
                    if isinstance(element, ast.Constant) and isinstance(element.value, str)
                }
                if len(aliases & ALIAS_UNIVERSE) >= 2:
                    found += 1
            if found:
                relative = path.relative_to(REPO_ROOT / package)
                counts[f"{package}/{relative}"] = found
    return counts


def test_no_module_spells_out_the_allowlist_outside_the_shared_module() -> None:
    """A fresh copy of the alias list is what this PR removes; keep it out.

    The pre-mortem finding behind G19 was not the allowlist itself but the
    second copy of it: a resolver written per caller drifts in strictness, and
    a key one caller accepts is silently ignored by another.
    """
    observed = _alias_vocabulary_counts()
    undeclared = {
        path: count
        for path, count in observed.items()
        if path not in EXEMPT_ALIAS_VOCABULARIES
    }
    assert not undeclared, (
        "These spell out an SL/TP alias vocabulary outside risk.signal_levels: "
        f"{sorted(undeclared)}. Move the list there and call resolve_signal_level, "
        "or add the file to EXEMPT_ALIAS_VOCABULARIES with the number of "
        "vocabularies it may keep and the reason it is a different domain."
    )
    for path, allowed in sorted(EXEMPT_ALIAS_VOCABULARIES.items()):
        count = observed.get(path, 0)
        assert count == allowed.allowed_sites, (
            f"{path} holds {count} alias vocabularies, not the declared "
            f"{allowed.allowed_sites} ({allowed.reason}). A NEW vocabulary in an "
            "exempt file fails here: extract it into risk.signal_levels first, "
            "or raise the declared count in EXEMPT_ALIAS_VOCABULARIES and say "
            "why the new one is a different domain."
        )


def test_alpaca_rewrites_every_alias_from_the_shared_resolution() -> None:
    """`_round_bracket_levels_in_place` reads the level through the shared resolver.

    The tick rounding rewrites EVERY alias of the level it resolved, so a signal
    that published ``sl_price``/``tp_price`` only persists and submits the same
    rounded level the resolver read. Called before persistence (B-8), a
    malformed alias must refuse here rather than reach the broker.
    """
    from live_runner import alpaca_adapter as module

    signal = LiveSignal(
        deployment_id="dep-1",
        symbol="AAPL",
        action="buy",
        theoretical_price=354.85,
        timestamp=datetime.now(timezone.utc),
        metadata={"sl_price": 354.75300000000004, "tp_price": 369.04400000000004},
    )
    metadata = dict(signal.metadata or {})

    module._round_bracket_levels_in_place(  # noqa: SLF001 - the caller under test
        metadata, entry_price=354.85, signal=signal
    )

    # Buy: the stop rounds UP toward the entry (less risk than sized), the
    # target rounds DOWN (never beyond the requested level).
    for key in module.SL_METADATA_KEYS:
        if key in metadata:
            assert metadata[key] == pytest.approx(354.76), key
    for key in module.TP_METADATA_KEYS:
        if key in metadata:
            assert metadata[key] == pytest.approx(369.04), key
    assert metadata["stop_loss"] == pytest.approx(354.76)
    assert metadata["take_profit"] == pytest.approx(369.04)

    broken = dict(
        signal.metadata or {}, stop_loss="not-a-price", stop_price="still-one-alias"
    )
    with pytest.raises(ValueError, match="stop_loss: unreadable money value"):
        module._round_bracket_levels_in_place(  # noqa: SLF001 - the caller under test
            broken, entry_price=354.85, signal=signal
        )


@pytest.mark.parametrize(
    "alias,other_level",
    [(alias, {"take_profit": 369.0}) for alias in STOP_ALIASES]
    + [(alias, {"stop_loss": 354.0}) for alias in TAKE_ALIASES],
)
def test_alpaca_bracket_rounding_refuses_a_boolean_level(alias, other_level) -> None:
    """The pre-persistence rounding reads the same strict level (N03).

    ``_round_bracket_levels_in_place`` runs before the signal row is saved
    (B-8): a boolean level must refuse here, not be rewritten to a rounded
    ``1.0`` and persisted as if it were a real price. The OTHER level stays
    valid so the bool alias is the one the resolver reads.
    """
    from live_runner import alpaca_adapter as module

    signal = LiveSignal(
        deployment_id="dep-1",
        symbol="AAPL",
        action="buy",
        theoretical_price=354.85,
        timestamp=datetime.now(timezone.utc),
        metadata={**other_level, alias: True},
    )
    metadata = dict(signal.metadata or {})

    with pytest.raises(ValueError, match=f"{alias}: unreadable money value"):
        module._round_bracket_levels_in_place(  # noqa: SLF001 - the caller under test
            metadata, entry_price=354.85, signal=signal
        )


def test_alpaca_bracket_rounding_leaves_metadata_untouched_on_refusal() -> None:
    """A refused second level must not leave the first already rounded.

    ``_round_bracket_levels_in_place`` rewrites the dict the signal row is
    persisted from: resolving and rounding used to happen per level inside
    one loop, so a boolean take profit left the (valid) stop already
    rewritten to its tick-rounded value even though the order was refused.
    """
    from live_runner import alpaca_adapter as module

    signal = LiveSignal(
        deployment_id="dep-1",
        symbol="AAPL",
        action="buy",
        theoretical_price=354.85,
        timestamp=datetime.now(timezone.utc),
        metadata={"stop_loss": 354.123456, "take_profit": True},
    )
    metadata = dict(signal.metadata or {})

    with pytest.raises(ValueError, match="take_profit: unreadable money value"):
        module._round_bracket_levels_in_place(  # noqa: SLF001 - the caller under test
            metadata, entry_price=354.85, signal=signal
        )

    assert metadata["stop_loss"] == 354.123456


# ── zero-distance and empty-payload edges the mutation bot flagged ────────────


def test_an_empty_string_is_unreadable_not_absent() -> None:
    """An empty payload value is a value, not an absent level (G19 / mutation gap).

    A publisher that sends ``{"stop_loss": ""}`` has answered the question
    badly; treating it as "no stop" would let a later alias (or nothing at all)
    stand in for the refused one and disarm the bracket.
    """
    with pytest.raises(ValueError, match="stop_loss"):
        resolve_signal_level({"stop_loss": "", "sl_price": 95.0}, SL_METADATA_KEYS)


#: (leg, stop, take, the message fragment the refusal must name) for a level
#: that sits exactly AT the reference price: a zero distance is not a level, so
#: the guard must reject it with its own (named) message. The fragment pins
#: WHICH message: the wrong-side guard's "is on the wrong side of the reference
#: price", not ``_relative_distance``'s generic "equals the reference price",
#: which does not say the distance was zero in the first place.
_AT_REFERENCE_CASES = [
    ("stop", 100.0, 105.0, "SL price is on the wrong side"),
    ("take", 95.0, 100.0, "TP price is on the wrong side"),
]


@pytest.mark.parametrize("leg,stop,take,expected_fragment", _AT_REFERENCE_CASES)
def test_ctrader_refuses_a_level_exactly_at_the_reference_price(leg, stop, take, expected_fragment):
    """A zero-distance SL/TP is refused by its own guard, naming the leg.

    ``<= 0`` vs ``< 0`` mattered here: with ``<`` a level equal to the reference
    falls through to the generic "equals the reference price" error, which does
    not say which leg was equal to it (the mutation bot's gap 11/17).
    """
    metadata = {"stop_loss": stop, "take_profit": take}

    with pytest.raises(ValueError, match=expected_fragment):
        _ctrader(metadata)


def test_ctrader_wrong_side_stop_names_the_stop():
    """A stop on the wrong side must be refused as the STOP, not by the TP guard.

    The existing ``test_ctrader_relative_sl_tp_direction_and_rejections`` pairs
    a wrong-side stop with a wrong-side take profit, so its
    ``match="wrong side of the reference price"`` also passes when only the TP
    guard fired - which is how the SL guard could be deleted unnoticed.
    """
    metadata = {"stop_loss": 110.0, "take_profit": 105.0}

    with pytest.raises(ValueError, match="SL price is on the wrong side"):
        _ctrader(metadata)


@pytest.mark.parametrize(
    ("alias", "level"),
    [
        ("stop_loss", 354.85),  # a buy's stop exactly at the entry
        ("take_profit", 354.85),  # a buy's take profit exactly at the entry
    ],
)
def test_alpaca_refuses_a_bracket_level_exactly_at_the_entry(alias, level):
    """A zero-distance leg is refused as wrong-side, before any rounding.

    ``outward <= 0`` vs ``< 0`` decides it: with ``<`` the level reaches the
    rounding step and the refusal becomes "within one tick", which does not say
    the level was AT the entry. Both legs are pinned so neither ``<=`` can be
    loosened on its own (the pre-existing suite pins only the take profit at
    the entry).
    """
    from live_runner import alpaca_adapter as module

    signal = LiveSignal(
        deployment_id="dep-1",
        symbol="AAPL",
        action="buy",
        theoretical_price=354.85,
        timestamp=datetime.now(timezone.utc),
        metadata={"stop_loss": 354.0, "take_profit": 369.0},
    )
    metadata = dict(signal.metadata or {})
    metadata[alias] = level

    with pytest.raises(ValueError, match="is on the wrong side of the entry"):
        module._round_bracket_levels_in_place(  # noqa: SLF001 - the caller under test
            metadata, entry_price=354.85, signal=signal
        )


# ── unknown SL/TP-shaped keys (N08) ──────────────────────────────────────────
#
# The allowlist is closed, so a publisher spelling a level ``sl``,
# ``stopLoss`` or ``take_profit_price`` gets NO level resolved: the entry's
# stop silently becomes the 2% fallback stop (sizing and risk on the wrong
# distance), a missing TP is refused by the SL/TP guard, and a second
# spelling beside an allowlisted key is dropped. ``unknown_level_keys`` is
# the matcher the live entry gate uses to refuse such entries; these tables
# pin both sides of it.

#: Spellings the resolver never reads that MUST be flagged: bare level words,
#: camelCase/kebab/upper variants of allowlisted shapes, fused compounds,
#: level words with price-ish suffixes, numbered levels (``tp1``/``tp2``/
#: ``target1`` — the most common publisher format) and level-spec keys the
#: resolver does not read (``sl_distance``, ``tp_source``, ...).
FLAGGED_LEVEL_KEYS = [
    "sl",
    "tp",
    "stop",
    "stoploss",
    "takeprofit",
    "stopLoss",
    "takeProfit",
    "takeProfitPrice",
    "SLPrice",
    "STOP_LOSS",
    "stop-loss",
    "stop loss",
    "profit_target",
    "price_target",
    "target_price",
    "take_profit_price",
    "stop_loss_price",
    "bracket_stop",
    "sl_pips",
    "tp_points",
    "foo_sl_bar",
    "myStop",
    "exit_stop",
    "initial_sl",
    "final_stop_loss",
    "signal_stop_loss",
    "tp_price_at_exit",
    "reject_missing_stop",
    "trailing_stop",
    "use_trailing_sl",
    # Numbered levels: digit suffixes on every phrase, any casing/split.
    "tp1",
    "tp2",
    "tp3",
    "TP1",
    "sl1",
    "tp2_price",
    "target1",
    "target2",
    "target_1",
    "target_2",
    "takeProfit1",
    "take_profit1",
    "takeprofit2",
    "stop1",
    "stop_loss2",
    "price_target1",
    "tp_1",
    "take_profit_1",
    "stopLoss1",
    # Level-SHAPED keys that are still level specs the resolver ignores:
    # distance/source/config spellings are NOT non-level just because they
    # carry a qualifier word.
    "sl_distance",
    "tp_distance",
    "stop_loss_distance",
    "take_profit_distance",
    "tp_source",
    "sl_config",
    "tp_multiplier",
    "tp_direction",
]


@pytest.mark.parametrize("key", FLAGGED_LEVEL_KEYS)
def test_unknown_level_keys_flags_sl_tp_shaped_spellings(key: str) -> None:
    """Every SL/TP-shaped spelling outside the allowlist is reported, raw."""
    assert unknown_level_keys({key: 95.0}) == (key,)


#: Keys that must NEVER be flagged: the allowlist itself plus every
#: SL/TP-adjacent metadata key the repo already produces or consumes.
NOT_FLAGGED_LEVEL_KEYS = [
    # The allowlist, verbatim - these are the spellings the resolver reads.
    "stop_loss",
    "sl_price",
    "stop_price",
    "resolved_stop_loss",
    "take_profit",
    "tp_price",
    # Sizing-only engine fields (internal strategy runner skips entries that
    # carry them; they must still not trip the matcher if one slips through).
    "sizing_sl_price",
    "sizing_stop",
    "sizing_sl",
    "stop_distance",
    # Provenance / policy / configuration metadata that merely mentions a
    # level word.
    "stop_source",
    "internal_stop_source",
    "fallback_stop_allowed",
    "enforce_stop_direction",
    "take_profit_policy",
    "trailing_sl_config",
    "sl_multiplier",
    "entry_deviation_sl_fraction",
    "max_entry_deviation_sl_fraction",
    # Level-adjacent keys that are not bracket levels.
    "tp1_price",
    "tp1_exit_percent",
    # Ramjet's only TP spellings: exempted verbatim (exact raw keys) so the
    # numbered-TP matcher does not flag replay payloads. Any OTHER tpN
    # spelling is refused.
    # Plain ``target``/``targets``/``t1`` stay silent by decision: too
    # generic to be level evidence. ``target1``/``target2`` ARE flagged.
    "target",
    "targets",
    "t1",
    "signal_price",
    "entry_price",
    "slippage_params",
    "slippage_vs_signal",
    "slippage_bps",
    "profit_factor",
    "exit_target_signal_id",
    "ramjet_config",
    "theoretical_price",
]


@pytest.mark.parametrize("key", NOT_FLAGGED_LEVEL_KEYS)
def test_unknown_level_keys_ignores_allowlisted_and_non_level_keys(key: str) -> None:
    assert unknown_level_keys({key: 95.0}) == ()


#: Every top-level metadata key the repo's producers and the live path stamp
#: or read (signal_bots ramjet/nitro/rocketfuel, the internal strategy
#: runner, daemon submission stamps, exit intents, broker/reject records,
#: deployment gate settings carried in metadata, sizing output). Grep
#: ``metadata["..."]`` / ``metadata.get("...")`` over ``live_runner/``,
#: ``risk/``, ``signal_bots/``, ``strategies/`` and ``shared/`` plus the
#: sizing keys ``size_live_signal_for_submission`` writes. Pinned so a new
#: producer key that happens to be level-shaped fails here, loudly, instead
#: of refusing live entries in production.
REPO_SIGNAL_METADATA_KEYS = frozenset({
    "account_balance",
    "action",
    "atr",
    "broker_ack_at",
    "broker_clock",
    "broker_close_reason",
    "broker_order_id",
    "broker_side_close",
    "calendar",
    "capped_by_notional",
    "conflicting_broker_order_ids",
    "csv_verification",
    "current_positions",
    "derived_from",
    "discord_author_id",
    "discord_bot_name",
    "discord_channel_id",
    "discord_content",
    "discord_message_id",
    "discord_signal_type",
    "duration_seconds",
    "enforce_stop_direction",
    "entry_deviation_direction",
    "entry_deviation_sl_fraction",
    "entry_gate_rejection_rule",
    "entry_price",
    "entry_quote_age_seconds",
    "entry_quote_ask",
    "entry_quote_bid",
    "entry_quote_price",
    "entry_quote_side",
    "entry_quote_source",
    "entry_quote_time",
    "entry_quote_time_source",
    "error",
    "exit_fraction",
    "exit_ledger_qty",
    "exit_only",
    "exit_position_side",
    "exit_reprotection",
    "exit_target_signal_id",
    "explicit_qty",
    "extended_hours",
    "fallback_stop_allowed",
    "fee_params",
    "fee_reconciliation",
    "holiday_calendar",
    "idempotency_key",
    "internal_bar_close",
    "internal_bar_open",
    "internal_direction",
    "internal_stop_source",
    "internal_strategy",
    "known_limitations",
    "legacy_idempotency_key",
    "market_close",
    "market_open",
    "max_entry_deviation_sl_fraction",
    "max_entry_quote_age_seconds",
    "max_notional_per_trade",
    "max_positions",
    "max_total_exposure",
    "model",
    "note",
    "open_positions",
    "order_submitted_at",
    "orders",
    "parent_signal_id",
    "parsed_meta",
    "pid",
    "pip_value",
    "pip_value_account_asset",
    "pip_value_conversion_quote_ages_seconds",
    "pip_value_conversion_rate",
    "pip_value_conversion_symbols",
    "pip_value_quote_asset",
    "pip_value_source",
    "pip_value_units_per_qty",
    "position_count",
    "position_fills",
    "position_id",
    "position_ids",
    "processor_mode",
    "provenance",
    "provider",
    "qty",
    "ramjet_config",
    "realized_risk_amount",
    "realized_risk_percent",
    "received_at",
    "received_at_local",
    "requested_model",
    "resolved_stop_loss",
    "risk_amount",
    "risk_math",
    "risk_percent",
    "risk_reward_ratio",
    "risk_sizing_mode",
    "risk_timeframe",
    "rocketfuel_variant",
    "session",
    "session_end",
    "session_start",
    "signal_action",
    "signal_bot",
    "signal_filepath",
    "signal_id",
    "signal_intent",
    "signal_price",
    "signal_processor",
    "signal_source_label",
    "signal_timestamp",
    "sizing_sl",
    "sizing_sl_price",
    "sizing_stop",
    "sl_multiplier",
    "slippage_params",
    "slippage_vs_signal",
    "source",
    "source_fingerprint",
    "source_signal_id",
    "source_timezone",
    "status",
    "stop_distance",
    "stop_loss",
    "stop_source",
    "supertrend_green_at_entry",
    "supertrend_ready",
    "tags",
    "take_profit",
    "take_profit_policy",
    "temperature",
    "temperature_applied",
    "theoretical_price",
    "timeframe",
    "timestamp",
    "tp1_exit_percent",
    "tp1_price",
    "trailing_sl_config",
    "version",
    "wait_candle_close",
    "wait_for_candle_close",
    # The allowlist spellings themselves.
    "sl_price",
    "stop_price",
    "tp_price",
})


def test_no_repo_signal_metadata_key_is_flagged_as_unknown_level() -> None:
    """Every metadata key the repo produces must pass the N08 matcher.

    A false positive here refuses real live entries, so the full keyspace is
    pinned: adding a producer key that the matcher flags fails this test and
    forces a decision (rename the key, or document it as non-level).
    """
    metadata = {key: object() for key in REPO_SIGNAL_METADATA_KEYS}
    assert unknown_level_keys(metadata) == ()


def test_unknown_level_keys_reports_every_offender_sorted() -> None:
    metadata = {"tp": 1.0, "note": "x", "stopLoss": 2.0, "qty": 3.0}
    assert unknown_level_keys(metadata) == ("stopLoss", "tp")


def test_unknown_level_keys_empty_and_missing_metadata() -> None:
    assert unknown_level_keys(None) == ()
    assert unknown_level_keys({}) == ()


def test_unknown_level_keys_ignores_non_string_keys() -> None:
    metadata: dict[Any, Any] = {1: "x", ("a",): "y"}
    assert unknown_level_keys(metadata) == ()


def test_unknown_level_keys_only_checks_top_level_keys() -> None:
    """A nested mapping is a VALUE: its inner keys are not metadata keys."""
    metadata = {"ramjet_config": {"sl_multiplier": 2.0, "stop": 1.0}}
    assert unknown_level_keys(metadata) == ()


def test_unknown_signal_level_keys_error_names_the_keys() -> None:
    exc = UnknownSignalLevelKeysError(("stopLoss", "tp"))
    assert "stopLoss" in str(exc)
    assert "tp" in str(exc)
    assert exc.keys == ("stopLoss", "tp")
