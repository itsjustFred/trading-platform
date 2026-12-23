"""The trading start the backtest engine tells a strategy about (#748).

A run with ``warmup_start`` hands ``generate_signals`` bars from before the
trading window so indicators can warm up. A strategy with its own position
state must not open a simulated position on those bars: it would still be
"open" at the trading start and block the first real entry.

Usage inside a strategy::

    first_entry = first_entry_bar(df)
    for i in range(len(df)):
        if not in_trade and i >= first_entry and signal[i]:
            ...

See ``docs/cross-engine-backtest-contract.md`` for the full contract.
"""

from __future__ import annotations

import pandas as pd

#: ``DataFrame.attrs`` key. The value is an ISO-8601 string with a UTC offset:
#: pandas copies ``attrs`` along with most frame operations, and a string stays
#: serialisable if a strategy writes the frame to parquet.
TRADING_START_ATTR = "trading_start"


def trading_start(df: pd.DataFrame) -> pd.Timestamp | None:
    """Time (tz-aware UTC) from which ``df``'s strategy may signal.

    It is the configured start of the trading window, not necessarily the time
    of a bar: compare with ``>=``.

    ``None`` means no restriction: the run has no warm-up, or the caller is
    live trading, where every bar handed to the strategy may signal.

    Read it from the frame ``generate_signals`` received: a ``merge`` or
    ``concat`` with a frame of your own drops ``attrs``.
    """
    value = df.attrs.get(TRADING_START_ATTR)
    return None if value is None else pd.Timestamp(value).tz_convert("UTC")


def first_entry_bar(df: pd.DataFrame) -> int:
    """Position of the first bar on which ``df``'s strategy may signal an entry.

    0 without a restriction, ``len(df)`` when every bar is a warm-up bar. For
    bar loops: ``if not in_trade and i >= first_entry and signal``. Like
    :func:`trading_start`, call it on the frame ``generate_signals`` received.
    """
    start = trading_start(df)
    if start is None:
        return 0
    times = df["timestamp"] if "timestamp" in df.columns else df.index
    return int((pd.to_datetime(times, utc=True) < start).sum())
