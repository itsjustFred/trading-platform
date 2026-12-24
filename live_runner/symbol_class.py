"""Asset-class classification for Alpaca symbols.

Classification is by *asset class*, never by string shape alone. ``endswith("USD")``
is wrong in both directions: it misses nothing it should catch but would send any
equity ticker ending in ``USD`` to the crypto feed. A crypto pair is therefore
recognised only when its base currency is in
:data:`shared.alpaca_symbols.ALPACA_CRYPTO_BASES`, which is an offline allowlist (issue #122, option 2) and has to be maintained when Alpaca lists a
new coin.

Anything that cannot be classified raises :class:`UnclassifiableSymbolError`. Callers
must refuse to subscribe / fetch rather than fall back to the stock feed, because a
crypto pair routed to the stock feed silently produces no data.

The quote currencies and the equity-ticker rule come from :mod:`shared.alpaca_symbols`
(one definition for the fee backfill and this routing). Only this module applies the
base allowlist: it is the intentional difference that makes an unknown base fail
closed here, while the fee backfill accepts any base.
"""

from __future__ import annotations

import re

from shared.alpaca_symbols import ALPACA_CRYPTO_BASES, CRYPTO_QUOTES, US_EQUITY_TICKER_RE

AssetClass = str  # "crypto" | "stock"

_PAIR_RE = re.compile(r"^([A-Z0-9]{2,10})[/-]([A-Z]{3,4})$")


class UnclassifiableSymbolError(ValueError):
    """The symbol is neither a recognised crypto pair nor a plausible equity ticker."""


def _is_known_pair(base: str, quote: str) -> bool:
    """True for a pair Alpaca actually lists.

    ``base == quote`` is excluded on purpose: ``BTC/BTC`` (and its unslashed
    ``BTCBTC`` spelling) is not a listed pair, so subscribing it would be a silent
    no-data feed — the failure mode this module exists to prevent.
    """
    return base != quote and base in ALPACA_CRYPTO_BASES and quote in CRYPTO_QUOTES


def _split_crypto(symbol: str) -> tuple[str, str] | None:
    """Return (base, quote) for a recognised crypto pair in any supported form."""
    pair = _PAIR_RE.match(symbol)
    if pair is not None:
        base, quote = pair.groups()
        return (base, quote) if _is_known_pair(base, quote) else None
    for quote in CRYPTO_QUOTES:
        if symbol.endswith(quote):
            base = symbol[: -len(quote)]
            if _is_known_pair(base, quote):
                return base, quote
    return None


def classify_symbol(symbol: str) -> AssetClass:
    """Return ``"crypto"`` or ``"stock"``; raise if the symbol cannot be classified."""
    normalized = str(symbol or "").strip().upper()
    if not normalized:
        raise UnclassifiableSymbolError("empty symbol")
    if _split_crypto(normalized) is not None:
        return "crypto"
    # A share-class equity (BRK-B) carries the same separator as a pair, so the
    # equity rule has to be applied before the "looks like a pair" refusal.
    if US_EQUITY_TICKER_RE.match(normalized):
        return "stock"
    if "/" in normalized or "-" in normalized:
        raise UnclassifiableSymbolError(
            f"{normalized!r} looks like a pair but its base/quote is not a known crypto "
            "pair; refusing to route it to the stock feed"
        )
    raise UnclassifiableSymbolError(
        f"{normalized!r} is neither a known crypto pair nor a valid equity ticker"
    )


def canonical_crypto_symbol(symbol: str) -> str:
    """``BTCUSD`` / ``BTC-USD`` / ``btc/usd`` -> ``BTC/USD`` (Alpaca's crypto form)."""
    normalized = str(symbol or "").strip().upper()
    split = _split_crypto(normalized)
    if split is None:
        raise UnclassifiableSymbolError(f"{normalized!r} is not a known crypto pair")
    return f"{split[0]}/{split[1]}"
