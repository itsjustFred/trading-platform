"""The platform's timestamp convention: a naive timestamp is UTC."""

from __future__ import annotations

from typing import Any

import pandas as pd


def as_utc_timestamp(value: Any) -> pd.Timestamp:
    """``value`` as a UTC ``Timestamp``; a naive value is taken to be UTC already."""
    ts = pd.Timestamp(value)
    if ts.tzinfo is None:
        return ts.tz_localize("UTC")
    return ts.tz_convert("UTC")
