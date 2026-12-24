"""Classify Alpaca symbols as crypto or equity from the symbol itself (#124, review of #143).

Alpaca accepts a crypto pair with or without a slash (``BTC/USD`` and ``BTCUSD``), and the
market-data layer also accepts ``BTC-USD``, so a slash is not evidence of crypto, and its absence
is not evidence of an equity. A signal stored as ``BTCUSD``
must still be recognised: its fee is a ``CFEE`` to backfill, and a hard-coded ``0.0`` on it was
never a stated fee.

The rules, deliberately narrow so anything else is ``unknown`` (and readers fail closed):

* ``BASE/QUOTE`` with two alphanumeric parts is crypto - Alpaca uses the slash only for crypto.
* ``BASE-QUOTE`` is crypto only when the quote is in ``CRYPTO_QUOTES`` and the base has at least
  three letters. The hyphen is also the share-class separator (``BF-B``), but a share-class suffix
  is one or two letters and can never be a quote, so the two cannot collide.
* Without a separator, a symbol of at least six letters that ends in a known quote
  (``CRYPTO_QUOTES``, longest first) after a base of at least three letters is crypto. Every
  Alpaca crypto base has at least three letters, and no US equity ticker has six.
* One to five letters, optionally with a one- or two-letter share-class suffix (``BRK.B``,
  ``BF-B``), is a US equity - including ``USD``, an ETF named like a quote.
* Everything else (an OCC option symbol, an empty or malformed string) is ``unknown``.
"""

from __future__ import annotations

import re
from typing import Any, Literal

#: Quote currencies Alpaca crypto pairs trade against, longest first so a quote that is
#: a suffix of another (a future ``D`` alongside ``USD``) still resolves deterministically.
#: Shared with ``live_runner/symbol_class.py``, which routes market data by asset class
#: and pairs these with its own, stricter base allowlist.
CRYPTO_QUOTES: tuple[str, ...] = ("USDT", "USDC", "USD", "BTC")

_MIN_CRYPTO_BASE = 3
#: Base currencies tradable on Alpaca crypto. Keep sorted.
ALPACA_CRYPTO_BASES: frozenset[str] = frozenset(
    {
        "AAVE", "ADA", "ARB", "AVAX", "BAT", "BCH", "BTC", "CRV", "DOGE", "DOT",
        "ETH", "GRT", "LINK", "LTC", "MKR", "PEPE", "SHIB", "SOL", "SUSHI",
        "TRUMP", "UNI", "XRP", "XTZ", "YFI",
    }
)

#: US equity tickers are at most 5 letters, optionally with a share-class suffix
#: (``BRK.B``, ``BRK-B``). The one rule fee backfill, market-data routing and venue
#: resolution all apply.
US_EQUITY_TICKER_RE = re.compile(r"^[A-Z]{1,5}(?:[.\-][A-Z]{1,2})?$")
_ALNUM_RE = re.compile(r"^[A-Z0-9]+$")

AlpacaAssetKind = Literal["crypto", "us_equity", "unknown"]


def _normalize(symbol: Any) -> str:
    return str(symbol or "").strip().upper()


def split_crypto_pair(symbol: Any) -> tuple[str, str] | None:
    """``(base, quote)`` for a crypto pair in any accepted spelling, else ``None``."""
    text = _normalize(symbol)
    if "/" in text:
        parts = text.split("/")
        if len(parts) == 2 and all(_ALNUM_RE.match(part) for part in parts):
            return parts[0], parts[1]
        return None
    if "-" in text:
        parts = text.split("-")
        if (
            len(parts) == 2
            and all(_ALNUM_RE.match(part) for part in parts)
            and parts[1] in CRYPTO_QUOTES
            and len(parts[0]) >= _MIN_CRYPTO_BASE
        ):
            return parts[0], parts[1]
        return None
    if len(text) < 2 * _MIN_CRYPTO_BASE or not _ALNUM_RE.match(text):
        return None
    for quote in CRYPTO_QUOTES:
        base = text[: -len(quote)]
        if text.endswith(quote) and len(base) >= _MIN_CRYPTO_BASE:
            return base, quote
    return None


def crypto_pair_key(symbol: Any) -> str:
    """One comparable key for every spelling: ``BTC/USD``, ``BTC-USD``, ``BTCUSD`` -> ``BTCUSD``."""
    pair = split_crypto_pair(symbol)
    if pair is not None:
        return pair[0] + pair[1]
    return _normalize(symbol).replace("/", "")


def classify_alpaca_symbol(symbol: Any) -> AlpacaAssetKind:
    if split_crypto_pair(symbol) is not None:
        return "crypto"
    if US_EQUITY_TICKER_RE.match(_normalize(symbol)):
        return "us_equity"
    return "unknown"
