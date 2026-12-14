"""Strict parsing for broker money fields (qty, prices, cash, equity, PnL).

One helper for every live-path money read, so an unreadable value can never
silently become ``0.0`` — the coercion that made a malformed broker quantity
read as "flat" and a malformed stop price read as "no stop" (issue #280).

Two entry points:

* :func:`parse_money` — a required money field. ``None``, an unparseable
  value, a boolean or a non-finite number raises ``ValueError``.
* :func:`parse_optional` — a money field that may legitimately be absent.
  ``None`` maps to ``None``; anything else is held to :func:`parse_money`'s
  standard, so garbage still raises rather than degrading to "absent".

A stored commission is the exception: :func:`known_commission` reads a value
the write guard would refuse as ``None`` ("fee unknown", #124) rather than
raising, because it is a reader over already-persisted rows (viewer and
ledger, #646).
"""

from __future__ import annotations

import logging
import math
from typing import Any

import numpy as np
import pandas as pd

logger = logging.getLogger(__name__)


class MoneyParseError(ValueError):
    """A broker money field that is present but not readable as a finite float.

    A ``ValueError`` subclass so every existing ``except ValueError`` keeps
    working, but distinct enough for a caller to catch *only* parse failures:
    ``reconcile_executions`` skips one malformed order per pass without also
    swallowing programming errors or database-layer ``ValueError``s as
    "unreadable order data".
    """


def is_bool_value(value: Any) -> bool:
    """``True`` for Python ``bool`` and any bool-dtype array-like.

    The one boolean check for every money-path coercion: ``float(True)``,
    ``float(np.True_)`` and ``float(np.array(True))`` are all ``1.0``, so a
    level, quantity or distance that arrives as any of them must be refused,
    not parsed. The dtype check covers ``np.bool_``, bool ndarrays, masked
    arrays and pandas' nullable ``boolean`` dtype — every form a value lifted
    out of a pandas cell or a ``to_numpy()`` result can arrive as.
    """
    if isinstance(value, (bool, np.bool_)):
        return True
    dtype = getattr(value, "dtype", None)
    if dtype is None:
        return False
    # The dtype *kind* is the authority: ``"b"`` is boolean by definition,
    # so numpy ``bool``, pandas' nullable ``boolean`` and pyarrow-backed
    # ``bool[pyarrow]`` are all covered — including spellings a future
    # pandas/numpy extension adds — while a dtype merely *named* like
    # ``boolish`` (kind ``"O"``) is not swept into the refusal set
    # (pre-mortem on #601). Dtypes without a ``kind`` fall back to the
    # exact spellings plus the ``bool[...]`` bracket form.
    kind = getattr(dtype, "kind", None)
    if kind is not None:
        return kind == "b"
    name = getattr(dtype, "name", None)
    if name is None:
        return False
    text = str(name)
    return text in ("bool", "boolean") or text.startswith("bool[")


def parse_money(value: Any) -> float:
    """``value`` as a finite float, or ``MoneyParseError`` when it is not readable.

    ``None`` is unreadable for a required money field: a broker that omits a
    quantity, price or balance has not told us zero, it has told us nothing.
    Booleans are rejected — ``True`` is not a price — and non-finite results
    (``nan``, ``inf``) are rejected because they poison every comparison
    downstream. ``np.bool_`` counts as a boolean: a level read out of a pandas
    cell arrives as one, and ``float(np.True_)`` is just as much ``1.0``.

    There is deliberately no "unpriced" spelling here: every NaN — text,
    ``Decimal``, numpy or pandas-missing — is refused. The backtest bar
    readers (``runner/engines/_shared.py::_read_bar_cell``) apply the OHLC
    missing-bar convention in front of this parser; it must not move into it.
    """
    if value is None or is_bool_value(value):
        raise MoneyParseError(f"unreadable money value: {value!r}")
    try:
        parsed = float(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise MoneyParseError(f"unreadable money value: {value!r}") from exc
    if not math.isfinite(parsed):
        raise MoneyParseError(f"non-finite money value: {value!r}")
    return parsed


def parse_optional(value: Any) -> float | None:
    """``value`` as a finite float, ``None`` when the field is absent.

    Absence (``None``) is the only tolerated non-answer: a present but
    unreadable value still raises, so "the broker sent garbage" can never be
    confused with "the broker sent nothing".
    """
    if value is None:
        return None
    return parse_money(value)


def parse_optional_distance_absence(
    value: Any, *, field: str
) -> tuple[float | None, bool]:
    """``(distance, absent)`` — one parse, both verdicts (#601).

    ``absent`` is True only when the cell is missing — ``None`` or a
    pandas missing marker (``pd.NA``, ``pd.NaT``, which ``float()``
    rejects outright) — or parses to NaN, the spellings ``float()``
    reads as NaN like ``"nan"`` or ``Decimal("NaN")``. The ``pd.isna``
    check mirrors ``TradeEngine._entry_signal_raw`` so both engines reach
    the same absent verdict on the same cell (pre-mortem on #601). A
    *present* ``<= 0`` distance parses to
    ``(None, False)``: "no distance" for sizing, but NOT absent — callers
    that gate a fallback on cell absence (the native engine's ATR sizing
    distance) must not conflate the two, and must not re-parse the raw
    cell to find out (pre-mortem on #601).
    """
    if value is None:
        return None, True
    if is_bool_value(value):
        raise MoneyParseError(f"{field} must not be a boolean ({value!r})")
    try:
        if bool(pd.isna(value)):
            return None, True
    except (TypeError, ValueError):
        # Array-like or otherwise uninspectable: the float() parse below
        # fails loudly on what it cannot use, same as _entry_signal_raw.
        pass
    try:
        distance = float(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise MoneyParseError(f"{field} must be numeric") from exc
    if math.isnan(distance):
        return None, True
    if not math.isfinite(distance):
        raise MoneyParseError(f"{field} must be finite")
    if distance <= 0:
        return None, False
    return distance, False


def parse_optional_distance(value: Any, *, field: str) -> float | None:
    """A positive-finite distance, or ``None`` when the field carries none.

    The single absent-vs-refuse rule for ``stop_distance``-style fields,
    shared by ``risk.engine._fallback_stop_distance`` and
    ``TradeEngine._entry_signal_distance`` so the live sizing path and the
    native backtest can never drift apart on the same signal's distance
    (#601). Despite the ``parse_`` prefix it is not a bare accessor: like
    :func:`parse_money` it refuses booleans, unparseable spellings and
    non-finite values with ``MoneyParseError`` — a ``ValueError``.

    Absent means ``None``, a pandas missing marker, NaN or ``<= 0`` — the
    long-standing ``> 0``-gate "no distance" idiom every sizing branch
    shares, and shipped strategies legitimately emit ``0.0`` on
    zero-ATR bars; degrading to the documented fallback there is
    behaviour, not a guessed stop. Callers that must distinguish "cell
    absent" from "present but ``<= 0``" use
    :func:`parse_optional_distance_absence`, which returns both verdicts
    from the one parse.
    """
    return parse_optional_distance_absence(value, field=field)[0]


# Distinct corrupt commission values already warned about: the viewer's
# payload builders and the ledger readers run on every poll/tick, so an
# undeduped warning would flood the log.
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
