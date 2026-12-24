"""Shape of the Dukascopy symbol table every venue-calendar and pipeline lookup indexes."""

from __future__ import annotations

from shared.dukascopy_symbols import SYMBOL_CONFIG


def test_every_entry_names_its_instrument_and_asset_class() -> None:
    """``venue_calendar._config_asset_class`` and the downloader index these
    fields directly, so an entry missing one would raise inside calendar
    resolution instead of classifying the symbol."""
    for symbol, entry in SYMBOL_CONFIG.items():
        for field in ("instrument", "asset_class"):
            value = entry.get(field)
            assert isinstance(value, str) and value, (symbol, field)
            assert value == value.strip().lower(), (symbol, field)
