"""Small shared helpers for viewer modules."""

from __future__ import annotations

import logging
import math
from datetime import datetime, timezone

import pandas as pd

logger = logging.getLogger(__name__)

# Distinct corrupt commission values already warned about: payload builders
# run on every viewer poll, so an undeduped warning would flood the log.
_REJECTED_COMMISSIONS: set[str] = set()
_REJECTED_COMMISSIONS_CAP_LOGGED = False


def _warn_rejected_commission(value: object) -> None:
    try:
        key = repr(value)
    except Exception:
        # repr() itself can fail (a huge int exceeds the int->str digit
        # limit); the type name still identifies the corrupt value.
        key = f"<{type(value).__name__}>"
    # Bounded: the viewer is long-lived, so the dedup set is capped rather
    # than grown once per distinct corrupt value forever. Accepted
    # trade-off: once 1000 distinct corrupt values have been seen, further
    # distinct ones are treated as unknown silently — the first occurrences
    # are what an operator needs to find the corrupt writer.
    if len(_REJECTED_COMMISSIONS) >= 1000:
        global _REJECTED_COMMISSIONS_CAP_LOGGED
        if not _REJECTED_COMMISSIONS_CAP_LOGGED:
            _REJECTED_COMMISSIONS_CAP_LOGGED = True
            logger.info(
                "known_commission: rejected-value warnings capped at 1000 "
                "distinct values; further corrupt values counted but not logged"
            )
        return
    if key not in _REJECTED_COMMISSIONS:
        _REJECTED_COMMISSIONS.add(key)
        logger.warning("known_commission rejected unreadable value %s", key)


def safe_float(value: object, default: float = 0.0) -> float:
    try:
        numeric = float(value)
    except (TypeError, ValueError, OverflowError):
        return default
    if not math.isfinite(numeric):
        return default
    return numeric


def known_commission(value: object) -> float | None:
    """A commission as a known non-negative cost, or ``None`` when it is not one.

    ``None`` already means "the broker has not told us yet" (#124). A non-NULL
    value that cannot be read as a finite non-negative number - NaN, a string,
    a bool, a negative cost - is just as unknown: the write guard
    (`shared.models.validate_commission_cost`) refuses those, so one reaching
    the reader is corrupt data, and `safe_float(..., 0.0)` would silently
    publish it as a measured $0 fee (HR-K11, G22).
    """
    if value is None:
        return None
    # Only real numbers are storable commissions: the write guard
    # (shared.models.validate_commission_cost) refuses strings, so a numeric
    # string here is corrupt data the reader must not repair.
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        _warn_rejected_commission(value)
        return None
    try:
        commission = float(value)
    except (TypeError, ValueError, OverflowError):
        # A stored int outside float64 range raises OverflowError here.
        _warn_rejected_commission(value)
        return None
    if not math.isfinite(commission) or commission < 0.0:
        _warn_rejected_commission(value)
        return None
    return commission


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
