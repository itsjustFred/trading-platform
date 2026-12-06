"""Ensure OHLCV data exists before runner scripts start a backtest."""
from __future__ import annotations

import logging
import math
import os
import re
from bisect import bisect_left, bisect_right
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date
from functools import lru_cache
from itertools import pairwise
from pathlib import Path
from typing import Any, Callable

import pandas as pd
import pyarrow.parquet as pq

from data_tools.path_safety import validate_dataset_component
from shared import market_calendar, venue_calendar
from shared.constants import DATA_DIR, STORE_TIMEFRAMES, normalize_timeframe
from shared.ohlcv_store import DatasetEntry, dataset_bounds, list_datasets, read_frame

logger = logging.getLogger(__name__)

ProgressCallback = Callable[[float, str], None]
LogCallback = Callable[[str], None]

# Derived from the store vocabulary so a new store timeframe cannot be
# silently skipped by coverage/gap math (#488 pre-mortem).
TIMEFRAME_ORDER = list(STORE_TIMEFRAMES)
US_INTRADAY_TIMEFRAMES = {"1m", "5m", "15m", "30m", "1h"}
DEFAULT_HF_INTRADAY_COVERAGE_END = "2025-07-31"
DEFAULT_ALPACA_INTRADAY_START = "2025-07-01"
_US_STOCK_SYMBOL_PATTERN = re.compile(r"^[A-Z][A-Z.\-]{0,9}$")

# Parent Decision Record (2026-08-31): coverage checks fail closed on
# significant internal gaps. Small missing-bar windows may warn; larger gaps
# fail. The parent issue's figures are INTERNAL_GAP_FAIL_DAYS (3 calendar days)
# and INTERNAL_GAP_WARN_DAYS (1 calendar day), and those remain the base.
#
# They are the base, not the whole rule. `scaled_gap_threshold_days` scales the
# threshold by the timeframe's own bar spacing, because a flat 3-day budget flags
# every bar of a weekly series as a hole and no weekly or monthly backtest could
# pass the gate at all. What is actually applied:
#
#     1m .. 1d   3 days   (unchanged from the parent record)
#     1w        21 days   (3 x the 7-day bar spacing)
#     1mo       90 days   (3 x the 30-day bar spacing)
#
# A separate calendar-derived allowance covers scheduled closures; see
# `_gap_is_market_closure` for why it only speaks for US equity venues. This
# comment previously stated a flat 3 days for every timeframe, which was wrong for
# 1w and 1mo by a factor of seven and thirty - anyone reasoning about the gate from
# the comment rather than from `scaled_gap_threshold_days` would have modelled it
# incorrectly.
#
# Thresholds deliberately count calendar days, not business days (the parent
# record states the fail threshold in calendar days): a regular FX weekend
# (~2 days) therefore warns, and only holes beyond 3 calendar days fail.
INTERNAL_GAP_FAIL_DAYS = 3
INTERNAL_GAP_WARN_DAYS = 1

# #86: segment-coverage rule replacing the 1-bar check. Expected bars are
# derived from timeframe x TRADING minutes in the segment (Saturdays and
# Sundays excluded — no venue in this repo prints Sat bars, so wall-clock
# counting would reject every multi-week segment); >=95% of expected bars
# must be present and no single bar-to-bar gap may exceed 3x the timeframe
# in trading minutes, regardless of density.
#
# Nominal spacing surrogate for ``mn1`` coverage/density math only - monthly
# bars are 28-31 days, so this is deliberately NOT a fixed bar length and
# must never feed candle-close, staleness or bar-duration logic; it is
# private so no other module can import it as a bar length (#488).
_MN1_NOMINAL_MINUTES = 43200.0
TIMEFRAME_MINUTES: dict[str, float] = {
    "1m": 1.0,
    "5m": 5.0,
    "15m": 15.0,
    "30m": 30.0,
    "1h": 60.0,
    "4h": 240.0,
    "1d": 1440.0,
    "1w": 10080.0,
    # Nominal-only surrogate for monthly coverage/density math (bars are
    # 28-31 days); NEVER a bar length - see _MN1_NOMINAL_MINUTES (#488).
    "mn1": _MN1_NOMINAL_MINUTES,
}
# ``tick``/``s1`` have no fixed bar length and carry no minute step; every
# other timeframe in ``TIMEFRAME_ORDER`` must, or coverage math silently
# skips or KeyErrors on it (#488 pre-mortem).
assert set(TIMEFRAME_MINUTES) == set(TIMEFRAME_ORDER) - {"tick", "s1"}
SEGMENT_MIN_DENSITY = 0.95
SEGMENT_MAX_GAP_MULTIPLIER = 3.0
# Canonical spellings from shared.venue_calendar: index underlyings share
# the US equity session calendar, so they belong in the same set.
US_EQUITY_ASSET_CLASSES = (
    venue_calendar.US_EQUITY_ASSET_CLASSES | venue_calendar.INDEX_ASSET_CLASSES
)
US_EQUITY_CALENDAR_SOURCES = frozenset(
    {"alpaca", "dolthub", "huggingface", "test", "yfinance"}
)


@lru_cache(maxsize=None)
def _nyse_holidays(year: int) -> frozenset[str]:
    """ISO dates of the NYSE closures in ``year``.

    Delegates to :mod:`shared.market_calendar`, the single holiday model in this
    repo, so the coverage gate, the validator and the walk-forward runner cannot
    disagree about which days were closed. A hand-written second copy used to live
    here; it matched the calendar's scheduled holidays for 2000-2030 but did not
    know the special closures (September 2001, Sandy, the 2025 Carter day).
    """
    return frozenset(
        day.isoformat()
        for day in market_calendar.holidays(date(year, 1, 1), date(year, 12, 31))
    )


def is_us_equity_holiday(value: object) -> bool:
    day = pd.Timestamp(value).date()
    return any(
        day.isoformat() in _nyse_holidays(adjacent_year)
        for adjacent_year in (day.year - 1, day.year, day.year + 1)
    )


def _weekend_overlap_minutes(start_ts: pd.Timestamp, end_ts: pd.Timestamp) -> float:
    """Minutes of ``[start_ts, end_ts]`` falling on Saturday/Sunday (UTC)."""
    if end_ts <= start_ts:
        return 0.0
    total = 0.0
    cursor = start_ts.normalize()
    while cursor <= end_ts:
        if cursor.weekday() >= 5:
            day_start = max(start_ts, cursor)
            day_end = min(end_ts, cursor + pd.Timedelta(days=1))
            if day_end > day_start:
                total += (day_end - day_start).total_seconds() / 60.0
        cursor += pd.Timedelta(days=1)
    return total


def _holiday_overlap_minutes(
    start_ts: pd.Timestamp,
    end_ts: pd.Timestamp,
    holidays: frozenset[date],
) -> float:
    if end_ts <= start_ts:
        return 0.0
    total = 0.0
    cursor = start_ts.normalize()
    while cursor <= end_ts.normalize():
        if cursor.weekday() < 5 and cursor.date() in holidays:
            day_start = max(start_ts, cursor)
            day_end = min(end_ts, cursor + pd.Timedelta(days=1))
            if day_end > day_start:
                total += (day_end - day_start).total_seconds() / 60.0
        cursor += pd.Timedelta(days=1)
    return total


def _trading_minutes_between(
    start_ts: pd.Timestamp,
    end_ts: pd.Timestamp,
    holidays: frozenset[date] = frozenset(),
) -> float:
    """Wall-clock minutes minus full-weekend overlap (CodeRabbit round)."""
    total = max((end_ts - start_ts).total_seconds() / 60.0, 0.0)
    weekend = _weekend_overlap_minutes(start_ts, end_ts)
    holiday = _holiday_overlap_minutes(start_ts, end_ts, holidays)
    return max(total - weekend - holiday, 0.0)


def _is_trading_instant(
    ts: pd.Timestamp,
    step_minutes: float,
    holidays: frozenset[date] = frozenset(),
) -> bool:
    """Whether a bar grid instant falls in trading time."""
    if step_minutes >= 10080.0:
        return True
    return ts.weekday() < 5 and ts.date() not in holidays


def _parse_session_clock(value: object) -> int:
    text = str(value or "").strip()
    if not text:
        raise ValueError("session clock must not be empty")
    if text in {"24:00", "24:00:00"}:
        return 1440
    parsed = pd.to_datetime(f"2000-01-01 {text}", errors="coerce")
    if pd.isna(parsed):
        raise ValueError(f"invalid session clock: {value!r}")
    return int(parsed.hour * 60 + parsed.minute)


def _explicit_session_window(
    session: Mapping[str, object] | tuple[str, str] | None,
    session_start: str | None,
    session_end: str | None,
) -> tuple[int, int] | None:
    start_value: object = session_start
    end_value: object = session_end
    if isinstance(session, Mapping):
        start_value = session.get("start", session.get("session_start", session.get("open")))
        end_value = session.get("end", session.get("session_end", session.get("close")))
    elif isinstance(session, (tuple, list)) and len(session) == 2:
        start_value, end_value = session
    if start_value is None and end_value is None:
        return None
    if start_value is None or end_value is None:
        raise ValueError("session requires both start and end")
    start_minutes = _parse_session_clock(start_value)
    end_minutes = _parse_session_clock(end_value)
    if end_minutes <= start_minutes:
        raise ValueError("session end must be after session start")
    return start_minutes, end_minutes


def _observed_session_window(
    stamps: list[pd.Timestamp],
    step_minutes: float,
    *,
    start_ts: pd.Timestamp | None = None,
    end_ts: pd.Timestamp | None = None,
) -> tuple[int, int] | None:
    if step_minutes >= 1440.0 or len(stamps) < 4:
        return None
    by_day: dict[pd.Timestamp, list[pd.Timestamp]] = {}
    for stamp in stamps:
        by_day.setdefault(stamp.normalize(), []).append(stamp)
    if len(by_day) < 2 or max(len(rows) for rows in by_day.values()) < 2:
        return None
    day_windows = [
        (
            day,
            min(int(stamp.hour * 60 + stamp.minute) for stamp in rows),
            max(int(stamp.hour * 60 + stamp.minute) for stamp in rows)
            + int(step_minutes),
        )
        for day, rows in sorted(by_day.items())
    ]
    windows = {(start, end) for _, start, end in day_windows}
    if len(windows) == 1:
        start_minutes, end_minutes = next(iter(windows))
    else:
        if start_ts is None or end_ts is None or len(day_windows) < 2:
            return None
        first_day = day_windows[0][0]
        last_day = day_windows[-1][0]
        interior_windows = {
            (start, end)
            for day, start, end in day_windows
            if first_day < day < last_day
        }
        if len(interior_windows) > 1:
            return None
        if interior_windows:
            start_minutes, end_minutes = next(iter(interior_windows))
        else:
            start_minutes = day_windows[-1][1]
            end_minutes = day_windows[0][2]
        step = pd.Timedelta(minutes=int(step_minutes))
        for day, window_start, window_end in day_windows:
            if window_start != start_minutes and not (
                day == first_day
                and start_ts.normalize() == first_day
                and start_ts > day + pd.Timedelta(minutes=start_minutes)
                and day + pd.Timedelta(minutes=window_start)
                <= start_ts
                <= day + pd.Timedelta(minutes=window_start) + step
            ):
                return None
            if window_end != end_minutes and not (
                day == last_day
                and end_ts.normalize() == last_day
                and end_ts < day + pd.Timedelta(minutes=end_minutes)
                and day + pd.Timedelta(minutes=window_end - int(step_minutes))
                <= end_ts
                <= day + pd.Timedelta(minutes=window_end)
            ):
                return None
    if end_minutes - start_minutes < step_minutes * 3:
        return None
    return start_minutes, end_minutes


def _session_trading_minutes_between(
    start_ts: pd.Timestamp,
    end_ts: pd.Timestamp,
    session_window: tuple[int, int],
    holidays: frozenset[date] = frozenset(),
) -> float:
    if end_ts <= start_ts:
        return 0.0
    start_minutes, end_minutes = session_window
    total = 0.0
    cursor = start_ts.normalize()
    while cursor <= end_ts.normalize():
        if cursor.weekday() < 5 and cursor.date() not in holidays:
            session_start = cursor + pd.Timedelta(minutes=start_minutes)
            session_end = cursor + pd.Timedelta(minutes=end_minutes)
            overlap_start = max(start_ts, session_start)
            overlap_end = min(end_ts, session_end)
            if overlap_end > overlap_start:
                total += (overlap_end - overlap_start).total_seconds() / 60.0
        cursor += pd.Timedelta(days=1)
    return total


def _expected_trading_bars(
    start_ts: pd.Timestamp,
    end_ts: pd.Timestamp,
    step_minutes: float,
    session_window: tuple[int, int] | None = None,
    holidays: frozenset[date] = frozenset(),
) -> int:
    """Count expected bars on the venue/session grid when it is known."""
    if step_minutes <= 0:
        return 0
    if session_window is None:
        span_minutes = (end_ts - start_ts).total_seconds() / 60.0
        steps = int(span_minutes // step_minutes)
        return sum(
            1
            for k in range(steps + 1)
            if _is_trading_instant(
                start_ts + pd.Timedelta(minutes=k * step_minutes),
                step_minutes,
                holidays,
            )
        )
    start_minutes, end_minutes = session_window
    count = 0
    cursor = start_ts.normalize()
    while cursor <= end_ts.normalize():
        if cursor.weekday() < 5 and cursor.date() not in holidays:
            day_start = cursor + pd.Timedelta(minutes=start_minutes)
            day_end = cursor + pd.Timedelta(minutes=end_minutes)
            first = max(start_ts, day_start)
            last = min(end_ts, day_end)
            if last >= first:
                offset = math.ceil(
                    (first - day_start).total_seconds() / (step_minutes * 60)
                )
                instant = day_start + pd.Timedelta(minutes=offset * step_minutes)
                while instant <= last and instant < day_end:
                    count += 1
                    instant += pd.Timedelta(minutes=step_minutes)
        cursor += pd.Timedelta(days=1)
    return count


@dataclass
class InternalGap:
    """A hole between two consecutive bars inside the stored range."""

    start: str
    end: str
    gap_days: float
    # The exact UTC instants of the bars either side of the hole. `start`/`end`
    # above are their UTC *dates*, which is the wrong calendar day for a US
    # session that runs past 19:00 Eastern - see `_session_dates_of_gap`.
    start_ts: str | None = None
    end_ts: str | None = None

    def to_dict(self) -> dict[str, object]:
        report: dict[str, object] = {
            "start": self.start,
            "end": self.end,
            "gap_days": round(self.gap_days, 2),
            # The rounded `gap_days` above cannot resolve a one-minute bar
            # (1/1440 of a day is 0.0007, and the report carries two decimals),
            # and the closure allowance needs a one-bar margin. The exact width
            # travels alongside it so the calendar check never has to work from
            # a rounded number.
            "gap_seconds": round(self.gap_days * 86_400.0),
        }
        if self.start_ts is not None and self.end_ts is not None:
            report["start_ts"] = self.start_ts
            report["end_ts"] = self.end_ts
        return report


def _coverage_window_from_env(env_value: str | None, default: str) -> str:
    text = str(env_value or "").strip()
    if not text:
        return default
    parsed = pd.to_datetime(text, utc=True, errors="coerce")
    if pd.isna(parsed):
        logger.warning("Ignoring invalid coverage window value %r; using %s", env_value, default)
        return default
    return parsed.date().isoformat()


def reload_coverage_windows() -> tuple[str, str]:
    """(Re)load the vendor coverage windows from the environment.

    Called at import and after tests change the env, so the bounds stay
    configurable without a code change when a vendor extends coverage.
    """
    global HF_INTRADAY_COVERAGE_END, ALPACA_INTRADAY_START
    HF_INTRADAY_COVERAGE_END = _coverage_window_from_env(
        os.environ.get("HF_INTRADAY_COVERAGE_END"),
        DEFAULT_HF_INTRADAY_COVERAGE_END,
    )
    ALPACA_INTRADAY_START = _coverage_window_from_env(
        os.environ.get("ALPACA_INTRADAY_START"),
        DEFAULT_ALPACA_INTRADAY_START,
    )
    return HF_INTRADAY_COVERAGE_END, ALPACA_INTRADAY_START


reload_coverage_windows()


@dataclass(frozen=True)
class DataRequirement:
    symbol: str
    timeframe: str
    start: str
    end: str


def ensure_backtest_data(
    *,
    symbols: list[str],
    timeframe: str,
    start: str = "",
    end: str = "",
    data_dir: str | Path = "",
    modeling_resolution: str = "main_timeframe",
    progress_callback: ProgressCallback | None = None,
    log_callback: LogCallback | None = None,
) -> list[dict[str, Any]]:
    """Download missing OHLCV files/ranges needed by a backtest.

    Returns a list of downloaded requirement payloads. If everything is already
    covered locally, returns an empty list.
    """
    data_root = _resolve_data_root(data_dir)
    requirements = _build_requirements(
        symbols=symbols,
        timeframe=timeframe,
        start=start,
        end=end,
        modeling_resolution=modeling_resolution,
    )
    if not requirements:
        return []

    missing = [
        requirement
        for requirement in requirements
        if not _has_required_coverage(data_root, requirement)
    ]
    if not missing:
        _fail_on_internal_gaps(data_root, requirements)
        return []

    downloaded: list[dict[str, Any]] = []
    total = len(missing)
    for index, requirement in enumerate(missing, start=1):
        if progress_callback is not None:
            progress_callback(
                5.0 + ((index - 1) / total) * 35.0,
                f"Downloading data for {requirement.symbol} {requirement.timeframe}...",
            )

        source_plan = auto_download_source_plan(
            symbol=requirement.symbol,
            timeframe=requirement.timeframe,
            start=requirement.start or None,
            end=requirement.end or None,
        )
        for source_index, step in enumerate(source_plan, start=1):
            source = str(step.get("source") or "").strip().lower()
            step_start = str(step.get("start") or "").strip() or None
            step_end = str(step.get("end") or "").strip() or None
            if log_callback is not None:
                suffix = f" [{source_index}/{len(source_plan)}]" if len(source_plan) > 1 else ""
                coverage_note = (
                    " [coverage unknown: no configured vendor window covers this range]"
                    if str(step.get("coverage") or "") == "unknown"
                    else ""
                )
                log_callback(
                    f"Auto-download{suffix}: {requirement.symbol} {requirement.timeframe} "
                    f"via {source} ({step_start or 'auto'} -> {step_end or 'latest'})"
                    f"{coverage_note}"
                )
            download_missing_ohlcv_data(
                data_root=data_root,
                symbol=requirement.symbol,
                timeframe=requirement.timeframe,
                start=step_start,
                end=step_end,
                source=source,
            )

        if not _has_required_coverage(data_root, requirement):
            raise RuntimeError(
                "Auto-download did not provide required OHLCV coverage for "
                f"{requirement.symbol} {requirement.timeframe} "
                f"({requirement.start or 'auto'} -> {requirement.end or 'latest'})"
            )
        payload = {
            "symbol": requirement.symbol,
            "timeframe": requirement.timeframe,
            "start": requirement.start,
            "end": requirement.end,
            "sources": [step.get("source") for step in source_plan],
        }
        downloaded.append(payload)

        if progress_callback is not None:
            progress_callback(
                5.0 + (index / total) * 35.0,
                f"Downloaded data for {requirement.symbol} {requirement.timeframe}",
            )

    # C5: global min/max bounds are not coverage — fail on internal gaps
    # the bounds check cannot see (DV-B15). Verified for every requirement,
    # not just freshly downloaded ones.
    _fail_on_internal_gaps(data_root, requirements)

    _invalidate_catalog_cache(data_root)
    return downloaded


def check_backtest_data_gaps(
    *,
    symbols: list[str],
    timeframe: str,
    start: str = "",
    end: str = "",
    data_dir: str | Path = "",
    modeling_resolution: str = "main_timeframe",
) -> None:
    """Raise when stored OHLCV coverage fails the internal-gap gate.

    This is the check half of :func:`ensure_backtest_data` without its
    download half: callers that must not fetch data (the viewer's job-spec
    dispatch, #556) still get the same fail-closed coverage verdict the CLI
    path enforces before a backtest starts.
    """
    requirements = _build_requirements(
        symbols=symbols,
        timeframe=timeframe,
        start=start,
        end=end,
        modeling_resolution=modeling_resolution,
    )
    if requirements:
        _fail_on_internal_gaps(_resolve_data_root(data_dir), requirements)


def _resolve_data_root(data_dir: str | Path) -> Path:
    if data_dir:
        return Path(data_dir).expanduser().resolve()
    return DATA_DIR


# A bar-to-bar hole only means something when it is far larger than the normal
# spacing of the series. Judging holes by an absolute calendar-day count instead
# misreports perfectly regular data: weekly bars sit 7 days apart, so every
# single one looked like a week-long hole and weekly coverage always failed.
# Sub-daily timeframes keep the fixed floor, because an overnight or weekend
# closure is legitimately longer than several bars of an intraday series.
GAP_SPACING_MULTIPLE = 3.0
MIN_INTERNAL_GAP_THRESHOLD_DAYS = INTERNAL_GAP_WARN_DAYS


#: Unit-first sub-daily labels, which the numeric-prefix pattern cannot express.
#: Values are the nominal bar spacing in days.
_SUBD_DAILY_TIMEFRAME_NOMINAL_DAYS: dict[str, float] = {
    "s1": 1.0 / 86_400.0,
    "tick": 1.0 / 86_400.0,
}


def timeframe_nominal_days(timeframe: str | None) -> float:
    """Nominal calendar spacing of one bar in ``timeframe``.

    The numeric prefix is part of the timeframe: ``5m`` bars are five minutes
    apart and ``4w`` bars are four weeks apart, so ignoring it would size the
    allowed hole against the wrong spacing.
    """
    normalized = str(timeframe or "").strip().lower()
    # The repo's own sub-daily labels put the unit first, so the numeric-prefix regex
    # below never matched them and they fell through to the `1.0` daily fallback -
    # sizing `s1` and `tick` as *one day* when they are one second. That silently
    # loosened their gap threshold 3x (1.0 -> 3.0 days), so a two-day hole in tick
    # data was reported as `ok` rather than as a warning. These are real labels:
    # `STORE_TIMEFRAMES` in shared.ohlcv_store and the viewer both spell them this
    # way, and the grid downloader lists them by name in UNSUPPORTED_TIMEFRAMES.
    #
    # Not a backtest hazard on its own - `TIMEFRAME_MINUTES` has no entry for either,
    # so `has_sufficient_segment_coverage` returns False and they cannot be traded -
    # but a coverage report that says "ok" about a two-day hole is a report nobody
    # should believe.
    if normalized in _SUBD_DAILY_TIMEFRAME_NOMINAL_DAYS:
        return _SUBD_DAILY_TIMEFRAME_NOMINAL_DAYS[normalized]
    if normalized in ("mn1", "monthly"):
        # ``mn1`` is a unit-first store label like ``s1``/``tick``, so the
        # numeric-prefix regex below cannot express it. Its nominal spacing
        # is the same 30-day surrogate ``TIMEFRAME_MINUTES`` uses for
        # coverage math - never a bar length, since months vary 28-31 days.
        return _MN1_NOMINAL_MINUTES / 1440.0
    match = re.match(r"^(\d+(?:\.\d+)?)\s*([a-z]+)$", normalized)
    if match is None:
        return 1.0
    try:
        count = float(match.group(1))
    except ValueError:  # pragma: no cover - guarded by the regex above
        return 1.0
    unit = match.group(2)
    if unit == "mo":
        return count * 30.0
    if unit == "w":
        return count * 7.0
    if unit == "d":
        return count
    if unit == "h":
        return count / 24.0
    if unit == "m":
        return count / 1440.0
    if unit == "s":
        return count / 86_400.0
    return count


# Every store timeframe must resolve through an explicit branch above — the
# numeric-prefix fallback cannot express unit-first labels like ``mn1``, so
# a new store token without a branch would silently size as 1.0 day and
# skew gap/coverage math (#489 pre-mortem).
_NOMINAL_DAYS_LABEL_RE = re.compile(r"^\d+(?:\.\d+)?(?:mo|[smhdw])$")
assert all(
    tf in _SUBD_DAILY_TIMEFRAME_NOMINAL_DAYS
    or tf == "mn1"
    or _NOMINAL_DAYS_LABEL_RE.match(tf) is not None
    for tf in STORE_TIMEFRAMES
), "store timeframe missing a timeframe_nominal_days branch"


def scaled_gap_threshold_days(
    timeframe: str | None,
    base_days: float,
    *,
    allow_long_weekend: bool = False,
) -> float:
    """Length budget: the longest hole in ``timeframe`` that still FAILS coverage.

    Widened for long-spaced series because a weekly bar sits 7 days apart, so a
    fixed 3-day allowance reported every weekly bar as a hole.

    ``allow_long_weekend`` used to raise a *floor* to 4 days, which meant it
    replaced the base threshold instead of adding to it and silently loosened
    every timeframe to 4 days. It no longer changes the length budget at all:
    the long-weekend allowance is now applied per hole, by
    :func:`market_calendar.closure_explains_hole`, so a hole the exchange
    calendar explains is excused while a hole of the same length straddling a
    live session is reported. The parameter is kept so the call sites that
    distinguish the failing threshold from the warning threshold stay explicit
    about which one they are asking for.
    """
    scaled = timeframe_nominal_days(timeframe) * GAP_SPACING_MULTIPLE
    return max(float(base_days), scaled, MIN_INTERNAL_GAP_THRESHOLD_DAYS)


def _fail_on_internal_gaps(data_root: Path, requirements: list[DataRequirement]) -> None:
    """Raise when any requirement's stored range hides an internal hole."""
    for requirement in requirements:
        report = analyze_ohlcv_coverage(data_root, requirement)
        if report.get("status") == "failed":
            # Report the two failure sources separately rather than collapsing them.
            # `status` is `failed` when there is an `error` OR when a gap is over the
            # fail threshold, and those are different problems: an `error` is a read
            # that did not happen (the report may still carry a full `gaps` list from
            # the bars it did see), while a `failed_downloads` entry is a hole the
            # data actually has. The old message printed `gaps` first, so an errored
            # read whose `gaps` list was non-empty described itself as a gap failure
            # and hid the error entirely.
            problems: list[str] = []
            error = report.get("error")
            if error:
                problems.append(f"error: {error}")
            failed_downloads = report.get("failed_downloads") or []
            if failed_downloads:
                problems.append(f"failing gaps: {failed_downloads}")
            if not problems:  # pragma: no cover - defensive; status failed implies one
                problems.append(f"gaps: {report.get('gaps')}")
            raise RuntimeError(
                "OHLCV coverage has internal gaps for "
                f"{requirement.symbol} {requirement.timeframe}: "
                + "; ".join(problems)
            )


def _timestamp_column_index(parquet_file: "pq.ParquetFile") -> int | None:
    """Index of the (case-insensitive) ``timestamp`` column, or None if absent."""
    columns = list(parquet_file.schema_arrow.names)
    lowered = [column.lower() for column in columns]
    if "timestamp" not in lowered:
        return None
    return lowered.index("timestamp")


def _stat_boundary(
    metadata: "pq.FileMetaData", column_index: int, row_group_index: int, boundary: str
) -> pd.Timestamp | None:
    """Min/max timestamp statistic of one row group, or None when unavailable."""
    stats = metadata.row_group(row_group_index).column(column_index).statistics
    if stats is None or not getattr(stats, "has_min_max", False):
        return None
    value = stats.min if boundary == "min" else stats.max
    parsed = pd.to_datetime(value, utc=True, errors="coerce")
    return None if pd.isna(parsed) else pd.Timestamp(parsed)


def _row_group_edge_timestamp(
    parquet_file: "pq.ParquetFile",
    columns: list[str],
    column_index: int,
    row_group_index: int,
    *,
    last: bool,
) -> pd.Timestamp | None:
    """First (``last=False``) or last (``last=True``) timestamp of a row group."""
    group = parquet_file.read_row_group(row_group_index, columns=[columns[column_index]])
    if not group.num_rows:
        return None
    position = group.num_rows - 1 if last else 0
    parsed = pd.to_datetime(group.column(0)[position].as_py(), utc=True, errors="coerce")
    return None if pd.isna(parsed) else pd.Timestamp(parsed)


def _parquet_timestamp_bounds(path: Path) -> tuple[pd.Timestamp, pd.Timestamp] | None:
    """Read the min/max timestamp of a parquet without materializing the column.

    Row-group min/max statistics are used when present; only the boundary row
    groups are read as a fallback. This keeps repeated coverage checks cheap
    instead of scanning the full timestamp column every time (DV-B17).

    Statistics are only a *lower bound* for the true max: a writer that
    appended rows out of order (or disabled statistics) reports a max below
    the newest stored row. The last-group statistic is therefore
    cross-checked against the actual last row of that group — the same rule
    as :meth:`data_tools.downloaders.base.Downloader._read_latest_timestamp`.
    """
    try:
        parquet_file = pq.ParquetFile(path)
    except Exception as exc:
        logger.warning("Could not inspect OHLCV timestamps for %s: %s", path, exc)
        return None

    column_index = _timestamp_column_index(parquet_file)
    if column_index is None:
        return None
    columns = list(parquet_file.schema_arrow.names)
    metadata = parquet_file.metadata
    if metadata is None or metadata.num_rows == 0 or metadata.num_row_groups == 0:
        return None

    last_group = metadata.num_row_groups - 1
    start = _stat_boundary(metadata, column_index, 0, "min")
    end = _stat_boundary(metadata, column_index, last_group, "max")

    # The last-group statistic understates the newest row for out-of-order
    # appends, so it is cross-checked against the group's actual last row.
    row_end = _row_group_edge_timestamp(
        parquet_file, columns, column_index, last_group, last=True
    )
    if row_end is not None and (end is None or row_end > end):
        end = row_end

    if start is None:
        start = _row_group_edge_timestamp(parquet_file, columns, column_index, 0, last=False)

    if start is None or end is None:
        return None
    return start, end


def _find_gaps_inside_file(
    path: Path, *, threshold_days: float = INTERNAL_GAP_WARN_DAYS
) -> list[InternalGap]:
    """Find the largest bar-to-bar hole inside one parquet file.

    Internal holes are not derivable from row-group min/max statistics, so
    this reads the timestamp column of **every** row group. Cost is
    O(file): fine for coverage checks at download time, not for hot paths.
    """
    try:
        parquet_file = pq.ParquetFile(path)
    except Exception as exc:
        logger.warning("Could not inspect %s for internal gaps: %s", path, exc)
        return []

    metadata = parquet_file.metadata
    columns = list(parquet_file.schema_arrow.names)
    lowered = [column.lower() for column in columns]
    if "timestamp" not in lowered or metadata is None or metadata.num_row_groups == 0:
        return []
    column_index = lowered.index("timestamp")
    threshold = pd.Timedelta(days=threshold_days)

    timestamps: list[pd.Timestamp] = []
    for group_index in range(metadata.num_row_groups):
        group = parquet_file.read_row_group(group_index, columns=[columns[column_index]])
        parsed = pd.to_datetime(group.column(0).to_pandas(), utc=True, errors="coerce").dropna()
        timestamps.extend(pd.Timestamp(value) for value in parsed)

    if len(timestamps) < 2:
        return []

    series = pd.Series(pd.to_datetime(sorted(set(timestamps)), utc=True))
    diffs = series.diff().dropna()
    large = diffs[diffs > threshold]
    gaps: list[InternalGap] = []
    gaps.extend(
        InternalGap(
            start=series[index - 1].date().isoformat(),
            end=series[index].date().isoformat(),
            gap_days=diffs[index].total_seconds() / 86400,
            start_ts=series[index - 1].isoformat(),
            end_ts=series[index].isoformat(),
        )
        for index in large.index
    )

    # Every hole above the threshold, largest first - not just the largest.
    #
    # Collapsing to the largest was a fail-open with the bias pointing the wrong
    # way. The coverage verdict is computed per gap, so a second, smaller hole was
    # never examined at all; and the *largest* hole is systematically the one most
    # likely to be an excusable market closure, because holiday weeks are the
    # longest holes there are. Demonstrated on real bar boundaries: a directory
    # holding a 3.50-day outage and a 4.00-day Friday-to-Tuesday US holiday week
    # reported only the holiday, which the calendar excused, and the coverage check
    # answered "warning" with no failed downloads - while the 3.50-day hole sat
    # above the 3.0-day fail threshold the whole time.
    #
    # Sorted largest-first so any caller that inspects only the first still gets
    # the most actionable one, which is what the old behaviour guaranteed.
    return sorted(gaps, key=lambda gap: gap.gap_days, reverse=True)


def find_internal_gaps(
    data_root: str | Path,
    symbol: str,
    timeframe: str | None = None,
    *,
    threshold_days: float | None = None,
) -> list[dict[str, object]]:
    """Detect holes *inside* the stored timestamp range of one symbol.

    Coverage based on global min/max passes files that simply stop in the
    middle (DV-B15). This compares the bar-to-bar boundaries of every dataset
    that belongs to the symbol: adjacent files (segmented/monthly storage) and
    the bars inside one file. Every hole longer than ``threshold_days``
    (default: ``INTERNAL_GAP_WARN_DAYS``, 1 calendar day) is reported, largest
    first, so the coverage verdict is computed over all of them rather than over
    whichever one happened to be longest. Gaps are measured in calendar days, so a
    regular weekend (~2 days) is reported as a warning.
    """
    normalized_symbol = str(symbol or "").strip().upper()
    normalized_timeframe = ""
    if timeframe is not None and str(timeframe).strip():
        normalized_timeframe = normalize_timeframe(str(timeframe).strip())
    try:
        validate_dataset_component(normalized_symbol, name="symbol")
        if normalized_timeframe:
            validate_dataset_component(normalized_timeframe, name="timeframe")
    except ValueError:
        return []

    if threshold_days is None:
        # Without a timeframe there is no nominal spacing to scale against, so
        # widening would only hide real holes. Keep the fixed floor.
        threshold_days = (
            scaled_gap_threshold_days(normalized_timeframe, INTERNAL_GAP_WARN_DAYS)
            if normalized_timeframe
            else INTERNAL_GAP_WARN_DAYS
        )

    entries = list_datasets(
        data_root,
        symbol=normalized_symbol,
        timeframe=normalized_timeframe,
    )
    gaps: list[InternalGap] = []
    for entry in entries:
        entry_threshold = (
            threshold_days
            if threshold_days is not None
            else scaled_gap_threshold_days(entry.timeframe, INTERNAL_GAP_WARN_DAYS)
        )
        bounds = []
        for path in entry.segments or (entry.path,):
            file_bounds = _parquet_timestamp_bounds(path)
            if file_bounds is not None:
                bounds.append((file_bounds[0], file_bounds[1], path))
        if not bounds:
            continue
        bounds.sort(key=lambda item: item[0])
        for (_, previous_end, _), (next_start, _, _) in pairwise(bounds):
            gap_days = (next_start - previous_end).total_seconds() / 86_400
            if gap_days > entry_threshold:
                gaps.append(
                    InternalGap(
                        start=previous_end.date().isoformat(),
                        end=next_start.date().isoformat(),
                        gap_days=gap_days,
                        start_ts=previous_end.isoformat(),
                        end_ts=next_start.isoformat(),
                    )
                )
        for _, _, path in bounds:
            gaps.extend(
                _find_gaps_inside_file(path, threshold_days=entry_threshold)
            )
    return [gap.to_dict() for gap in sorted(gaps, key=lambda g: g.gap_days, reverse=True)]


def has_ohlcv_bars_in_range(
    *,
    symbol: str,
    timeframe: str,
    start: str,
    end: str,
    data_dir: str | Path = "",
) -> bool:
    """Return whether canonical OHLCV data contains a valid bar in ``[start, end]``.

    NOTE (#86): presence-only — a single bar in a month-long segment still
    returns True. Backtest/optimizer segment gates must use
    :func:`has_sufficient_segment_coverage` instead; this helper stays for
    freshness checks (e.g. weekly refresh) where presence is the question.
    """
    normalized_symbol = str(symbol or "").strip().upper()
    normalized_timeframe = normalize_timeframe(str(timeframe or "").strip())
    if not normalized_symbol or not normalized_timeframe:
        return False

    start_ts = pd.to_datetime(str(start or ""), utc=True, errors="coerce")
    end_ts = pd.to_datetime(str(end or ""), utc=True, errors="coerce")
    if pd.isna(start_ts) or pd.isna(end_ts) or start_ts > end_ts:
        return False

    try:
        validate_dataset_component(normalized_symbol, name="symbol")
        validate_dataset_component(normalized_timeframe, name="timeframe")
    except ValueError:
        return False

    for entry in list_datasets(
        _resolve_data_root(data_dir),
        symbol=normalized_symbol,
        timeframe=normalized_timeframe,
    ):
        frame = read_frame(entry, start=start, end=end, columns=["timestamp"])
        if not frame.empty:
            return True
    return False


def _segment_dataset_entries(
    symbol: str,
    timeframe: str,
    data_dir: str | Path,
) -> list[DatasetEntry]:
    """Manifest entries for ``symbol``/``timeframe`` under ``ohlcv/``.

    One manifest scan serves timestamp collection AND venue-pair discovery;
    callers that need both must not scan twice per segment.
    """
    normalized_symbol = str(symbol or "").strip().upper()
    normalized_timeframe = normalize_timeframe(str(timeframe or "").strip())
    try:
        validate_dataset_component(normalized_symbol, name="symbol")
        validate_dataset_component(normalized_timeframe, name="timeframe")
    except ValueError:
        return []
    return list_datasets(
        _resolve_data_root(data_dir),
        symbol=normalized_symbol,
        timeframe=normalized_timeframe,
    )


def _timestamps_in_entries(
    entries: list[DatasetEntry],
    start_ts: pd.Timestamp,
    end_ts: pd.Timestamp,
) -> list[pd.Timestamp]:
    """Collect sorted unique bar timestamps in ``[start_ts, end_ts]``."""
    stamps: set[pd.Timestamp] = set()
    for entry in entries:
        for path in entry.segments or (entry.path,):
            try:
                frame = pd.read_parquet(path, columns=["timestamp"])
            except Exception:
                continue
            if "timestamp" not in frame.columns or frame.empty:
                continue
            parsed = pd.to_datetime(
                frame["timestamp"], utc=True, errors="coerce", format="mixed"
            ).dropna()
            for value in parsed:
                ts = pd.Timestamp(value)
                if start_ts <= ts <= end_ts:
                    stamps.add(ts)
    return sorted(stamps)


def _segment_venue_metadata(
    symbol: str,
    timeframe: str,
    data_dir: str | Path,
) -> tuple[set[str], set[str]]:
    normalized_symbol = str(symbol or "").strip().upper()
    normalized_timeframe = normalize_timeframe(str(timeframe or "").strip())
    asset_classes: set[str] = set()
    sources: set[str] = set()
    for entry in list_datasets(
        _resolve_data_root(data_dir),
        symbol=normalized_symbol,
        timeframe=normalized_timeframe,
    ):
        sources.add(entry.source.lower())
        asset_classes.add(entry.asset_class.lower())
    return asset_classes, sources


def _uses_us_equity_calendar(
    symbol: str,
    timeframe: str = "",
    data_dir: str | Path = "",
) -> bool:
    asset_classes, sources = _segment_venue_metadata(symbol, timeframe, data_dir)
    if asset_classes and sources:
        return asset_classes.issubset(US_EQUITY_ASSET_CLASSES) and sources.issubset(
            US_EQUITY_CALENDAR_SOURCES
        )
    if asset_classes:
        return False
    normalized = str(symbol or "").strip().upper()
    if is_forex_symbol(normalized) or is_dukascopy_symbol(normalized):
        return False
    crypto_bases = {"BTC", "ETH", "SOL", "XRP", "ADA", "DOGE", "LTC", "AVAX"}
    base = normalized.split("-", 1)[0].removesuffix("USD")
    if base in crypto_bases:
        return False
    return _US_STOCK_SYMBOL_PATTERN.fullmatch(normalized) is not None


def _resolve_segment_venue_calendar(
    symbol: str,
    timeframe: str,
    data_dir: str | Path,
    pairs: set[tuple[str, str]] | None = None,
) -> venue_calendar.VenueCalendar | None:
    """Resolve the broker/session calendar for a coverage segment.

    Every dataset path contributing bars must resolve to the SAME calendar;
    a mixed or unknown venue returns ``None`` so the caller fails closed.
    ``pairs`` may be supplied by a caller that already scanned the dataset
    files, avoiding a second ``rglob`` per segment.
    """
    if pairs is None:
        pairs = {
            (entry.source.lower(), entry.asset_class.lower())
            for entry in _segment_dataset_entries(symbol, timeframe, data_dir)
        }
    pairs = pairs or {("", "")}
    calendars: list[venue_calendar.VenueCalendar] = []
    for src, asset in sorted(pairs):
        calendar = venue_calendar.resolve_venue_calendar(
            symbol=symbol,
            timeframe=timeframe,
            data_dir=str(_resolve_data_root(data_dir)),
            asset_class=asset or None,
            source=src or None,
        )
        if calendar is None:
            logger.info(
                "Coverage unknown for %s %s: venue (%s, %s) resolved no calendar",
                symbol, timeframe, src or "<none>", asset or "<none>",
            )
            return None
        calendars.append(calendar)
    signatures = {
        (type(calendar).__name__, calendar.name, calendar.source)
        for calendar in calendars
    }
    if len(signatures) != 1:
        logger.info(
            "Coverage unknown for %s %s: mixed venue calendars %s",
            symbol, timeframe, sorted(signatures),
        )
        return None
    return calendars[0]


def _interval_overlap_minutes(
    lo: pd.Timestamp,
    hi: pd.Timestamp,
    intervals: list[venue_calendar.TradingInterval],
    opens: list[pd.Timestamp],
) -> float:
    """Minutes of ``[lo, hi)`` covered by sorted, non-overlapping intervals."""
    if hi <= lo:
        return 0.0
    total = 0.0
    first = max(0, bisect_right(opens, lo) - 1)
    last = bisect_left(opens, hi)
    for index in range(first, last):
        iv = intervals[index]
        a = max(lo, iv.open)
        b = min(hi, iv.close)
        if b > a:
            total += (b - a).total_seconds() / 60.0
    return total


def _expected_us_equity_holidays(
    symbol: str,
    timeframe: str,
    data_dir: str | Path,
    start_ts: pd.Timestamp,
    end_ts: pd.Timestamp,
) -> frozenset[date]:
    if not _uses_us_equity_calendar(symbol, timeframe, data_dir):
        return frozenset()
    values: set[date] = set()
    for year in range(start_ts.year - 1, end_ts.year + 2):
        values.update(
            pd.Timestamp(value).date()
            for value in _nyse_holidays(year)
            if start_ts.date() <= pd.Timestamp(value).date() <= end_ts.date()
        )
    return frozenset(values)


def has_sufficient_segment_coverage(
    *,
    symbol: str,
    timeframe: str,
    start: str,
    end: str,
    data_dir: str | Path = "",
    min_density: float = SEGMENT_MIN_DENSITY,
    max_gap_multiplier: float = SEGMENT_MAX_GAP_MULTIPLIER,
    session: Mapping[str, object] | tuple[str, str] | None = None,
    session_start: str | None = None,
    session_end: str | None = None,
) -> bool:
    """Return whether ``[start, end]`` has dense, gap-free coverage (#86, #133).

    Expected bars come from the venue/session calendar resolved for the
    dataset (``shared.venue_calendar``): US equities keep NYSE regular
    sessions, FX follows the 24/5 week, crypto is continuous, and broker-CFD
    venues use the cached cTrader/Alpaca schedule. Bars stamped outside a
    trading session are surplus and ignored; bars missing inside a session
    count against density, and no bar-to-bar gap may exceed
    ``max_gap_multiplier`` x the step in TRADING minutes. A segment whose
    venue cannot be resolved fails closed — it is never assumed 24/7.

    An explicit ``session``/``session_start``/``session_end`` window keeps the
    legacy intraday contract for callers that pass one.
    """
    normalized_timeframe = normalize_timeframe(str(timeframe or "").strip())
    step_minutes = TIMEFRAME_MINUTES.get(normalized_timeframe)
    if step_minutes is None:
        return False
    start_ts = pd.to_datetime(str(start or ""), utc=True, errors="coerce")
    end_ts = pd.to_datetime(str(end or ""), utc=True, errors="coerce")
    if pd.isna(start_ts) or pd.isna(end_ts) or start_ts > end_ts:
        return False
    try:
        explicit_session = _explicit_session_window(session, session_start, session_end)
    except ValueError:
        return False
    entries = _segment_dataset_entries(symbol, normalized_timeframe, data_dir)
    stamps = _timestamps_in_entries(entries, start_ts, end_ts)
    if not stamps:
        return False

    if explicit_session is not None and step_minutes < 1440.0:
        session_window = explicit_session
        holidays = _expected_us_equity_holidays(
            symbol, normalized_timeframe, data_dir, start_ts, end_ts
        )
        expected = max(
            _expected_trading_bars(
                start_ts, end_ts, step_minutes, session_window, holidays
            ),
            1,
        )
        if len(stamps) / expected < min_density:
            return False
        limit_minutes = step_minutes * max_gap_multiplier
        for prev, cur in pairwise(stamps):
            gap_trading_minutes = _session_trading_minutes_between(
                prev, cur, session_window, holidays
            )
            if gap_trading_minutes > limit_minutes:
                return False
        return True

    pairs = {
        (entry.source.lower(), entry.asset_class.lower())
        for entry in entries
    }
    calendar = _resolve_segment_venue_calendar(
        symbol, normalized_timeframe, data_dir, pairs=pairs
    )
    if calendar is None:
        logger.info(
            "Coverage unknown for %s %s %s -> %s: dataset venues %s resolved "
            "no single venue calendar",
            symbol, normalized_timeframe, start, end,
            sorted(pairs) or ["<none>"],
        )
        return False

    if isinstance(calendar, venue_calendar.ExchangeSessionCalendar) and (
        not calendar.covers_window(start_ts, end_ts)
    ):
        # The fetched session list does not provably cover this window: dates
        # absent from it may simply never have been fetched, so treating them
        # as closed could pass coverage vacuously. US-equity datasets fall
        # back to the built-in NYSE model instead of trusting a partial cache.
        logger.info(
            "Alpaca session cache for %s does not cover %s -> %s; "
            "falling back to the built-in US-equity calendar",
            symbol, start, end,
        )
        calendar = venue_calendar.NyseCalendar()

    if _calendar_segment_coverage_passes(
        calendar,
        start_ts=start_ts,
        end_ts=end_ts,
        stamps=stamps,
        step_minutes=step_minutes,
        min_density=min_density,
        max_gap_multiplier=max_gap_multiplier,
    ):
        return True

    # Broker caches only name the CURRENT year's non-recurring holidays, so a
    # segment crossing a PAST venue holiday fails the strict checks even
    # though the venue really was closed. Retry once with plausible US-market
    # closure dates added — a documented over-approximation for FX venues.
    tolerant = venue_calendar.us_holiday_tolerant_calendar(
        calendar, start_ts, end_ts
    )
    if tolerant is not calendar and _calendar_segment_coverage_passes(
        tolerant,
        start_ts=start_ts,
        end_ts=end_ts,
        stamps=stamps,
        step_minutes=step_minutes,
        min_density=min_density,
        max_gap_multiplier=max_gap_multiplier,
    ):
        logger.info(
            "Coverage for %s %s %s -> %s passes only under "
            "historical US-holiday tolerance",
            symbol, normalized_timeframe, start, end,
        )
        return True
    return False


def _vacuous_window_is_plausible(
    start_ts: pd.Timestamp,
    end_ts: pd.Timestamp,
    step_minutes: float,
) -> bool:
    """Whether "zero expected bars" can be believed for this window.

    The fully-closed shortcut (``expected <= 0`` -> pass) is fail-open when
    the calendar is broken or empty: a window containing in-session weekdays
    per the built-in NYSE model cannot really be closed everywhere. Only a
    window the NYSE model also sees as fully closed (weekends, long holiday
    stretches) may pass vacuously.

    The probe is always ``NyseCalendar``: for a non-US venue whose calendar
    legitimately expects zero bars on a day NYSE trades (e.g. a DAX session
    cache omitting Whit Monday), this fails closed. That is the safe
    direction, and practically unreachable for optimizer segments.
    """
    probe = venue_calendar.NyseCalendar()
    if 1440.0 <= step_minutes < 10080.0:
        return not probe.daily_bar_dates(start_ts, end_ts)
    return probe.expected_bars(start_ts, end_ts, step_minutes) <= 0


def _calendar_segment_coverage_passes(
    calendar: venue_calendar.VenueCalendar,
    *,
    start_ts: pd.Timestamp,
    end_ts: pd.Timestamp,
    stamps: list[pd.Timestamp],
    step_minutes: float,
    min_density: float,
    max_gap_multiplier: float,
) -> bool:
    """Density + trading-minute gap checks under one venue calendar."""
    if 1440.0 <= step_minutes < 10080.0:
        # Daily bars are labelled by trading date; weekly (1w) and larger
        # fall through to the grid path, which counts bar-start instants.
        expected_dates = calendar.daily_bar_dates(start_ts, end_ts)
        if not expected_dates:
            # Window fully closed: no daily bar is expected — but only when
            # the NYSE model agrees the window has no trading day, otherwise
            # an empty/broken calendar would pass vacuously.
            return _vacuous_window_is_plausible(start_ts, end_ts, step_minutes)
        present_dates = {
            day
            for stamp in stamps
            if (day := calendar.daily_bar_date(stamp)) in expected_dates
        }
        if len(present_dates) / len(expected_dates) < min_density:
            return False
        valid = sorted(
            stamp
            for stamp in stamps
            if calendar.daily_bar_date(stamp) in expected_dates
        )
        # The gap limit is measured in MISSING DAILY BARS, not trading
        # minutes: scaling 1440 minutes by the multiplier would let ~11 NYSE
        # sessions go missing before failing. A gap spanning more than
        # ``max_gap_multiplier`` bar slots fails, matching the intraday rule.
        for prev, cur in pairwise(valid):
            prev_day = calendar.daily_bar_date(prev)
            cur_day = calendar.daily_bar_date(cur)
            if prev_day is None or cur_day is None:
                continue
            skipped = sum(
                1 for day in expected_dates if prev_day < day < cur_day
            )
            if skipped + 1 > max_gap_multiplier:
                return False
        return True

    step = pd.Timedelta(minutes=step_minutes)
    intervals = calendar.trading_intervals(start_ts, end_ts)
    opens = [iv.open for iv in intervals]
    expected = calendar.expected_bars(start_ts, end_ts, step_minutes)
    if expected <= 0:
        # Same vacuous-pass guard as the daily branch above.
        return _vacuous_window_is_plausible(start_ts, end_ts, step_minutes)
    present = [
        stamp
        for stamp in stamps
        if _interval_overlap_minutes(stamp, stamp + step, intervals, opens) > 0
    ]
    if len(present) / expected < min_density:
        return False
    limit_minutes = step_minutes * max_gap_multiplier
    for prev, cur in pairwise(present):
        gap_trading_minutes = _interval_overlap_minutes(prev, cur, intervals, opens)
        if gap_trading_minutes > limit_minutes:
            return False
    return True


def _build_requirements(
    *,
    symbols: list[str],
    timeframe: str,
    start: str,
    end: str,
    modeling_resolution: str,
) -> list[DataRequirement]:
    normalized_timeframe = normalize_timeframe(str(timeframe or "").strip())
    if not normalized_timeframe:
        return []

    timeframes = [normalized_timeframe]
    intrabar_timeframe = _resolve_intrabar_timeframe(normalized_timeframe, modeling_resolution)
    if intrabar_timeframe and intrabar_timeframe not in timeframes:
        timeframes.append(intrabar_timeframe)

    requirements: list[DataRequirement] = []
    for raw_symbol in symbols:
        symbol = str(raw_symbol or "").strip().upper()
        if not symbol:
            continue
        # Legacy spellings (US100, US500, ...) resolve to the canonical
        # pipeline name so coverage checks and the download target the same
        # dataset the store actually publishes (#488).
        dukascopy_canonical = _dukascopy_canonical_symbol(symbol)
        if dukascopy_canonical is not None:
            symbol = dukascopy_canonical
        validate_dataset_component(symbol, name="symbol")
        for required_timeframe in timeframes:
            validate_dataset_component(required_timeframe, name="timeframe")
            requirements.append(
                DataRequirement(
                    symbol=symbol,
                    timeframe=required_timeframe,
                    start=str(start or "").strip(),
                    end=str(end or "").strip(),
                )
            )
    return requirements


def _resolve_intrabar_timeframe(base_timeframe: str, modeling_resolution: str | None) -> str | None:
    normalized = str(modeling_resolution or "").strip().lower()
    if normalized in {
        "",
        "main",
        "main_timeframe",
        "open_close",
        "open-close",
        base_timeframe.lower(),
    }:
        return None
    if normalized in {"m1", "1min", "min1"}:
        normalized = "1m"
    elif normalized not in {"s1", "tick"}:
        normalized = normalize_timeframe(normalized)

    if normalized == "1-lower":
        try:
            base_index = TIMEFRAME_ORDER.index(base_timeframe)
        except ValueError:
            return None
        return TIMEFRAME_ORDER[base_index - 1] if base_index > 0 else None

    try:
        base_index = TIMEFRAME_ORDER.index(base_timeframe)
        target_index = TIMEFRAME_ORDER.index(normalized)
    except ValueError:
        return None
    if target_index >= base_index:
        return None
    return normalized


def _has_required_coverage(data_root: Path, requirement: DataRequirement) -> bool:
    coverage = _coverage_for(data_root, requirement.symbol, requirement.timeframe)
    if coverage is None:
        return False

    required_start = _normalize_coverage_date(requirement.start)
    required_end = _normalize_coverage_date(requirement.end)
    if required_start is None and required_end is None:
        return True

    available_start, available_end = coverage
    if required_start is not None and required_start < available_start:
        return False
    if required_end is not None and required_end > available_end:
        return False
    return True


def _coverage_for(data_root: Path, symbol: str, timeframe: str) -> tuple[str, str] | None:
    try:
        validate_dataset_component(symbol, name="symbol")
        validate_dataset_component(timeframe, name="timeframe")
    except ValueError:
        return None
    entries = list_datasets(data_root, symbol=symbol, timeframe=timeframe)
    starts: list[str] = []
    ends: list[str] = []
    for entry in entries:
        bounds = dataset_bounds(entry)
        if bounds is None:
            logger.warning("Could not inspect OHLCV coverage for %s", entry.path)
            continue
        start, end = bounds
        starts.append(start.date().isoformat())
        ends.append(end.date().isoformat())

    if not starts or not ends:
        return None
    return min(starts), max(ends)


def closure_hole_allowance_seconds(
    timeframe: str | None, *, start: date, end: date
) -> float:
    """Widest hole *this* exchange closure can account for, in seconds.

    Composed from calendar facts rather than declared, and it is *not* a
    threshold that fails or passes coverage on its own -- it is only ever
    consulted for a hole that :func:`market_calendar.closure_explains_hole` has
    already accepted by shape. Three terms:

    * the closure itself, from the modelled close of the last session before it
      to the modelled open of the first session after it. Measured per hole
      rather than taken as the calendar's longest closure: a plain weekend and a
      holiday week are both excusable by shape, and only the first should be
      allowed to be two days wide.
    * two regular session lengths of tail, because the calendar models the
      6.5-hour regular session while an early close cuts three hours off it and
      a 24/5 venue may place its first bar of a reopening session up to a full
      session after the modelled open.
    * one bar, which is arithmetic rather than slack: the last bar before a
      closure is stamped at the last minute of the session, so the measured hole
      is one bar interval wider than the closure itself.
    """
    bar_seconds = max(1.0, round(timeframe_nominal_days(timeframe) * 86_400.0))
    closure_seconds = (
        market_calendar.session_open_utc(end) - market_calendar.session_close_utc(start)
    ).total_seconds()
    return (
        max(0.0, closure_seconds)
        + 2.0 * market_calendar.session_span_seconds(start)
        + bar_seconds
    )


def _session_dates_of_gap(
    gap: dict[str, object], timeframe: str | None, start: date, end: date
) -> tuple[date, date]:
    """The US trading dates of the bars either side of a hole.

    A gap report stores the *UTC* date of each bar. For an intraday US series that
    is the wrong day whenever extended-hours trading runs past 19:00 Eastern
    (00:00 UTC in winter, 23:00 UTC in summer): the last bar of a Friday session
    before a Monday holiday is stamped on Saturday UTC, and the calendar - which
    asks whether the hole *starts on a session* - refused a legitimate holiday
    weekend. So when the exact instants are present they are converted to
    America/New_York. Daily and longer bars are left on their stamped date: a
    daily bar is labelled by a date, not an instant, and shifting a midnight-UTC
    stamp back into the previous evening would mis-date it.

    Reports without the instants (hand-built, or from before they existed) keep
    their UTC dates, which is the previous behaviour.
    """
    if timeframe_nominal_days(timeframe) >= 1.0:
        return start, end
    raw_start_ts = gap.get("start_ts")
    raw_end_ts = gap.get("end_ts")
    if not raw_start_ts or not raw_end_ts:
        return start, end
    zone = market_calendar.US_EASTERN
    start_ts = pd.Timestamp(str(raw_start_ts))
    end_ts = pd.Timestamp(str(raw_end_ts))
    if start_ts.tzinfo is None or end_ts.tzinfo is None:
        raise ValueError("gap instants must be timezone-aware")
    return start_ts.tz_convert(zone).date(), end_ts.tz_convert(zone).date()


def _gap_is_market_closure(
    gap: dict[str, object],
    *,
    timeframe: str | None,
    symbol: str = "",
    data_dir: str | Path = "",
) -> bool:
    """Whether the exchange calendar accounts for this hole.

    Three questions, in this order. **First: is this venue one the calendar
    models at all?** :func:`market_calendar` says so itself — "Non-US venues are
    not modelled ... nothing here should be used to judge those" — and the shape
    test it offers is not venue-agnostic. A Monday-holiday week in US equities
    has no US session between Friday and Tuesday, so a Dukascopy FX series that
    simply died for those four days matched the shape exactly and was excused,
    while `_uses_us_equity_calendar` already knew the symbol was not a US venue.
    A silent four-day hole in FX is worse than a spurious failure, so a venue the
    calendar does not model gets no excuse at all.

    That is deliberately fail-closed, and it has a known cost: a *genuine* 24/5
    venue closure (FX reopens Sunday ~22:00 UTC, so the resuming bar's date is a
    Sunday and the shape test refuses it) now hard-fails rather than being
    excused. Closing that properly needs a real per-venue calendar, and guessing
    a width for a market we do not model is the failure this whole check exists
    to prevent. Recorded rather than papered over.

    The remaining two questions are the original ones. The shape comes from
    :func:`market_calendar.closure_explains_hole` -- did the hole span any
    scheduled session? Then the width is checked against
    :func:`closure_hole_allowance_seconds`.

    Fails closed on anything it cannot read: a gap whose endpoints or exact width
    are missing or unparseable is treated as a data hole, never as market
    behaviour. An unparseable date is a bug in the gap report, and excusing it
    would hide it -- as would guessing a width from the rounded ``gap_days``,
    which cannot resolve a one-minute bar.
    """
    if not _uses_us_equity_calendar(symbol, timeframe or "", data_dir):
        # A venue the calendar does not model. Refusing here is the whole point:
        # the alternative is certifying a data hole as market behaviour.
        return False
    raw_start = str(gap.get("start") or "").strip()
    raw_end = str(gap.get("end") or "").strip()
    if not raw_start or not raw_end or "gap_seconds" not in gap:
        return False
    try:
        start_date = date.fromisoformat(raw_start)
        end_date = date.fromisoformat(raw_end)
        gap_seconds = float(gap["gap_seconds"])
        start_date, end_date = _session_dates_of_gap(
            gap, timeframe, start_date, end_date
        )
    except (TypeError, ValueError):
        return False
    if not market_calendar.closure_explains_hole(start_date, end_date):
        return False
    return gap_seconds <= closure_hole_allowance_seconds(
        timeframe, start=start_date, end=end_date
    )


def _gaps_overlapping_window(
    gaps: list[dict[str, object]], start: str | None, end: str | None
) -> list[dict[str, object]]:
    """Keep only holes strictly overlapping [start, end] (CodeRabbit round).

    Ancient history outside the required window must not fail a requirement
    that never touches it; boundary-touching holes carry no interior
    missing bars and are excluded too. The list is copied on the pass-through
    path so the caller never receives an alias of the input.
    """
    if start is None or end is None:
        return list(gaps)
    return [
        gap
        for gap in gaps
        if str(gap.get("end", "")) > start and str(gap.get("start", "")) < end
    ]


def analyze_ohlcv_coverage(data_root: Path, requirement: DataRequirement) -> dict[str, Any]:
    """Report coverage for one requirement, including internal holes.

    Returns a dict with ``status`` ("ok", "warning" or "failed"), the global
    ``start``/``end`` bounds, and any internal ``gaps``. Status is fail-closed:
    missing data and significant internal holes both report "failed" (Decision
    Record 2026-08-31), small holes warn.
    """
    symbol = str(requirement.symbol or "").strip().upper()
    timeframe = normalize_timeframe(str(requirement.timeframe or "").strip())
    try:
        validate_dataset_component(symbol, name="symbol")
        validate_dataset_component(timeframe, name="timeframe")
    except ValueError as exc:
        return {
            "symbol": symbol,
            "timeframe": timeframe,
            "status": "failed",
            "gaps": [],
            "failed_downloads": [],
            "error": str(exc),
        }
    gaps = find_internal_gaps(data_root, symbol, timeframe)
    bounds = _coverage_for(data_root, symbol, timeframe)

    error: str | None = None
    # Both the stored-bounds check below and the gap window filter further down
    # need the requested window, so it is normalized once, unconditionally. The
    # explicit annotations keep it bound on every path, including the
    # ``bounds is None`` branch where no bounds comparison happens.
    required_start: str | None = _normalize_coverage_date(requirement.start)
    required_end: str | None = _normalize_coverage_date(requirement.end)
    if bounds is None:
        error = (
            f"No {symbol} {timeframe} parquet found under {data_root / 'ohlcv'}"
        )
    else:
        if required_start is not None and required_start < bounds[0]:
            error = (
                f"Requested start {required_start} is before stored coverage start {bounds[0]}"
            )
        elif required_end is not None and required_end > bounds[1]:
            error = f"Requested end {required_end} is after stored coverage end {bounds[1]}"

    # The fail threshold scales with the timeframe: a weekly series has 7-day
    # bar spacing, so a fixed 3-day allowance flagged every bar as a hole and no
    # weekly or monthly backtest could pass the gate.
    #
    # The long-weekend allowance is a SEPARATE term applied here rather than a
    # floor on that threshold. A hole the exchange calendar explains -- it starts
    # on a session, resumes on the next session after a closure, and spans no
    # session of its own -- is market behaviour and stays a warning. A hole of the
    # same length that straddles a live session is a downloader that stopped, and
    # fails. No single length budget can tell those apart: an ordinary long
    # weekend is 2.73 days and a Monday-holiday week is 3.73, so any constant big
    # enough for the second also passes the 3.6-day hole that motivated the
    # original 4.0-day floor.
    #
    # The calendar only speaks for venues it models, so `_gap_is_market_closure`
    # returns False for anything else. Known cost, accepted deliberately: a
    # genuine multi-day closure on a 24/5 venue (FX, metals, crypto) now hard-fails
    # rather than being excused, because a 24/5 venue reopens Sunday ~22:00 UTC and
    # the resuming bar's date is a Sunday, which the US shape test refuses. Closing
    # that properly needs a real per-venue calendar; guessing closure dates for a
    # market we do not model is the exact failure this check prevents. Ordinary
    # weekends on those venues are unaffected -- they pass on the threshold above,
    # not on the calendar.
    fail_threshold = scaled_gap_threshold_days(
        requirement.timeframe,
        INTERNAL_GAP_FAIL_DAYS,
        allow_long_weekend=True,
    )
    significant_gaps = _gaps_overlapping_window(
        [
            gap
            for gap in gaps
            if float(gap.get("gap_days", 0)) > fail_threshold
            and not _gap_is_market_closure(
                gap,
                timeframe=requirement.timeframe,
                symbol=requirement.symbol,
                # data_root is the already-resolved root; _resolve_data_root
                # accepts either form, so passing it here keeps the venue lookup
                # reading the same tree the coverage check just read.
                data_dir=data_root,
            )
        ],
        required_start,
        required_end,
    )

    if error or significant_gaps:
        status = "failed"
    elif gaps:
        status = "warning"
    else:
        status = "ok"

    report: dict[str, Any] = {
        "symbol": symbol,
        "timeframe": timeframe,
        "status": status,
        "gaps": gaps,
        "failed_downloads": list(significant_gaps),
    }
    if bounds is not None:
        report["start"] = bounds[0]
        report["end"] = bounds[1]
    if error:
        report["error"] = error
    return report


def _normalize_coverage_date(value: str | None) -> str | None:
    if value is None or not str(value).strip():
        return None
    parsed = pd.to_datetime(str(value), utc=True, errors="coerce")
    if pd.isna(parsed):
        return None
    return pd.Timestamp(parsed).date().isoformat()


def is_forex_symbol(symbol: str) -> bool:
    # Calendar heuristic only — it decides whether the US equity calendar
    # applies, not which vendor serves the symbol. Routing is decided by
    # ``_dukascopy_canonical_symbol``/``is_dukascopy_symbol`` (#488).
    normalized = str(symbol or "").strip().upper()
    if venue_calendar.is_fx_pair(normalized):
        return True
    # Exotic pairs can quote a currency outside ``FX_CURRENCY_CODES``
    # (USDBDT, EURXOF). Requiring BOTH halves ISO would class them as US
    # equity tickers - the stock pattern accepts any 6-letter symbol - so a
    # single known currency half is enough. Requiring NEITHER would
    # re-admit equity names like NVIDIA into the forex bucket.
    if len(normalized) == 6 and normalized.isalpha():
        return (
            normalized[:3] in venue_calendar.FX_CURRENCY_CODES
            or normalized[3:] in venue_calendar.FX_CURRENCY_CODES
        )
    # Metals (XAUUSD/XAGUSD) are Dukascopy instruments and are excluded by
    # the ``is_dukascopy_symbol`` checks at both call sites.
    return False


def _dukascopy_canonical_symbol(symbol: str) -> str | None:
    """Canonical pipeline symbol for ``symbol``, or ``None`` if unserved."""
    from data_tools.dukascopy.convert import canonical_symbol

    return canonical_symbol(symbol)


def is_dukascopy_symbol(symbol: str) -> bool:
    return _dukascopy_canonical_symbol(symbol) is not None


def is_us_intraday_stock(symbol: str, timeframe: str) -> bool:
    normalized_symbol = str(symbol or "").strip().upper()
    normalized_timeframe = normalize_timeframe(str(timeframe or "").strip())
    if normalized_timeframe not in US_INTRADAY_TIMEFRAMES:
        return False
    if is_forex_symbol(normalized_symbol) or is_dukascopy_symbol(normalized_symbol):
        return False
    if not _US_STOCK_SYMBOL_PATTERN.fullmatch(normalized_symbol):
        return False
    if normalized_symbol.endswith("USD") and len(normalized_symbol) > 5:
        return False
    return True


def auto_download_source(symbol: str, timeframe: str) -> str:
    normalized_symbol = str(symbol or "").strip().upper()
    normalized_timeframe = normalize_timeframe(str(timeframe or "").strip())
    # Only symbols the Dukascopy pipeline can fetch route there; other
    # forex-looking pairs fall through to the generic vendors (#488).
    if _dukascopy_canonical_symbol(normalized_symbol) is not None:
        return "dukascopy"
    if is_us_intraday_stock(normalized_symbol, normalized_timeframe):
        return "huggingface"
    return "yfinance"


def auto_download_source_plan(
    *,
    symbol: str,
    timeframe: str,
    start: str | None,
    end: str | None,
) -> list[dict[str, str | None]]:
    normalized_symbol = str(symbol or "").strip().upper()
    normalized_timeframe = normalize_timeframe(str(timeframe or "").strip())
    default_source = auto_download_source(normalized_symbol, normalized_timeframe)
    if default_source != "huggingface":
        return [{"source": default_source, "start": start, "end": end}]

    normalized_start = _normalize_coverage_date(start)
    normalized_end = _normalize_coverage_date(end)
    if normalized_start and normalized_end and normalized_start > normalized_end:
        normalized_start, normalized_end = normalized_end, normalized_start

    if normalized_start is None and normalized_end is None:
        return [{"source": "alpaca", "start": None, "end": None}]

    plan: list[dict[str, str | None]] = []
    hf_start = normalized_start or normalized_end
    hf_end = normalized_end
    if hf_start is not None and hf_start > HF_INTRADAY_COVERAGE_END:
        hf_start = None
        hf_end = None
    elif hf_end is None or hf_end > HF_INTRADAY_COVERAGE_END:
        hf_end = HF_INTRADAY_COVERAGE_END
    if hf_start and hf_end and hf_start <= hf_end:
        plan.append({"source": "huggingface", "start": hf_start, "end": hf_end})

    alpaca_start = normalized_start or normalized_end
    alpaca_end = normalized_end
    if alpaca_end is None or alpaca_end >= ALPACA_INTRADAY_START:
        if alpaca_start is None or alpaca_start < ALPACA_INTRADAY_START:
            alpaca_start = ALPACA_INTRADAY_START
        if alpaca_end is None or alpaca_start <= alpaca_end:
            plan.append({"source": "alpaca", "start": alpaca_start, "end": alpaca_end or end})

    if not plan:
        # No known vendor window covers this range: say so explicitly instead
        # of silently re-routing to a daily-grade fallback.
        logger.warning(
            "No configured vendor coverage for %s %s %s..%s; coverage unknown",
            normalized_symbol,
            normalized_timeframe,
            normalized_start,
            normalized_end,
        )
        return [
            {
                "source": "alpaca",
                "start": start,
                "end": end,
                "coverage": "unknown",
            }
        ]
    return plan


def download_missing_ohlcv_data(
    *,
    data_root: Path,
    symbol: str,
    timeframe: str,
    start: str | None,
    end: str | None,
    source: str,
) -> None:
    normalized_symbol = str(symbol or "").strip().upper()
    normalized_timeframe = normalize_timeframe(timeframe) or "1d"
    selected_source = str(source or "").strip().lower() or "dukascopy"

    if selected_source == "huggingface":
        from data_tools.downloaders.huggingface_dl import HuggingFaceDownloader

        HuggingFaceDownloader().download(
            symbol=normalized_symbol,
            timeframe=normalized_timeframe,
            output_dir=data_root,
            start=start,
            end=end,
        )
        return

    if selected_source == "alpaca":
        from data_tools.downloaders.alpaca_dl import AlpacaDownloader

        try:
            AlpacaDownloader().download(
                symbol=normalized_symbol,
                timeframe=normalized_timeframe,
                output_dir=data_root,
                start=start,
                end=end,
            )
        except RuntimeError as exc:
            if "Missing Alpaca credentials" not in str(exc):
                raise
            logger.warning(
                "Alpaca credentials missing; falling back to yfinance for %s", normalized_symbol
            )
            from data_tools.downloaders.yfinance_dl import YFinanceDownloader

            YFinanceDownloader().download(
                symbol=normalized_symbol,
                timeframe=normalized_timeframe,
                output_dir=data_root,
                start=start,
                end=end,
            )
        return

    if selected_source == "yfinance":
        from data_tools.downloaders.yfinance_dl import YFinanceDownloader

        YFinanceDownloader().download(
            symbol=normalized_symbol,
            timeframe=normalized_timeframe,
            output_dir=data_root,
            start=start,
            end=end,
        )
        return

    if selected_source == "dolthub":
        from data_tools.downloaders.dolthub_dl import DolthubDownloader

        DolthubDownloader().download(
            symbol=normalized_symbol,
            timeframe=normalized_timeframe,
            output_dir=data_root,
            start=start,
            end=end,
        )
        return

    if selected_source in {"dukascopy", "jforex"}:
        _download_dukascopy_pipeline_missing(
            data_root=data_root,
            symbol=normalized_symbol,
            timeframe=normalized_timeframe,
            start=start,
            end=end,
        )
        return

    raise ValueError(
        f"Unsupported auto-download source '{selected_source}' for {normalized_symbol}"
    )


def _download_dukascopy_pipeline_missing(
    *,
    data_root: Path,
    symbol: str,
    timeframe: str,
    start: str | None,
    end: str | None,
) -> None:
    # The Dukascopy pipeline is the only writer of ohlcv/dukascopy: it
    # fetches bi5, stores two-sided bid/ask M1 and rebuilds every higher
    # timeframe from M1. There is no per-timeframe or single-side mode.
    from data_tools.dukascopy import pipeline as dukascopy_pipeline

    # ``normalize_timeframe`` only knows the small alias table; genesis
    # spellings (``m5``, ``h4``, ``w1`` …) pass through unchanged and would
    # fail the whitelist below. ``platform_timeframe_spelling`` maps both
    # genesis and platform spellings onto the platform tokens the pipeline
    # serves (#488).
    pipeline_timeframe = dukascopy_pipeline.convert.platform_timeframe_spelling(
        normalize_timeframe(timeframe)
    )
    if pipeline_timeframe not in dukascopy_pipeline.TIMEFRAME_WHITELIST:
        raise ValueError(
            f"Dukascopy pipeline does not provide timeframe "
            f"'{timeframe}' for {symbol} "
            f"(supported: {', '.join(sorted(dukascopy_pipeline.TIMEFRAME_WHITELIST))})"
        )
    dukascopy_symbol = _dukascopy_canonical_symbol(symbol)
    if dukascopy_symbol is None:
        raise ValueError(f"Dukascopy pipeline does not serve symbol '{symbol}'")
    dukascopy_pipeline.update_dataset(
        data_root,
        symbols=[dukascopy_symbol],
        timeframes=[pipeline_timeframe],
        start=start or None,
        end=dukascopy_pipeline.exclusive_end_for_inclusive(end),
    )


def _invalidate_catalog_cache(data_root: Path) -> None:
    try:
        from data_tools import cache_manager

        cache_manager.invalidate_after_download(data_root)
    except Exception as exc:
        logger.debug("Could not invalidate catalog cache after auto-download: %s", exc)
