"""Small shared helpers for viewer modules."""

from __future__ import annotations

import math
from datetime import datetime, timezone

import pandas as pd

from shared.money import known_commission


def safe_float(value: object, default: float = 0.0) -> float:
    """``value`` as a finite float, else ``default``.

    ``OverflowError`` counts as unreadable too: a JSON integer outside float64
    range is a corrupt artifact, not a number this platform can price.
    """
    try:
        numeric = float(value)
    except (TypeError, ValueError, OverflowError):
        return default
    if not math.isfinite(numeric):
        return default
    return numeric


def serialize_live_timestamp(value: datetime | str | None) -> tuple[str, float]:
    """ISO string plus epoch seconds for sorting; naive datetimes are read as UTC."""
    if isinstance(value, datetime):
        ts = value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)
    elif isinstance(value, str):
        parsed = pd.to_datetime(value, utc=True, errors="coerce")
        if pd.isna(parsed):
            return "", 0.0
        ts = parsed.to_pydatetime()
    else:
        return "", 0.0
    return ts.isoformat(), float(ts.timestamp())


__all__ = ["known_commission", "safe_float", "serialize_live_timestamp"]
