"""Platform symbols the Dukascopy feed serves, with their feed instrument and asset class.

Static data, below every layer that needs it: the downloader resolves a
symbol to its feed instrument through it, and ``shared.venue_calendar`` reads
the declared asset class when a dataset carries none.
"""

from __future__ import annotations

SYMBOL_CONFIG: dict[str, dict[str, str]] = {
    "EURUSD": {"instrument": "eurusd", "asset_class": "forex"},
    "GBPUSD": {"instrument": "gbpusd", "asset_class": "forex"},
    "USDJPY": {"instrument": "usdjpy", "asset_class": "forex"},
    "AUDUSD": {"instrument": "audusd", "asset_class": "forex"},
    "USDCAD": {"instrument": "usdcad", "asset_class": "forex"},
    "USDCHF": {"instrument": "usdchf", "asset_class": "forex"},
    "NZDUSD": {"instrument": "nzdusd", "asset_class": "forex"},
    "EURGBP": {"instrument": "eurgbp", "asset_class": "forex"},
    "EURJPY": {"instrument": "eurjpy", "asset_class": "forex"},
    "GBPJPY": {"instrument": "gbpjpy", "asset_class": "forex"},
    "EURCHF": {"instrument": "eurchf", "asset_class": "forex"},
    "EURCAD": {"instrument": "eurcad", "asset_class": "forex"},
    "EURAUD": {"instrument": "euraud", "asset_class": "forex"},
    "GBPCAD": {"instrument": "gbpcad", "asset_class": "forex"},
    "GBPCHF": {"instrument": "gbpchf", "asset_class": "forex"},
    "AUDJPY": {"instrument": "audjpy", "asset_class": "forex"},
    "AUDCAD": {"instrument": "audcad", "asset_class": "forex"},
    "AUDCHF": {"instrument": "audchf", "asset_class": "forex"},
    "AUDNZD": {"instrument": "audnzd", "asset_class": "forex"},
    "CADJPY": {"instrument": "cadjpy", "asset_class": "forex"},
    "CHFJPY": {"instrument": "chfjpy", "asset_class": "forex"},
    "NZDJPY": {"instrument": "nzdjpy", "asset_class": "forex"},
    "NZDCAD": {"instrument": "nzdcad", "asset_class": "forex"},
    "NZDCHF": {"instrument": "nzdchf", "asset_class": "forex"},
    "CADCHF": {"instrument": "cadchf", "asset_class": "forex"},
    # Metals
    "XAUUSD": {"instrument": "xauusd", "asset_class": "metals"},
    "XAGUSD": {"instrument": "xagusd", "asset_class": "metals"},
    # Indices
    "US30": {"instrument": "usa30idxusd", "asset_class": "indices"},
    "SP500": {"instrument": "usa500idxusd", "asset_class": "indices"},
    "US500": {"instrument": "usa500idxusd", "asset_class": "indices"},
    "NAS100": {"instrument": "usatechidxusd", "asset_class": "indices"},
    "US100": {"instrument": "usatechidxusd", "asset_class": "indices"},
    "USTEC": {"instrument": "usatechidxusd", "asset_class": "indices"},
    "USA30IDXUSD": {"instrument": "usa30idxusd", "asset_class": "indices"},
    "USA500IDXUSD": {"instrument": "usa500idxusd", "asset_class": "indices"},
    "USATECHIDXUSD": {"instrument": "usatechidxusd", "asset_class": "indices"},
    "DEUIDXEUR": {"instrument": "deuidxeur", "asset_class": "indices"},
    "GBRIDXGBP": {"instrument": "gbridxgbp", "asset_class": "indices"},
    "AUSIDXAUD": {"instrument": "ausidxaud", "asset_class": "indices"},
    "FRAIDXEUR": {"instrument": "fraidxeur", "asset_class": "indices"},
    "ESPIDXEUR": {"instrument": "espidxeur", "asset_class": "indices"},
    "HKGIDXHKD": {"instrument": "hkgidxhkd", "asset_class": "indices"},
    "EUSIDXEUR": {"instrument": "eusidxeur", "asset_class": "indices"},
    "CHEIDXCHF": {"instrument": "cheidxchf", "asset_class": "indices"},
    "JPNIDXJPY": {"instrument": "jpnidxjpy", "asset_class": "indices"},
    # Energy
    "UKOIL": {"instrument": "brentcmdusd", "asset_class": "energy"},
    "USOIL": {"instrument": "lightcmdusd", "asset_class": "energy"},
    "BRENTCMDUSD": {"instrument": "brentcmdusd", "asset_class": "energy"},
    "LIGHTCMDUSD": {"instrument": "lightcmdusd", "asset_class": "energy"},
    # Volatility
    "DOLLARIDXUSD": {"instrument": "dollaridxusd", "asset_class": "volatility"},
    "VOLIDXUSD": {"instrument": "volidxusd", "asset_class": "volatility"},
}
