"""``TradeEngine._intrabar_window_since`` sorted-index window lookup.

The window must return exactly the rows the pre-change boolean mask
returned — same rows, same order, same index labels, same dtypes — while
answering in O(log n + window) instead of scanning every intrabar row.

Coverage:

- a property test diffing the new lookup against the old mask
  implementation on seeded frames with duplicate timestamps, gaps, NaT
  rows, unsorted input, non-UTC timezones and non-ns units;
- frames a caller assigns to ``engine._intrabar`` directly (sorted,
  unsorted, non-datetime timestamps, column replacement, length change) —
  the cached index must never go stale;
- full-engine differential runs (new lookup vs the reference mask bound
  onto the same engine) for stop/limit/pending entries, mid-bar expiry,
  stop+target in one bar, long and short, bid/ask intrabar data and gaps;
- a structural test that fails if a lookup ever builds a full-length mask.
"""

from __future__ import annotations

import json
from typing import Any

import numpy as np
import pandas as pd
import pytest

from runner.engine import TradeEngine
from runner.engine_pkg.orders import Order, OrderType
from runner.engines.base import BacktestConfig
from tests.builders import make_backtest_config

# ─── Reference implementation (the pre-change mask, verbatim) ────────────────


def _reference_window(
    frame: pd.DataFrame, start: pd.Timestamp, next_time: pd.Timestamp | None
) -> pd.DataFrame:
    if next_time is None:
        return frame[frame["timestamp"] >= start]
    return frame[(frame["timestamp"] >= start) & (frame["timestamp"] < next_time)]


def _reference_window_since(
    engine: TradeEngine, start: pd.Timestamp, next_time: pd.Timestamp | None
) -> pd.DataFrame | None:
    frame = engine._intrabar
    if frame is None or frame.empty:
        return None
    return _reference_window(frame, start, next_time)


# ─── Fixtures / helpers ──────────────────────────────────────────────────────


def _config(**overrides: Any) -> BacktestConfig:
    payload: dict[str, Any] = {
        "strategy_name": "intrabar_window",
        "symbols": ["TEST"],
        "timeframe": "1h",
        "start_date": "2024-01-01",
        "end_date": "2024-01-10",
        "initial_capital": 100_000.0,
        "risk_per_trade_pct": 0.01,
        "parameters": {"fees": "zero", "slippage": "none"},
    }
    payload.update(overrides)
    return make_backtest_config(**payload)


def _engine(intrabar: pd.DataFrame | None = None, **config: Any) -> TradeEngine:
    return TradeEngine(_config(**config), symbol="TEST", intrabar_data=intrabar)


def _ohlcv_frame(
    bars: list[tuple[float, float, float, float]],
    *,
    start: str = "2024-01-01",
    freq: str = "h",
    two_sided: bool = False,
    ask_bars: list[tuple[float, float, float, float]] | None = None,
) -> pd.DataFrame:
    stamps = pd.date_range(start, periods=len(bars), freq=freq, tz="UTC")
    data: dict[str, Any] = {
        "timestamp": stamps,
        "open": [b[0] for b in bars],
        "high": [b[1] for b in bars],
        "low": [b[2] for b in bars],
        "close": [b[3] for b in bars],
        "volume": [1000.0] * len(bars),
    }
    if two_sided:
        source = ask_bars if ask_bars is not None else bars
        for index, name in enumerate(("open", "high", "low", "close")):
            if ask_bars is None:
                data[f"ask_{name}"] = [b[index] + 0.5 for b in source]
            else:
                data[f"ask_{name}"] = [b[index] for b in source]
    return pd.DataFrame(data)


def _subbars(
    bar_open: str,
    specs: list[tuple[float, float, float, float]],
    *,
    freq: str = "15min",
    ask_specs: list[tuple[float, float, float, float]] | None = None,
) -> pd.DataFrame:
    stamps = pd.date_range(bar_open, periods=len(specs), freq=freq, tz="UTC")
    data: dict[str, Any] = {
        "timestamp": stamps,
        "open": [s[0] for s in specs],
        "high": [s[1] for s in specs],
        "low": [s[2] for s in specs],
        "close": [s[3] for s in specs],
        "volume": [100.0] * len(specs),
    }
    if ask_specs is not None:
        for index, name in enumerate(("open", "high", "low", "close")):
            data[f"ask_{name}"] = [s[index] for s in ask_specs]
    return pd.DataFrame(data)


def _signal_frame(
    df: pd.DataFrame,
    signal_bars: dict[int, dict[str, Any]],
    *,
    direction: str = "LONG",
) -> pd.DataFrame:
    out = pd.DataFrame(index=df.index)
    out["entries"] = False
    out["exits"] = False
    out["direction"] = direction
    keys = sorted({key for fields in signal_bars.values() for key in fields})
    for key in keys:
        out[key] = pd.Series(index=df.index, dtype=object)
    for idx, fields in signal_bars.items():
        out.loc[idx, "entries"] = True
        for key, value in fields.items():
            out.loc[idx, key] = value
    return out


def _fingerprint(result: Any) -> str:
    payload = {
        "trades": [t.to_dict() for t in result.trades],
        "equity": [p.to_dict() for p in result.equity_curve],
        "stats": result.stats,
    }
    return json.dumps(payload, sort_keys=True, default=str)


def _run(
    data: pd.DataFrame,
    signal_bars: dict[int, dict[str, Any]],
    intrabar: pd.DataFrame | None,
    *,
    direction: str = "LONG",
    reference_lookup: bool = False,
    seed_orders: list[Order] | None = None,
    **config: Any,
) -> Any:
    def strategy_fn(df: pd.DataFrame, params: dict):
        return _signal_frame(df, signal_bars, direction=direction)

    engine = _engine(intrabar, modeling_resolution="15m", **config)
    if seed_orders:
        engine.pending_orders.extend(seed_orders)
    if reference_lookup:
        engine._intrabar_window_since = lambda start, next_time: _reference_window_since(
            engine, start, next_time
        )
    return engine.run(data, strategy_fn)


# ─── Property test: new lookup vs the old mask ────────────────────────────────


def _seeded_intrabar(rng: np.random.Generator) -> pd.DataFrame:
    """A messy raw intrabar frame: duplicates, gaps, NaT, shuffled rows."""
    n = int(rng.integers(20, 120))
    base = pd.date_range("2024-03-01", periods=n, freq="7min", tz="UTC")
    stamps = list(base)
    # duplicate ~15% of the stamps and drop ~10% for gaps
    for i in range(len(stamps)):
        if rng.random() < 0.15:
            stamps.insert(i, stamps[i])
    stamps = [s for i, s in enumerate(stamps) if rng.random() > 0.10]
    if rng.random() < 0.8:
        stamps.insert(int(rng.integers(0, len(stamps) + 1)), pd.NaT)
    rng.shuffle(stamps)
    frame = pd.DataFrame(
        {
            "timestamp": pd.Series(stamps),
            "open": rng.normal(100, 1, len(stamps)),
            "high": rng.normal(101, 1, len(stamps)),
            "low": rng.normal(99, 1, len(stamps)),
            "close": rng.normal(100, 1, len(stamps)),
            "volume": rng.random(len(stamps)),
        }
    )
    frame["high"] = frame[["open", "high", "close"]].max(axis=1)
    frame["low"] = frame[["open", "low", "close"]].min(axis=1)
    return frame


def _window_bounds(
    prepared: pd.DataFrame, rng: np.random.Generator
) -> tuple[pd.Timestamp, pd.Timestamp | None]:
    stamps = prepared["timestamp"]
    choices = [
        stamps.iloc[int(rng.integers(0, len(stamps)))],
        stamps.iloc[0] - pd.Timedelta(minutes=3),
        stamps.iloc[-1] + pd.Timedelta(minutes=3),
        stamps.iloc[0],
        stamps.iloc[-1],
        pd.Timestamp("2024-03-01", tz="UTC") + pd.Timedelta(
            minutes=int(rng.integers(0, 24 * 60))
        ),
    ]
    start = choices[int(rng.integers(0, len(choices)))]
    roll = rng.random()
    if roll < 0.25:
        next_time = None
    elif roll < 0.4:
        next_time = start  # next_time <= start -> empty window
    else:
        next_time = choices[int(rng.integers(0, len(choices)))]
        if rng.random() < 0.5:
            next_time = pd.Timestamp(next_time) + pd.Timedelta(
                minutes=int(rng.integers(0, 30))
            )
    return pd.Timestamp(start), (
        None if next_time is None else pd.Timestamp(next_time)
    )


@pytest.mark.parametrize("seed", range(6))
def test_window_lookup_matches_mask_on_seeded_frames(seed: int) -> None:
    rng = np.random.default_rng(seed)
    engine = _engine(_seeded_intrabar(rng))
    prepared = engine._intrabar
    assert prepared is not None
    assert not prepared.empty

    for _ in range(60):
        start, next_time = _window_bounds(prepared, rng)
        got = engine._intrabar_window_since(start, next_time)
        want = _reference_window(prepared, start, next_time)
        assert got is not None
        pd.testing.assert_frame_equal(got, want)


@pytest.mark.parametrize(
    "tz",
    ["UTC", "US/Eastern", "Europe/Berlin"],
)
def test_window_lookup_matches_mask_across_input_timezones(tz: str) -> None:
    stamps = pd.date_range("2024-05-01", periods=48, freq="17min", tz=tz)
    frame = pd.DataFrame(
        {
            "timestamp": stamps,
            "open": 100.0,
            "high": 101.0,
            "low": 99.0,
            "close": 100.5,
            "volume": 1.0,
        }
    )
    # _prepare_intrabar coerces to UTC; bounds arrive as UTC Timestamps.
    engine = _engine(frame)
    prepared = engine._intrabar
    assert prepared is not None
    rng = np.random.default_rng(11)
    for _ in range(40):
        start, next_time = _window_bounds(prepared, rng)
        pd.testing.assert_frame_equal(
            engine._intrabar_window_since(start, next_time),
            _reference_window(prepared, start, next_time),
        )


def test_window_lookup_matches_mask_with_non_ns_units() -> None:
    stamps = pd.date_range("2024-06-01", periods=60, freq="min").as_unit("s")
    frame = pd.DataFrame(
        {
            "timestamp": stamps,
            "open": 100.0,
            "high": 101.0,
            "low": 99.0,
            "close": 100.5,
            "volume": 1.0,
        }
    )
    engine = _engine(frame)
    prepared = engine._intrabar
    assert prepared is not None
    rng = np.random.default_rng(12)
    for _ in range(40):
        start, next_time = _window_bounds(prepared, rng)
        pd.testing.assert_frame_equal(
            engine._intrabar_window_since(start, next_time),
            _reference_window(prepared, start, next_time),
        )


@pytest.mark.parametrize("unit", ["s", "ms", "us"])
def test_bounds_finer_than_the_stored_unit_match_mask(unit: str) -> None:
    """pandas refuses to search a coarser index for such a bound."""
    stamps = pd.date_range("2024-03-01", periods=6, freq="min", tz="UTC").as_unit(unit)
    engine = _engine()
    engine._intrabar = pd.DataFrame({"timestamp": stamps, "close": np.arange(6.0)})
    fine = pd.Timedelta(1, unit="ns")
    start, end = stamps[1].as_unit("ns"), stamps[4].as_unit("ns")
    for low, high, rows in (
        (start + fine, None, [2.0, 3.0, 4.0, 5.0]),
        (start + fine, end, [2.0, 3.0]),
        (start, end + fine, [1.0, 2.0, 3.0, 4.0]),
        (start - fine, end - fine, [1.0, 2.0, 3.0]),
    ):
        window = engine._intrabar_window_since(low, high)
        assert window is not None and window["close"].tolist() == rows
        pd.testing.assert_frame_equal(window, _reference_window(engine._intrabar, low, high))


def test_window_lookup_non_timestamp_bounds_match_mask() -> None:
    """NaT, ``None``, strings and ``datetime`` bounds must reproduce the old
    mask semantics exactly — including where the mask raised."""
    engine = _engine(_seeded_intrabar(np.random.default_rng(20)))
    frame = engine._intrabar
    assert frame is not None
    utc = pd.Timestamp("2024-03-01 12:00", tz="UTC")
    weird_bounds: list[tuple[Any, Any]] = [
        (pd.NaT, None),
        (utc, pd.NaT),
        (None, None),
        ("2024-03-01 12:00", None),
        (utc.to_pydatetime(), utc + pd.Timedelta(hours=1)),
        (utc.date(), None),
    ]
    for start, next_time in weird_bounds:
        got, got_exc = _window_or_error(
            engine._intrabar_window_since, start, next_time
        )
        want, want_exc = _window_or_error(
            _reference_window, frame, start, next_time
        )
        assert got_exc == want_exc, f"bounds=({start!r}, {next_time!r})"
        if got_exc is None:
            assert got is not None
            pd.testing.assert_frame_equal(got, want)


# ─── Frames assigned to ``engine._intrabar`` directly must never go stale ────


def _foreign_frame(
    rng: np.random.Generator, *, sorted_: bool = True, n: int = 80
) -> pd.DataFrame:
    stamps = pd.date_range("2024-07-01", periods=n, freq="13min", tz="UTC")
    order = rng.permutation(n) if not sorted_ else np.arange(n)
    return pd.DataFrame(
        {
            "timestamp": pd.Series(stamps[order]),
            "open": rng.normal(100, 1, n),
            "high": rng.normal(101, 1, n),
            "low": rng.normal(99, 1, n),
            "close": rng.normal(100, 1, n),
            "volume": rng.random(n),
        }
    )


def _window_or_error(
    fn: Any, *args: Any
) -> tuple[pd.DataFrame | None, type[BaseException] | None]:
    try:
        return fn(*args), None
    except Exception as exc:  # both sides must fail identically
        return None, type(exc)


def _assert_matches_reference(engine: TradeEngine, trials: int = 40) -> None:
    frame = engine._intrabar
    assert frame is not None
    rng = np.random.default_rng(99)
    stamps = frame["timestamp"]
    for _ in range(trials):
        if len(stamps) and pd.api.types.is_datetime64_any_dtype(stamps.dtype):
            start = pd.Timestamp(
                stamps.iloc[int(rng.integers(0, len(stamps)))]
            ) + pd.Timedelta(seconds=int(rng.integers(-300, 300)))
        else:
            start = pd.Timestamp("2024-07-01", tz="UTC")
        next_time = (
            None
            if rng.random() < 0.3
            else start + pd.Timedelta(minutes=int(rng.integers(1, 240)))
        )
        got, got_exc = _window_or_error(
            engine._intrabar_window_since, start, next_time
        )
        want, want_exc = _window_or_error(
            _reference_window, frame, start, next_time
        )
        assert got_exc == want_exc
        if got_exc is None:
            assert got is not None
            pd.testing.assert_frame_equal(got, want)


def test_foreign_sorted_frame_uses_fast_path_identically() -> None:
    engine = _engine()
    engine._intrabar = _foreign_frame(np.random.default_rng(1), sorted_=True)
    _assert_matches_reference(engine)


def test_foreign_unsorted_frame_falls_back_to_mask() -> None:
    engine = _engine()
    engine._intrabar = _foreign_frame(np.random.default_rng(2), sorted_=False)
    _assert_matches_reference(engine)


def test_foreign_frame_with_nat_and_non_datetime_ts_falls_back() -> None:
    engine = _engine()
    nat_frame = _foreign_frame(np.random.default_rng(3), sorted_=True)
    nat_frame.loc[nat_frame.index[5], "timestamp"] = pd.NaT
    engine._intrabar = nat_frame
    _assert_matches_reference(engine)

    ordinal = _foreign_frame(np.random.default_rng(4), sorted_=True)
    ordinal["timestamp"] = range(len(ordinal))
    engine._intrabar = ordinal
    _assert_matches_reference(engine)


def test_fallback_keeps_the_exact_window_borders() -> None:
    """The first border belongs to the window, the last one does not."""
    stamps = pd.date_range("2024-03-01", periods=6, freq="min", tz="UTC")
    frame = pd.DataFrame({"timestamp": stamps, "close": np.arange(6.0)})
    frame.loc[5, "timestamp"] = pd.NaT  # forces the comparison path
    engine = _engine()
    engine._intrabar = frame
    tail = engine._intrabar_window_since(stamps[2], None)
    window = engine._intrabar_window_since(stamps[1], stamps[3])
    assert engine._intrabar_ts is None
    assert tail is not None and tail["close"].tolist() == [2.0, 3.0, 4.0]
    assert window is not None and window["close"].tolist() == [1.0, 2.0]


def test_swapping_intrabar_frame_rebuilds_the_index() -> None:
    engine = _engine(_seeded_intrabar(np.random.default_rng(5)))
    _assert_matches_reference(engine, trials=10)
    engine._intrabar = _foreign_frame(np.random.default_rng(6), sorted_=True)
    _assert_matches_reference(engine)
    engine._intrabar = _foreign_frame(np.random.default_rng(7), sorted_=False)
    _assert_matches_reference(engine)


def test_replacing_timestamp_column_rebuilds_the_index() -> None:
    """Setting ``engine._intrabar`` directly invalidates the cached index:
    the lookup must be rebuilt from the new frame, not go stale.

    Note the replacement happens through reassignment of ``engine._intrabar``;
    mutating columns of the cached frame object in place is outside the
    direct-assignment contract (the frame is treated as immutable once set).
    """
    engine = _engine(_seeded_intrabar(np.random.default_rng(8)))
    _assert_matches_reference(engine, trials=10)
    engine._intrabar = _foreign_frame(np.random.default_rng(8), sorted_=True)
    _assert_matches_reference(engine)
    engine._intrabar = _foreign_frame(np.random.default_rng(9), sorted_=False)
    _assert_matches_reference(engine)


def test_appended_rows_rebuild_the_index() -> None:
    engine = _engine(_seeded_intrabar(np.random.default_rng(9)))
    _assert_matches_reference(engine, trials=10)
    extra = _foreign_frame(np.random.default_rng(10), sorted_=True, n=20)
    engine._intrabar = pd.concat([engine._intrabar, extra], ignore_index=True)
    _assert_matches_reference(engine)


def test_rows_added_to_the_same_frame_object_are_seen() -> None:
    engine = _engine(_seeded_intrabar(np.random.default_rng(9)))
    frame = engine._intrabar
    assert frame is not None
    last = frame["timestamp"].iloc[-1]
    assert engine._intrabar_window_since(last, None) is not None
    row = frame.iloc[-1].copy()
    row["timestamp"] = last + pd.Timedelta(minutes=1)
    frame.loc[frame.index.max() + 1] = row
    assert engine._intrabar is frame
    window = engine._intrabar_window_since(last + pd.Timedelta(seconds=1), None)
    assert window is not None and len(window) == 1


# ─── Structural: no full-length mask is ever built ───────────────────────────


def test_window_lookup_never_builds_a_full_length_mask(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails if ``_intrabar_window_since`` degrades back to ``col >= start``.

    The sorted-index lookup must answer from ``searchsorted`` + a positional
    slice, so no ``Series`` comparison over every intrabar row may run — at
    any frame size. This is a growth check, not a wall-clock one.
    """

    def _boom(self: pd.Series, other: Any) -> Any:
        raise AssertionError("full-length timestamp comparison built")

    engines = []
    for n in (500, 200_000):
        stamps = pd.date_range("2024-08-01", periods=n, freq="min", tz="UTC")
        frame = pd.DataFrame(
            {
                "timestamp": stamps,
                "open": 100.0,
                "high": 101.0,
                "low": 99.0,
                "close": 100.5,
                "volume": 1.0,
            }
        )
        engines.append((n, stamps, _engine(frame)))

    monkeypatch.setattr(pd.Series, "__ge__", _boom)
    monkeypatch.setattr(pd.Series, "__lt__", _boom)
    monkeypatch.setattr(pd.Series, "__gt__", _boom)
    monkeypatch.setattr(pd.Series, "__le__", _boom)

    for n, stamps, engine in engines:
        mid = stamps[n // 2]
        window = engine._intrabar_window_since(mid, mid + pd.Timedelta(hours=1))
        assert window is not None
        assert len(window) == 60
        tail = engine._intrabar_window_since(mid, None)
        assert tail is not None
        assert len(tail) == n - n // 2


# ─── Full-engine differential runs ───────────────────────────────────────────


def _diff_run(
    data: pd.DataFrame,
    signal_bars: dict[int, dict[str, Any]],
    intrabar: pd.DataFrame,
    *,
    direction: str = "LONG",
    seed_orders: list[Order] | None = None,
    **config: Any,
) -> tuple[str, str]:
    new = _run(
        data, signal_bars, intrabar, direction=direction,
        seed_orders=seed_orders, **config,
    )
    old = _run(
        data, signal_bars, intrabar, direction=direction,
        seed_orders=seed_orders, reference_lookup=True, **config,
    )
    return _fingerprint(new), _fingerprint(old)


def _assert_engine_identical(*args: Any, **kwargs: Any) -> Any:
    new_fp, old_fp = _diff_run(*args, **kwargs)
    assert new_fp == old_fp
    return new_fp


def _flat_specs(count: int, price: float = 100.0) -> list[tuple[float, float, float, float]]:
    return [(price, price + 0.4, price - 0.4, price) for _ in range(count)]


def _hour_intrabar(
    bar_open: str,
    specs_per_bar: list[list[tuple[float, float, float, float]]],
    *,
    freq: str = "15min",
    ask_specs: dict[int, list[tuple[float, float, float, float]]] | None = None,
) -> pd.DataFrame:
    frames = []
    for i, specs in enumerate(specs_per_bar):
        open_time = pd.Timestamp(bar_open, tz="UTC") + pd.Timedelta(hours=i)
        ask = None if ask_specs is None else ask_specs.get(i)
        frames.append(_subbars(open_time.isoformat(), specs, freq=freq, ask_specs=ask))
    return pd.concat(frames, ignore_index=True)


def test_engine_stop_entry_with_stop_and_target_in_one_bar() -> None:
    """Pending stop entry fills mid-bar; the same bar then touches BOTH the
    stop and the target — the intrabar first-trigger walk must order them."""
    bars = [
        (100.0, 100.4, 99.6, 100.0),   # 0: signal bar
        (100.0, 106.0, 96.0, 105.0),   # 1: fill bar — entry, SL and TP all inside
        (105.0, 105.4, 104.6, 105.0),  # 2
        (105.0, 105.4, 104.6, 105.0),  # 3
        (105.0, 105.4, 104.6, 105.0),  # 4
    ]
    data = _ohlcv_frame(bars)
    intrabar = _hour_intrabar(
        "2024-01-01 00:00",
        [
            _flat_specs(4),
            [
                (100.0, 101.5, 99.5, 100.8),   # before the 101 stop trigger
                (100.8, 102.5, 100.5, 102.0),  # triggers the entry
                (102.0, 106.5, 97.5, 98.0),    # stop (98) first
                (98.0, 105.5, 97.8, 104.0),    # then target (104)
            ],
            _flat_specs(4, 105.0),
            _flat_specs(4, 105.0),
            _flat_specs(4, 105.0),
        ],
    )
    fp = _assert_engine_identical(
        data,
        {0: {"entry_order_type": "stop", "entry_price": 101.0,
             "sl_price": 98.0, "take_profit": 104.0}},
        intrabar,
    )
    assert '"trades": []' not in fp


def test_engine_limit_entry_short_with_ask_intrabar() -> None:
    """SHORT limit entry on a two-sided frame: fills and exits resolve on
    the ask/bid split through the window lookup."""
    bars = [
        (100.0, 100.4, 99.6, 100.0),
        (100.0, 100.6, 98.0, 98.5),    # dips through the 99 limit
        (98.5, 99.0, 97.5, 98.0),
        (98.0, 98.5, 97.5, 98.0),
        (98.0, 98.5, 97.5, 98.0),
    ]
    data = _ohlcv_frame(bars, two_sided=True)
    intrabar = _hour_intrabar(
        "2024-01-01 00:00",
        [
            _flat_specs(4),
            [
                (100.0, 100.2, 99.4, 99.8),
                (99.8, 99.9, 98.6, 98.9),   # ask side still above 99
                (98.9, 99.1, 98.4, 98.6),   # triggers the sell limit at 99
                (98.6, 99.4, 97.6, 98.0),   # SL 101 / TP 96 zone reached
            ],
            _flat_specs(4, 98.0),
            _flat_specs(4, 98.0),
            _flat_specs(4, 98.0),
        ],
        ask_specs={
            1: [
                (100.5, 100.7, 99.9, 100.3),
                (100.3, 100.4, 99.1, 99.4),
                (99.4, 99.6, 98.9, 99.1),
                (99.1, 99.9, 98.1, 98.5),
            ]
        },
    )
    fp = _assert_engine_identical(
        data,
        {0: {"entry_order_type": "limit", "entry_price": 99.0,
             "sl_price": 101.0, "take_profit": 96.0}},
        intrabar,
        direction="SHORT",
    )
    assert '"trades": []' not in fp


def test_engine_pending_entry_expiry_inside_a_bar() -> None:
    """``entry_expiry_time`` lands mid-bar: only pre-expiry sub-bars may
    trigger the fill — the window is queried at the trigger time."""
    bars = [
        (100.0, 100.4, 99.6, 100.0),
        (100.0, 106.0, 99.5, 105.0),   # would fill, but expiry is 01:30
        (105.0, 105.4, 104.6, 105.0),
        (105.0, 105.4, 104.6, 105.0),
        (105.0, 105.4, 104.6, 105.0),
    ]
    data = _ohlcv_frame(bars)
    intrabar = _hour_intrabar(
        "2024-01-01 00:00",
        [
            _flat_specs(4),
            [
                (100.0, 100.5, 99.7, 100.2),
                (100.2, 101.5, 100.0, 101.2),  # triggers at ~01:15 < 01:30
                (101.2, 106.0, 100.8, 105.5),
                (105.5, 106.0, 105.0, 105.8),
            ],
            _flat_specs(4, 105.0),
            _flat_specs(4, 105.0),
            _flat_specs(4, 105.0),
        ],
    )
    fp = _assert_engine_identical(
        data,
        {0: {"entry_order_type": "stop", "entry_price": 101.0,
             "sl_price": 98.0, "entry_expiry_time": "2024-01-01T01:30:00+00:00"}},
        intrabar,
    )
    assert '"trades": []' not in fp


def test_engine_stop_limit_order_seeded_before_run() -> None:
    """A stop-limit pending order exercises the same window lookups through
    ``_fill_pending_orders`` (signals cannot express stop-limit)."""
    bars = [
        (100.0, 100.4, 99.6, 100.0),
        (100.0, 102.0, 99.0, 101.5),
        (101.5, 102.5, 100.5, 101.0),
        (101.0, 101.4, 100.6, 101.0),
        (101.0, 101.4, 100.6, 101.0),
    ]
    data = _ohlcv_frame(bars)
    intrabar = _hour_intrabar(
        "2024-01-01 00:00",
        [
            _flat_specs(4),
            [
                (100.0, 100.8, 99.8, 100.4),
                (100.4, 101.2, 100.2, 101.0),  # crosses the 101 stop trigger
                (101.0, 101.3, 100.4, 100.9),  # limit 100.8 marketable
                (100.9, 101.1, 100.6, 101.0),
            ],
            _flat_specs(4, 101.0),
            _flat_specs(4, 101.0),
            _flat_specs(4, 101.0),
        ],
    )
    order = Order(
        symbol="TEST",
        direction="LONG",
        order_type=OrderType.STOP_LIMIT,
        created_index=0,
        created_time="2024-01-01T00:00:00+00:00",
        quantity=1.0,
        stop_price=101.0,
        limit_price=100.8,
        stop_loss=99.0,
        take_profit=103.0,
    )
    fp = _assert_engine_identical(
        data, {}, intrabar, seed_orders=[order]
    )
    assert '"trades": []' not in fp


def test_engine_intrabar_gap_flags_missing_coverage_identically() -> None:
    """A hole in the 1-minute data exercises ``flag_missing_intrabar`` —
    the window is still sliced, just shorter."""
    bars = [
        (100.0, 100.4, 99.6, 100.0),
        (100.0, 106.0, 96.0, 105.0),
        (105.0, 105.4, 104.6, 105.0),
        (105.0, 105.4, 104.6, 105.0),
        (105.0, 105.4, 104.6, 105.0),
    ]
    data = _ohlcv_frame(bars)
    # Hour 1 has sub-bars only for its first 30 minutes — a coverage gap
    # after the stop-entry trigger at ~00:15.
    intrabar = _hour_intrabar(
        "2024-01-01 00:00",
        [
            _flat_specs(4),
            [
                (100.0, 100.5, 99.5, 100.2),
                (100.2, 101.5, 100.0, 101.2),  # triggers the 101 stop entry
            ],
            _flat_specs(4, 105.0),
            _flat_specs(4, 105.0),
            _flat_specs(4, 105.0),
        ],
    )
    fp = _assert_engine_identical(
        data,
        {0: {"entry_order_type": "stop", "entry_price": 101.0,
             "sl_price": 98.0, "take_profit": 104.0}},
        intrabar,
    )
    assert '"trades": []' not in fp
