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
"""

from __future__ import annotations

import math
from typing import Any

import numpy as np
import pandas as pd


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
    out of a pandas cell or a ``to_numpy()`` result can arrive as, including
    pyarrow-backed ``bool[pyarrow]`` (matched by the ``bool[...]`` bracket
    form, not a bare name prefix).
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
