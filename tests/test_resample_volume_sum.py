"""The array volume sum of ``data_tools/resample.py`` keeps every stored bit.

The reference is the per-bucket Python call it replaced. Bars are hashed when
stored, so a difference in the last digit already counts as a change.
"""

from __future__ import annotations

import logging

import numpy as np
import pandas as pd
import pytest

import data_tools.resample as resample_module
from data_tools.resample import TIMEFRAME_MAP, resample_with_origin


@pytest.fixture(autouse=True)
def _quiet():
    logging.getLogger("data_tools.resample").setLevel(logging.ERROR)
    yield
    logging.getLogger("data_tools.resample").setLevel(logging.NOTSET)


def _reference(df: pd.DataFrame, rule: str, **kwargs) -> pd.DataFrame:
    """The same resample with one ``_sum_preserving_missing`` call per bucket."""
    result = resample_with_origin(df, rule, **kwargs)
    frame = df.copy()
    frame["timestamp"] = pd.to_datetime(frame["timestamp"], utc=True)
    frame = frame.set_index("timestamp").sort_index()
    if rule == resample_module.WEEKLY_RULE:
        frame.index = frame.index + resample_module.WEEKLY_SHIFT
    grouped = frame.resample(
        rule, **resample_module._resample_kwargs(rule, kwargs.get("origin", "start_day"))
    )
    bars = grouped.agg({"open": "first", "volume": resample_module._sum_preserving_missing})
    result["volume"] = bars.dropna(subset=["open"])["volume"].to_numpy()
    return result


def _frame(seed: int, rows: int = 6000, *, volume: str = "plain") -> pd.DataFrame:
    rng = np.random.default_rng(seed)
    price = 1.1 + np.cumsum(rng.normal(0, 1e-5, rows))
    df = pd.DataFrame(
        {
            "timestamp": pd.date_range("2024-02-26 21:07", periods=rows, freq="min", tz="UTC"),
            "open": price,
            "high": price + 1e-5,
            "low": price - 1e-5,
            "close": price,
            "volume": rng.random(rows) * 100,
            "ask_open": price + 2e-5,
        }
    )
    if volume == "wide":
        df["volume"] = 10.0 ** rng.uniform(-9, 12, rows)
    if volume == "missing":
        df.loc[rng.random(rows) < 0.5, "volume"] = np.nan
        df.loc[1000:3500, "volume"] = np.nan
    keep = rng.random(rows) > 0.2
    keep[4000:4700] = False  # empty buckets
    return df[keep].reset_index(drop=True)


def _assert_same_bits(new: pd.DataFrame, old: pd.DataFrame) -> None:
    pd.testing.assert_frame_equal(new, old, check_exact=True)
    assert new["volume"].dtype == old["volume"].dtype
    np.testing.assert_array_equal(
        new["volume"].to_numpy().view("i8"), old["volume"].to_numpy().view("i8")
    )


@pytest.mark.parametrize("rule", list(TIMEFRAME_MAP.values()))
@pytest.mark.parametrize("volume", ["plain", "wide", "missing"])
def test_volume_bits_match_the_per_bucket_sum(rule: str, volume: str) -> None:
    for seed in range(3):
        df = _frame(seed, volume=volume)
        new = resample_with_origin(df, rule)
        assert len(new)
        _assert_same_bits(new, _reference(df, rule))


def test_a_grouped_sum_would_not_keep_the_bits() -> None:
    """Why the helper exists: these inputs do tell the two sums apart."""
    df = _frame(0)
    grouped = df.set_index("timestamp").resample("15min")["volume"].sum(min_count=1).dropna()
    assert (grouped.to_numpy() != resample_with_origin(df, "15min")["volume"].to_numpy()).any()


def test_all_missing_buckets_stay_missing() -> None:
    bars = resample_with_origin(_frame(1, volume="missing"), "1h")
    assert bars["volume"].isna().any()
    assert bars["volume"].notna().any()


@pytest.mark.parametrize("cells", [1, 7, 64])
def test_small_gather_blocks_change_nothing(monkeypatch, cells: int) -> None:
    df = _frame(2, rows=2000, volume="missing")
    whole = resample_with_origin(df, "15min")
    monkeypatch.setattr(resample_module, "_GATHER_CELLS", cells)
    _assert_same_bits(resample_with_origin(df, "15min"), whole)


def test_long_buckets_summed_directly_change_nothing(monkeypatch) -> None:
    df = _frame(9, volume="missing")
    whole = resample_with_origin(df, "1h")
    monkeypatch.setattr(resample_module, "_DIRECT_SUM_ROWS", 40)
    _assert_same_bits(resample_with_origin(df, "1h"), whole)


def test_unsorted_and_duplicate_timestamps() -> None:
    df = _frame(3)
    df = pd.concat([df, df.iloc[100:400]], ignore_index=True)
    df = df.sample(frac=1.0, random_state=0).reset_index(drop=True)
    _assert_same_bits(resample_with_origin(df, "5min"), _reference(df, "5min"))


def test_origin_and_zero_volume_flag() -> None:
    df = _frame(4)
    df.loc[:200, "volume"] = 0.0
    df["zero_volume_bar"] = df["volume"] <= 0
    new = resample_with_origin(df, "1h", origin="start")
    _assert_same_bits(new, _reference(df, "1h", origin="start"))
    assert new["zero_volume_bar"].any()
    assert not new["zero_volume_bar"].all()
    # The origin moves the buckets, so this case differs from the default one.
    assert new["timestamp"].iloc[0] != resample_with_origin(df, "1h")["timestamp"].iloc[0]


def test_missing_timestamp_rows_are_left_out() -> None:
    df = _frame(5, rows=500)
    df.loc[[3, 250], "timestamp"] = pd.NaT
    _assert_same_bits(resample_with_origin(df, "15min"), _reference(df, "15min"))


def test_one_row() -> None:
    df = _frame(6).iloc[:1]
    _assert_same_bits(resample_with_origin(df, "5min"), _reference(df, "5min"))


@pytest.mark.parametrize("dtype", ["int64", "Int64", "Float64", "float32", "object"])
def test_other_volume_dtypes_keep_value_and_dtype(dtype: str) -> None:
    df = _frame(7, rows=900)
    df["volume"] = df["volume"].round().astype(dtype)
    new = resample_with_origin(df, "15min")
    old = _reference(df, "15min")
    reference = (
        df.set_index("timestamp")
        .resample("15min", origin="start_day", label="left", closed="left")
        .agg({"open": "first", "volume": resample_module._sum_preserving_missing})
        .dropna(subset=["open"])["volume"]
    )
    assert new["volume"].dtype == reference.dtype
    assert new["volume"].tolist() == old["volume"].tolist() == reference.tolist()


def test_no_python_call_per_bar(monkeypatch) -> None:
    """The regression itself: float volumes must not go through the per-bucket call."""

    def _refuse(values):
        raise AssertionError("per-bucket volume call")

    monkeypatch.setattr(resample_module, "_sum_preserving_missing", _refuse)
    assert len(resample_with_origin(_frame(8), "5min"))
