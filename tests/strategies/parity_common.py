"""Shared helpers for the generate_signals old-vs-new differential tests.

The numpy-loop optimisation of the session strategies must keep ``generate_signals``
bit-identical. Each ``test_*_signal_parity.py`` module loads the frozen pre-change
implementation from ``tests/strategies/frozen/`` and the live one from
``strategies/`` and compares every output on seeded frames.
"""

from __future__ import annotations

import importlib
import importlib.util
from pathlib import Path

import numpy as np
import pandas as pd
import pandas.testing as tm

FROZEN_DIR = Path(__file__).resolve().parent / "frozen"
REPO_ROOT = Path(__file__).resolve().parents[2]


def load_frozen(stem: str):
    """Import ``tests/strategies/frozen/<stem>.py`` as a module."""
    spec = importlib.util.spec_from_file_location(stem, FROZEN_DIR / f"{stem}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def load_live(strategy: str):
    """Import ``strategies/<strategy>/<strategy>.py`` and return generate_signals."""
    return importlib.import_module(
        f"strategies.{strategy}.{strategy}"
    ).generate_signals


def missing_sentinels(series: pd.Series) -> list[str]:
    """repr() of every missing value in ``series`` (catches NaN vs None drift)."""
    return [repr(v) for v in series.array if pd.isna(v)]


def assert_signal_outputs_equal(old, new) -> None:
    """Compare two ``generate_signals`` 4-tuples exactly.

    ``entries``/``exits`` and every indicator must match with
    ``check_exact=True, check_dtype=True, check_names=True``; object columns
    must carry the same missing-value sentinel (``nan`` vs ``None``); drawings
    must be equal dict-for-dict.
    """
    old_entries, old_exits, old_ind, old_draw = old
    new_entries, new_exits, new_ind, new_draw = new

    tm.assert_series_equal(
        old_entries, new_entries, check_exact=True, check_dtype=True, check_names=True
    )
    tm.assert_series_equal(
        old_exits, new_exits, check_exact=True, check_dtype=True, check_names=True
    )
    assert set(old_ind) == set(new_ind), (
        f"indicator keys differ: {sorted(set(old_ind) ^ set(new_ind))}"
    )
    for key in old_ind:
        if not isinstance(old_ind[key], pd.Series):
            assert type(old_ind[key]) is type(new_ind[key])
            assert old_ind[key] == new_ind[key], f"indicator {key!r}"
            continue
        tm.assert_series_equal(
            old_ind[key],
            new_ind[key],
            check_exact=True,
            check_dtype=True,
            check_names=True,
            obj=f"indicator {key!r}",
        )
        if old_ind[key].dtype == object:
            assert missing_sentinels(old_ind[key]) == missing_sentinels(
                new_ind[key]
            ), f"indicator {key!r}: missing-value sentinel changed"
    assert old_draw == new_draw


def assert_same_outcome(old_call, new_call) -> None:
    """Same signals, or the same refusal (very short frames raise)."""

    def _outcome(call):
        try:
            return "signals", call()
        except Exception as exc:  # noqa: BLE001 - the refusal is what is compared
            return "refused", (type(exc), str(exc))

    old_kind, old = _outcome(old_call)
    new_kind, new = _outcome(new_call)
    assert new_kind == old_kind
    if old_kind == "signals":
        assert_signal_outputs_equal(old, new)
    else:
        assert new == old


def session_timestamps(
    days: list[str],
    freq: str = "5min",
    day_start: str = "08:00",
    day_end: str | dict[str, str] = "17:00",
    tz: str = "America/New_York",
) -> pd.DatetimeIndex:
    """Bar-start timestamps for ``days`` (YYYY-MM-DD) between day_start/day_end in ``tz``.

    ``day_end`` is exclusive; a dict maps individual dates to their own end
    (half days). Skips nothing itself — pass the day list already filtered
    for weekends/holidays.
    """
    step = pd.Timedelta(freq)
    stamps: list[pd.Timestamp] = []
    start_min = int(day_start.split(":")[0]) * 60 + int(day_start.split(":")[1])

    def _end_min(day: str) -> int:
        end = day_end.get(day, "17:00") if isinstance(day_end, dict) else day_end
        return int(end.split(":")[0]) * 60 + int(end.split(":")[1])

    for day in days:
        midnight = pd.Timestamp(f"{day} 00:00", tz=tz)
        t = midnight + pd.Timedelta(minutes=start_min)
        while t < midnight + pd.Timedelta(minutes=_end_min(day)):
            stamps.append(t)
            t += step
    return pd.DatetimeIndex(stamps)


def weekdays(start: str, count: int, skip: set[str] | None = None) -> list[str]:
    """``count`` weekday dates (YYYY-MM-DD) from ``start``, minus ``skip``."""
    skip = skip or set()
    out: list[str] = []
    day = pd.Timestamp(start)
    while len(out) < count:
        if day.weekday() < 5 and day.strftime("%Y-%m-%d") not in skip:
            out.append(day.strftime("%Y-%m-%d"))
        day += pd.Timedelta(days=1)
    return out


def make_ohlcv_frame(
    timestamps: pd.DatetimeIndex,
    closes: np.ndarray,
    *,
    seed: int = 7,
    spread: float = 0.2,
    volume: bool = True,
    volume_nan: bool = False,
    index=None,
    timestamp_col: bool = True,
    trading_start: str | None = None,
) -> pd.DataFrame:
    """Build an OHLCV frame from bar-start timestamps and a close array.

    ``open`` is the previous bar's close (first bar opens at its close minus a
    small offset), ``high``/``low`` pad by ``spread`` — deterministic, no RNG.
    """
    n = len(closes)
    closes = np.asarray(closes, dtype=float)
    opens = np.empty(n)
    opens[0] = closes[0] - spread * 0.5
    opens[1:] = closes[:-1]
    high = np.maximum(opens, closes) + spread
    low = np.minimum(opens, closes) - spread
    data: dict[str, object] = {}
    if timestamp_col:
        data["timestamp"] = timestamps
    data.update(
        {
            "open": opens,
            "high": high,
            "low": low,
            "close": closes,
        }
    )
    if volume:
        rng = np.random.default_rng(seed)
        vol = rng.uniform(100.0, 1000.0, n)
        if volume_nan:
            vol[:: max(1, n // 17)] = np.nan
        data["volume"] = vol
    df = pd.DataFrame(data)
    if index is not None:
        df.index = index
    if trading_start is not None:
        df.attrs["trading_start"] = trading_start
    return df


def assert_has_trades_and_reasons(
    out, expected_reasons: set[str], *, min_entries: int = 1
) -> None:
    """Guard: the frame must really trade, covering ``expected_reasons``."""
    entries, exits, indicators, _drawings = out
    assert int(entries.sum()) >= min_entries, "frame produced no entries"
    assert int(exits.sum()) >= min_entries, "frame produced no exits"
    reasons = set(indicators["exit_reason"].dropna().unique())
    missing = expected_reasons - reasons
    assert not missing, f"exit reasons not covered: {sorted(missing)} (got {sorted(reasons)})"
