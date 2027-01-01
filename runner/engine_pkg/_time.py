"""Shared timestamp formatting for the native engine.

Single source of truth for the ISO-UTC encoding used by trade timestamps,
equity-curve points, and indicator-series points. The viewer compares these
strings, so they must come from one formatter (pre-mortem PM-3).
"""

from __future__ import annotations

from typing import Any

import numpy as np
import pandas as pd


def to_iso_utc(value: Any) -> str:
    """Format a timestamp-like value as a UTC ISO-8601 string."""
    ts = pd.Timestamp(value, tz="UTC") if not isinstance(value, pd.Timestamp) else value
    if ts.tzinfo is None:
        ts = ts.tz_localize("UTC")
    return ts.isoformat()


def iso_utc_column(values: pd.Series) -> list[str] | None:
    """:func:`to_iso_utc` for a whole UTC column, or ``None`` when unproven.

    Whole-second UTC timestamps have one spelling, which NumPy formats for the
    column at once. A sub-second part changes ``isoformat``'s digits per value
    and another time zone changes the offset, so both return ``None`` and the
    caller formats each value with :func:`to_iso_utc`.
    """
    dtype = values.dtype
    if not isinstance(dtype, pd.DatetimeTZDtype) or str(dtype.tz) != "UTC":
        return None
    if values.isna().any():
        return None
    instants = values.dt.tz_convert(None).to_numpy()
    seconds = instants.astype("datetime64[s]")
    if not np.array_equal(seconds.astype(instants.dtype), instants):
        return None
    return [f"{text}+00:00" for text in np.datetime_as_string(seconds, unit="s").tolist()]
