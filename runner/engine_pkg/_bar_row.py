"""Lightweight per-bar row for ``TradeEngine.run``'s hot loop.

``frame.iloc[i]`` materializes a pandas Series per bar — by far the dominant
cost of an idle bar. ``BarRow`` answers the same lookups (``row[col]``,
``row.get``, ``in``, ``row.index``, ``row.items()``, ``row.name``,
``row["timestamp"]`` staying a ``pd.Timestamp``) from per-column arrays taken
once per run: the plain NumPy array where pandas stores one (its scalars keep
the ``np.float64``/``np.int64`` types a row cell has), the pandas extension
array otherwise, and one list of boxed ``Timestamp`` objects.

Fidelity contract: the column array yields the scalar ``frame.iloc[i][col]``
yields. :class:`BarRowSource` checks type and repr of every cell of row 0 at
construction and raises :class:`UnsupportedFrameError` when they differ, or
when column labels repeat; the engine then keeps ``frame.iloc`` for the whole
run.

``BarRow.combine_first`` reproduces ``Series.combine_first`` for the inputs
the engine can produce: the bar row is always object dtype (the ``timestamp``
column guarantees mixed dtypes), so the concatenated result is object dtype
and every cell is verbatim — except values filled from a NON-object signal
row, which pandas re-boxes to Python natives (``maybe_box_native``:
``np.float64`` -> ``float``, ``np.int64`` -> ``int``, ``np.bool_`` -> ``bool``,
``pd.NA`` -> ``None``). Anything outside that proof — non-object bar rows,
non-unique signal columns, NaN-like labels, array-like cells whose ``isna``
verdict is not a scalar — falls back to real pandas for that row.
"""

from __future__ import annotations

from typing import Any

import numpy as np
import pandas as pd
from pandas.api.types import is_bool, is_float, is_integer

from runner.engine_pkg._time import iso_utc_column, to_iso_utc


class UnsupportedFrameError(Exception):
    """The frame cannot be represented by :class:`BarRow` exactly."""


class _MergedRowUnsupported(Exception):
    """This ``combine_first`` input needs real pandas."""


def _scalar_isna(value: Any) -> bool:
    """``pd.isna`` restricted to scalar verdicts.

    ``Series.isna`` on an object-dtype row treats array-like cells as
    *present*; ``pd.isna`` on the same cell returns an array, which has no
    scalar verdict — that case is handed back to real pandas.
    """
    result = pd.isna(value)
    if isinstance(result, (bool, np.bool_)):
        return bool(result)
    raise _MergedRowUnsupported


def _box_signal_value(value: Any) -> Any:
    """``maybe_box_native`` for a scalar taken from a non-object signal row.

    ``concat`` into an object-dtype result re-boxes typed-block scalars to
    Python natives; object-dtype signal values pass through verbatim instead
    (the caller picks the branch on ``other.dtype``). ``np.datetime64`` /
    ``np.timedelta64`` scalars cannot come out of a ``Series`` getitem on a
    non-object dtype, so they stay a loud fallback rather than a guess.
    """
    if is_float(value):
        return float(value)
    if is_integer(value):
        return int(value)
    if is_bool(value):
        return bool(value)
    if value is pd.NA:
        return None
    if isinstance(value, (np.datetime64, np.timedelta64)):
        raise _MergedRowUnsupported
    return value


class BarRowSource:
    """Per-run column views shared by every :class:`BarRow` of one frame."""

    __slots__ = (
        "_union_for",
        "_union_index",
        "ask_columns",
        "cols",
        "columns",
        "frame",
        "has_ask_columns",
        "index_values",
        "iso_times",
        "row_is_object",
        "signal_plan",
        "signals_unique",
    )

    def __init__(
        self,
        frame: pd.DataFrame,
        *,
        ask_columns: tuple[str, ...],
        signals_unique: bool,
    ) -> None:
        if not frame.columns.is_unique:
            raise UnsupportedFrameError("duplicate column labels")
        self.frame = frame
        self.columns = frame.columns
        self.cols = {
            column: self._column_values(frame[column]) for column in frame.columns
        }
        self.index_values = frame.index.tolist()
        #: ``to_iso_utc`` text per bar, or ``None`` to format on demand.
        self.iso_times = (
            iso_utc_column(frame["timestamp"]) if "timestamp" in self.cols else None
        )
        self.ask_columns = ask_columns
        self.has_ask_columns = any(c in ask_columns for c in self.columns)
        self.signals_unique = signals_unique
        #: Per merged label: its bar column and its signal column (or ``None``).
        self.signal_plan: list[tuple[Any, Any, Any]] | None = None
        self._union_index: pd.Index | None = None
        self._union_for: pd.Index | None = None
        # Row-0 fidelity probe: ``array[i]`` must yield the same scalar
        # ``iloc`` yields, or the whole run stays on the pandas path.
        probe = frame.iloc[0]
        if not probe.index.equals(self.columns):
            raise UnsupportedFrameError("row index mismatch")
        self.row_is_object = probe.dtype == object
        self._check_first_row(probe, self.cols)

    @staticmethod
    def _check_first_row(probe: pd.Series, cols: dict[Any, Any]) -> None:
        for column, values in cols.items():
            expected = probe[column]
            actual = values[0]
            if type(expected) is not type(actual) or repr(expected) != repr(actual):
                raise UnsupportedFrameError(
                    f"column {column!r}: {actual!r} != {expected!r}"
                )

    def attach_signals(self, signals: pd.DataFrame) -> None:
        """Let :meth:`signal_row` read ``signals`` column by column.

        Left undone when a row of either frame is not object dtype (pandas then
        converts the cells to one common type) or a signal column does not give
        back the scalars of ``signals.iloc[0]``.
        """
        if not self.row_is_object or not self.signals_unique or signals.empty:
            return
        probe = signals.iloc[0]
        if probe.dtype != object:
            return
        cols = {column: self._column_values(signals[column]) for column in signals.columns}
        try:
            self._check_first_row(probe, cols)
            union = self.merged_index(signals.columns)
        except (UnsupportedFrameError, _MergedRowUnsupported):
            return
        self.signal_plan = [(key, self.cols.get(key), cols.get(key)) for key in union]

    def signal_row(self, i: int) -> "MergedRow | None":
        """``frame.iloc[i].combine_first(signals.iloc[i])``, ``None`` when that needs pandas."""
        if self.signal_plan is None:
            return None
        data: dict[Any, Any] = {}
        try:
            for key, bar_values, signal_values in self.signal_plan:
                if bar_values is not None:
                    value = bar_values[i]
                    if signal_values is None or not _scalar_isna(value):
                        data[key] = value
                        continue
                data[key] = signal_values[i]
        except _MergedRowUnsupported:
            return None
        assert self._union_index is not None
        return MergedRow(data, self._union_index, self.index_values[i], self.ask_columns)

    @staticmethod
    def _column_values(series: pd.Series) -> Any:
        """Random-access cells of one column with ``frame.iloc`` scalar types."""
        dtype = series.dtype
        if isinstance(dtype, np.dtype) and dtype.kind in "fiubO":
            return series.to_numpy()
        if isinstance(dtype, pd.DatetimeTZDtype):
            return series.tolist()
        return series.array

    def row(self, i: int) -> "BarRow":
        return BarRow(self, i)

    def merged_index(self, other_index: pd.Index) -> pd.Index:
        """``self.columns.union(other_index)`` — the same ``Index.union``
        ``Series.combine_first`` computes, cached per signal frame."""
        cached_for = self._union_for
        if cached_for is not None and cached_for.equals(other_index):
            assert self._union_index is not None
            return self._union_index
        union = self.columns.union(other_index)
        if union.hasnans:
            raise _MergedRowUnsupported
        self._union_index = union
        self._union_for = other_index
        return union

    def merged_row(self, row: "BarRow", other: Any) -> "MergedRow":
        if not self.row_is_object or not self.signals_unique:
            raise _MergedRowUnsupported
        if not isinstance(other, pd.Series):
            raise _MergedRowUnsupported
        union = self.merged_index(other.index)
        i = row._i
        cols = self.cols
        other_is_object = other.dtype == object
        other_index = other.index
        data: dict[Any, Any] = {}
        for key in union:
            # pandas rule: ``other`` fills exactly the union labels where
            # ``this`` is missing — a this-only label keeps its own value
            # verbatim (even when missing), a both-present label keeps
            # ``this`` unless ``this`` isna there.
            if key in cols:
                value = cols[key][i]
                if key not in other_index or not _scalar_isna(value):
                    data[key] = value
                    continue
            raw = other[key]
            data[key] = raw if other_is_object else _box_signal_value(raw)
        return MergedRow(data, union, row.name, self.ask_columns)


class BarRow:
    """The ``frame.iloc[i]`` stand-in: same scalars, dict-speed lookups."""

    __slots__ = ("_cols", "_i", "_src")

    def __init__(self, src: BarRowSource, i: int) -> None:
        self._src = src
        self._cols = src.cols
        self._i = i

    @property
    def name(self) -> Any:
        return self._src.index_values[self._i]

    def __getitem__(self, key: Any) -> Any:
        return self._cols[key][self._i]

    def get(self, key: Any, default: Any = None) -> Any:
        values = self._cols.get(key)
        return default if values is None else values[self._i]

    def __contains__(self, key: Any) -> bool:
        return key in self._src.cols

    def __iter__(self):
        i = self._i
        cols = self._src.cols
        return (cols[key][i] for key in self._src.columns)

    def __len__(self) -> int:
        return len(self._src.cols)

    @property
    def index(self) -> pd.Index:
        return self._src.columns

    def items(self):
        i = self._i
        return ((key, values[i]) for key, values in self._src.cols.items())

    def keys(self):
        return self._src.columns

    def has_ask_columns(self) -> bool:
        """False only when the row provably carries no ``ask_*`` columns —
        the duck-typed hint ``runner.engines._shared`` probes skip on."""
        return self._src.has_ask_columns

    def iso_timestamp(self) -> str:
        """``to_iso_utc(row["timestamp"])``."""
        iso_times = self._src.iso_times
        if iso_times is None:
            return to_iso_utc(self["timestamp"])
        return iso_times[self._i]

    def combine_first(self, other: Any) -> Any:
        src = self._src
        try:
            return src.merged_row(self, other)
        except _MergedRowUnsupported:
            return src.frame.iloc[self._i].combine_first(other)

    def _to_series(self) -> pd.Series:
        """Real pandas row — the fallback ``combine_first`` and tests use."""
        return self._src.frame.iloc[self._i]


class MergedRow:
    """``row.combine_first(signal_row)`` materialized as a plain dict.

    Only built when :meth:`BarRowSource.merged_row` proves the result is
    value-identical to pandas (object-dtype concat, verbatim cells,
    pandas' own union index order); anything else is a real Series.
    """

    __slots__ = ("_ask_columns", "_d", "_index", "name")

    def __init__(
        self, data: dict[Any, Any], index: pd.Index, name: Any,
        ask_columns: tuple[str, ...],
    ) -> None:
        self._d = data
        self._index = index
        self.name = name
        self._ask_columns = ask_columns

    def __getitem__(self, key: Any) -> Any:
        try:
            return self._d[key]
        except KeyError:
            raise KeyError(key) from None

    def get(self, key: Any, default: Any = None) -> Any:
        return self._d.get(key, default)

    def __contains__(self, key: Any) -> bool:
        return key in self._d

    def __iter__(self):
        return iter(self._d.values())

    def __len__(self) -> int:
        return len(self._d)

    @property
    def index(self) -> pd.Index:
        return self._index

    def items(self):
        return self._d.items()

    def keys(self):
        return self._index

    def has_ask_columns(self) -> bool:
        return any(c in self._d for c in self._ask_columns)

    def combine_first(self, other: Any) -> Any:
        return self._to_series().combine_first(other)

    def _to_series(self) -> pd.Series:
        return pd.Series(self._d, index=self._index, name=self.name)
