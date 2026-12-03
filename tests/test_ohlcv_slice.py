"""Unit tests for ``shared.ohlcv_slice`` — the pinned-window hash (#474).

Offline only: datasets are synthetic frames written through
``tests.helpers.write_ohlcv``. The contract under test is that the hash is
a function of the *window content* — stable across rewrites, insensitive to
parquet column order, and changed by any in-window row or dtype change,
while rows outside ``[start, end]`` cannot move it (the weekly pipeline only
appends).
"""

from __future__ import annotations

import struct

import pandas as pd
import pytest

from shared import ohlcv_slice
from tests.helpers import write_ohlcv


def _frame(
    start: str = "2025-01-01",
    periods: int = 48,
    *,
    freq: str = "h",
    close0: float = 2000.0,
) -> pd.DataFrame:
    timestamps = pd.date_range(start, periods=periods, freq=freq, tz="UTC")
    closes = [close0 + i * 0.5 for i in range(periods)]
    return pd.DataFrame(
        {
            "timestamp": timestamps,
            "open": closes,
            "high": [c + 1.0 for c in closes],
            "low": [c - 1.0 for c in closes],
            "close": closes,
            "volume": [100.0] * periods,
        }
    )


def _hash(data_dir, **overrides) -> str:
    kwargs = {
        "source": "testsrc",
        "symbol": "XAUUSD",
        "timeframe": "1h",
        "start": "2025-01-01",
        "end": "2025-01-03",
    }
    kwargs.update(overrides)
    return ohlcv_slice.window_slice_hash(data_dir, **kwargs)


def test_slice_hash_is_deterministic(tmp_path):
    write_ohlcv(tmp_path, "XAUUSD", _frame(), timeframe="1h", source="testsrc")
    first = _hash(tmp_path)
    assert _hash(tmp_path) == first
    assert len(first) == 64
    assert all(c in "0123456789abcdef" for c in first)


def test_rows_outside_the_window_do_not_change_the_hash(tmp_path):
    """The weekly-append case: later data must not move a pinned window."""
    write_ohlcv(tmp_path, "XAUUSD", _frame(periods=48), timeframe="1h",
                source="testsrc")
    before = _hash(tmp_path)
    # Append rows after the pinned window and rewrite the dataset.
    later = _frame(start="2025-01-10", periods=24)
    write_ohlcv(
        tmp_path,
        "XAUUSD",
        pd.concat([_frame(periods=48), later], ignore_index=True),
        timeframe="1h",
        source="testsrc",
    )
    assert _hash(tmp_path) == before


def test_in_window_change_moves_the_hash(tmp_path):
    write_ohlcv(tmp_path, "XAUUSD", _frame(), timeframe="1h", source="testsrc")
    before = _hash(tmp_path)
    changed = _frame()
    changed.loc[10, "close"] = changed.loc[10, "close"] + 5.0
    write_ohlcv(tmp_path, "XAUUSD", changed, timeframe="1h", source="testsrc")
    assert _hash(tmp_path) != before


def test_column_order_in_the_source_frame_does_not_matter(tmp_path):
    frame = _frame()
    write_ohlcv(tmp_path, "XAUUSD", frame, timeframe="1h", source="testsrc")
    before = _hash(tmp_path)
    reordered = frame[list(reversed(frame.columns))]
    write_ohlcv(tmp_path, "XAUUSD", reordered, timeframe="1h",
                source="testsrc")
    assert _hash(tmp_path) == before


def test_bid_ask_columns_are_part_of_the_hash(tmp_path):
    """Two-sided frames hash their ask side too, not just the bid view."""
    frame = _frame()
    frame["bid_open"] = frame["open"]
    frame["bid_high"] = frame["high"]
    frame["bid_low"] = frame["low"]
    frame["bid_close"] = frame["close"]
    frame["bid_volume"] = frame["volume"]
    frame["ask_open"] = frame["open"] + 0.1
    frame["ask_high"] = frame["high"] + 0.1
    frame["ask_low"] = frame["low"] + 0.1
    frame["ask_close"] = frame["close"] + 0.1
    frame["ask_volume"] = frame["volume"]
    write_ohlcv(tmp_path, "XAUUSD", frame, timeframe="1h", source="testsrc")
    baseline = _hash(tmp_path)
    frame2 = frame.copy()
    frame2["ask_close"] = frame2["ask_close"] + 0.5
    write_ohlcv(tmp_path, "XAUUSD", frame2, timeframe="1h", source="testsrc")
    assert _hash(tmp_path) != baseline


def test_missing_dataset_raises(tmp_path):
    with pytest.raises(LookupError, match="no testsrc dataset"):
        _hash(tmp_path)


def test_source_pin_never_resolves_another_source_by_asset_class(tmp_path):
    # ``find_dataset``'s ``data_source`` filter also matches asset class and
    # region; a pin names one exact source, so a different source whose asset
    # class happens to equal the pinned source name must not satisfy it.
    write_ohlcv(
        tmp_path, "XAUUSD", _frame(), timeframe="1h",
        source="othersrc", asset_class="testsrc",
    )
    with pytest.raises(LookupError, match="no testsrc dataset"):
        _hash(tmp_path)


def test_empty_window_raises(tmp_path):
    write_ohlcv(tmp_path, "XAUUSD", _frame(), timeframe="1h", source="testsrc")
    with pytest.raises(LookupError, match="no rows"):
        _hash(tmp_path, start="2030-01-01", end="2030-01-02")


def test_date_only_end_covers_the_whole_day(tmp_path):
    """The hash window uses the shared inclusive end-of-day convention."""
    frame = _frame(start="2025-01-01", periods=24 * 3, freq="h")
    write_ohlcv(tmp_path, "XAUUSD", frame, timeframe="1h", source="testsrc")
    full = _hash(tmp_path, start="2025-01-01", end="2025-01-03")
    # Same rows reached through an explicit end-of-day timestamp.
    eod = _hash(
        tmp_path,
        start="2025-01-01",
        end="2025-01-03T23:59:59.999999+00:00",
    )
    assert full == eod


def test_canonical_bytes_are_pinned_to_the_documented_format():
    """Lock the hand-rolled byte format so a writer/metadata regression
    cannot slip back in (#546 review: the hash must not depend on pandas
    or pyarrow versions)."""
    frame = pd.DataFrame(
        {
            "timestamp": pd.to_datetime(
                ["2025-01-01T00:00:00Z", "2025-01-01T01:00:00Z"]
            ),
            "open": [1, 2],
            "high": [3, 4],
            "low": [0, 1],
            "close": [2, 3],
            "volume": [10, 20],
        }
    )
    assert (
        ohlcv_slice.slice_hash(frame)
        == "b8b3440fc4217607616e018b80d49fb83b1b95630422653a46e08d1ecdab4518"
    )


def test_hash_ignores_frame_attrs_and_numeric_dtype_width():
    """Pandas metadata (``attrs``) and int-vs-float storage of equal values
    are not content: neither may move the pin."""
    frame = _frame(periods=4)
    baseline = ohlcv_slice.slice_hash(frame)
    decorated = frame.copy()
    decorated.attrs["pandas_version"] = "0.0.0-not-a-real-release"
    decorated["volume"] = decorated["volume"].astype("int64")
    assert ohlcv_slice.slice_hash(decorated) == baseline


def test_duplicate_timestamps_keep_stable_sort_order():
    """Equal timestamps must keep input order (``kind="stable"``): an
    unstable sort would make the hash depend on the sort algorithm's tie
    order rather than the data."""
    frame = pd.DataFrame(
        {
            "timestamp": pd.to_datetime(["2025-01-01"] * 60),
            "close": [float(i) for i in range(60)],
            "open": [float(i) for i in range(60)],
        }
    )
    assert (
        ohlcv_slice.slice_hash(frame)
        == "986cf07e13cc84c0daccd3c98a9e0925a0507b9910dd18baeaf5217585de3143"
    )


def test_nat_timestamp_and_nan_encode_deterministically():
    """``NaT`` encodes as int64-min and ``NaN`` as the canonical NaN bits —
    pinned so the documented edge encoding cannot drift (#546 review)."""
    frame = pd.DataFrame(
        {
            "timestamp": pd.to_datetime(
                ["2025-01-01T00:00:00Z", None, "2025-01-01T02:00:00Z"]
            ),
            "close": [1.0, 2.0, float("nan")],
        }
    )
    assert (
        ohlcv_slice.slice_hash(frame)
        == "855af21382219b1495d116d117a8d766011474ddade5701458ce93a0c99e1a1a"
    )


def test_nan_payload_variants_encode_identically():
    """Any NaN bit pattern canonicalizes to ``0x7FF8000000000000``: a NaN
    carrying payload bits must hash identically to a quiet NaN."""
    payload_nan = struct.unpack("<d", struct.pack("<Q", 0x7FF8000000000001))[0]
    base = pd.DataFrame(
        {
            "timestamp": pd.to_datetime(
                ["2025-01-01T00:00:00Z", "2025-01-01T01:00:00Z"]
            ),
            "close": [1.0, float("nan")],
        }
    )
    payload = base.copy()
    payload.loc[1, "close"] = payload_nan
    assert ohlcv_slice.slice_hash(payload) == ohlcv_slice.slice_hash(base)


def test_numeric_overflow_falls_back_to_string_encoding():
    """A numeric value too large for float64 must not crash the hash: it
    encodes through the string path, so the huge int and its string spelling
    hash identically."""
    huge = 10**400
    timestamp = pd.to_datetime(["2025-01-01T00:00:00Z"], utc=True)
    numeric = pd.DataFrame(
        {"timestamp": timestamp, "close": pd.Series([huge], dtype=object)}
    )
    as_string = pd.DataFrame({"timestamp": timestamp, "close": [str(huge)]})
    assert ohlcv_slice.slice_hash(numeric) == ohlcv_slice.slice_hash(as_string)
