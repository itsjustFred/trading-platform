"""Read the timestamps of an equity curve without parsing them one by one.

The stats and the daily curve each read the same tens of thousands of strings
several times. Our own engines write one shape, ``2026-04-06T13:30:00+00:00``;
a list in exactly that shape is read in one numpy step. Everything else goes to
``pd.to_datetime`` with the caller's arguments, so unusual, mixed and broken
timestamps keep the result, or the error, they always had.
"""

from __future__ import annotations

from typing import Any, Literal

import numpy as np
import pandas as pd

_SHAPE = "0000-00-00T00:00:00+00:00"
_WIDTH = len(_SHAPE)
_SHAPE_CODES = np.array([_SHAPE]).view(np.uint32)
_DIGIT = _SHAPE_CODES == ord("0")
#: The offset is part of the shape: its zeros are fixed characters.
_DIGIT[-6:] = False
_FIXED = ~_DIGIT


def curve_times(
    times: list[Any],
    *,
    format: Literal["ISO8601", "mixed"],
    errors: Literal["raise", "coerce"] = "raise",
) -> pd.DatetimeIndex:
    """The same index as ``pd.to_datetime(times, utc=True, format=…, errors=…)``."""
    parsed = _engine_times(times)
    if parsed is not None:
        return parsed
    return pd.DatetimeIndex(pd.to_datetime(times, utc=True, format=format, errors=errors))


def text_order_is_time_order(times: list[Any]) -> bool:
    """True when every item is a real time in the engine's shape.

    The shape has a fixed width, runs from year to second and is always UTC, so
    comparing two such strings compares the times.
    """
    return _engine_times(times) is not None


def _engine_times(times: list[Any]) -> pd.DatetimeIndex | None:
    """The index when every item has the engine's shape, else ``None``."""
    if not times or set(map(type, times)) != {str} or set(map(len, times)) != {_WIDTH}:
        return None
    codes = np.array(times).view(np.uint32).reshape(len(times), -1)
    if codes.shape[1] != _WIDTH:  # trailing NULs are not stored
        return None
    digits = codes[:, _DIGIT]
    if (codes[:, _FIXED] != _SHAPE_CODES[_FIXED]).any() or (digits < 48).any() or (digits > 57).any():
        return None
    try:
        # A real calendar check too: month 13 or 24:00 is a ValueError here.
        naive = np.array([time[:19] for time in times], dtype="datetime64[us]")
    except ValueError:
        return None
    return pd.DatetimeIndex(naive).tz_localize("UTC")
