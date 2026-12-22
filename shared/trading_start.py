"""The trading start the backtest engine tells a strategy about (#748).

A run with ``warmup_start`` hands ``generate_signals`` bars from before the
trading window so indicators can warm up. A strategy with its own position
state must not open a simulated position on those bars: it would still be
"open" at the trading start and block the first real entry.

Usage inside a strategy::

    start = trading_start(df)
    may_enter = start is None or bar_time >= start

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
