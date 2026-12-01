"""Complete Dukascopy instrument registry.

The weekly pipeline publishes a fixed 16-symbol set (:data:`INSTRUMENTS`),
but the Dukascopy feed serves ~1600 instruments — FX pairs, metals, index
CFDs, energy/commodity futures, volatility indices, crypto CFDs and listed-
equity CFDs — catalogued in ``data_tools/config/dukascopy_instruments.json``
(``code -> {decimal_factor, name, start_tick}``). This module is the single
place that turns a feed code into everything a download needs:

- ``code``: the feed instrument id used in bi5 URLs (``eurjpy``,
  ``aaplususd``, ``usa500idxusd`` …)
- ``symbol``: the canonical store symbol (``EURJPY``, ``AAPLUSUSD``,
  ``NAS100`` …). For the weekly 16 this is the existing pipeline canonical
  name; for every other instrument it is the alphanumeric upper-case form of
  the Dukascopy display name (``EUR/USD`` -> ``EURUSD``,
  ``AAPL.US/USD`` -> ``AAPLUSUSD``).
- ``asset_class``: manifest asset class. The ~50 instruments declared in the
  downloader's ``SYMBOL_CONFIG`` keep their declared class; everything else
  is derived from the display name (``.IDX`` -> indices, ``.CMD`` ->
  energy/commodity/metals, ``.XXX`` equity listings -> equity, known crypto
  underlyings -> crypto, precious-metal bases -> metals, fiat pairs ->
  forex).
- ``decimal_factor``: raw-price divisor, from the instruments JSON.
- ``start_tick``: earliest date the feed serves ticks for the instrument —
  the practical floor for a first download (pre-listing days are empty and
  would trip the market-gap check).
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import date
from functools import lru_cache
from pathlib import Path
from typing import Any

# Dukascopy datafeed instrument code -> (canonical symbol, decimal factor).
# The canonical names and factors mirror manifest.json in the published dataset.
INSTRUMENTS: dict[str, tuple[str, int]] = {
    "EURUSD": ("EURUSD", 100000),
    "GBPUSD": ("GBPUSD", 100000),
    "USDJPY": ("USDJPY", 1000),
    "USDCHF": ("USDCHF", 100000),
    "USDCAD": ("USDCAD", 100000),
    "AUDUSD": ("AUDUSD", 100000),
    "USATECHIDXUSD": ("NAS100", 1000),
    "USA500IDXUSD": ("SP500", 1000),
    "USA30IDXUSD": ("US30", 1000),
    "DEUIDXEUR": ("DAX", 1000),
    "EUSIDXEUR": ("EURO50", 1000),
    "GBRIDXGBP": ("FTSE100", 1000),
    "XAUUSD": ("XAUUSD", 1000),
    "XAGUSD": ("XAGUSD", 1000),
    "BRENTCMDUSD": ("BRENT", 1000),
    "LIGHTCMDUSD": ("CRUDE", 1000),
}

CANONICAL_SYMBOLS: tuple[str, ...] = tuple(
    dict.fromkeys(name for name, _ in INSTRUMENTS.values())
)

# User-facing spellings the retired native downloader accepted, mapped to the
# canonical names this pipeline publishes.
CANONICAL_ALIASES: dict[str, str] = {
    "US100": "NAS100",
    "USTEC": "NAS100",
    "US500": "SP500",
    "USOIL": "CRUDE",
    "UKOIL": "BRENT",
}

_PUBLISHED_CANONICAL = {name for name, _factor in INSTRUMENTS.values()}
assert len(_PUBLISHED_CANONICAL) == len(INSTRUMENTS), (
    "INSTRUMENTS canonical names must be unique; resolve() returns "
    "the first match's factor/code"
)
assert all(
    target in _PUBLISHED_CANONICAL for target in CANONICAL_ALIASES.values()
), "every CANONICAL_ALIASES target must be a published canonical symbol"
assert set(CANONICAL_ALIASES).isdisjoint(_PUBLISHED_CANONICAL) and set(
    CANONICAL_ALIASES
).isdisjoint(INSTRUMENTS), (
    "CANONICAL_ALIASES keys must not collide with canonical names or "
    "Dukascopy instrument codes"
)

INSTRUMENTS_JSON = (
    Path(__file__).resolve().parent.parent / "config" / "dukascopy_instruments.json"
)

#: Commodity underlyings quoted through the ``.CMD`` feed suffix.
_CMD_ENERGY = frozenset({"BRENT", "LIGHT", "GAS", "DIESEL"})
_CMD_METALS = frozenset({"XPT", "XPD"})
_METAL_BASES = frozenset({"XAU", "XAG", "XPT", "XPD"})

#: Crypto underlyings Dukascopy serves as CFDs. ``shared.venue_calendar``'s
#: ``CRYPTO_BASES`` covers the majors; the remainder are the smaller tokens
#: observed in the instrument catalogue (no fiat code collides with them).
_CRYPTO_EXTRA_BASES = frozenset({"AVE", "CMP", "DSH", "ENJ", "LNK", "MAT"})

_NON_ALNUM_RE = re.compile(r"[^A-Z0-9]+")


@dataclass(frozen=True)
class Instrument:
    """One downloadable Dukascopy instrument."""

    code: str  # feed instrument id, upper-case (``EURJPY``, ``AAPLUSUSD``)
    symbol: str  # canonical store symbol (``EURJPY``, ``NAS100``)
    name: str  # Dukascopy display name (``EUR/USD``, ``AAPL.US/USD``)
    asset_class: str
    decimal_factor: int
    start_tick: date | None


def _symbol_config() -> dict[str, dict[str, str]]:
    """Declared asset classes from the native downloader's SYMBOL_CONFIG."""
    try:
        from data_tools.dukascopy.native import SYMBOL_CONFIG
    except Exception:  # pragma: no cover - defensive; config is in-repo
        return {}
    return SYMBOL_CONFIG


def _crypto_bases() -> frozenset[str]:
    try:
        from shared.venue_calendar import CRYPTO_BASES
    except Exception:  # pragma: no cover - defensive
        CRYPTO_BASES = frozenset()
    return CRYPTO_BASES | _CRYPTO_EXTRA_BASES


def _asset_class(code: str, symbol: str, name: str) -> str:
    """Asset class for ``code``: declared config first, then name-derived."""
    config = _symbol_config()
    for key in (code, symbol):
        entry = config.get(key)
        if isinstance(entry, dict) and entry.get("asset_class"):
            return str(entry["asset_class"]).strip().lower()

    base, _, quote = name.partition("/")
    base_root = base.split(".", 1)[0].upper()
    if ".IDX" in base.upper():
        return "indices"
    if ".CMD" in base.upper():
        if base_root in _CMD_METALS:
            return "metals"
        if base_root in _CMD_ENERGY:
            return "energy"
        return "commodity"
    if base_root in _METAL_BASES or quote.split(".", 1)[0].upper() in _METAL_BASES:
        return "metals"
    if "." in base:
        return "equity"
    if base_root in _crypto_bases():
        return "crypto"
    return "forex"


def _canonical_symbol(code: str, name: str) -> str:
    """Store symbol for ``code``: the weekly-16 canonical name, else the
    alphanumeric upper-case display name (``AAPL.US/USD`` -> ``AAPLUSUSD``)."""
    for feed_code, (canonical, _factor) in INSTRUMENTS.items():
        if feed_code == code:
            return canonical
    stripped = _NON_ALNUM_RE.sub("", name.upper())
    return stripped or code


def _start_tick(value: Any) -> date | None:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        return date.fromisoformat(text[:10])
    except ValueError:
        return None


def _decimal_factor(code: str, raw: Any) -> int:
    """Validated ``decimal_factor`` for a registry entry.

    ``round``, not ``int``: the JSON stores some factors as floats
    (``999999.9999999999``) and truncation yields a non-power-of-ten that
    ``convert._price_decimals`` refuses, so those instruments could never
    download (#488 review). A factor below 1 is meaningless — it is the
    raw-price divisor — and ``round`` would silently turn e.g. ``0.4``
    into ``0`` (a ``ZeroDivisionError`` at parse time) or ``0.6`` into
    ``1`` (every price off by the full factor), so the registry refuses
    it at build time instead (#488 pre-mortem).
    """
    factor = round(float(raw or 1))
    if factor < 1:
        raise ValueError(
            f"dukascopy instruments entry {code!r} has decimal_factor "
            f"{raw!r} (rounded to {factor}); the raw-price divisor must "
            "be at least 1"
        )
    probe = factor
    while probe % 10 == 0:
        probe //= 10
    if probe != 1:
        raise ValueError(
            f"dukascopy instruments entry {code!r} has decimal_factor "
            f"{raw!r} (rounded to {factor}); convert._price_decimals "
            "requires an exact power of ten"
        )
    return factor


@lru_cache(maxsize=1)
def registry() -> tuple[Instrument, ...]:
    """Every instrument the feed catalogue lists, sorted by symbol."""
    raw: dict[str, Any] = json.loads(INSTRUMENTS_JSON.read_text())
    instruments: list[Instrument] = []
    seen_symbols: dict[str, str] = {}
    for code_key, meta in raw.items():
        code = str(code_key).strip().upper()
        name = str((meta or {}).get("name") or code)
        symbol = _canonical_symbol(code, name)
        prior = seen_symbols.get(symbol)
        if prior is not None and prior != code:
            raise ValueError(
                f"dukascopy instruments {prior!r} and {code!r} both map to "
                f"symbol {symbol!r}"
            )
        seen_symbols[symbol] = code
        instruments.append(
            Instrument(
                code=code,
                symbol=symbol,
                name=name,
                asset_class=_asset_class(code, symbol, name),
                # ``round``, not ``int``: the JSON stores some factors as
                # floats (``999999.9999999999``) and truncation yields a
                # non-power-of-ten that ``convert._price_decimals`` refuses,
                # so those instruments could never download (#488 review).
                decimal_factor=_decimal_factor(
                    code, (meta or {}).get("decimal_factor")
                ),
                start_tick=_start_tick((meta or {}).get("start_tick")),
            )
        )
    return tuple(sorted(instruments, key=lambda i: i.symbol))


_ALIASES_BY_SYMBOL: dict[str, tuple[str, ...]] = {}
for _alias, _canonical in CANONICAL_ALIASES.items():
    _ALIASES_BY_SYMBOL[_canonical] = (
        *_ALIASES_BY_SYMBOL.get(_canonical, ()),
        _alias,
    )


def _lookup() -> dict[str, Instrument]:
    """Normalized spelling -> instrument, covering symbol, code, alias and
    display-name spellings (``EUR/USD``, ``eurjpy``, ``US100`` …).

    A spelling claimed by two different instruments is a registry bug —
    ``resolve`` would silently pick the first — so it raises at build time,
    mirroring the canonical-symbol check in :func:`registry` (#488).
    """
    lookup: dict[str, Instrument] = {}
    for inst in registry():
        spellings = [
            inst.symbol,
            _NON_ALNUM_RE.sub("", inst.code.upper()),
            _NON_ALNUM_RE.sub("", inst.name.upper()),
            *_ALIASES_BY_SYMBOL.get(inst.symbol, ()),
        ]
        for spelling in spellings:
            if not spelling:
                continue
            prior = lookup.get(spelling)
            if prior is not None and prior is not inst:
                raise ValueError(
                    f"dukascopy instruments {prior.code!r} and {inst.code!r} "
                    f"share spelling {spelling!r}"
                )
            lookup[spelling] = inst
    return lookup


@lru_cache(maxsize=1)
def _lookup_cached() -> dict[str, Instrument]:
    return _lookup()


def resolve(key: str) -> Instrument | None:
    """Resolve a user-facing symbol spelling to its :class:`Instrument`.

    Accepts canonical symbols, Dukascopy feed codes, legacy aliases and the
    display-name spelling with separators stripped (``EUR/USD`` ->
    ``EURUSD``); returns ``None`` for anything the feed does not list.
    """
    normalized = _NON_ALNUM_RE.sub("", str(key or "").strip().upper())
    if not normalized:
        return None
    return _lookup_cached().get(normalized)


def canonical_symbol(key: str) -> str | None:
    """Canonical store symbol for ``key``, or ``None`` when unserved."""
    inst = resolve(key)
    return inst.symbol if inst is not None else None


def instrument_for_symbol(symbol: str) -> Instrument | None:
    """The registry entry for a canonical store symbol, or ``None``."""
    inst = resolve(symbol)
    if inst is not None and inst.symbol == str(symbol or "").strip().upper():
        return inst
    return None


def start_date_for(symbol: str) -> date | None:
    """Earliest feed date for ``symbol`` (its ``start_tick``), or ``None``.

    Alias and feed-code spellings resolve to the canonical entry, so a
    caller passing ``US100`` gets NAS100's start date rather than ``None``
    (#488).
    """
    inst = resolve(symbol)
    return inst.start_tick if inst is not None else None


def served_symbols() -> tuple[str, ...]:
    """Every canonical symbol the registry can serve, sorted."""
    return tuple(inst.symbol for inst in registry())
