"""``shared.money`` — the single strict parser for broker money fields (#280).

The live path used to copy a ``_to_float(..., default=0.0)`` coercion that
turned an unreadable quantity, price or balance into ``0.0`` — reading as
"flat" or "no stop". ``parse_money`` raises on anything unreadable;
``parse_optional`` tolerates only absence (``None``), never garbage.
"""

from __future__ import annotations

from decimal import Decimal

import numpy as np
import pandas as pd
import pytest

from shared.money import MoneyParseError, is_bool_value, parse_money, parse_optional


def test_parse_failures_are_money_parse_errors() -> None:
    # MoneyParseError is a ValueError (every existing handler keeps working)
    # but distinct, so reconcile_executions can skip parse failures without
    # also swallowing programming errors or database ValueErrors.
    with pytest.raises(MoneyParseError):
        parse_money("junk")
    assert issubclass(MoneyParseError, ValueError)


@pytest.mark.parametrize("value", [0, 0.0, -1.5, "12.5", " 3 ", Decimal("2.5")])
def test_parse_money_reads_valid_values(value) -> None:
    assert parse_money(value) == pytest.approx(float(value))


@pytest.mark.parametrize(
    "value",
    [None, "junk", "", "nan", float("nan"), float("inf"), -float("inf"), True, False, object()],
)
def test_parse_money_raises_on_unreadable_values(value) -> None:
    with pytest.raises(ValueError):
        parse_money(value)


@pytest.mark.parametrize(
    "value",
    [
        "nan",
        "NaN",
        " nan ",
        "-nan",
        np.str_("nan"),
        Decimal("NaN"),
        Decimal("sNaN"),
        np.float64("nan"),
        pd.NA,
        pd.NaT,
    ],
)
def test_parse_money_has_no_unpriced_spelling(value) -> None:
    """The live money path has no "missing bar" convention: EVERY NaN
    spelling — text, ``Decimal``, numpy, pandas-missing — is refused, so a
    broker quantity/price/balance that is NaN can never read as "nothing".

    The backtest bar readers (``runner/engines/_shared.py::bar_price`` /
    ``intrabar_price``) put a ``pd.isna`` carve-out IN FRONT of this parser
    for the OHLC missing-bar convention (#682); that carve-out must never
    move into ``parse_money`` itself, or a live NaN would degrade to
    "unpriced"."""
    with pytest.raises(ValueError):
        parse_money(value)
    with pytest.raises(ValueError):
        parse_optional(value)


def test_parse_optional_returns_none_only_for_absence() -> None:
    assert parse_optional(None) is None
    assert parse_optional(1.5) == 1.5
    assert parse_optional("2.5") == 2.5


@pytest.mark.parametrize("value", ["junk", float("nan"), True])
def test_parse_optional_still_raises_on_garbage(value) -> None:
    """"The broker sent something" must never degrade to "the broker sent nothing"."""
    with pytest.raises(ValueError):
        parse_optional(value)


@pytest.mark.parametrize(
    "value",
    [
        True,
        False,
        np.bool_(True),
        np.bool_(False),
        np.array(True),
        pd.array([True], dtype="boolean"),
    ],
)
def test_is_bool_value_recognises_every_boolean_spelling(value) -> None:
    """Every form ``float()`` would read as ``1.0``/``0.0`` is a boolean.

    Pyarrow-backed ``bool[pyarrow]`` dtype coverage lives in
    ``tests/test_nonfinite_coercions.py::test_is_bool_value_covers_arrow_backed_dtype``
    (code-review on #601)."""
    assert is_bool_value(value) is True


@pytest.mark.parametrize(
    "value",
    [
        0,
        1,
        1.5,
        "true",
        "1",
        None,
        np.float64(1.0),
        np.array([1.0]),
        pd.array([1.0], dtype="Float64"),
    ],
)
def test_is_bool_value_leaves_non_booleans_alone(value) -> None:
    assert is_bool_value(value) is False
