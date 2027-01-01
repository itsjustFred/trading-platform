"""``bar_spread_units``: reading only the quote cells changes no value."""

from __future__ import annotations

import itertools
import math
from decimal import Decimal
from typing import Any

import numpy as np
import pandas as pd
import pytest

from runner.engine_pkg._bar_row import BarRowSource
from runner.engines import _shared
from runner.engines._shared import ASK_COLUMNS, bar_spread_units

_BID = {"open": 100.0, "high": 101.0, "low": 99.0, "close": 100.5}
_ASK = {"ask_open": 100.2, "ask_high": 101.1, "ask_low": 99.4, "ask_close": 100.8}


def _general(row: Any) -> float | None:
    """The reader that looks at every cell of the row."""
    diffs = _shared._ask_bid_spreads(_shared._row_numeric_values(row))
    return _shared._median(diffs) if diffs else None


_CELLS = [
    None,
    math.nan,
    math.inf,
    -math.inf,
    0.0,
    1e308,
    -1e308,
    np.float64(100.7),
    np.float32(100.7),
    np.int64(101),
    101,
    True,
    np.bool_(True),
    "100.7",
    "abc",
    Decimal("100.7"),
    pd.NA,
    pd.NaT,
]


@pytest.mark.parametrize("cell", _CELLS, ids=repr)
def test_every_cell_type_gives_the_general_result(cell: Any) -> None:
    for column in (*_BID, *_ASK):
        cells = {"timestamp": pd.Timestamp("2024-01-01", tz="UTC"), **_BID, **_ASK, column: cell}
        for row in (cells, pd.Series(cells, dtype=object)):
            assert repr(bar_spread_units(row)) == repr(_general(row)), column


def test_any_set_of_quote_columns_gives_the_general_result() -> None:
    names = (*_BID, *_ASK)
    for present in itertools.product((False, True), repeat=len(names)):
        cells = {
            name: value
            for (name, value), keep in zip({**_BID, **_ASK}.items(), present, strict=True)
            if keep
        }
        row = pd.Series(cells, dtype=object)
        assert repr(bar_spread_units(row)) == repr(_general(row))


@pytest.mark.parametrize("ask_open", [100.0, 99.9], ids=["equal", "below"])
def test_an_ask_that_is_not_above_the_bid_is_no_spread(ask_open: float) -> None:
    """It is left out of the median instead of pulling it down."""
    row = pd.Series({**_BID, "ask_open": ask_open, "ask_high": 103.0}, dtype=object)
    assert bar_spread_units(row) == _general(row) == 2.0
    alone = pd.Series({**_BID, "ask_open": ask_open}, dtype=object)
    assert bar_spread_units(alone) is _general(alone) is None


@pytest.mark.parametrize("labels", [("ASK_HIGH", "ask_high"), ("ask_high", "Ask_High")])
def test_labels_in_another_case_still_count(labels: tuple[str, str]) -> None:
    values = {**_BID, labels[0]: 102.0, labels[1]: 103.0}
    row = pd.Series(values, dtype=object)
    assert bar_spread_units(row) == _general(row) == 2.0


def test_rows_of_different_frames_do_not_share_their_label_check() -> None:
    plain = pd.Series({**_BID, "ask_high": 102.0}, dtype=object)
    upper = pd.Series({**_BID, "ASK_HIGH": 103.0}, dtype=object)
    for _ in range(3):
        assert bar_spread_units(plain) == 1.0
        assert bar_spread_units(upper) == 2.0
    assert bar_spread_units({**_BID, "ASK_HIGH": 103.0}) == 2.0
    assert bar_spread_units(object()) is None


def test_engine_rows_read_only_their_quote_cells(monkeypatch: pytest.MonkeyPatch) -> None:
    rng = np.random.default_rng(3)
    frame = pd.DataFrame({name: rng.random(200) + 100 for name in (*_BID, *_ASK)})
    frame.insert(0, "timestamp", pd.date_range("2024-01-01", periods=200, freq="h", tz="UTC"))
    frame.loc[::7, "ask_high"] = np.nan
    source = BarRowSource(frame, ask_columns=ASK_COLUMNS, signals_unique=True)
    rows = [source.row(i) for i in range(len(frame))]
    expected = [repr(_general(row)) for row in rows]

    def refuse(_row: Any) -> dict[str, float]:
        raise AssertionError("the whole row was read")

    monkeypatch.setattr(_shared, "_row_numeric_values", refuse)
    assert [repr(bar_spread_units(row)) for row in rows] == expected
