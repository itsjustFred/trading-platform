"""Tests for the in-repo incremental Dukascopy dataset pipeline.

All fixtures are network-free: bi5 payloads are built in memory with the same
``>5if`` record layout Dukascopy serves, lzma-compressed, and a fake fetcher
writes them into the raw cache exactly like ``fetch.fetch_bi5_range`` would.
"""

from __future__ import annotations

import asyncio
import functools
import hashlib
import inspect
import json
import lzma
import os
import struct
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from data_tools.dukascopy import calendar as duk_calendar
from data_tools.dukascopy import convert, pipeline, upload, validate
from data_tools.dukascopy import fetch as fetch_mod
from data_tools.dukascopy.fetch import FetchStats
from shared import ohlcv_store

UTC = timezone.utc
FACTOR = 100000
PRICE = 1.10000


def _encode_bi5(records: list[tuple[int, int, int, int, int, float]]) -> bytes:
    """Build a compressed daily m1 candle payload.

    Record layout ``>5if`` = (seconds_into_day, open, close, low, high, volume)
    with prices as raw integer ticks (price * FACTOR).
    """
    buf = b"".join(struct.pack(">5if", *r) for r in records)
    return lzma.compress(buf)


def _minute_records(
    day: date, minutes: list[int], base: float = PRICE
) -> list[tuple[int, int, int, int, int, float]]:
    """One record per minute offset; deterministic OHLC around ``base``."""
    raw = round(base * FACTOR)
    out: list[tuple[int, int, int, int, int, float]] = []
    for m in minutes:
        o = raw + m
        c = raw + m + 1
        out.append((m * 60, o, c, o - 1, c + 1, 10.0 + m))
    return out


def _write_day(
    raw_dir: Path,
    duk: str,
    side: str,
    day: date,
    payload: bytes | None,
) -> None:
    path = raw_dir / duk / side / f"{day.year:04d}" / f"{day.month:02d}" / f"{day.day:02d}.bi5"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(payload if payload is not None else b"")


def _side_frame(day: date, minutes: list[int], *, ask: bool) -> pd.DataFrame:
    """Expected per-side M1 frame for the same synthetic records."""
    rows = []
    for m in minutes:
        ts = pd.Timestamp(datetime.combine(day, time.min, UTC)) + pd.Timedelta(minutes=m)
        o = (PRICE + (m + (1 if ask else 0)) / FACTOR)
        rows.append(
            {
                "timestamp": ts,
                "open": o,
                "high": o + 2 / FACTOR,
                "low": o - 1 / FACTOR,
                "close": o + 1 / FACTOR,
                "volume": 10.0 + m,
            }
        )
    df = pd.DataFrame(rows)
    df["timestamp"] = pd.to_datetime(df["timestamp"], utc=True)
    return df


class FakeFetcher:
    """Fetcher that materialises fixture days into the raw bi5 cache."""

    def __init__(self, days: dict[date, dict[str, bytes | None]]):
        # days[day][side] -> compressed payload or None (empty day file)
        self.days = days
        self.calls: list[tuple[str, date, date]] = []
        self.fail_urls: list[str] = []

    def __call__(self, raw_dir: Path, symbol: str, start: date, end: date) -> FetchStats:
        self.calls.append((symbol, start, end))
        st = FetchStats()
        day = start
        while day < end:
            payloads = self.days.get(day, {})
            for side in ("BID", "ASK"):
                if side not in payloads:
                    continue
                _write_day(raw_dir, symbol, side, day, payloads[side])
                if payloads[side]:
                    st.ok += 1
                else:
                    st.empty += 1
            day += timedelta(days=1)
        st.failed = list(self.fail_urls)
        return st


def _trading_minutes(day: date) -> list[int]:
    """FX-like session: 22:00-23:59 plus, for weekdays, 00:00-20:59."""
    minutes = list(range(22 * 60, 24 * 60))
    if day.weekday() < 5:
        minutes = list(range(0, 21 * 60)) + minutes
    return minutes


@functools.lru_cache(maxsize=None)
def _day_payloads(day: date) -> tuple[bytes, bytes]:
    """Compressed (BID, ASK) of one synthetic day; most tests use the same few days."""
    records = _minute_records(day, _trading_minutes(day))
    tick = FACTOR // 10
    ask = [(s, o + tick, c + tick, lw + tick, h + tick, v) for (s, o, c, lw, h, v) in records]
    return _encode_bi5(records), _encode_bi5(ask)


def _fixture_days(start: date, ndays: int, *, duk: str = "EURUSD") -> dict:
    """Synthetic two-sided fixture: ``ndays`` consecutive days from ``start``."""
    days: dict[date, dict[str, bytes | None]] = {}
    for i in range(ndays):
        day = start + timedelta(days=i)
        bid, ask = _day_payloads(day)
        days[day] = {"BID": bid, "ASK": ask}
    return days


def _expected_frames(days: dict[date, dict[str, bytes | None]]) -> dict[str, pd.DataFrame]:
    """Ground truth: decode every fixture day and build all TF frames."""
    bid_parts, ask_parts = [], []
    for day in sorted(days):
        payloads = days[day]
        for side, parts in (("BID", bid_parts), ("ASK", ask_parts)):
            raw = lzma.decompress(payloads[side]) if payloads[side] else b""
            parts.append(convert.decode_bi5_day(raw, day, FACTOR))
    bid = pd.concat(bid_parts, ignore_index=True)
    ask = pd.concat(ask_parts, ignore_index=True)
    return convert.frames_for(bid, ask)


def _read(root: Path, symbol: str, tf: str) -> pd.DataFrame:
    return pd.read_parquet(root / symbol / f"{symbol}_{tf}.parquet")


# ─── bi5 decode ──────────────────────────────────────────────────────────────


def test_decode_bi5_day_decodes_records_and_drops_flats():
    day = date(2026, 11, 20)
    records = _minute_records(day, [0, 1, 2])
    # A flat filler minute: volume 0 and O=H=L=C.
    flat_raw = round(PRICE * FACTOR)
    records.append((3 * 60, flat_raw, flat_raw, flat_raw, flat_raw, 0.0))
    df = convert.decode_bi5_day(lzma.decompress(_encode_bi5(records)), day, FACTOR)

    assert list(df.columns) == ["timestamp", "open", "high", "low", "close", "volume"]
    assert len(df) == 3  # flat minute dropped
    assert str(df["timestamp"].iloc[0]) == "2026-11-20 00:00:00+00:00"
    assert df["open"].iloc[0] == pytest.approx(PRICE + 0 / FACTOR, abs=1e-9)
    assert df["close"].iloc[0] == pytest.approx(PRICE + 1 / FACTOR, abs=1e-9)
    assert df["high"].iloc[0] == pytest.approx(PRICE + 2 / FACTOR, abs=1e-9)
    assert df["low"].iloc[0] == pytest.approx(PRICE - 1 / FACTOR, abs=1e-9)


def test_decode_bi5_day_rejects_truncated_payload():
    with pytest.raises(ValueError, match="truncated"):
        convert.decode_bi5_day(b"\x00" * 7, date(2026, 1, 1), FACTOR)


def test_decode_bi5_day_rejects_non_power_of_ten_factor():
    day = date(2026, 1, 5)
    raw = lzma.decompress(_encode_bi5([(0, 110000, 110000, 110000, 110000, 1.0)]))
    with pytest.raises(ValueError, match="power of ten"):
        convert.decode_bi5_day(raw, day, 3)


def test_decode_bi5_day_factor_one_keeps_integer_prices():
    day = date(2026, 1, 5)
    raw = lzma.decompress(_encode_bi5([(0, 12345, 12346, 12344, 12347, 1.0)]))
    df = convert.decode_bi5_day(raw, day, 1)
    assert df["open"].iloc[0] == 12345.0
    assert df["close"].iloc[0] == 12346.0


@pytest.mark.parametrize(
    "values",
    [
        ["2026-01-05 05:00", "2026-01-05 05:00"],
        pd.DatetimeIndex(["2026-01-05 05:00"] * 2),
        pd.DatetimeIndex(["2026-01-05 00:00"] * 2, tz="America/New_York"),
    ],
    ids=["text", "naive", "new-york"],
)
def test_utc_timestamps_returns_utc_whatever_the_column_held(values):
    out = convert.utc_timestamps(pd.Series(values))
    assert str(out.dt.tz) == "UTC"
    assert (out == pd.Timestamp("2026-01-05 05:00", tz="UTC")).all()


def test_entry_ts_normalizes_naive_strings_to_utc():
    ts = pipeline._entry_ts("2026-01-05 00:00:00")
    assert ts is not None
    assert str(ts.tz) == "UTC"
    assert ts == pd.Timestamp("2026-01-05", tz="UTC")


def test_parquet_footer_reports_zero_rows_for_empty_frame(tmp_path):
    path = tmp_path / "SYM_M1.parquet"
    pd.DataFrame({"timestamp": pd.to_datetime([], utc=True)}).to_parquet(path)
    assert pipeline._parquet_footer(path) == {"rows": 0}


def test_load_m1_side_rejects_inconsistent_ohlc(tmp_path):
    day = date(2026, 11, 20)
    # factor=1 keeps the raw ticks readable: high (10) is below close (11).
    _write_day(tmp_path, "SYM", "BID", day, _encode_bi5([(0, 10, 11, 9, 10, 1.0)]))
    with pytest.raises(ValueError, match="inconsistent OHLC"):
        convert.load_m1_side(tmp_path / "SYM" / "BID", 1)


def test_load_m1_side_rejects_duplicate_timestamps(tmp_path):
    day = date(2026, 11, 20)
    record = (0, 10, 11, 9, 12, 1.0)
    _write_day(tmp_path, "SYM", "BID", day, _encode_bi5([record, record]))
    with pytest.raises(ValueError, match="duplicate timestamps"):
        convert.load_m1_side(tmp_path / "SYM" / "BID", 1)


# ─── resampling ──────────────────────────────────────────────────────────────


def test_resample_m1_to_h1_d1_w1_boundaries():
    # Friday 2026-11-20 session plus Sunday 2026-11-22 evening (FX reopen).
    fri = date(2026, 11, 20)
    sun = date(2026, 11, 22)
    bid = pd.concat(
        [
            _side_frame(fri, [20 * 60, 21 * 60, 22 * 60, 23 * 60], ask=False),
            _side_frame(sun, [22 * 60, 23 * 60], ask=False),
        ],
        ignore_index=True,
    )
    ask = pd.concat(
        [
            _side_frame(fri, [20 * 60, 21 * 60, 22 * 60, 23 * 60], ask=True),
            _side_frame(sun, [22 * 60, 23 * 60], ask=True),
        ],
        ignore_index=True,
    )
    frames = convert.frames_for(bid, ask)

    h1 = frames["H1"]
    assert list(h1["timestamp"].dt.strftime("%Y-%m-%d %H:%M")) == [
        "2026-11-20 20:00",
        "2026-11-20 21:00",
        "2026-11-20 22:00",
        "2026-11-20 23:00",
        "2026-11-22 22:00",
        "2026-11-22 23:00",
    ]

    d1 = frames["D1"]
    # D1 bins are calendar days: Fri bars land on the 20th, Sun evening on the 22nd.
    assert list(d1["timestamp"].dt.strftime("%Y-%m-%d")) == ["2026-11-20", "2026-11-22"]

    w1 = frames["W1"]
    # W1 runs Sunday 00:00 -> next Sunday, labelled by the starting Sunday:
    # Friday's bars belong to the week starting 2026-11-15, Sunday evening's
    # bars open the week starting 2026-11-22.
    assert list(w1["timestamp"].dt.strftime("%Y-%m-%d")) == ["2026-11-15", "2026-11-22"]
    expected_vol = sum(10.0 + m for m in [20 * 60, 21 * 60, 22 * 60, 23 * 60])
    assert w1["bid_volume"].iloc[0] == pytest.approx(expected_vol)
    assert w1["bid_volume"].iloc[1] == pytest.approx(
        (10.0 + 22 * 60) + (10.0 + 23 * 60)
    )


def test_week_floor_sunday_alignment():
    assert str(convert.week_floor(pd.Timestamp("2026-11-25 13:45", tz="UTC"))) == (
        "2026-11-22 00:00:00+00:00"
    )
    assert str(convert.week_floor(pd.Timestamp("2026-11-22 00:00", tz="UTC"))) == (
        "2026-11-22 00:00:00+00:00"
    )
    assert str(convert.week_floor(pd.Timestamp("2026-11-21 23:59", tz="UTC"))) == (
        "2026-11-15 00:00:00+00:00"
    )


def test_combine_sides_sorts_minutes_present_on_one_side_only():
    """One-sided-only minutes must not leave the joined frame unsorted."""
    day = date(2026, 11, 20)
    # bid: 00:00 and 02:00; ask: 01:00 and 02:00 -> 00:00 bid-only, 01:00
    # ask-only; inputs deliberately out of order.
    bid = _side_frame(day, [120, 0], ask=False)
    ask = _side_frame(day, [60, 120], ask=True)
    out = convert.combine_sides(bid, ask)
    assert out["timestamp"].is_monotonic_increasing
    assert list(out["timestamp"].dt.strftime("%H:%M")) == ["00:00", "01:00", "02:00"]
    assert bool(out["bid_open"].isna().iloc[1])
    assert bool(out["ask_open"].isna().iloc[0])


def test_split_combined_m1_rejects_partial_side_nan():
    df = _valid_frame()
    df.loc[0, "bid_close"] = np.nan  # one missing bid column: partial side
    with pytest.raises(ValueError, match="partial-side"):
        convert.split_combined_m1(df)


def test_file_entry_handles_empty_frame():
    assert convert.file_entry(_valid_frame().iloc[0:0]) == {"rows": 0}


# ─── validation ──────────────────────────────────────────────────────────────


def _valid_frame() -> pd.DataFrame:
    ts = pd.to_datetime(["2026-11-20 00:00", "2026-11-20 00:01"], utc=True)
    row = {
        "bid_open": 1.0, "bid_high": 1.1, "bid_low": 0.9, "bid_close": 1.05, "bid_volume": 1.0,
        "ask_open": 1.01, "ask_high": 1.11, "ask_low": 0.91, "ask_close": 1.06, "ask_volume": 1.0,
    }
    return pd.DataFrame([{"timestamp": t, **row} for t in ts])


@pytest.mark.parametrize(
    "mutate, match",
    [
        (
            lambda df: df.assign(
                timestamp=pd.to_datetime(
                    ["2026-11-20 00:01", "2026-11-20 00:00"], utc=True
                )
            ),
            "increasing",
        ),
        (lambda df: df.iloc[[0, 0]].reset_index(drop=True), "increasing"),
        (lambda df: df.assign(bid_open=np.nan), "NaN"),
        (lambda df: df.assign(ask_open=0.5), "ask_open"),
        (lambda df: df.assign(bid_high=0.5), "inconsistent"),
        (lambda df: df.assign(ask_low=2.0), "inconsistent"),
        (lambda df: df.assign(bid_volume=-1.0), "negative volume"),
        (lambda df: df.assign(ask_volume=-0.5), "negative volume"),
        (
            lambda df: df.assign(timestamp=df["timestamp"].dt.tz_localize(None)),
            "tz-aware",
        ),
        (
            lambda df: df.assign(
                timestamp=df["timestamp"].dt.tz_convert("US/Eastern")
            ),
            "UTC",
        ),
    ],
)
def test_validate_frame_rejects_contract_violations(mutate, match):
    df = mutate(_valid_frame())
    with pytest.raises(validate.DatasetValidationError, match=match):
        validate.validate_frame(df, context="T")


def test_validate_frame_accepts_valid():
    validate.validate_frame(_valid_frame(), context="T")


# ─── market-closed calendar ──────────────────────────────────────────────────


def test_market_closed_good_friday_fx_vs_indices():
    day = duk_calendar.good_friday(2026)
    assert duk_calendar.market_closed("EURUSD", day, set()) is False
    assert duk_calendar.market_closed("SP500", day, set()) is True


def test_market_closed_year_end_weekdays():
    assert duk_calendar.market_closed("EURUSD", date(2026, 12, 24), set()) is True
    assert duk_calendar.market_closed("EURUSD", date(2026, 12, 31), set()) is True


def test_market_closed_easter_monday_only_for_listed_symbols():
    day = duk_calendar.easter_monday(2026)
    assert duk_calendar.market_closed("EURO50", day, set()) is True
    assert duk_calendar.market_closed("BRENT", day, set()) is True
    assert duk_calendar.market_closed("EURUSD", day, set()) is False
    assert duk_calendar.market_closed("SP500", day, set()) is False


def test_market_closed_recurring_weekday_holiday():
    # May 1 was a weekday holiday in the surrounding years; one unrelated bar
    # day keeps the recurrence window anchored before 2026.
    bar_days = {date(2018, 1, 2)}
    assert duk_calendar.market_closed("DAX", date(2026, 5, 1), bar_days) is True


def test_market_closed_recurrence_needs_minimum_occurrences():
    """A single empty past occurrence is not enough evidence of a holiday."""
    # Only 2025 history: May 1 2025 was empty, but that is one occurrence —
    # too few to call 2026-05-01 closed, so an empty day must fail the run.
    bar_days = {date(2025, 6, 2)}
    assert duk_calendar.market_closed("DAX", date(2026, 5, 1), bar_days) is False
    # With two more empty occurrences the recurrence rule kicks in.
    bar_days |= {date(2024, 6, 3), date(2023, 6, 5)}
    assert duk_calendar.market_closed("DAX", date(2026, 5, 1), bar_days) is True


def test_fx_sunday_is_open_even_without_sunday_history():
    """FX pairs have a structural Sunday session; no empirical check needed."""
    bar_days = {date(2026, 11, 16)}  # a Monday; no Sundays at all
    sunday = date(2026, 11, 22)
    assert sunday.weekday() == 6
    assert duk_calendar.market_closed("EURUSD", sunday, bar_days) is False
    # Non-FX symbols still use the empirical Sunday rule.
    assert duk_calendar.market_closed("SP500", sunday, bar_days) is True


def test_year_end_sunday_is_closed_for_fx():
    """Dec 25 2022 was a Sunday: year-end closure must beat the Sunday rule."""
    christmas_sunday = date(2022, 12, 25)
    assert christmas_sunday.weekday() == 6
    # Enough Sunday sessions in history that the empirical rule (and the FX
    # Sunday default) alone would call the day open.
    bar_days = {
        date(2022, 1, 2) + timedelta(weeks=i) for i in range(52)
    }
    bar_days.discard(christmas_sunday)
    assert duk_calendar.market_closed("EURUSD", christmas_sunday, bar_days) is True


# ─── incremental update ──────────────────────────────────────────────────────


def test_incremental_update_appends_without_duplicate_or_missing_bars(tmp_path):
    data = tmp_path / "data"
    root = ohlcv_store.source_dir(data, "dukascopy")
    raw = tmp_path / "raw"
    start = date(2026, 11, 16)  # Monday; 7 days covers a full Sunday-start week
    days1 = _fixture_days(start, 4)
    days2 = _fixture_days(start + timedelta(days=4), 3)

    fetcher = FakeFetcher({**days1, **days2})

    # First publish: explicit start so the window is small.
    rep1 = pipeline.update_dataset(
        data, symbols=["EURUSD"], start="2026-11-16", end="2026-11-20",
        raw_dir=raw, fetcher=fetcher,
    )
    assert rep1.ok and rep1.manifest_written
    # Second run: no start -> resumes from manifest last (2026-11-19 last day
    # fetched; its bars end 23:59). Fetcher now also serves 3 more days.
    rep2 = pipeline.update_dataset(
        data, symbols=["EURUSD"], end="2026-11-23",
        raw_dir=raw, fetcher=fetcher,
    )
    assert rep2.ok
    (sym,) = [s for s in rep2.symbols if s.symbol == "EURUSD"]
    assert sym.status == "updated"
    assert sym.new_m1_rows > 0

    m1 = _read(root, "EURUSD", "M1")
    assert not m1["timestamp"].duplicated().any()
    assert m1["timestamp"].is_monotonic_increasing

    # Seam: every stored day-1..3 timestamp is still present exactly once and
    # the tail matches the ground truth built from all seven days.
    expected = _expected_frames({**days1, **days2})
    pd.testing.assert_frame_equal(
        m1.reset_index(drop=True), expected["M1"].reset_index(drop=True),
        check_dtype=False,
    )
    for tf in convert.TIMEFRAMES:
        got = _read(root, "EURUSD", tf)
        pd.testing.assert_frame_equal(
            got.reset_index(drop=True), expected[tf].reset_index(drop=True),
            check_dtype=False,
        )

    manifest = json.loads((root / "manifest.json").read_text())
    entry = manifest["EURUSD"]
    assert entry["dukascopy_symbol"] == "EURUSD"
    assert entry["files"]["EURUSD_M1.parquet"]["rows"] == len(m1)
    assert entry["files"]["EURUSD_M1.parquet"]["last"] == str(m1["timestamp"].iloc[-1])
    assert pipeline.verify_manifest(data) == []


def test_incremental_update_is_idempotent_when_up_to_date(tmp_path):
    data = tmp_path / "data"
    root = ohlcv_store.source_dir(data, "dukascopy")
    raw = tmp_path / "raw"
    days = _fixture_days(date(2026, 11, 16), 3)
    fetcher = FakeFetcher(days)
    pipeline.update_dataset(
        data, symbols=["EURUSD"], start="2026-11-16", end="2026-11-19",
        raw_dir=raw, fetcher=fetcher,
    )
    before = {p: p.read_bytes() for p in (root / "EURUSD").glob("*.parquet")}
    rep = pipeline.update_dataset(
        data, symbols=["EURUSD"], end="2026-11-19",
        raw_dir=raw, fetcher=fetcher,
    )
    (sym,) = rep.symbols
    # Window collapses (last bar day == fetch end - nothing new) or refetches
    # identical data -> up-to-date, files untouched.
    assert sym.status in {"up-to-date"}
    after = {p: p.read_bytes() for p in (root / "EURUSD").glob("*.parquet")}
    assert before == after


def test_refetched_day_wins_over_stored_m1_on_timestamp_ties(tmp_path):
    data = tmp_path / "data"
    root = ohlcv_store.source_dir(data, "dukascopy")
    raw = tmp_path / "raw"
    day = date(2026, 11, 16)
    minutes = _trading_minutes(day)

    def payloads(base: float) -> dict[str, bytes]:
        bid_records = _minute_records(day, minutes, base=base)
        ask_records = [
            (s, o + FACTOR // 10, c + FACTOR // 10, low + FACTOR // 10, high + FACTOR // 10, v)
            for s, o, c, low, high, v in bid_records
        ]
        return {"BID": _encode_bi5(bid_records), "ASK": _encode_bi5(ask_records)}

    days = {day: payloads(1.10)}
    fetcher = FakeFetcher(days)
    pipeline.update_dataset(
        data, symbols=["EURUSD"], start="2026-11-16", end="2026-11-17",
        raw_dir=raw, fetcher=fetcher,
    )
    days[day] = payloads(1.11)
    rep = pipeline.update_dataset(
        data, symbols=["EURUSD"], end="2026-11-17", raw_dir=raw, fetcher=fetcher,
    )
    assert rep.ok
    m1 = _read(root, "EURUSD", "M1")
    ts = pd.Timestamp("2026-11-16 00:00", tz="UTC")
    assert m1.loc[m1["timestamp"] == ts, "bid_open"].iloc[0] == pytest.approx(1.11)


def test_failed_validation_publishes_nothing(tmp_path):
    data = tmp_path / "data"
    root = ohlcv_store.source_dir(data, "dukascopy")
    raw = tmp_path / "raw"
    days = _fixture_days(date(2026, 11, 16), 2)
    # Corrupt the ASK side of the second day: ask below bid.
    bad = dict(days[date(2026, 11, 17)])
    minutes = _trading_minutes(date(2026, 11, 17))
    bad["ASK"] = _encode_bi5(
        [
            (s, o - 2 * FACTOR, c - 2 * FACTOR, lw - 2 * FACTOR, h - 2 * FACTOR, v)
            for (s, o, c, lw, h, v) in _minute_records(date(2026, 11, 17), minutes)
        ]
    )
    days[date(2026, 11, 17)] = bad

    fetcher = FakeFetcher(days)
    with pytest.raises(pipeline.IncompleteFetchError):
        pipeline.update_dataset(
            data, symbols=["EURUSD"], start="2026-11-16", end="2026-11-18",
            raw_dir=raw, fetcher=fetcher,
        )
    # Nothing published: no symbol dir files, no manifest.
    assert not (root / "manifest.json").exists()
    leftovers = list(root.rglob("*.parquet"))
    assert leftovers == []
    # Staged temps are cleaned up too.
    assert list(root.rglob("*.tmp")) == []


def test_tmp_sibling_name_carries_owner_pid(tmp_path):
    """``_tmp_owner_pid`` must keep recognising temps ``_tmp_sibling``
    creates; a naming change that breaks the contract would let
    ``_clean_stale_tmps`` delete a concurrent run's live temps (#488)."""
    final = tmp_path / "EURUSD" / "EURUSD_M1.parquet"
    final.parent.mkdir(parents=True)
    tmp = pipeline._tmp_sibling(final, final.name + ".")
    try:
        assert pipeline._tmp_owner_pid(tmp) == os.getpid()
    finally:
        tmp.unlink(missing_ok=True)


def test_tmp_sibling_uses_the_shared_store_naming(tmp_path):
    """``_tmp_sibling`` must name temps via ``ohlcv_store.temp_sibling`` so
    the store and the pipeline share ONE publish-temp contract — a private
    naming scheme is how orphan cleanup and the store's sweeps silently
    diverge (#488 pre-mortem)."""
    final = tmp_path / "EURUSD" / "EURUSD_M1.parquet"
    final.parent.mkdir(parents=True)
    tmp = pipeline._tmp_sibling(final, final.name + ".")
    try:
        assert tmp.name == ohlcv_store.temp_sibling(final).name
        assert tmp.name.startswith(".")
    finally:
        tmp.unlink(missing_ok=True)


def test_tmp_owner_pid_recognises_store_temp_names():
    """``_TMP_PID_RE`` must extract the owner pid from the temp names
    ``ohlcv_store`` actually writes, not just the pipeline's own — the
    import-time assert and this test pin the shared naming contract so a
    rename on either side cannot silently orphan live temps (#488)."""
    pid = os.getpid()
    for name in (
        f".EURUSD_M1.parquet.{pid}.tmp",  # ohlcv_store.write_frame
        f".manifest.json.{pid}.tmp",  # ohlcv_store.write_manifest
    ):
        assert pipeline._tmp_owner_pid(Path(name)) == pid


def test_clean_stale_tmps_sweeps_dotfile_store_temps(tmp_path):
    """``ohlcv_store`` names temps ``.<name>.<pid>.tmp`` — a leading dot.
    ``_clean_stale_tmps`` must still match them or every orphaned store
    temp accumulates forever (#488)."""
    src = tmp_path / "dukascopy"
    sym_dir = src / "EURUSD"
    sym_dir.mkdir(parents=True)
    store_tmp = sym_dir / ".EURUSD_M1.parquet.999999.deadbeef.tmp"
    store_tmp.write_text("dead")
    pipeline_tmp = sym_dir / f".EURUSD_M1.parquet.{os.getpid()}.abc.tmp"
    pipeline_tmp.write_text("live")

    removed = pipeline._clean_stale_tmps(src)

    assert removed == 1
    assert not store_tmp.exists()
    assert pipeline_tmp.exists()


def test_clean_stale_tmps_keeps_live_owner_temps(tmp_path):
    """Stale-temp cleanup must not delete a concurrent run's in-flight
    temps: names embed the owner pid and live pids are skipped (#488)."""
    src = tmp_path / "dukascopy"
    sym_dir = src / "EURUSD"
    sym_dir.mkdir(parents=True)
    live = sym_dir / f"EURUSD_M1.parquet.{os.getpid()}.abc123.tmp"
    live.write_text("live")
    dead = sym_dir / "EURUSD_M1.parquet.999999.deadbeef.tmp"
    dead.write_text("dead")
    manifest_live = src / f".manifest.json.{os.getpid()}.tmp"
    manifest_live.write_text("live")

    removed = pipeline._clean_stale_tmps(src)

    assert removed == 1
    assert live.exists()
    assert manifest_live.exists()
    assert not dead.exists()


def test_incomplete_fetch_publishes_nothing(tmp_path):
    data = tmp_path / "data"
    root = ohlcv_store.source_dir(data, "dukascopy")
    raw = tmp_path / "raw"
    days = _fixture_days(date(2026, 11, 16), 2)
    fetcher = FakeFetcher(days)
    fetcher.fail_urls = ["http://datafeed.dukascopy.com/datafeed/EURUSD/x"]
    with pytest.raises(pipeline.IncompleteFetchError, match="failed"):
        pipeline.update_dataset(
            data, symbols=["EURUSD"], start="2026-11-16", end="2026-11-18",
            raw_dir=raw, fetcher=fetcher,
        )
    assert not (root / "manifest.json").exists()


def test_missing_day_files_are_recorded_in_manifest(tmp_path):
    data = tmp_path / "data"
    root = ohlcv_store.source_dir(data, "dukascopy")
    raw = tmp_path / "raw"
    # Fri 20 .. Sun 22; Saturday has no data (market closed): empty files, no
    # bars, so the two-sided join never sees a NaN and no gap is raised.
    days = _fixture_days(date(2026, 11, 20), 3)
    sat = date(2026, 11, 21)
    days[sat] = {"BID": None, "ASK": None}
    fetcher = FakeFetcher(days)
    rep = pipeline.update_dataset(
        data, symbols=["EURUSD"], start="2026-11-20", end="2026-11-23",
        raw_dir=raw, fetcher=fetcher,
    )
    assert rep.ok
    manifest = json.loads((root / "manifest.json").read_text())
    assert manifest["EURUSD"]["missing_days_ask"] == [sat.isoformat()]
    assert manifest["EURUSD"]["missing_days_bid"] == [sat.isoformat()]


# ─── R2 upload ───────────────────────────────────────────────────────────────


class FakeR2:
    """In-memory R2: stores size + MD5 ETag per key like a single-part PUT."""

    def __init__(self):
        self.puts: list[str] = []
        self.heads: list[str] = []
        self.sizes: dict[str, int] = {}
        self.etags: dict[str, str] = {}

    def put_file(self, local_path: Path, key: str) -> int:
        self.puts.append(key)
        data = local_path.read_bytes()
        self.sizes[key] = len(data)
        self.etags[key] = hashlib.md5(data, usedforsecurity=False).hexdigest()
        return self.sizes[key]

    def head(self, key: str) -> tuple[int | None, str | None]:
        self.heads.append(key)
        if key not in self.sizes:
            return None, None
        return self.sizes[key], self.etags.get(key)


def _make_dataset(root: Path) -> list[str]:
    sym = root / "EURUSD"
    sym.mkdir(parents=True)
    frame = _valid_frame()
    frame.to_parquet(sym / "EURUSD_M1.parquet", index=False)
    (root / "manifest.json").write_text(
        json.dumps(
            {
                "EURUSD": {
                    "asset_class": "forex",
                    "files": {"EURUSD_M1.parquet": {"rows": len(frame)}},
                }
            }
        )
    )
    return ["EURUSD/EURUSD_M1.parquet", "manifest.json"]


def test_upload_orders_manifest_last_and_verifies_sizes(tmp_path):
    root = tmp_path / "ds"
    _make_dataset(root)
    client = FakeR2()
    uploaded = upload.upload_dataset(root, client=client)
    assert client.puts == ["dukascopy/EURUSD/EURUSD_M1.parquet", "dukascopy/manifest.json"]
    assert client.heads == [
        "dukascopy/EURUSD/EURUSD_M1.parquet",
        "dukascopy/EURUSD/EURUSD_M1.parquet",
        "dukascopy/manifest.json",
    ]
    assert uploaded == ["dukascopy/EURUSD/EURUSD_M1.parquet", "dukascopy/manifest.json"]


def test_upload_size_mismatch_raises(tmp_path):
    root = tmp_path / "ds"
    _make_dataset(root)

    class BadHead(FakeR2):
        def head(self, key):
            return 1, None

    with pytest.raises(RuntimeError, match="size mismatch"):
        upload.upload_dataset(root, client=BadHead())


def test_r2_config_requires_env():
    with pytest.raises(RuntimeError, match="R2_ENDPOINT"):
        upload.r2_config_from_env({})
    cfg = upload.r2_config_from_env(
        {
            "R2_ENDPOINT": "https://acct.r2.cloudflarestorage.com",
            "R2_ACCESS_KEY_ID": "k",
            "R2_SECRET_ACCESS_KEY": "s",
            "R2_BUCKET": "tp-ohlcv",
        }
    )
    assert cfg["bucket"] == "tp-ohlcv" and cfg["region"] == "auto"


# ─── review fixes: one-sided minutes, manifest metadata, gaps, repair ────────


def _one_sided_frame() -> pd.DataFrame:
    """Two rows: one normal, one where the whole ask side is NaN."""
    df = _valid_frame()
    extra = df.iloc[[0]].copy()
    for c in ("ask_open", "ask_high", "ask_low", "ask_close", "ask_volume"):
        extra[c] = np.nan
    extra["timestamp"] = pd.Timestamp("2026-11-20 00:02", tz="UTC")
    return pd.concat([df, extra], ignore_index=True)


def test_validate_frame_allows_one_sided_rows_and_counts_them():
    count = validate.validate_frame(_one_sided_frame(), context="T")
    assert count == 1


def test_validate_frame_rejects_partial_and_double_sided_nan():
    df = _one_sided_frame()
    # Partial NaN on the ask side (only open missing) must still fail.
    partial = df.copy()
    partial.loc[partial["ask_high"].isna(), "ask_open"] = 1.01
    with pytest.raises(validate.DatasetValidationError, match="NaN"):
        validate.validate_frame(partial, context="T")
    # A row with both sides fully NaN must fail.
    both = df.copy()
    both.loc[
        both["ask_high"].isna(),
        [f"bid_{c}" for c in ("open", "high", "low", "close", "volume")],
    ] = np.nan
    with pytest.raises(validate.DatasetValidationError, match="NaN"):
        validate.validate_frame(both, context="T")


def test_incremental_update_tolerates_one_sided_minutes(tmp_path):
    """SP500-style fixture: a minute where only one side traded must publish."""
    data = tmp_path / "data"
    root = ohlcv_store.source_dir(data, "dukascopy")
    raw = tmp_path / "raw"
    day = date(2026, 11, 16)
    minutes = _trading_minutes(day)
    # Bid has minute 60; ask does not -> one-sided minute in the combined M1.
    ask_minutes = [m for m in minutes if m != 60]
    days = {
        day: {
            "BID": _encode_bi5(_minute_records(day, minutes)),
            "ASK": _encode_bi5(
                [
                    (s, o + FACTOR // 10, c + FACTOR // 10, lw + FACTOR // 10, h + FACTOR // 10, v)
                    for (s, o, c, lw, h, v) in _minute_records(day, ask_minutes)
                ]
            ),
        }
    }
    rep = pipeline.update_dataset(
        data, symbols=["EURUSD"], start="2026-11-16", end="2026-11-17",
        raw_dir=raw, fetcher=FakeFetcher(days),
    )
    assert rep.ok
    (sym,) = rep.symbols
    assert sym.one_sided_rows["M1"] == 1
    m1 = _read(root, "EURUSD", "M1")
    row = m1.loc[m1["timestamp"] == pd.Timestamp("2026-11-16 01:00", tz="UTC")]
    assert len(row) == 1 and bool(row["bid_open"].notna().iloc[0])
    assert bool(row["ask_open"].isna().iloc[0])


def test_manifest_entries_carry_asset_class_region_source_symbol(tmp_path):
    data = tmp_path / "data"
    root = ohlcv_store.source_dir(data, "dukascopy")
    raw = tmp_path / "raw"
    # Pre-seed a manifest entry for a symbol that will NOT be updated.
    (root / "GBPUSD").mkdir(parents=True)
    (root / "manifest.json").write_text(
        json.dumps(
            {"GBPUSD": {"dukascopy_symbol": "GBPUSD", "decimal_factor": 100000, "files": {}}}
        )
    )
    days = _fixture_days(date(2026, 11, 16), 2)
    pipeline.update_dataset(
        data, symbols=["EURUSD"], start="2026-11-16", end="2026-11-18",
        raw_dir=raw, fetcher=FakeFetcher(days),
    )
    manifest = json.loads((root / "manifest.json").read_text())
    eur = manifest["EURUSD"]
    assert eur["asset_class"] == "forex"
    assert eur["region"] == ""
    assert eur["source_symbol"] == "EURUSD"
    gbp = manifest["GBPUSD"]
    assert gbp["asset_class"] == "forex"
    assert gbp["region"] == ""
    assert gbp["source_symbol"] == "GBPUSD"


def test_every_canonical_symbol_has_a_store_asset_class():
    """The store's dukascopy fallback must classify every pipeline symbol."""
    for symbol in convert.CANONICAL_SYMBOLS:
        assert pipeline.asset_class_for(symbol), symbol


def test_every_canonical_symbol_resolves_through_canonical_symbol():
    """Each published canonical name must round-trip through the request-side
    resolver, so the API never 400s a symbol the pipeline serves (#488)."""
    for symbol in convert.CANONICAL_SYMBOLS:
        assert convert.canonical_symbol(symbol) == symbol


def test_canonical_names_map_to_unique_instrument_codes():
    """``instruments.resolve`` picks the first code for a canonical name, so each
    canonical name must be served by exactly one Dukascopy instrument code —
    otherwise a second spelling with a different price factor would silently
    rescale bars."""
    names = [name for name, _factor in convert.INSTRUMENTS.values()]
    assert len(names) == len(set(names))
    for name in names:
        assert pipeline.instruments.resolve(name) is not None


def test_exclusive_end_for_inclusive_bounds():
    assert pipeline.exclusive_end_for_inclusive(None) is None
    assert pipeline.exclusive_end_for_inclusive("") is None
    assert pipeline.exclusive_end_for_inclusive("   ") is None
    assert pipeline.exclusive_end_for_inclusive("2026-01-02") == "2026-01-03"


def test_parse_date_normalizes_datetime_inputs():
    """datetime is a date subclass; callers only ever mean the day (#488)."""
    assert pipeline._parse_date(
        datetime(2026, 1, 2, 13, 45, tzinfo=timezone.utc)
    ) == date(2026, 1, 2)
    assert pipeline._parse_date("2026-01-02T13:45:00") == date(2026, 1, 2)
    assert pipeline.exclusive_end_for_inclusive(
        datetime(2026, 1, 2, 13, 45, tzinfo=timezone.utc)
    ) == "2026-01-03"
    # Aware datetimes resolve to the UTC day, not the wall-clock day (#488).
    assert pipeline._parse_date(
        "2026-01-02T23:30:00+02:00"
    ) == date(2026, 1, 2)
    assert pipeline._parse_date(
        "2026-01-03T00:30:00+02:00"
    ) == date(2026, 1, 2)


def test_index_symbol_gets_indices_asset_class(tmp_path):
    data = tmp_path / "data"
    root = ohlcv_store.source_dir(data, "dukascopy")
    raw = tmp_path / "raw"
    days = _fixture_days(date(2026, 11, 16), 1, duk="USA500IDXUSD")
    # Fixture prices are FX-scale; SP500 factor is 1000 so prices will be huge
    # but still valid OHLC — validation only checks internal consistency.
    pipeline.update_dataset(
        data, symbols=["SP500"], start="2026-11-16", end="2026-11-17",
        raw_dir=raw, fetcher=FakeFetcher(days),
    )
    manifest = json.loads((root / "manifest.json").read_text())
    assert manifest["SP500"]["asset_class"] == "indices"
    assert manifest["SP500"]["dukascopy_symbol"] == "USA500IDXUSD"
    assert manifest["SP500"]["source_symbol"] == "USA500IDXUSD"


def test_weekday_gap_fails_the_run(tmp_path):
    """An empty both-sides day on an open weekday must fail and publish nothing."""
    data = tmp_path / "data"
    root = ohlcv_store.source_dir(data, "dukascopy")
    raw = tmp_path / "raw"
    start = date(2026, 11, 16)  # Monday
    days = _fixture_days(start, 7)  # Mon 16 .. Sun 22
    # Thursday 2026-11-19: market open, but Dukascopy returns nothing.
    days[date(2026, 11, 19)] = {"BID": None, "ASK": None}
    fetcher = FakeFetcher(days)
    with pytest.raises(pipeline.IncompleteFetchError, match="gap"):
        pipeline.update_dataset(
            data, symbols=["EURUSD"], start="2026-11-16", end="2026-11-23",
            raw_dir=raw, fetcher=fetcher,
        )
    assert not (root / "manifest.json").exists()


def test_saturday_gap_is_accepted_and_recorded(tmp_path):
    data = tmp_path / "data"
    root = ohlcv_store.source_dir(data, "dukascopy")
    raw = tmp_path / "raw"
    start = date(2026, 11, 16)
    days = _fixture_days(start, 7)
    sat = date(2026, 11, 21)
    days[sat] = {"BID": None, "ASK": None}
    rep = pipeline.update_dataset(
        data, symbols=["EURUSD"], start="2026-11-16", end="2026-11-23",
        raw_dir=raw, fetcher=FakeFetcher(days),
    )
    assert rep.ok
    manifest = json.loads((root / "manifest.json").read_text())
    assert manifest["EURUSD"]["missing_days_bid"] == [sat.isoformat()]
    assert manifest["EURUSD"]["missing_days_ask"] == [sat.isoformat()]


def test_one_sided_day_fails_when_market_open(tmp_path):
    """BID has bars, ASK file empty on a weekday -> not a silent one-sided day."""
    data = tmp_path / "data"
    root = ohlcv_store.source_dir(data, "dukascopy")
    raw = tmp_path / "raw"
    start = date(2026, 11, 16)
    days = _fixture_days(start, 2)
    tue = date(2026, 11, 17)
    days[tue] = {"BID": days[tue]["BID"], "ASK": None}
    with pytest.raises(pipeline.IncompleteFetchError, match="one-sided"):
        pipeline.update_dataset(
            data, symbols=["EURUSD"], start="2026-11-16", end="2026-11-18",
            raw_dir=raw, fetcher=FakeFetcher(days),
        )
    assert not (root / "manifest.json").exists()


def test_late_arriving_day_is_picked_up_on_next_run(tmp_path):
    """A 0-byte cached day inside the fetch window is refetched, not final."""
    data = tmp_path / "data"
    root = ohlcv_store.source_dir(data, "dukascopy")
    raw = tmp_path / "raw"
    # Friday+Saturday window inside the served range: the pipeline refuses
    # starts beyond the last complete UTC day (#488), so the dates are
    # derived from it, not hardcoded. Saturday is always market-closed, so
    # an empty Saturday is acceptable; Friday keeps the last published bar
    # so the next run's ``[last_day, end)`` window still covers Saturday.
    last_complete = pipeline.last_complete_utc_day()
    sat = last_complete - timedelta(days=(last_complete.weekday() - 5) % 7)
    fri = sat - timedelta(days=1)
    end_exclusive = sat + timedelta(days=1)  # Sunday, exclusive
    days = _fixture_days(fri, 2)  # Friday .. Saturday
    days[sat] = {"BID": None, "ASK": None}
    fetcher = FakeFetcher(days)
    rep1 = pipeline.update_dataset(
        data, symbols=["EURUSD"], start=fri.isoformat(),
        end=end_exclusive.isoformat(),
        raw_dir=raw, fetcher=fetcher,
    )
    assert rep1.ok
    # Dukascopy publishes Saturday bars late (or the feed recovers): the next
    # run's window still covers the cached 0-byte day and must overwrite it.
    late = _fixture_days(sat, 1)[sat]
    days[sat] = late
    rep2 = pipeline.update_dataset(
        data, symbols=["EURUSD"], end=end_exclusive.isoformat(),
        raw_dir=raw, fetcher=fetcher,
    )
    assert rep2.ok
    m1 = _read(root, "EURUSD", "M1")
    sat_bars = m1.loc[m1["timestamp"].dt.date == sat]
    assert len(sat_bars) > 0


def test_missing_m1_file_fails_and_only_full_rebuilds(tmp_path, monkeypatch):
    data = tmp_path / "data"
    root = ohlcv_store.source_dir(data, "dukascopy")
    raw = tmp_path / "raw"
    monkeypatch.setattr(pipeline, "DATASET_START", date(2026, 11, 16))
    days = _fixture_days(date(2026, 11, 16), 3)
    fetcher = FakeFetcher(days)
    pipeline.update_dataset(
        data, symbols=["EURUSD"], start="2026-11-16", end="2026-11-19",
        raw_dir=raw, fetcher=fetcher,
    )
    (root / "EURUSD" / "EURUSD_M1.parquet").unlink()
    # Incremental run must refuse: rebuilding history from a 1-day window
    # would silently truncate the dataset.
    with pytest.raises(pipeline.IncompleteFetchError, match="M1"):
        pipeline.update_dataset(
            data, symbols=["EURUSD"], end="2026-11-19",
            raw_dir=raw, fetcher=fetcher,
        )
    # --full rebuilds from scratch and restores a consistent dataset.
    rep = pipeline.update_dataset(
        data, symbols=["EURUSD"], full=True, end="2026-11-19",
        raw_dir=raw, fetcher=fetcher,
    )
    assert rep.ok
    assert pipeline.verify_manifest(data) == []


def test_full_ignores_stored_m1_and_refuses_shrinking_coverage(tmp_path, monkeypatch):
    data = tmp_path / "data"
    root = ohlcv_store.source_dir(data, "dukascopy")
    raw = tmp_path / "raw"
    monkeypatch.setattr(pipeline, "DATASET_START", date(2026, 11, 16))
    days = _fixture_days(date(2026, 11, 16), 3)
    fetcher = FakeFetcher(days)
    pipeline.update_dataset(
        data, symbols=["EURUSD"], start="2026-11-16", end="2026-11-19",
        raw_dir=raw, fetcher=fetcher,
    )
    # Poison the stored M1 with an extra stale row and a matching manifest lie
    # about the row count (first/last stay truthful so the --full span guard
    # still sees the published coverage).
    m1_path = root / "EURUSD" / "EURUSD_M1.parquet"
    m1 = pd.read_parquet(m1_path)
    stale = m1.iloc[[0]].copy()
    stale["timestamp"] = pd.Timestamp("2015-06-01", tz="UTC")
    poisoned = pd.concat([stale, m1], ignore_index=True)
    poisoned.to_parquet(m1_path, index=False)
    manifest = json.loads((root / "manifest.json").read_text())
    manifest["EURUSD"]["files"]["EURUSD_M1.parquet"]["rows"] = len(poisoned)
    (root / "manifest.json").write_text(json.dumps(manifest))
    fetcher.calls.clear()
    rep = pipeline.update_dataset(
        data, symbols=["EURUSD"], full=True, end="2026-11-19",
        raw_dir=raw, fetcher=fetcher,
    )
    assert rep.ok
    # Full rebuild started at DATASET_START and ignored the poisoned stored M1.
    assert fetcher.calls[0][1] == date(2026, 11, 16)
    m1 = _read(root, "EURUSD", "M1")
    assert "2015-06-01" not in set(m1["timestamp"].dt.strftime("%Y-%m-%d"))
    assert pipeline.verify_manifest(data) == []


def test_full_refuses_rebuild_that_shrinks_the_published_span(tmp_path, monkeypatch):
    data = tmp_path / "data"
    root = ohlcv_store.source_dir(data, "dukascopy")
    raw = tmp_path / "raw"
    monkeypatch.setattr(pipeline, "DATASET_START", date(2026, 11, 16))
    days = _fixture_days(date(2026, 11, 16), 3)
    fetcher = FakeFetcher(days)
    pipeline.update_dataset(
        data, symbols=["EURUSD"], start="2026-11-16", end="2026-11-19",
        raw_dir=raw, fetcher=fetcher,
    )
    # The manifest claims data through next week; the rebuild cannot cover it.
    manifest = json.loads((root / "manifest.json").read_text())
    manifest["EURUSD"]["files"]["EURUSD_M1.parquet"]["last"] = (
        "2026-11-25 00:00:00+00:00"
    )
    (root / "manifest.json").write_text(json.dumps(manifest))
    with pytest.raises(pipeline.IncompleteFetchError, match="span"):
        pipeline.update_dataset(
            data, symbols=["EURUSD"], full=True, end="2026-11-19",
            raw_dir=raw, fetcher=fetcher,
        )


def test_full_refuses_rebuild_below_coverage_floor(tmp_path, monkeypatch):
    data = tmp_path / "data"
    root = ohlcv_store.source_dir(data, "dukascopy")
    raw = tmp_path / "raw"
    monkeypatch.setattr(pipeline, "DATASET_START", date(2026, 11, 16))
    days = _fixture_days(date(2026, 11, 16), 3)
    fetcher = FakeFetcher(days)
    pipeline.update_dataset(
        data, symbols=["EURUSD"], start="2026-11-16", end="2026-11-19",
        raw_dir=raw, fetcher=fetcher,
    )
    m1 = _read(root, "EURUSD", "M1")
    manifest = json.loads((root / "manifest.json").read_text())
    # 1.5x rows puts the correct 0.9 floor above the rebuild while a 0.5 floor
    # would still pass, so this pins both the guard and FULL_MIN_ROW_RATIO.
    manifest["EURUSD"]["files"]["EURUSD_M1.parquet"]["rows"] = int(len(m1) * 1.5)
    (root / "manifest.json").write_text(json.dumps(manifest))
    with pytest.raises(pipeline.IncompleteFetchError, match="coverage floor"):
        pipeline.update_dataset(
            data, symbols=["EURUSD"], full=True, start="2026-11-16",
            end="2026-11-19", raw_dir=raw, fetcher=fetcher,
        )


def test_start_after_manifest_last_extends_fetch_over_gap(tmp_path):
    """``start`` after the last published bar no longer fails the run: the
    candle fetch extends back to the stored end so the gap is covered
    (#488 review)."""
    data = tmp_path / "data"
    raw = tmp_path / "raw"
    days = _fixture_days(date(2026, 11, 16), 5)
    fetcher = FakeFetcher(days)
    pipeline.update_dataset(
        data, symbols=["EURUSD"], start="2026-11-16", end="2026-11-19",
        raw_dir=raw, fetcher=fetcher,
    )
    logs: list[str] = []
    rep = pipeline.update_dataset(
        data, symbols=["EURUSD"], start="2026-11-20", end="2026-11-22",
        raw_dir=raw, fetcher=fetcher, log=logs.append,
    )
    assert rep.ok
    assert any("extending the fetch back" in line for line in logs), logs
    assert fetcher.calls[-1] == ("EURUSD", date(2026, 11, 18), date(2026, 11, 22))


def test_stale_higher_tf_is_repaired_on_rerun(tmp_path):
    """Stored higher TFs drifted behind the manifest: rerun rebuilds them."""
    data = tmp_path / "data"
    root = ohlcv_store.source_dir(data, "dukascopy")
    raw = tmp_path / "raw"
    days = _fixture_days(date(2026, 11, 16), 3)
    fetcher = FakeFetcher(days)
    pipeline.update_dataset(
        data, symbols=["EURUSD"], start="2026-11-16", end="2026-11-19",
        raw_dir=raw, fetcher=fetcher,
    )
    # Simulate the crash: H1 on disk is an older, shorter file while the
    # manifest still describes the full one.
    h1_path = root / "EURUSD" / "EURUSD_H1.parquet"
    h1 = pd.read_parquet(h1_path)
    h1.iloc[:-3].to_parquet(h1_path, index=False)
    rep = pipeline.update_dataset(
        data, symbols=["EURUSD"], end="2026-11-19",
        raw_dir=raw, fetcher=fetcher,
    )
    assert rep.ok
    assert pipeline.verify_manifest(data) == []
    fixed = pd.read_parquet(h1_path)
    assert len(fixed) == len(h1)


def test_crash_after_m1_rename_is_repaired_without_full(tmp_path, monkeypatch):
    """Crash after the M1 rename but before the manifest write must self-repair.

    The publish loop renames M1 first and writes ``manifest.json`` last, so an
    interrupted run leaves a stored M1 that is newer than the manifest. The
    next run must adopt that M1 (it validates and strictly extends the
    manifest span), rebuild the higher TFs and fix the manifest entry —
    not demand ``--full``.
    """
    import os

    data = tmp_path / "data"
    root = ohlcv_store.source_dir(data, "dukascopy")
    raw = tmp_path / "raw"
    days1 = _fixture_days(date(2026, 11, 16), 3)  # Mon 16 .. Wed 18
    days2 = _fixture_days(date(2026, 11, 19), 3)  # Thu 19 .. Sat 21
    fetcher = FakeFetcher({**days1, **days2})
    pipeline.update_dataset(
        data, symbols=["EURUSD"], start="2026-11-16", end="2026-11-19",
        raw_dir=raw, fetcher=fetcher,
    )

    # Crash mid-publish: M1 (and M5/M15, staged before H1) are renamed, H1
    # onwards and the manifest are not.
    real_replace = os.replace
    crash = {"armed": True}

    def flaky_replace(src, dst, *args, **kwargs):
        if crash["armed"] and Path(dst).name == "EURUSD_H1.parquet":
            raise OSError("simulated crash mid-publish")
        return real_replace(src, dst, *args, **kwargs)

    monkeypatch.setattr(os, "replace", flaky_replace)
    with pytest.raises(OSError, match="simulated crash"):
        pipeline.update_dataset(
            data, symbols=["EURUSD"], end="2026-11-22",
            raw_dir=raw, fetcher=fetcher,
        )
    crash["armed"] = False

    # The stored M1 is newer than the manifest; the rerun must repair, not fail.
    rep = pipeline.update_dataset(
        data, symbols=["EURUSD"], end="2026-11-22",
        raw_dir=raw, fetcher=fetcher,
    )
    assert rep.ok
    assert pipeline.verify_manifest(data) == []

    manifest = json.loads((root / "manifest.json").read_text())
    m1 = _read(root, "EURUSD", "M1")
    entry = manifest["EURUSD"]["files"]["EURUSD_M1.parquet"]
    assert entry["rows"] == len(m1)
    assert entry["last"] == str(m1["timestamp"].iloc[-1])

    expected = _expected_frames({**days1, **days2})
    for tf in convert.TIMEFRAMES:
        pd.testing.assert_frame_equal(
            _read(root, "EURUSD", tf).reset_index(drop=True),
            expected[tf].reset_index(drop=True),
            check_dtype=False,
        )


def test_shrunk_or_invalid_stored_m1_still_requires_full(tmp_path):
    """An M1 that does NOT extend the manifest must keep failing loudly."""
    data = tmp_path / "data"
    root = ohlcv_store.source_dir(data, "dukascopy")
    raw = tmp_path / "raw"
    days = _fixture_days(date(2026, 11, 16), 3)
    fetcher = FakeFetcher(days)
    pipeline.update_dataset(
        data, symbols=["EURUSD"], start="2026-11-16", end="2026-11-19",
        raw_dir=raw, fetcher=fetcher,
    )
    # Truncate stored M1: fewer rows than the manifest claims -> not an
    # extension, so the run must still refuse without --full.
    m1_path = root / "EURUSD" / "EURUSD_M1.parquet"
    m1 = pd.read_parquet(m1_path)
    m1.iloc[:-10].to_parquet(m1_path, index=False)
    with pytest.raises(pipeline.IncompleteFetchError, match="--full"):
        pipeline.update_dataset(
            data, symbols=["EURUSD"], end="2026-11-19",
            raw_dir=raw, fetcher=fetcher,
        )


def test_drifted_higher_tf_is_fully_resampled_when_new_data_arrives(tmp_path):
    """tf_rebuild must resample all M1, not just the incremental tail."""
    data = tmp_path / "data"
    root = ohlcv_store.source_dir(data, "dukascopy")
    raw = tmp_path / "raw"
    days = _fixture_days(date(2026, 11, 16), 4)  # Mon 16 .. Thu 19
    fetcher = FakeFetcher(days)
    pipeline.update_dataset(
        data, symbols=["EURUSD"], start="2026-11-16", end="2026-11-19",
        raw_dir=raw, fetcher=fetcher,
    )
    h1_path = root / "EURUSD" / "EURUSD_H1.parquet"
    h1 = pd.read_parquet(h1_path)
    # Keep only Monday's H1 bins; rows/span drift makes the consistency check
    # request tf_rebuild while the next fetch window stays incremental.
    h1.loc[h1["timestamp"] < pd.Timestamp("2026-11-17", tz="UTC")].to_parquet(
        h1_path, index=False
    )
    rep = pipeline.update_dataset(
        data, symbols=["EURUSD"], end="2026-11-20", raw_dir=raw, fetcher=fetcher,
    )
    assert rep.ok
    expected = _expected_frames(days)
    pd.testing.assert_frame_equal(
        _read(root, "EURUSD", "H1").reset_index(drop=True),
        expected["H1"].reset_index(drop=True),
        check_dtype=False,
    )
    assert pipeline.verify_manifest(data) == []


def test_missing_higher_tf_is_rebuilt_from_full_m1_not_the_fetch_tail(tmp_path):
    """A deleted higher-TF parquet with no manifest entry must not truncate."""
    data = tmp_path / "data"
    root = ohlcv_store.source_dir(data, "dukascopy")
    raw = tmp_path / "raw"
    # Three weeks of fixture: the incremental tail slice starts at the W1
    # week floor, so anything older would be silently dropped from a rebuilt
    # higher timeframe.
    days = _fixture_days(date(2026, 11, 2), 20)  # Mon Nov 2 .. Sat Nov 21
    fetcher = FakeFetcher(days)
    pipeline.update_dataset(
        data, symbols=["EURUSD"], start="2026-11-02", end="2026-11-19",
        raw_dir=raw, fetcher=fetcher,
    )
    # Delete M5 and its manifest entry so the drift check stays quiet; the
    # next incremental run must still rebuild M5 from the whole stored M1,
    # not just the fetched tail.
    (root / "EURUSD" / "EURUSD_M5.parquet").unlink()
    manifest = json.loads((root / "manifest.json").read_text())
    del manifest["EURUSD"]["files"]["EURUSD_M5.parquet"]
    (root / "manifest.json").write_text(json.dumps(manifest))
    rep = pipeline.update_dataset(
        data, symbols=["EURUSD"], end="2026-11-22", raw_dir=raw, fetcher=fetcher,
    )
    assert rep.ok
    expected = _expected_frames(days)
    pd.testing.assert_frame_equal(
        _read(root, "EURUSD", "M5").reset_index(drop=True),
        expected["M5"].reset_index(drop=True),
        check_dtype=False,
    )
    assert pipeline.verify_manifest(data) == []


def test_incremental_update_validates_rebuilt_higher_tfs(tmp_path):
    """A corrupted stored H1 head must fail validation instead of publishing."""
    data = tmp_path / "data"
    root = ohlcv_store.source_dir(data, "dukascopy")
    raw = tmp_path / "raw"
    days = _fixture_days(date(2026, 11, 16), 4)
    fetcher = FakeFetcher(days)
    pipeline.update_dataset(
        data, symbols=["EURUSD"], start="2026-11-16", end="2026-11-19",
        raw_dir=raw, fetcher=fetcher,
    )
    h1_path = root / "EURUSD" / "EURUSD_H1.parquet"
    h1 = pd.read_parquet(h1_path)
    # Same rows/timestamps (so the consistency check stays quiet) but the first
    # bin's bid_high is below its open/close: invalid if it survives the merge.
    h1.loc[h1.index[0], "bid_high"] = 0.5
    h1.to_parquet(h1_path, index=False)
    with pytest.raises(pipeline.IncompleteFetchError, match="OHLC inconsistent"):
        pipeline.update_dataset(
            data, symbols=["EURUSD"], end="2026-11-20", raw_dir=raw, fetcher=fetcher,
        )


def test_published_parquet_is_world_readable(tmp_path):
    import stat as stat_mod

    data = tmp_path / "data"
    root = ohlcv_store.source_dir(data, "dukascopy")
    raw = tmp_path / "raw"
    days = _fixture_days(date(2026, 11, 16), 1)
    pipeline.update_dataset(
        data, symbols=["EURUSD"], start="2026-11-16", end="2026-11-17",
        raw_dir=raw, fetcher=FakeFetcher(days),
    )
    for p in (root / "EURUSD").glob("*.parquet"):
        mode = stat_mod.S_IMODE(p.stat().st_mode)
        assert mode & 0o004, f"{p.name} mode {mode:o} is not world-readable"


def test_fetch_jobs_refetch_existing_and_empty_files(tmp_path):
    """The raw cache must not treat a cached file (even non-empty) as final."""
    from data_tools.dukascopy import fetch as fetch_mod

    raw = tmp_path / "raw"
    out = raw / "EURUSD" / "BID" / "2026" / "11" / "20.bi5"
    out.parent.mkdir(parents=True)
    out.write_bytes(b"cached")
    todo = list(fetch_mod.jobs(raw, date(2026, 11, 20), date(2026, 11, 21), ["EURUSD"]))
    urls = [u for u, _ in todo]
    assert any("2026/10/20/BID" in u for u in urls)


def test_fetch_uses_https():
    from data_tools.dukascopy import fetch as fetch_mod

    assert fetch_mod.URL.startswith("https://")


def test_fetch_empty_body_is_confirmed_once_after_delay(monkeypatch, tmp_path):
    calls: list[str] = []
    sleeps: list[float] = []

    async def fake_get_body(session, url: str) -> bytes:
        calls.append(url)
        return b"" if len(calls) == 1 else b"confirmed"

    async def fake_sleep(delay: float) -> None:
        sleeps.append(delay)

    monkeypatch.setattr(fetch_mod, "_get_body", fake_get_body)
    monkeypatch.setattr(fetch_mod.asyncio, "sleep", fake_sleep)
    out = tmp_path / "EURUSD" / "BID" / "2026" / "11" / "20.bi5"
    stats = FetchStats()
    asyncio.run(fetch_mod._fetch_one(object(), "https://example.test/day", out, stats))

    assert calls == ["https://example.test/day"] * 2
    assert out.read_bytes() == b"confirmed"
    assert stats.ok == 1 and stats.empty == 0
    assert sleeps == [3.0]


def test_verify_manifest_checks_span_without_column_statistics(tmp_path):
    """Parquet files written without stats still get their span verified."""
    import pyarrow as pa
    import pyarrow.parquet as pq

    data = tmp_path / "data"
    root = ohlcv_store.source_dir(data, "dukascopy")
    sym = root / "EURUSD"
    sym.mkdir(parents=True)
    df = _valid_frame()
    table = pa.Table.from_pandas(df, preserve_index=False)
    pq.write_table(table, sym / "EURUSD_M1.parquet", write_statistics=False)
    manifest = {
        "EURUSD": {
            "files": {
                "EURUSD_M1.parquet": {
                    "rows": len(df),
                    "first": str(df["timestamp"].iloc[0]),
                    "last": str(df["timestamp"].iloc[-1]),
                }
            }
        }
    }
    (root / "manifest.json").write_text(json.dumps(manifest))
    assert pipeline.verify_manifest(data) == []
    # Drift the claimed span: the stats-free footer must still catch it.
    manifest["EURUSD"]["files"]["EURUSD_M1.parquet"]["last"] = (
        "2027-01-01 00:00:00+00:00"
    )
    (root / "manifest.json").write_text(json.dumps(manifest))
    assert any("span" in p for p in pipeline.verify_manifest(data))


def test_empty_symbol_list_processes_nothing(tmp_path):
    rep = pipeline.update_dataset(
        tmp_path / "data", symbols=[], end="2026-11-19",
        raw_dir=tmp_path / "raw",
    )
    assert rep.symbols == []
    assert rep.ok


# ─── upload: manifest-driven, idempotent ─────────────────────────────────────


def _seed_dataset(root: Path) -> None:
    sym = root / "EURUSD"
    sym.mkdir(parents=True)
    _valid_frame().to_parquet(sym / "EURUSD_M1.parquet", index=False)
    (root / "manifest.json").write_text(
        json.dumps(
            {
                "EURUSD": {
                    "asset_class": "forex",
                    "region": "",
                    "source_symbol": "EURUSD",
                    "files": {"EURUSD_M1.parquet": {"rows": 2}},
                }
            }
        )
    )


def test_upload_decides_from_manifest_not_publish_list(tmp_path):
    """A rerun after a failed upload must re-send the data files, not only the manifest."""
    root = tmp_path / "ds"
    _seed_dataset(root)
    client = FakeR2()
    # Simulate the earlier failure: remote has only an old manifest.
    client.sizes["dukascopy/manifest.json"] = 1
    uploaded = upload.upload_dataset(root, client=client)
    assert client.puts == ["dukascopy/EURUSD/EURUSD_M1.parquet", "dukascopy/manifest.json"]
    assert uploaded[-1] == "dukascopy/manifest.json"


def test_upload_is_idempotent_and_skips_matching_sizes(tmp_path):
    root = tmp_path / "ds"
    _seed_dataset(root)
    client = FakeR2()
    upload.upload_dataset(root, client=client)
    client.puts.clear()
    client.heads.clear()
    upload.upload_dataset(root, client=client)
    # Data file size and ETag already match -> only the manifest commit
    # point re-PUTs.
    assert client.puts == ["dukascopy/manifest.json"]


def test_upload_reuploads_same_size_rewritten_file(tmp_path):
    """A file rewritten to the same size must not be skipped on ETag grounds."""
    root = tmp_path / "ds"
    _seed_dataset(root)
    client = FakeR2()
    upload.upload_dataset(root, client=client)
    client.puts.clear()
    client.heads.clear()
    # Rewrite the data file in place: identical size, different bytes. A
    # size-only skip decision would wrongly treat the remote copy as current.
    parquet = root / "EURUSD" / "EURUSD_M1.parquet"
    size_before = parquet.stat().st_size
    data = bytearray(parquet.read_bytes())
    data[-1] ^= 0xFF
    parquet.write_bytes(bytes(data))
    assert parquet.stat().st_size == size_before

    uploaded = upload.upload_dataset(root, client=client)
    assert "dukascopy/EURUSD/EURUSD_M1.parquet" in client.puts
    assert uploaded[0] == "dukascopy/EURUSD/EURUSD_M1.parquet"


def test_upload_reuploads_when_remote_etag_is_not_single_part_md5(tmp_path):
    """A multipart-style ETag cannot prove equality -> re-upload, then skip."""
    root = tmp_path / "ds"
    _seed_dataset(root)
    client = FakeR2()
    # Remote holds the same bytes but reports a multipart ETag.
    parquet = root / "EURUSD" / "EURUSD_M1.parquet"
    data = parquet.read_bytes()
    client.sizes["dukascopy/EURUSD/EURUSD_M1.parquet"] = len(data)
    client.etags["dukascopy/EURUSD/EURUSD_M1.parquet"] = (
        hashlib.md5(data, usedforsecurity=False).hexdigest() + "-2"
    )

    upload.upload_dataset(root, client=client)
    # The unverifiable object was re-PUT; the rerun now skips it.
    assert client.puts.count("dukascopy/EURUSD/EURUSD_M1.parquet") == 1
    client.puts.clear()
    upload.upload_dataset(root, client=client)
    assert "dukascopy/EURUSD/EURUSD_M1.parquet" not in client.puts


def test_upload_never_sends_manifest_before_data(tmp_path):
    root = tmp_path / "ds"
    _seed_dataset(root)

    class FailingPut(FakeR2):
        def put_file(self, local_path: Path, key: str) -> int:
            if key != "dukascopy/manifest.json":
                raise RuntimeError("boom")
            return super().put_file(local_path, key)

    with pytest.raises(RuntimeError, match="boom"):
        upload.upload_dataset(root, client=FailingPut())


# ─── CLI ─────────────────────────────────────────────────────────────────────


def test_update_cli_failure_emits_alert(monkeypatch, tmp_path):
    import data_tools.dukascopy.__main__ as cli
    from data_tools.dukascopy import pipeline

    alerts = []
    monkeypatch.setattr(cli, "_emit_alert", lambda msg, **kw: alerts.append(msg))
    monkeypatch.setattr(cli, "_alert_sink", lambda: None)
    monkeypatch.setattr(cli, "_close_alert_sink", lambda: None)

    def _boom(*args, **kwargs):
        raise RuntimeError("pipeline exploded")

    monkeypatch.setattr(pipeline, "update_dataset", _boom)
    # shared.constants must be imported so .env is loaded before alerts/upload.
    rc = cli.main(
        ["update", "--data-dir", str(tmp_path / "ds2"), "--symbols", "EURUSD"]
    )
    assert rc == 1
    assert alerts


def test_update_cli_rejects_unknown_symbols(tmp_path):
    """``--symbols`` spellings the pipeline cannot serve fail at argument
    parsing with the served list, not deep inside update_dataset (#488)."""
    import data_tools.dukascopy.__main__ as cli

    with pytest.raises(SystemExit) as excinfo:
        cli.main(
            [
                "update",
                "--data-dir",
                str(tmp_path / "ds3"),
                "--symbols",
                "EURUSD,NOTASYMBOL",
            ]
        )
    assert excinfo.value.code == 2


# ─── foreign writers sharing the dukascopy source ────────────────────────────


def _merge_foreign_write(
    data: Path, symbol: str, timeframe: str, new_df: pd.DataFrame
) -> None:
    """Simulate a viewer/native download merged into an existing store file.

    ``downloaders/base._merge_and_store_single_file`` concatenates the stored
    frame with the incoming one (which may carry plain ``open``..``volume``
    columns a two-sided file lacks) and hands the union to
    ``ohlcv_store.write_frame``.
    """
    path = ohlcv_store.data_path(data, "dukascopy", symbol, timeframe)
    existing = pd.read_parquet(path)
    combined = pd.concat([existing, new_df], ignore_index=True, sort=False)
    combined = (
        combined.drop_duplicates(subset=["timestamp"], keep="last")
        .sort_values("timestamp")
        .reset_index(drop=True)
    )
    ohlcv_store.write_frame(
        data, "dukascopy", symbol, timeframe, combined, asset_class="forex"
    )


def _plain_frame(timestamps: pd.Series, price: float = 1.15) -> pd.DataFrame:
    """A single-side download frame: plain OHLCV columns, no bid_/ask_."""
    return pd.DataFrame(
        {
            "timestamp": timestamps,
            "open": price,
            "high": price,
            "low": price,
            "close": price,
            "volume": 1.0,
        }
    )


def test_stored_m1_plain_column_rows_are_kept_as_bid_side(tmp_path):
    """The 3-minute single-side scenario: a viewer/native download writes
    plain ``open``..``volume`` rows into the pipeline's M1 file; the next
    update must keep those minutes (as bid-side one-sided rows), not drop
    them and still report ``ok``."""
    data = tmp_path / "data"
    root = ohlcv_store.source_dir(data, "dukascopy")
    raw = tmp_path / "raw"
    days1 = _fixture_days(date(2026, 11, 16), 3)  # Mon 16 .. Wed 18
    days2 = _fixture_days(date(2026, 11, 19), 3)  # Thu 19 .. Sat 21
    fetcher = FakeFetcher({**days1, **days2})
    pipeline.update_dataset(
        data, symbols=["EURUSD"], start="2026-11-16", end="2026-11-19",
        raw_dir=raw, fetcher=fetcher,
    )

    # Three minutes on Monday — outside the next fetch window — overwritten
    # by a single-side (plain-column) download.
    m1 = _read(root, "EURUSD", "M1")
    target = m1["timestamp"].iloc[100:103].reset_index(drop=True)
    _merge_foreign_write(data, "EURUSD", "1m", _plain_frame(target))

    rep = pipeline.update_dataset(
        data, symbols=["EURUSD"], end="2026-11-22",
        raw_dir=raw, fetcher=fetcher,
    )
    assert rep.ok
    m1b = _read(root, "EURUSD", "M1")
    assert not m1b["timestamp"].duplicated().any()
    kept = m1b[m1b["timestamp"].isin(target)]
    assert len(kept) == 3
    # Kept as the store's canonical single-side representation: bid side
    # populated, ask side NaN — an ordinary tolerated one-sided minute.
    assert kept["bid_open"].notna().all()
    assert kept["ask_open"].isna().all()
    assert kept["bid_open"].iloc[0] == pytest.approx(1.15)
    assert pipeline.verify_manifest(data) == []


def test_stored_m1_plain_only_file_becomes_bid_side_rows(tmp_path):
    """A stored M1 with ONLY plain columns (no bid_/ask_ at all) is kept:
    every row becomes a bid-side one-sided row."""
    data = tmp_path / "data"
    root = ohlcv_store.source_dir(data, "dukascopy")
    raw = tmp_path / "raw"
    days = _fixture_days(date(2026, 11, 16), 2)  # Mon 16 .. Tue 17
    fetcher = FakeFetcher(days)
    pipeline.update_dataset(
        data, symbols=["EURUSD"], start="2026-11-16", end="2026-11-18",
        raw_dir=raw, fetcher=fetcher,
    )
    # Replace M1 with a plain-only frame on the SAME timestamps, so the
    # manifest footer checks stay quiet and the merge path is reached.
    m1_path = root / "EURUSD" / "EURUSD_M1.parquet"
    m1 = _read(root, "EURUSD", "M1")
    plain = _plain_frame(m1["timestamp"])
    plain.to_parquet(m1_path, index=False)
    rep = pipeline.update_dataset(
        data, symbols=["EURUSD"], end="2026-11-18", raw_dir=raw, fetcher=fetcher,
    )
    assert rep.ok
    m1b = _read(root, "EURUSD", "M1")
    # Monday's rows were outside the refetch window: kept as bid-only.
    mon = m1b[m1b["timestamp"].dt.date == date(2026, 11, 16)]
    assert len(mon) == len(m1[m1["timestamp"].dt.date == date(2026, 11, 16)])
    assert mon["bid_open"].notna().all()
    assert mon["ask_open"].isna().all()
    # Tuesday was refetched: fresh two-sided data won the seam.
    tue = m1b[m1b["timestamp"].dt.date == date(2026, 11, 17)]
    assert tue["ask_open"].notna().all()


def test_stored_m1_plain_columns_with_ask_side_fails_loudly(tmp_path):
    """Plain ``open``..``volume`` values on a row that still carries ask-side
    data (bid side absent) are ambiguous provenance: mapping them onto bid
    would fabricate a two-sided bar out of an ask-only minute. The run must
    fail loudly instead of publishing it."""
    data = tmp_path / "data"
    root = ohlcv_store.source_dir(data, "dukascopy")
    raw = tmp_path / "raw"
    days1 = _fixture_days(date(2026, 11, 16), 3)
    days2 = _fixture_days(date(2026, 11, 19), 3)
    fetcher = FakeFetcher({**days1, **days2})
    pipeline.update_dataset(
        data, symbols=["EURUSD"], start="2026-11-16", end="2026-11-19",
        raw_dir=raw, fetcher=fetcher,
    )
    manifest_before = (root / "manifest.json").read_text()

    # On minutes outside the refetch window: blank the bid side, keep the
    # ask side, and fill the plain columns — a mixed-provenance row.
    m1_path = root / "EURUSD" / "EURUSD_M1.parquet"
    m1 = pd.read_parquet(m1_path)
    idx = m1.index[100:103]
    m1.loc[idx, [f"bid_{c}" for c in convert.OHLCV]] = np.nan
    for c in convert.OHLCV:
        m1.loc[idx, c] = 1.15
    m1.to_parquet(m1_path, index=False)

    with pytest.raises(pipeline.IncompleteFetchError):
        pipeline.update_dataset(
            data, symbols=["EURUSD"], end="2026-11-22",
            raw_dir=raw, fetcher=fetcher,
        )
    assert (root / "manifest.json").read_text() == manifest_before


def test_higher_tf_frame_sorts_unsorted_existing():
    """A foreign writer can leave a stored higher-TF frame unsorted; the
    head+tail rebuild must still publish time-sorted bins."""
    existing = pd.DataFrame(
        {
            "timestamp": pd.to_datetime(
                ["2026-11-16 11:00", "2026-11-16 09:00", "2026-11-16 10:00"],
                utc=True,
            ),
            **{c: 1.0 for c in convert.SIDE_COLUMNS},
        }
    )
    cutoff = pd.Timestamp("2026-11-16 12:00", tz="UTC")
    tail_ts = pd.to_datetime(["2026-11-16 12:30", "2026-11-16 12:31"], utc=True)
    bid = pd.DataFrame({"timestamp": tail_ts, **{c: 1.0 for c in convert.OHLCV}})
    ask = bid.copy()
    out = pipeline._higher_tf_frame(existing, bid, ask, "H1", cutoff)
    assert out["timestamp"].is_monotonic_increasing
    assert len(out) == 4  # three head bins + one resampled 12:00 tail bin


def test_stored_m1_with_unrepresentable_rows_fails_loudly(tmp_path):
    """A stored-M1 row with every side NaN and no plain columns cannot be
    represented: the run must fail, not publish a lossy frame."""
    data = tmp_path / "data"
    root = ohlcv_store.source_dir(data, "dukascopy")
    raw = tmp_path / "raw"
    days1 = _fixture_days(date(2026, 11, 16), 3)
    days2 = _fixture_days(date(2026, 11, 19), 3)
    fetcher = FakeFetcher({**days1, **days2})
    pipeline.update_dataset(
        data, symbols=["EURUSD"], start="2026-11-16", end="2026-11-19",
        raw_dir=raw, fetcher=fetcher,
    )
    manifest_before = (root / "manifest.json").read_text()

    # NaN out both sides of one interior row. Row count and span are
    # unchanged, so the manifest consistency check stays quiet and the
    # merge path is reached — where the row must fail validation.
    m1_path = root / "EURUSD" / "EURUSD_M1.parquet"
    m1 = pd.read_parquet(m1_path)
    m1.loc[50, list(convert.SIDE_COLUMNS)] = np.nan
    m1.to_parquet(m1_path, index=False)

    with pytest.raises(pipeline.IncompleteFetchError):
        pipeline.update_dataset(
            data, symbols=["EURUSD"], end="2026-11-22",
            raw_dir=raw, fetcher=fetcher,
        )
    # Nothing was published: the manifest is untouched.
    assert (root / "manifest.json").read_text() == manifest_before


def test_publish_keeps_foreign_manifest_file_entries(tmp_path):
    """A viewer-downloaded ``EURUSD_M30`` is not pipeline-owned: the publish
    must keep its manifest entry instead of dropping it."""
    data = tmp_path / "data"
    root = ohlcv_store.source_dir(data, "dukascopy")
    raw = tmp_path / "raw"
    days1 = _fixture_days(date(2026, 11, 16), 3)
    days2 = _fixture_days(date(2026, 11, 19), 3)
    fetcher = FakeFetcher({**days1, **days2})
    pipeline.update_dataset(
        data, symbols=["EURUSD"], start="2026-11-16", end="2026-11-19",
        raw_dir=raw, fetcher=fetcher,
    )
    m30 = _plain_frame(
        pd.date_range("2026-11-16", periods=4, freq="30min", tz="UTC")
    )
    ohlcv_store.write_frame(
        data, "dukascopy", "EURUSD", "30m", m30, asset_class="forex"
    )
    manifest = json.loads((root / "manifest.json").read_text())
    assert "EURUSD_M30.parquet" in manifest["EURUSD"]["files"]

    rep = pipeline.update_dataset(
        data, symbols=["EURUSD"], end="2026-11-22",
        raw_dir=raw, fetcher=fetcher,
    )
    assert rep.ok
    manifest = json.loads((root / "manifest.json").read_text())
    files = manifest["EURUSD"]["files"]
    assert "EURUSD_M30.parquet" in files
    # The dataset still resolves through the store.
    assert (
        ohlcv_store.find_dataset(data, "EURUSD", "30m", data_source="dukascopy")
        is not None
    )
    assert pipeline.verify_manifest(data) == []


def test_publish_keeps_foreign_symbol_entries(tmp_path):
    """A manifest entry for a symbol the pipeline does not own survives."""
    data = tmp_path / "data"
    root = ohlcv_store.source_dir(data, "dukascopy")
    raw = tmp_path / "raw"
    days = _fixture_days(date(2026, 11, 16), 2)
    fetcher = FakeFetcher(days)
    pipeline.update_dataset(
        data, symbols=["EURUSD"], start="2026-11-16", end="2026-11-18",
        raw_dir=raw, fetcher=fetcher,
    )
    nzd = _plain_frame(
        pd.date_range("2026-11-16", periods=4, freq="30min", tz="UTC")
    )
    ohlcv_store.write_frame(
        data, "dukascopy", "NZDUSD", "30m", nzd, asset_class="forex"
    )
    rep = pipeline.update_dataset(
        data, symbols=["EURUSD"], end="2026-11-18",
        raw_dir=raw, fetcher=fetcher,
    )
    assert rep.ok
    manifest = json.loads((root / "manifest.json").read_text())
    assert "NZDUSD_M30.parquet" in manifest["NZDUSD"]["files"]
    assert pipeline.verify_manifest(data) == []


def test_update_dataset_scoped_fetch_params_match_viewer_key():
    """``update_dataset`` honours the scope fields in ``SCOPED_FETCH_PARAMS``
    (``timeframes`` selects candle/tick outputs; the side/merge fields are
    signature-compatible no-ops and deliberately not scope), so
    ``supports_scoped_fetch`` is True and the viewer's single-flight key
    partitions requests by them. Removing a param here silently collapses
    distinct scopes into one download (#488).
    """
    assert pipeline.supports_scoped_fetch() is True
    params = inspect.signature(pipeline.update_dataset).parameters
    for scoped in pipeline.SCOPED_FETCH_PARAMS:
        assert scoped in params


def test_rebuild_manifest_collapses_alias_keys(tmp_path):
    """A stored manifest still keyed by a legacy alias merges into the
    canonical symbol instead of keeping a second dataset entry (#488)."""
    manifest = {
        "NAS100": {
            "files": {
                "NAS100_M1.parquet": {"rows": 10},
                "NAS100_H1.parquet": {"rows": 3},
            },
            "missing_days_bid": ["2024-01-02"],
        },
        "US100": {
            "files": {
                "US100_M1.parquet": {"rows": 5},
                "NAS100_M1.parquet": {"rows": 999},
            },
            "missing_days_ask": ["2024-01-03"],
        },
    }

    rebuilt = pipeline._rebuild_manifest(manifest, {})

    assert set(rebuilt) == {"NAS100"}
    entry = rebuilt["NAS100"]
    assert "US100_M1.parquet" in entry["files"]
    # The canonical entry wins on conflicting file keys; missing-day lists
    # from both spellings are unioned.
    assert entry["files"]["NAS100_M1.parquet"] == {"rows": 10}
    assert entry["files"]["NAS100_H1.parquet"] == {"rows": 3}
    assert entry["missing_days_bid"] == ["2024-01-02"]
    assert entry["missing_days_ask"] == ["2024-01-03"]


# ─── cutover guard ───────────────────────────────────────────────────────────


def test_parquet_without_manifest_refuses_to_run(tmp_path):
    """Unmigrated data (parquet files, no/empty manifest) must not trigger a
    silent since-2015 refetch."""
    data = tmp_path / "data"
    root = ohlcv_store.source_dir(data, "dukascopy")
    # The old JForex layout nests symbol dirs under an asset-class dir —
    # deeper than one level. That alone (the production host's state) must
    # trip the guard.
    legacy = root / "forex" / "EURUSD"
    legacy.mkdir(parents=True)
    _valid_frame().to_parquet(legacy / "EURUSD_1h.parquet", index=False)
    with pytest.raises(pipeline.CutoverRefusedError, match="bootstrap"):
        pipeline.update_dataset(
            data, symbols=["EURUSD"], raw_dir=tmp_path / "raw",
            fetcher=FakeFetcher({}),
        )

    sym = root / "EURUSD"
    sym.mkdir(parents=True)
    _valid_frame().to_parquet(sym / "EURUSD_M1.parquet", index=False)
    with pytest.raises(pipeline.CutoverRefusedError, match="bootstrap"):
        pipeline.update_dataset(
            data, symbols=["EURUSD"], raw_dir=tmp_path / "raw",
            fetcher=FakeFetcher({}),
        )
    # An empty manifest is the same unmigrated state.
    (root / "manifest.json").write_text("{}")
    with pytest.raises(pipeline.CutoverRefusedError):
        pipeline.update_dataset(
            data, symbols=["EURUSD"], raw_dir=tmp_path / "raw",
            fetcher=FakeFetcher({}),
        )


def test_bootstrap_flag_allows_deliberate_full_download(tmp_path):
    data = tmp_path / "data"
    root = ohlcv_store.source_dir(data, "dukascopy")
    sym = root / "EURUSD"
    sym.mkdir(parents=True)
    _valid_frame().to_parquet(sym / "EURUSD_M1.parquet", index=False)

    days = _fixture_days(date(2026, 11, 16), 1)
    rep = pipeline.update_dataset(
        data, symbols=["EURUSD"], start="2026-11-16", end="2026-11-17",
        raw_dir=tmp_path / "raw", fetcher=FakeFetcher(days), bootstrap=True,
    )
    assert rep.ok
    assert pipeline.verify_manifest(data) == []


def test_empty_dir_without_parquet_runs_without_bootstrap(tmp_path):
    """A genuinely empty source dir needs no flag."""
    data = tmp_path / "data"
    days = _fixture_days(date(2026, 11, 16), 1)
    rep = pipeline.update_dataset(
        data, symbols=["EURUSD"], start="2026-11-16", end="2026-11-17",
        raw_dir=tmp_path / "raw", fetcher=FakeFetcher(days),
    )
    assert rep.ok


def test_update_parser_accepts_bootstrap_flag():
    import data_tools.dukascopy.__main__ as cli

    args = cli.build_parser().parse_args(
        ["update", "--data-dir", "x", "--bootstrap"]
    )
    assert args.bootstrap is True


# ─── symbol resolution / scoped-fetch capability ─────────────────────────────


def _resolved(key: str):
    inst = pipeline.instruments.resolve(key)
    return None if inst is None else (inst.symbol, inst.code, inst.decimal_factor)


def test_resolve_symbol_handles_aliases_and_codes():
    """``instruments.resolve`` must map every accepted spelling — canonical name,
    legacy alias, feed code and registry display name — to the same
    ``(symbol, code, factor)`` triple (#488)."""
    assert _resolved("NAS100") == ("NAS100", "USATECHIDXUSD", 1000)
    assert _resolved("US100") == ("NAS100", "USATECHIDXUSD", 1000)
    assert _resolved("USTEC") == ("NAS100", "USATECHIDXUSD", 1000)
    assert _resolved("USATECHIDXUSD") == ("NAS100", "USATECHIDXUSD", 1000)
    assert _resolved("USOIL") == ("CRUDE", "LIGHTCMDUSD", 1000)
    assert _resolved("UKOIL") == ("BRENT", "BRENTCMDUSD", 1000)
    assert _resolved("eurusd") == ("EURUSD", "EURUSD", 100000)
    # The full feed registry resolves crosses the weekly-16 never served.
    assert _resolved("EURGBP") is not None
    assert _resolved("NOTASYMBOL") is None


def test_supports_scoped_fetch_derives_from_update_dataset_signature():
    """The capability must be derived from the signature, not hardcoded — a
    constant ``False`` would silently keep collapsing scoped requests into
    one single-flight key forever (#488)."""
    params = inspect.signature(pipeline.update_dataset).parameters
    expected = all(field in params for field in pipeline.SCOPED_FETCH_PARAMS)
    assert pipeline.supports_scoped_fetch() is expected


def test_update_dataset_kwargs_are_classified_scope_or_not():
    """Every ``update_dataset`` kwarg must be classified: either it is in
    ``SCOPED_FETCH_PARAMS`` (the viewer's single-flight key honours it) or
    it is in this explicit non-scope list. A new kwarg that changes what is
    fetched/published but is added without a decision here fails this test —
    otherwise the viewer would coalesce requests that differ in it (#488).
    """
    params = set(inspect.signature(pipeline.update_dataset).parameters) - {
        "data_root"
    }
    scoped = set(pipeline.SCOPED_FETCH_PARAMS)
    non_scoped = {
        # Identity/scope already carried by dedicated key fields.
        "symbols", "start", "end", "timeframes",
        # Ignored signature-compatibility fields: they cannot change what
        # is fetched or published, so they must NOT split the
        # single-flight key into redundant identical runs (#488 review).
        "price_type", "merge_tick", "merge_s1",
        # Execution controls that do not change what is fetched.
        "full", "bootstrap", "raw_dir", "fetcher", "tick_fetcher",
        "concurrency", "log",
    }
    # ``timeframes`` lives in both views: it is a SCOPED_FETCH_PARAM and a
    # dedicated key field — counted once, as scoped.
    assert params == scoped | non_scoped
    assert not (scoped - {"timeframes"}) & (non_scoped - {"timeframes"})


def test_genesis_spelling_known_rejects_passthrough_spellings():
    """Spellings with no explicit alias-map entry are not "known": a new
    timeframe must add both map directions or requests in the genesis
    spelling would be refused while the pipeline serves them (#488)."""
    assert convert.genesis_spelling_known("1h") is True
    assert convert.genesis_spelling_known("h1") is True
    assert convert.genesis_spelling_known("2h") is False
    assert convert.genesis_spelling_known("mn1") is True
    assert convert.genesis_spelling_known("tick") is True
    assert convert.genesis_spelling_known("") is False


# ─── end-date clamping ───────────────────────────────────────────────────────


def test_update_dataset_clamps_end_to_last_complete_day(tmp_path):
    """An end at or beyond today must not reach the fetch window: today's
    bi5 files are unpublished, so the exclusive end clamps to today UTC
    (covering through the last complete day) (#488)."""
    data = tmp_path / "data"
    today = datetime.now(UTC).date()
    last_complete = today - timedelta(days=1)
    # Fixture covers the last complete day; a clamped run fetches it, an
    # unclamped one would also ask for today and hit a market gap.
    days = _fixture_days(last_complete - timedelta(days=2), 3)
    fetcher = FakeFetcher(days)
    rep = pipeline.update_dataset(
        data,
        symbols=["EURUSD"],
        start=(last_complete - timedelta(days=2)).isoformat(),
        end=(today + timedelta(days=30)).isoformat(),
        raw_dir=tmp_path / "raw",
        fetcher=fetcher,
    )
    assert rep.ok
    # The fetch window never extends past today (exclusive).
    for _symbol, _start, end in fetcher.calls:
        assert end <= today


def test_update_dataset_rejects_start_after_last_complete_day(tmp_path):
    """A start beyond the last complete UTC day can never be served; it
    fails loudly instead of producing an empty window (#488)."""
    data = tmp_path / "data"
    future_start = (
        datetime.now(UTC).date() + timedelta(days=10)
    ).isoformat()
    fetcher = FakeFetcher({})
    with pytest.raises(ValueError, match="last complete UTC day"):
        pipeline.update_dataset(
            data,
            symbols=["EURUSD"],
            start=future_start,
            raw_dir=tmp_path / "raw",
            fetcher=fetcher,
        )


def test_update_dataset_clamps_end_of_today(tmp_path):
    """``end`` equal to today (exclusive) already means "through yesterday";
    the clamp must leave that untouched rather than shrinking it (#488)."""
    data = tmp_path / "data"
    today = datetime.now(UTC).date()
    last_complete = today - timedelta(days=1)
    days = _fixture_days(last_complete - timedelta(days=1), 2)
    fetcher = FakeFetcher(days)
    rep = pipeline.update_dataset(
        data,
        symbols=["EURUSD"],
        start=(last_complete - timedelta(days=1)).isoformat(),
        end=today.isoformat(),
        raw_dir=tmp_path / "raw",
        fetcher=fetcher,
    )
    assert rep.ok


def test_update_dataset_dedupes_alias_spellings_of_one_symbol(tmp_path):
    """``US100`` and ``NAS100`` name the same dataset; a request listing both
    must fetch it once, not twice (#488)."""
    data = tmp_path / "data"
    raw = tmp_path / "raw"
    days = _fixture_days(date(2026, 11, 16), 3)
    fetcher = FakeFetcher(days)
    rep = pipeline.update_dataset(
        data,
        symbols=["NAS100", "US100"],
        start="2026-11-16",
        end="2026-11-19",
        raw_dir=raw,
        fetcher=fetcher,
    )
    assert rep.ok
    assert len(fetcher.calls) == 1
    assert {entry.symbol for entry in rep.symbols} == {"NAS100"}


# ─── Scoped timeframes, tick data and the full instrument registry ──────────


def _encode_ticks(
    records: list[tuple[int, int, int, float, float]],
) -> bytes:
    """Compressed hourly tick payload: ``>3i2f`` = (ms, ask, bid, ask_vol, bid_vol)."""
    buf = b"".join(struct.pack(">3i2f", *r) for r in records)
    return lzma.compress(buf)


def _tick_records(n: int = 4, *, base: int = 110000) -> list[tuple[int, int, int, float, float]]:
    """``n`` synthetic ticks 1s apart inside the hour; ask 10 ticks above bid."""
    return [
        (i * 1000, base + 10 + i, base + i, 1.5, 2.5) for i in range(n)
    ]


def _write_tick_hour(
    raw_dir: Path, duk: str, day: date, hour: int, payload: bytes | None
) -> None:
    path = (
        raw_dir
        / duk
        / "ticks"
        / f"{day.year:04d}"
        / f"{day.month:02d}"
        / f"{day.day:02d}"
        / f"{hour:02d}.bi5"
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(payload if payload is not None else b"")


class FakeTickFetcher:
    """Writes fixture tick hours into the raw cache like ``fetch_tick_range``."""

    def __init__(self, hours: dict[tuple[date, int], bytes | None]):
        self.hours = hours
        self.calls: list[tuple[str, date, date]] = []
        self.fail_urls: list[str] = []

    def __call__(self, raw_dir: Path, symbol: str, start: date, end: date) -> FetchStats:
        self.calls.append((symbol, start, end))
        st = FetchStats()
        day = start
        while day < end:
            for hour in range(24):
                payload = self.hours.get((day, hour))
                if payload is None and (day, hour) not in self.hours:
                    continue
                _write_tick_hour(raw_dir, symbol, day, hour, payload)
                if payload:
                    st.ok += 1
                else:
                    st.empty += 1
            day += timedelta(days=1)
        st.failed = list(self.fail_urls)
        return st


def _tick_fixture(start: date, ndays: int, *, duk: str = "EURUSD") -> dict:
    """Tick payloads for a few hours of each day (the rest stay absent)."""
    hours: dict[tuple[date, int], bytes] = {}
    for i in range(ndays):
        day = start + timedelta(days=i)
        for hour in (0, 12):
            hours[(day, hour)] = _encode_ticks(_tick_records())
    return hours


def test_normalize_timeframes_splits_candle_and_tick_scope():
    candle, tick = pipeline._normalize_timeframes(None)
    assert tick == frozenset()
    assert candle == frozenset(convert.TIMEFRAMES)

    candle, tick = pipeline._normalize_timeframes(["m1", "m30", "mn1"])
    assert candle == frozenset({"M1", "M30", "MN1"})
    assert tick == frozenset()

    candle, tick = pipeline._normalize_timeframes("tick,s1")
    assert candle == frozenset()
    assert tick == frozenset({"TICK", "S1"})

    # Genesis and platform spellings name the same scope.
    assert pipeline._normalize_timeframes("w1") == (
        frozenset({"W1"}),
        frozenset(),
    )
    assert pipeline._normalize_timeframes("1w") == (
        frozenset({"W1"}),
        frozenset(),
    )

    with pytest.raises(ValueError, match="unknown Dukascopy timeframe"):
        pipeline._normalize_timeframes("2h")


def test_fingerprint_normalizes_nan_payloads():
    """IEEE-754 NaNs carry payload bits; a foreign writer's NaN must hash the
    same as the pipeline's canonical one or every incremental run would see a
    spurious diff and rewrite the file (#489 review)."""
    ts = pd.to_datetime(["2026-01-05 00:00:00"], utc=True)
    payload_nan = struct.unpack("<d", struct.pack("<Q", 0x7FF0000000000001))[0]
    assert np.isnan(payload_nan)
    base = pd.DataFrame(
        {
            "timestamp": ts,
            "open": [payload_nan],
            "close": [1.5],
            "low": [1.4],
            "high": [1.6],
            "volume": [10.0],
        }
    )
    canonical = base.copy()
    canonical["open"] = [np.nan]
    assert pipeline._fingerprint(base) == pipeline._fingerprint(canonical)

    changed = canonical.copy()
    changed.loc[0, "close"] = 1.55
    assert pipeline._fingerprint(changed) != pipeline._fingerprint(canonical)


def test_decode_tick_hour_builds_two_sided_frames():
    hour = datetime(2026, 11, 16, 10, tzinfo=UTC)
    bid, ask = convert.decode_tick_hour(
        lzma.decompress(_encode_ticks(_tick_records())), hour, FACTOR
    )
    assert len(bid) == len(ask) == 4
    assert bid["timestamp"].iloc[0] == hour
    # bid_raw/base prices land on the same instants for both sides.
    pd.testing.assert_series_equal(
        bid["timestamp"].reset_index(drop=True),
        ask["timestamp"].reset_index(drop=True),
        check_names=False,
    )
    assert bid["open"].iloc[0] == pytest.approx(1.1)
    assert ask["open"].iloc[0] == pytest.approx(1.1001)


def test_tick_frames_produce_tick_and_s1():
    hour = datetime(2026, 11, 16, 10, tzinfo=UTC)
    bid, ask = convert.decode_tick_hour(
        lzma.decompress(_encode_ticks(_tick_records())), hour, FACTOR
    )
    frames = convert.tick_frames(bid, ask)
    tick = frames["TICK"]
    assert {"bid_open", "ask_open", "bid_volume", "ask_volume"} <= set(tick.columns)
    assert len(tick) == 4
    s1 = frames["S1"]
    # Four ticks one second apart collapse into per-second bars.
    assert len(s1) == 4
    assert s1["timestamp"].is_monotonic_increasing


def test_mn1_and_m30_resample_from_m1():
    # Bars every 30 minutes across a month boundary exercise both new rules.
    ts = pd.Timestamp("2026-01-30 00:00", tz="UTC")
    rows = [
        {
            "timestamp": ts + pd.Timedelta(minutes=30 * i),
            "open": 1.1,
            "high": 1.2,
            "low": 1.0,
            "close": 1.15,
            "volume": 1.0,
        }
        for i in range(96 * 3)
    ]
    side = pd.DataFrame(rows)
    side["timestamp"] = pd.to_datetime(side["timestamp"], utc=True)
    frames = convert.frames_for(side, side, tfs=("M30", "MN1"))
    m30 = frames["M30"]
    assert (pd.to_datetime(m30["timestamp"], utc=True).dt.minute % 30 == 0).all()
    mn1 = frames["MN1"]
    labels = pd.to_datetime(mn1["timestamp"], utc=True)
    assert (labels == labels.dt.normalize()).all()
    assert (labels.dt.day == 1).all()
    assert labels.dt.month.tolist() == [1, 2]


def test_store_mn1_token_roundtrip(tmp_path):
    from shared.constants import STORE_TIMEFRAMES

    assert "mn1" in STORE_TIMEFRAMES
    assert ohlcv_store.tf_token("mn1") == "MN1"
    assert ohlcv_store.platform_timeframe("MN1") == "mn1"
    path = ohlcv_store.data_path(tmp_path, "dukascopy", "EURUSD", "mn1")
    assert path.name == "EURUSD_MN1.parquet"


def test_instruments_registry_resolves_full_feed():
    from data_tools.dukascopy import instruments

    registry = instruments.registry()
    assert len(registry) > 1500
    symbols = [inst.symbol for inst in registry]
    assert len(symbols) == len(set(symbols))

    eurusd = instruments.resolve("EURUSD")
    assert eurusd is not None
    assert eurusd.code == "EURUSD"
    assert eurusd.asset_class == "forex"
    assert eurusd.decimal_factor == 100000

    # Weekly-16 canonical names and legacy aliases still resolve.
    assert instruments.resolve("US100").symbol == "NAS100"  # noqa: SLF001
    assert instruments.canonical_symbol("USOIL") == "CRUDE"
    # Display-name and feed-code spellings resolve for non-weekly instruments.
    aapl = instruments.resolve("AAPL.US/USD")
    assert aapl is not None
    assert aapl.symbol == "AAPLUSUSD"
    assert aapl.asset_class == "equity"
    assert instruments.resolve("NOSUCHSYM") is None


def test_instruments_registry_decimal_factors_are_exact_powers_of_ten():
    """``convert._price_decimals`` requires the factor to be an exact power
    of ten; the JSON stores some as floats like ``999999.9999999999`` and an
    ``int()`` read truncates them to a non-power-of-ten that makes every
    download for those instruments fail (#488 review)."""
    from data_tools.dukascopy import instruments

    powers_of_ten = {10**k for k in range(10)}
    for inst in instruments.registry():
        factor = inst.decimal_factor
        assert factor in powers_of_ten, (
            f"{inst.code} ({inst.symbol}) decimal_factor {factor!r} is not an "
            "exact power of ten"
        )

    # The five instruments whose JSON factor is 999999.9999999999 must
    # resolve to 1000000, not the truncated 999999.
    for code in ("AUDCNH", "CZKTHB", "CZKTRY", "MXNCZK", "MXNTHB"):
        inst = instruments.resolve(code)
        assert inst is not None, code
        assert inst.decimal_factor == 1000000, (code, inst.decimal_factor)


def test_registry_rejects_non_power_of_ten_decimal_factor(tmp_path, monkeypatch):
    """``convert._price_decimals`` refuses any factor that is not an exact
    power of ten, so a registry entry like ``12345`` would build fine and
    then fail every download for that instrument; the registry must reject
    it at build time (#489 review)."""
    import json

    from data_tools.dukascopy import instruments

    bad = tmp_path / "instruments.json"
    bad.write_text(
        json.dumps({"EURUSD": {"name": "Euro/US Dollar", "decimal_factor": 12345}})
    )
    monkeypatch.setattr(instruments, "INSTRUMENTS_JSON", bad)
    instruments.registry.cache_clear()
    try:
        with pytest.raises(ValueError, match="decimal_factor"):
            instruments.registry()
    finally:
        instruments.registry.cache_clear()


def test_registry_rejects_sub_unit_decimal_factor(tmp_path, monkeypatch):
    """A ``decimal_factor`` below 1 rounds to 0 (or a wrong power of ten)
    and would silently rescale every raw price; the registry must refuse
    it at build time instead (#488 pre-mortem)."""
    import json

    from data_tools.dukascopy import instruments

    bad = tmp_path / "instruments.json"
    bad.write_text(
        json.dumps({"EURUSD": {"name": "Euro/US Dollar", "decimal_factor": 0.4}})
    )
    monkeypatch.setattr(instruments, "INSTRUMENTS_JSON", bad)
    instruments.registry.cache_clear()
    try:
        with pytest.raises(ValueError, match="decimal_factor"):
            instruments.registry()
    finally:
        instruments.registry.cache_clear()


def test_scoped_candle_run_publishes_only_requested_timeframes(tmp_path):
    """``timeframes=["m1","m30"]`` writes M1+M30 and nothing else; a later
    differently-scoped run keeps the earlier files' manifest entries."""
    data = tmp_path / "data"
    root = ohlcv_store.source_dir(data, "dukascopy")
    raw = tmp_path / "raw"
    days = _fixture_days(date(2026, 11, 16), 3)
    fetcher = FakeFetcher(days)

    rep = pipeline.update_dataset(
        data,
        symbols=["EURUSD"],
        start="2026-11-16",
        end="2026-11-19",
        raw_dir=raw,
        fetcher=fetcher,
        timeframes=["m1", "m30"],
    )
    assert rep.ok
    files = sorted(p.name for p in (root / "EURUSD").glob("*.parquet"))
    assert files == ["EURUSD_M1.parquet", "EURUSD_M30.parquet"]

    manifest = json.loads((root / "manifest.json").read_text())
    assert set(manifest["EURUSD"]["files"]) == {
        "EURUSD_M1.parquet",
        "EURUSD_M30.parquet",
    }

    # A second run scoped to m5 must not drop the M30 manifest entry.
    rep2 = pipeline.update_dataset(
        data,
        symbols=["EURUSD"],
        end="2026-11-19",
        raw_dir=raw,
        fetcher=fetcher,
        timeframes=["m5"],
    )
    assert rep2.ok
    manifest = json.loads((root / "manifest.json").read_text())
    assert "EURUSD_M30.parquet" in manifest["EURUSD"]["files"]
    assert "EURUSD_M5.parquet" in manifest["EURUSD"]["files"]
    assert (root / "EURUSD" / "EURUSD_M30.parquet").exists()


def test_tick_download_publishes_monthly_segments(tmp_path):
    """``timeframes=["tick","s1"]`` fetches hourly tick files and writes
    ``<SYM>_<TF>_<YYYY>_<MM>.parquet`` segments — never a candle fetch."""
    data = tmp_path / "data"
    root = ohlcv_store.source_dir(data, "dukascopy")
    raw = tmp_path / "raw"
    start = date(2026, 11, 16)
    tick_hours = _tick_fixture(start, 3)
    tick_fetcher = FakeTickFetcher(tick_hours)
    candle_fetcher = FakeFetcher({})

    rep = pipeline.update_dataset(
        data,
        symbols=["EURUSD"],
        start="2026-11-16",
        end="2026-11-19",
        raw_dir=raw,
        fetcher=candle_fetcher,
        tick_fetcher=tick_fetcher,
        timeframes=["tick", "s1"],
    )
    assert rep.ok
    # Tick scope never touches the daily candle fetcher.
    assert candle_fetcher.calls == []
    assert tick_fetcher.calls == [("EURUSD", start, date(2026, 11, 19))]

    tick_path = root / "EURUSD" / "EURUSD_TICK_2026_11.parquet"
    s1_path = root / "EURUSD" / "EURUSD_S1_2026_11.parquet"
    assert tick_path.exists()
    assert s1_path.exists()

    tick = pd.read_parquet(tick_path)
    assert {"bid_open", "ask_open", "bid_volume", "ask_volume"} <= set(tick.columns)
    assert tick["timestamp"].is_monotonic_increasing
    assert tick["timestamp"].iloc[0] >= pd.Timestamp("2026-11-16", tz="UTC")
    assert tick["timestamp"].iloc[-1] < pd.Timestamp("2026-11-19", tz="UTC")

    manifest = json.loads((root / "manifest.json").read_text())
    entry = manifest["EURUSD"]
    assert entry["asset_class"] == "forex"
    assert entry["dukascopy_symbol"] == "EURUSD"
    assert "EURUSD_TICK_2026_11.parquet" in entry["files"]
    assert "EURUSD_S1_2026_11.parquet" in entry["files"]
    assert pipeline.verify_manifest(data) == []

    # Identical rerun is a no-op. Tick scopes require an explicit start
    # date, so the rerun repeats the same window rather than omitting it.
    rep2 = pipeline.update_dataset(
        data,
        symbols=["EURUSD"],
        start="2026-11-16",
        end="2026-11-19",
        raw_dir=raw,
        fetcher=candle_fetcher,
        tick_fetcher=tick_fetcher,
        timeframes=["tick", "s1"],
    )
    (sym,) = rep2.symbols
    assert sym.status == "up-to-date"


def test_tick_scope_requires_an_explicit_start(tmp_path):
    """A tick/s1 request without ``start`` would fetch every hourly tick
    file since the instrument's first tick — years of data. The pipeline
    refuses it loudly; candle scopes keep the incremental default (#488
    review)."""
    data = tmp_path / "data"
    raw = tmp_path / "raw"
    tick_fetcher = FakeTickFetcher({})

    for scope in (["tick"], ["s1"], ["tick", "s1"], "tick,s1"):
        with pytest.raises(ValueError, match="explicit start date"):
            pipeline.update_dataset(
                data,
                symbols=["EURUSD"],
                end="2026-11-19",
                raw_dir=raw,
                tick_fetcher=tick_fetcher,
                timeframes=scope,
            )
    assert tick_fetcher.calls == []

    # Candle-only scopes are unaffected: no start still means incremental.
    candle_fetcher = FakeFetcher(_fixture_days(date(2026, 11, 16), 3))
    pipeline.update_dataset(
        data,
        symbols=["EURUSD"],
        start="2026-11-16",
        end="2026-11-19",
        raw_dir=raw,
        fetcher=candle_fetcher,
        timeframes=["m1"],
    )
    rep = pipeline.update_dataset(
        data,
        symbols=["EURUSD"],
        end="2026-11-19",
        raw_dir=raw,
        fetcher=candle_fetcher,
        timeframes=["m1"],
    )
    assert rep.ok


def test_tick_scoped_run_preserves_rows_outside_fetch_window(tmp_path):
    """Extending tick coverage refetches only the requested window; rows
    outside ``[start, end)`` in a touched month segment survive."""
    data = tmp_path / "data"
    root = ohlcv_store.source_dir(data, "dukascopy")
    raw = tmp_path / "raw"
    tick_hours = _tick_fixture(date(2026, 11, 16), 4)
    tick_fetcher = FakeTickFetcher(tick_hours)

    pipeline.update_dataset(
        data,
        symbols=["EURUSD"],
        start="2026-11-16",
        end="2026-11-20",
        raw_dir=raw,
        tick_fetcher=tick_fetcher,
        timeframes=["tick"],
    )
    first = pd.read_parquet(root / "EURUSD" / "EURUSD_TICK_2026_11.parquet")
    first_last = first["timestamp"].iloc[-1]

    # Second run only refetches the last day; earlier ticks must remain.
    rep = pipeline.update_dataset(
        data,
        symbols=["EURUSD"],
        start="2026-11-19",
        end="2026-11-20",
        raw_dir=raw,
        tick_fetcher=tick_fetcher,
        timeframes=["tick"],
    )
    assert rep.ok
    second = pd.read_parquet(root / "EURUSD" / "EURUSD_TICK_2026_11.parquet")
    kept = second[second["timestamp"] < pd.Timestamp("2026-11-19", tz="UTC")]
    pd.testing.assert_frame_equal(
        kept.reset_index(drop=True),
        first[first["timestamp"] < pd.Timestamp("2026-11-19", tz="UTC")].reset_index(
            drop=True
        ),
        check_dtype=False,
    )
    assert second["timestamp"].iloc[-1] >= first_last


def test_tick_scope_allows_non_adjacent_months(tmp_path):
    """Tick/S1 monthly segments are independent files: a later window that
    does not overlap stored tick data fetches only itself instead of
    failing the run on the gap (#488 review)."""
    data = tmp_path / "data"
    root = ohlcv_store.source_dir(data, "dukascopy")
    raw = tmp_path / "raw"
    hours = {
        **_tick_fixture(date(2026, 1, 5), 3),
        **_tick_fixture(date(2026, 6, 1), 3),
    }
    tick_fetcher = FakeTickFetcher(hours)

    rep1 = pipeline.update_dataset(
        data,
        symbols=["EURUSD"],
        start="2026-01-05",
        end="2026-01-08",
        raw_dir=raw,
        tick_fetcher=tick_fetcher,
        timeframes=["tick"],
    )
    assert rep1.ok
    jan_path = root / "EURUSD" / "EURUSD_TICK_2026_01.parquet"
    assert jan_path.exists()
    jan_bytes = jan_path.read_bytes()

    # June does not touch January's segment and must not fail on the gap.
    rep2 = pipeline.update_dataset(
        data,
        symbols=["EURUSD"],
        start="2026-06-01",
        end="2026-06-04",
        raw_dir=raw,
        tick_fetcher=tick_fetcher,
        timeframes=["tick"],
    )
    assert rep2.ok
    # "Fetches only itself" means the June run issues exactly one tick
    # fetch for the June window — no backward extension into January, which
    # would cost months of hourly bi5 files (#488 review).
    assert tick_fetcher.calls == [
        ("EURUSD", date(2026, 1, 5), date(2026, 1, 8)),
        ("EURUSD", date(2026, 6, 1), date(2026, 6, 4)),
    ]
    jun_path = root / "EURUSD" / "EURUSD_TICK_2026_06.parquet"
    assert jun_path.exists()

    assert jan_path.read_bytes() == jan_bytes
    jan = pd.read_parquet(jan_path)
    assert jan["timestamp"].iloc[-1] < pd.Timestamp("2026-02-01", tz="UTC")
    assert pipeline.verify_manifest(data) == []


def test_candle_scope_extends_fetch_to_cover_gap(tmp_path):
    """A requested start after the last published bar used to fail the run.
    Candle frames merge across the whole window, so the fetch now extends
    back to the stored end — filling the gap — and logs the extension
    (#488 review)."""
    data = tmp_path / "data"
    root = ohlcv_store.source_dir(data, "dukascopy")
    raw = tmp_path / "raw"

    # First publish: Mon 2026-01-05 .. Fri 2026-01-09.
    days = _fixture_days(date(2026, 1, 5), 5)
    fetcher = FakeFetcher(days)
    rep1 = pipeline.update_dataset(
        data,
        symbols=["EURUSD"],
        start="2026-01-05",
        end="2026-01-10",
        raw_dir=raw,
        fetcher=fetcher,
        timeframes=["m1"],
    )
    assert rep1.ok

    # Second request starts Mon 2026-01-19 — two weekends past the stored
    # end. The gap week (Jan 12-16) must be fetched too or the M1 frame
    # would publish across a hole.
    gap_days = {}
    for chunk in (
        _fixture_days(date(2026, 1, 9), 1),  # stored end day is refetched
        _fixture_days(date(2026, 1, 11), 1),  # Sunday: FX opens ~22:00 UTC
        _fixture_days(date(2026, 1, 12), 5),
        _fixture_days(date(2026, 1, 18), 1),  # second Sunday
        _fixture_days(date(2026, 1, 19), 3),
    ):
        gap_days.update(chunk)
    fetcher2 = FakeFetcher(gap_days)
    logs: list[str] = []
    rep2 = pipeline.update_dataset(
        data,
        symbols=["EURUSD"],
        start="2026-01-19",
        end="2026-01-22",
        raw_dir=raw,
        fetcher=fetcher2,
        timeframes=["m1"],
        log=logs.append,
    )
    assert rep2.ok
    assert any("extending the fetch back" in line for line in logs), logs
    # The fetch really covered the gap: it started at the stored end
    # (2026-01-09), not at the requested 2026-01-19.
    assert fetcher2.calls == [("EURUSD", date(2026, 1, 9), date(2026, 1, 22))]

    m1 = pd.read_parquet(root / "EURUSD" / "EURUSD_M1.parquet")
    ts = pd.to_datetime(m1["timestamp"], utc=True)
    assert ts.iloc[-1] >= pd.Timestamp("2026-01-21", tz="UTC")
    # No hole: every weekday in the extended window has bars.
    covered = set(ts.dt.date)
    for day in (
        date(2026, 1, 12),
        date(2026, 1, 13),
        date(2026, 1, 14),
        date(2026, 1, 15),
        date(2026, 1, 16),
    ):
        assert day in covered


def test_candle_scope_extends_fetch_forward_to_cover_gap(tmp_path):
    """Mirror of the after-the-end gap-fill: a requested window that ends
    before the stored first bar used to publish M1 and every higher
    timeframe across a hole. The fetch now extends forward to cover the
    gap through the first stored day (#488 review)."""
    data = tmp_path / "data"
    root = ohlcv_store.source_dir(data, "dukascopy")
    raw = tmp_path / "raw"

    # First publish: Sun 2026-01-18 .. Fri 2026-01-23.
    days = _fixture_days(date(2026, 1, 18), 6)
    fetcher = FakeFetcher(days)
    rep1 = pipeline.update_dataset(
        data,
        symbols=["EURUSD"],
        start="2026-01-18",
        end="2026-01-24",
        raw_dir=raw,
        fetcher=fetcher,
        timeframes=["m1", "h1", "d1"],
    )
    assert rep1.ok
    m1_before = pd.read_parquet(root / "EURUSD" / "EURUSD_M1.parquet")
    stored_tail = m1_before[
        pd.to_datetime(m1_before["timestamp"], utc=True)
        >= pd.Timestamp("2026-01-19", tz="UTC")
    ]

    # Second request ends Fri 2026-01-09 — before the stored first bar.
    # Without the forward extension the merged M1 keeps a hole over
    # Jan 9-17 (weekdays Jan 12-16) and every resampled TF inherits it.
    gap_days = _fixture_days(date(2026, 1, 4), 15)  # Jan 4 .. Jan 18
    fetcher2 = FakeFetcher(gap_days)
    logs: list[str] = []
    rep2 = pipeline.update_dataset(
        data,
        symbols=["EURUSD"],
        start="2026-01-04",
        end="2026-01-09",
        raw_dir=raw,
        fetcher=fetcher2,
        timeframes=["m1", "h1", "d1"],
        log=logs.append,
    )
    assert rep2.ok
    assert any("extending the fetch forward" in line for line in logs), logs
    # The fetch really covered the gap: it ended on the stored first day
    # (2026-01-19 exclusive), not on the requested 2026-01-09.
    assert fetcher2.calls == [("EURUSD", date(2026, 1, 4), date(2026, 1, 19))]

    expected_days = {
        date(2026, 1, d)
        for d in range(5, 24)
        if date(2026, 1, d).weekday() < 5
    }
    for tf in ("M1", "H1", "D1"):
        df = pd.read_parquet(root / "EURUSD" / f"EURUSD_{tf}.parquet")
        covered = set(pd.to_datetime(df["timestamp"], utc=True).dt.date)
        missing = expected_days - covered
        assert not missing, f"{tf} has a hole on {sorted(missing)}"

    # Rows stored before the run are untouched: everything at/after the
    # first day past the extended fetch window is byte-identical data.
    m1_after = pd.read_parquet(root / "EURUSD" / "EURUSD_M1.parquet")
    after_tail = m1_after[
        pd.to_datetime(m1_after["timestamp"], utc=True)
        >= pd.Timestamp("2026-01-19", tz="UTC")
    ]
    pd.testing.assert_frame_equal(
        after_tail.reset_index(drop=True),
        stored_tail.reset_index(drop=True),
        check_dtype=False,
    )
    assert pipeline.verify_manifest(data) == []


def test_scoped_download_reaches_back_to_feed_inception(tmp_path):
    """A manual/scoped download honours the requested start back to the
    instrument's feed inception: ``DATASET_START`` is only the default
    floor for open-ended runs, so a pre-2015 request must actually fetch
    that window instead of silently clamping to 2015-01-01 and reporting
    ``up-to-date`` (#489)."""
    data = tmp_path / "data"
    root = ohlcv_store.source_dir(data, "dukascopy")
    raw = tmp_path / "raw"

    # Stored dataset begins 2015-01-01, like the production GBPUSD M1 file.
    days = _fixture_days(date(2015, 1, 1), 4, duk="GBPUSD")
    fetcher = FakeFetcher(days)
    rep1 = pipeline.update_dataset(
        data,
        symbols=["GBPUSD"],
        start="2015-01-01",
        end="2015-01-05",
        raw_dir=raw,
        fetcher=fetcher,
        timeframes=["m1", "h1"],
    )
    assert rep1.ok
    m1_before = pd.read_parquet(root / "GBPUSD" / "GBPUSD_M1.parquet")
    # Rows at/after the gap-fill's exclusive end are outside the refetched
    # window, so they must survive the merge byte-identical.
    stored_rows = m1_before[
        pd.to_datetime(m1_before["timestamp"], utc=True)
        >= pd.Timestamp("2015-01-02", tz="UTC")
    ]

    # Request the week before the stored data (2014-12-11 -> 12-18,
    # exclusive end 12-19). The forward gap-fill extends the fetch through
    # the first stored day; the requested start must NOT be clamped to
    # DATASET_START because the feed serves GBPUSD since 2003-05-04.
    gap_days = _fixture_days(date(2014, 12, 11), 22, duk="GBPUSD")
    fetcher2 = FakeFetcher(gap_days)
    logs: list[str] = []
    rep2 = pipeline.update_dataset(
        data,
        symbols=["GBPUSD"],
        start="2014-12-11",
        end="2014-12-19",
        raw_dir=raw,
        fetcher=fetcher2,
        timeframes=["m1", "h1"],
        log=logs.append,
    )
    assert rep2.ok
    assert any("extending the fetch forward" in line for line in logs), logs
    # The fetch really covered the requested window: it started at the
    # requested 2014-12-11 (before DATASET_START) and ran through the
    # first stored day so the merged file stays contiguous.
    assert fetcher2.calls == [
        ("GBPUSD", date(2014, 12, 11), date(2015, 1, 2))
    ]

    m1_after = pd.read_parquet(root / "GBPUSD" / "GBPUSD_M1.parquet")
    ts = pd.to_datetime(m1_after["timestamp"], utc=True)
    assert ts.iloc[0] <= pd.Timestamp("2014-12-11", tz="UTC")
    # Stored rows are untouched: everything at/after the extended fetch
    # window's end is byte-identical data.
    after_tail = m1_after[ts >= pd.Timestamp("2015-01-02", tz="UTC")]
    pd.testing.assert_frame_equal(
        after_tail.reset_index(drop=True),
        stored_rows.reset_index(drop=True),
        check_dtype=False,
    )
    assert pipeline.verify_manifest(data) == []


def test_scoped_download_before_feed_inception_fails(tmp_path):
    """A requested window entirely before the instrument's feed inception
    can never be served; the run must fail loudly instead of publishing
    nothing and reporting ``up-to-date`` (#489)."""
    data = tmp_path / "data"
    raw = tmp_path / "raw"
    fetcher = FakeFetcher(_fixture_days(date(2000, 1, 3), 5, duk="GBPUSD"))
    with pytest.raises(pipeline.IncompleteFetchError, match="2003-05-04"):
        pipeline.update_dataset(
            data,
            symbols=["GBPUSD"],
            start="2000-01-03",
            end="2000-01-08",
            raw_dir=raw,
            fetcher=fetcher,
            timeframes=["m1"],
        )
    # Nothing was fetched or published for the impossible window.
    assert fetcher.calls == []
    root = ohlcv_store.source_dir(data, "dukascopy")
    assert not (root / "manifest.json").exists()


def test_open_ended_download_still_floors_at_dataset_start(
    tmp_path, monkeypatch
):
    """``DATASET_START`` remains the floor when no start is requested —
    the weekly job's incremental default — even though the instrument's
    feed inception is earlier (#489)."""
    data = tmp_path / "data"
    raw = tmp_path / "raw"
    monkeypatch.setattr(pipeline, "DATASET_START", date(2026, 11, 16))
    days = _fixture_days(date(2026, 11, 16), 3, duk="GBPUSD")
    fetcher = FakeFetcher(days)
    rep = pipeline.update_dataset(
        data,
        symbols=["GBPUSD"],
        end="2026-11-19",
        raw_dir=raw,
        fetcher=fetcher,
        timeframes=["m1"],
    )
    assert rep.ok
    # GBPUSD's feed inception is 2003-05-04, but an open-ended run still
    # starts at the dataset floor, not the inception.
    assert fetcher.calls == [("GBPUSD", date(2026, 11, 16), date(2026, 11, 19))]


def test_new_registry_symbol_publishes_with_derived_asset_class(tmp_path):
    """A first download of a non-weekly-16 instrument creates its manifest
    entry with the registry's asset class and feed code."""
    data = tmp_path / "data"
    root = ohlcv_store.source_dir(data, "dukascopy")
    raw = tmp_path / "raw"
    days = _fixture_days(date(2026, 11, 16), 3, duk="AAPLUSUSD")
    fetcher = FakeFetcher(days)

    rep = pipeline.update_dataset(
        data,
        symbols=["AAPLUSUSD"],
        start="2026-11-16",
        end="2026-11-19",
        raw_dir=raw,
        fetcher=fetcher,
        timeframes=["m1"],
    )
    assert rep.ok
    manifest = json.loads((root / "manifest.json").read_text())
    entry = manifest["AAPLUSUSD"]
    assert entry["asset_class"] == "equity"
    assert entry["dukascopy_symbol"] == "AAPLUSUSD"
    assert "AAPLUSUSD_M1.parquet" in entry["files"]


def test_instruments_alias_inputs_resolve_start_date_and_asset_class():
    """``start_date_for``/``asset_class_for`` accept alias spellings: a
    caller passing ``US100`` gets NAS100's start date and asset class
    rather than a misleading ``None``/fallback (#488)."""
    from data_tools.dukascopy import instruments, pipeline

    nas100 = instruments.resolve("NAS100")
    assert nas100 is not None
    assert instruments.start_date_for("US100") == nas100.start_tick
    assert instruments.start_date_for("NOSUCHSYM") is None
    assert pipeline.asset_class_for("US100") == "indices"


def test_monthly_alias_maps_onto_mn1_both_directions():
    """``monthly`` is the constants-layer alias for mn1: it must resolve to
    the canonical genesis spelling and back to the platform token so the
    viewer, CLI and pipeline all serve the same dataset (#488)."""
    from data_tools.dukascopy import convert

    assert convert.genesis_timeframe_spelling("monthly") == "mn1"
    assert convert.platform_timeframe_spelling("monthly") == "mn1"
    assert convert.genesis_spelling_known("monthly")
    assert convert.platform_timeframe_spelling("mn1") == "mn1"
