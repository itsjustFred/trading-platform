"""Session-window parsing and trading-minute math for ``data_tools``.

This module owns the mechanics that used to be copied between
``data_tools.auto_download`` and ``data_tools.validate``: session-clock
parsing, explicit/observed session-window inference, and trading-minute/bar
math. It deliberately does **not** choose a malformed-session policy. Parsing
returns an explicit :class:`SessionWindowResolution` distinguishing absent,
malformed and valid input; each caller decides whether malformed input raises
(``auto_download``) or is reported (``validate``). The resolvers never raise;
the trading-minute helpers further down do refuse a window outside the
day-grid convention with a ``ValueError`` (see :func:`_require_day_grid_window`).
Nothing here substitutes an observed window for a configured one.

The two observed-window inferences are intentionally separate, explicitly
named functions because they are not the same algorithm:

* :func:`observed_session_window_median_of_days` is the validator's
  median-of-days window. It is simple and stable, but a truncated first or
  last day still participates in the median.
* :func:`observed_session_window_edge_aware` is the downloader's edge-aware
  window. Interior days must agree, while differing first/last days are only
  accepted when the requested ``start_ts``/``end_ts`` explains the cut.

The trading-minute helpers below keep the downloader's session-grid semantics:
a session window is ``(start_minutes, end_minutes)`` on each timestamp's own
day and does not wrap midnight. Overnight sessions that cross midnight are a
validator-side policy and are represented there as ``end_minutes > 1440``.
Clocks are minutes after midnight in the timezone of the timestamps a helper
is called with (the grid walks each timestamp's normalized day); matching a
configured clock's timezone to the data's stamp timezone is the caller's job.
The helpers also do not check a window's width against a timeframe step -
where that gate matters, as in the segment-coverage check, the caller owns
the policy.
"""

from __future__ import annotations

import datetime as dt
import math
from collections.abc import Mapping
from dataclasses import dataclass
from enum import Enum
from functools import lru_cache

import pandas as pd

from shared import market_calendar

__all__ = [
    "DOWNLOADER_END_ALIASES",
    "DOWNLOADER_START_ALIASES",
    "SessionWindow",
    "SessionWindowReason",
    "SessionWindowResolution",
    "SessionWindowStatus",
    "SessionGridWindowError",
    "VALIDATOR_END_ALIASES",
    "VALIDATOR_START_ALIASES",
    "expected_trading_bars",
    "nyse_holidays",
    "observed_session_window_edge_aware",
    "observed_session_window_median_of_days",
    "parse_session_clock",
    "resolve_explicit_session_window",
    "resolve_session_window",
    "session_trading_minutes_between",
    "wall_clock_trading_minutes_between",
]

SessionWindow = tuple[int, int]


class SessionGridWindowError(ValueError):
    """A window that is not a same-day day-grid ``(start, end)`` pair.

    Separate from plain :class:`ValueError` so a caller that fails closed on
    this specific invariant (the downloader's coverage gate) does not swallow
    an unrelated ``ValueError`` from the arithmetic around it.
    """


class SessionWindowStatus(Enum):
    """Explicit parse outcome; callers map it to their own policy."""

    ABSENT = "absent"
    MALFORMED = "malformed"
    VALID = "valid"


class SessionWindowReason(Enum):
    """Why a session window was rejected, for callers that raise distinct errors."""

    MISSING_END = "missing_end"
    EMPTY_CLOCK = "empty_clock"
    INVALID_CLOCK = "invalid_clock"
    END_NOT_AFTER_START = "end_not_after_start"
    NO_SEPARATOR = "no_separator"
    INVALID_SESSION = "invalid_session"


@dataclass(frozen=True)
class SessionWindowResolution:
    """Result of resolving a configured session window.

    ``window`` is only set for :attr:`SessionWindowStatus.VALID`. ``detail``
    carries the offending clock value for :attr:`SessionWindowReason.INVALID_CLOCK`
    so a caller can reproduce its historical error message.
    """

    status: SessionWindowStatus
    window: SessionWindow | None = None
    reason: SessionWindowReason | None = None
    detail: object = None


def _resolution(
    status: SessionWindowStatus,
    *,
    window: SessionWindow | None = None,
    reason: SessionWindowReason | None = None,
    detail: object = None,
) -> SessionWindowResolution:
    return SessionWindowResolution(
        status=status, window=window, reason=reason, detail=detail
    )


def _absent() -> SessionWindowResolution:
    return _resolution(SessionWindowStatus.ABSENT)


def _malformed(
    reason: SessionWindowReason, detail: object = None
) -> SessionWindowResolution:
    return _resolution(SessionWindowStatus.MALFORMED, reason=reason, detail=detail)


def _valid(window: SessionWindow) -> SessionWindowResolution:
    return _resolution(SessionWindowStatus.VALID, window=window)


@lru_cache(maxsize=64)
def nyse_holidays(year: int) -> frozenset[dt.date]:
    """Dates of the NYSE closures in ``year``.

    Delegates to :mod:`shared.market_calendar`, the single holiday model in this
    repo, so the coverage gate, the validator and the walk-forward runner cannot
    disagree about which days were closed. Returns ``dt.date`` values - the same
    convention the trading-minute helpers take for their ``holidays`` argument;
    config-facing holiday lists that work in ISO strings format these with
    ``isoformat()``.
    """
    return frozenset(market_calendar.holidays(dt.date(year, 1, 1), dt.date(year, 12, 31)))


def parse_session_clock(value: object) -> int | None:
    """Parse a session clock to minutes after midnight, or ``None``.

    Never raises. ``None`` covers absent, blank and unparseable input alike;
    this is a validity check only. The resolvers distinguish the cases with
    :func:`_clock_is_blank` and :func:`_explicit_clock`, which report
    ``EMPTY_CLOCK`` versus ``INVALID_CLOCK``.
    """
    text = "" if value is None else str(value).strip()
    if not text:
        return None
    if text in {"24:00", "24:00:00"}:
        return 1440
    parsed = pd.to_datetime(f"2000-01-01 {text}", errors="coerce")
    if pd.isna(parsed):
        return None
    return int(parsed.hour * 60 + parsed.minute)


def _clock_is_blank(value: object, *, falsy_is_blank: bool = False) -> bool:
    # The validator checks None explicitly, so a numeric 0 (YAML parses an
    # unquoted `00:00` as the int 0) is INVALID_CLOCK there. The downloader
    # has always used `value or ""`, so any falsy value is EMPTY_CLOCK on its
    # side; `falsy_is_blank` keeps that message unchanged. Both tools reject
    # the value either way.
    if falsy_is_blank:
        return not str(value or "").strip()
    return value is None or not str(value).strip()


def _explicit_clock(
    value: object, *, falsy_is_blank: bool = False
) -> tuple[int | None, SessionWindowReason | None, object]:
    if _clock_is_blank(value, falsy_is_blank=falsy_is_blank):
        return None, SessionWindowReason.EMPTY_CLOCK, value
    minutes = parse_session_clock(value)
    if minutes is None:
        return None, SessionWindowReason.INVALID_CLOCK, value
    return minutes, None, None


# Each tool's historical alias precedence, kept as a named declaration rather
# than an inline tuple: the validator and the downloader resolve a mapping that
# carries more than one alias differently on purpose, and the pinning test in
# tests/test_session_model.py fails loudly if either order moves.
VALIDATOR_START_ALIASES = ("start", "open", "session_start")
VALIDATOR_END_ALIASES = ("end", "close", "session_end")
DOWNLOADER_START_ALIASES = ("start", "session_start", "open")
DOWNLOADER_END_ALIASES = ("end", "session_end", "close")


def _first_mapping_value(mapping: Mapping[object, object], keys: tuple[str, ...]) -> object:
    for key in keys:
        if key in mapping:
            return mapping[key]
    return None


def _session_window_values(
    value: object,
) -> tuple[object, object] | SessionWindowResolution:
    """Extract raw ``(start, end)`` values from a configured session.

    Returns an absent/malformed resolution for inputs rejected before clock
    parsing (an empty string, or a string with no ``-``/`` to `` separator).
    """
    if isinstance(value, Mapping):
        return (
            _first_mapping_value(value, VALIDATOR_START_ALIASES),
            _first_mapping_value(value, VALIDATOR_END_ALIASES),
        )
    if isinstance(value, (tuple, list)) and len(value) == 2:
        return value[0], value[1]
    text = str(value).strip()
    if not text:
        return _absent()
    if "-" in text:
        separator = "-"
    elif " to " in text:
        separator = " to "
    else:
        return _malformed(SessionWindowReason.NO_SEPARATOR, detail=value)
    start_value, end_value = text.split(separator, 1)
    return start_value, end_value


def resolve_explicit_session_window(
    session: object,
    session_start: object = None,
    session_end: object = None,
) -> SessionWindowResolution:
    """Resolve the downloader's explicit session window without raising.

    This is the ``auto_download`` input policy: a mapping (``start`` /
    ``session_start`` / ``open`` and ``end`` / ``session_end`` / ``close``), a
    two-item tuple/list, or separate ``session_start``/``session_end`` values.
    String session config is not part of this policy and resolves as absent
    unless separate start/end values are supplied. The window must end after
    it starts on the same day; overnight wrap-around is rejected here and is
    only a validator-side representation.
    """
    start_value: object = session_start
    end_value: object = session_end
    if isinstance(session, Mapping):
        start_value = _first_mapping_value(session, DOWNLOADER_START_ALIASES)
        end_value = _first_mapping_value(session, DOWNLOADER_END_ALIASES)
    elif isinstance(session, (tuple, list)) and len(session) == 2:
        start_value, end_value = session

    if start_value is None and end_value is None:
        return _absent()
    if start_value is None or end_value is None:
        return _malformed(SessionWindowReason.MISSING_END)

    start_minutes, reason, detail = _explicit_clock(start_value, falsy_is_blank=True)
    if reason is not None:
        return _malformed(reason, detail)
    end_minutes, reason, detail = _explicit_clock(end_value, falsy_is_blank=True)
    if reason is not None:
        return _malformed(reason, detail)
    if start_minutes is None or end_minutes is None:  # pragma: no cover - defensive
        return _malformed(SessionWindowReason.INVALID_SESSION)
    if end_minutes <= start_minutes:
        return _malformed(SessionWindowReason.END_NOT_AFTER_START)
    return _valid((start_minutes, end_minutes))


def resolve_session_window(value: object) -> SessionWindowResolution:
    """Resolve the validator's single session value without raising.

    Accepts ``None``/empty (absent), a mapping (``start`` / ``open`` /
    ``session_start`` and ``end`` / ``close`` / ``session_end``), a two-item
    tuple/list, or a string using ``-`` or `` to `` as the separator. A window
    whose end is not after its start wraps by adding 1440 minutes, which is
    how overnight sessions crossing midnight are represented. Malformed input
    is reported, never substituted with an observed window.

    A blank clock is reported as :attr:`SessionWindowReason.EMPTY_CLOCK` and an
    unparseable one as :attr:`SessionWindowReason.INVALID_CLOCK`, matching the
    downloader resolver. The validator only maps ``MALFORMED`` to its sentinel,
    so the reason is diagnostic and never changes a gap classification.
    """
    if value is None:
        return _absent()
    values = _session_window_values(value)
    if isinstance(values, SessionWindowResolution):
        return values
    start_value, end_value = values
    if start_value is None and end_value is None:
        return _absent()
    start_minutes, reason, detail = _explicit_clock(start_value)
    if reason is not None:
        return _malformed(reason, detail)
    end_minutes, reason, detail = _explicit_clock(end_value)
    if reason is not None:
        return _malformed(reason, detail)
    if start_minutes is None or end_minutes is None:  # pragma: no cover - defensive
        return _malformed(SessionWindowReason.INVALID_SESSION)
    if end_minutes <= start_minutes:
        end_minutes += 1440
    return _valid((start_minutes, end_minutes))


def observed_session_window_median_of_days(
    timestamps: list[pd.Timestamp], step_minutes: float
) -> SessionWindow | None:
    """Infer a session window from the median of per-day observed windows.

    This is the validator's algorithm: every observed day contributes one
    start/end pair and the median start/end are returned. Partial first or
    last days are not treated specially.
    """
    if step_minutes >= 1440.0 or len(timestamps) < 2:
        return None
    by_day: dict[pd.Timestamp, list[pd.Timestamp]] = {}
    for timestamp in timestamps:
        by_day.setdefault(timestamp.normalize(), []).append(timestamp)
    starts = [
        min(int(point.hour * 60 + point.minute) for point in points)
        for points in by_day.values()
    ]
    ends = [
        max(int(point.hour * 60 + point.minute) for point in points)
        + int(step_minutes)
        for points in by_day.values()
    ]
    start_minutes = round(float(sorted(starts)[len(starts) // 2]))
    end_minutes = round(float(sorted(ends)[len(ends) // 2]))
    if end_minutes <= start_minutes or end_minutes - start_minutes < step_minutes * 2:
        return None
    return start_minutes, end_minutes


def _start_edge_cut_explains(
    day: pd.Timestamp,
    window_start: int,
    start_minutes: int,
    start_ts: pd.Timestamp,
    step: pd.Timedelta,
    first_day: pd.Timestamp,
) -> bool:
    return (
        day == first_day
        and start_ts.normalize() == first_day
        and start_ts > day + pd.Timedelta(minutes=start_minutes)
        and day + pd.Timedelta(minutes=window_start)
        <= start_ts
        <= day + pd.Timedelta(minutes=window_start) + step
    )


def _end_edge_cut_explains(
    day: pd.Timestamp,
    window_end: int,
    end_minutes: int,
    end_ts: pd.Timestamp,
    step_minutes: float,
    last_day: pd.Timestamp,
) -> bool:
    return (
        day == last_day
        and end_ts.normalize() == last_day
        and end_ts < day + pd.Timedelta(minutes=end_minutes)
        and day + pd.Timedelta(minutes=window_end - int(step_minutes))
        <= end_ts
        <= day + pd.Timedelta(minutes=window_end)
    )


def _edge_aware_window_candidate(
    day_windows: list[tuple[pd.Timestamp, int, int]],
    step_minutes: float,
    start_ts: pd.Timestamp | None,
    end_ts: pd.Timestamp | None,
) -> SessionWindow | None:
    """Pick the session window when per-day windows differ, or ``None``.

    Interior days must agree on one window; a differing first or last day is
    accepted only when ``start_ts``/``end_ts`` show the requested range cut
    that day inside the observed bars.
    """
    windows = {(start, end) for _, start, end in day_windows}
    if len(windows) == 1:
        return next(iter(windows))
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
        # Only the first and last day exist. The first day can be cut at the
        # start (its earliest bar is later than the true session start) and
        # the last day at the end (its latest bar is earlier than the true
        # session end), so the un-cut edges are the *last* day's start and the
        # *first* day's end - deliberately a cross-day pairing. Swapping the
        # indices would take both cut edges as the window.
        start_minutes = day_windows[-1][1]
        end_minutes = day_windows[0][2]
    step = pd.Timedelta(minutes=int(step_minutes))
    for day, window_start, window_end in day_windows:
        if window_start != start_minutes and not _start_edge_cut_explains(
            day, window_start, start_minutes, start_ts, step, first_day
        ):
            return None
        if window_end != end_minutes and not _end_edge_cut_explains(
            day, window_end, end_minutes, end_ts, step_minutes, last_day
        ):
            return None
    return start_minutes, end_minutes


def observed_session_window_edge_aware(
    stamps: list[pd.Timestamp],
    step_minutes: float,
    *,
    start_ts: pd.Timestamp | None = None,
    end_ts: pd.Timestamp | None = None,
) -> SessionWindow | None:
    """Infer a session window using interior days and explained edge cuts.

    This is the downloader's algorithm, kept separate from the validator's
    median-of-days rule on purpose. It has no production caller today (none
    on main either); it is kept, with its tests, as the downloader-side
    semantics of issue #640 option b, not as live code. When daily windows differ, interior days
    must agree on one window; a differing first or last day is accepted only
    when ``start_ts``/``end_ts`` show the requested range cut that day inside
    the observed bars.
    """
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
    window = _edge_aware_window_candidate(day_windows, step_minutes, start_ts, end_ts)
    if window is None:
        return None
    start_minutes, end_minutes = window
    if end_minutes - start_minutes < step_minutes * 3:
        return None
    return start_minutes, end_minutes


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
    holidays: frozenset[dt.date],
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


def wall_clock_trading_minutes_between(
    start_ts: pd.Timestamp,
    end_ts: pd.Timestamp,
    holidays: frozenset[dt.date] = frozenset(),
) -> float:
    """Wall-clock minutes minus full-weekend and holiday overlap.

    This is not session-window aware; it is the downloader's generic
    trading-minutes measure used when no session grid is configured.
    """
    total = max((end_ts - start_ts).total_seconds() / 60.0, 0.0)
    weekend = _weekend_overlap_minutes(start_ts, end_ts)
    holiday = _holiday_overlap_minutes(start_ts, end_ts, holidays)
    return max(total - weekend - holiday, 0.0)


def _is_trading_instant(
    ts: pd.Timestamp,
    step_minutes: float,
    holidays: frozenset[dt.date] = frozenset(),
) -> bool:
    """Whether a bar grid instant falls in trading time."""
    if step_minutes >= 10080.0:
        return True
    return ts.weekday() < 5 and ts.date() not in holidays


def _require_day_grid_window(session_window: SessionWindow) -> None:
    """Refuse windows that are not same-day ``(start, end)`` minutes.

    The trading-minute helpers below walk one calendar day at a time and add
    ``end_minutes`` to that day's midnight. A window with ``end_minutes > 1440``
    — which :func:`resolve_session_window` legitimately produces for overnight
    sessions on the validator side — or ``end <= start`` would spill into the
    wrong part of the day and silently inflate session minutes and expected
    bars (PR #670 pre-mortem), so the two conventions must not meet here.
    """
    start_minutes, end_minutes = session_window
    if not 0 <= start_minutes < end_minutes <= 1440:
        raise SessionGridWindowError(
            f"session window {session_window!r} is not a same-day day-grid "
            "window (0 <= start < end <= 1440); downloader grid math requires "
            "a same-day window, so validator-side overnight windows "
            "(end > 1440) must not be passed here"
        )


def session_trading_minutes_between(
    start_ts: pd.Timestamp,
    end_ts: pd.Timestamp,
    session_window: SessionWindow,
    holidays: frozenset[dt.date] = frozenset(),
) -> float:
    """Minutes of ``[start_ts, end_ts]`` inside the session grid.

    ``session_window`` is ``(start_minutes, end_minutes)`` applied to each
    timestamp's normalized day. The window must be a same-day window
    (0 <= start < end <= 1440); overnight wrapping is rejected by
    :func:`_require_day_grid_window`.
    """
    if end_ts <= start_ts:
        return 0.0
    start_minutes, end_minutes = session_window
    _require_day_grid_window(session_window)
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


def expected_trading_bars(
    start_ts: pd.Timestamp,
    end_ts: pd.Timestamp,
    step_minutes: float,
    session_window: SessionWindow | None = None,
    holidays: frozenset[dt.date] = frozenset(),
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
    _require_day_grid_window(session_window)
    count = 0
    step = pd.Timedelta(minutes=step_minutes)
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
                # The day's grid ends before ``day_end`` itself.
                final = min(last, day_end - pd.Timedelta(1, unit="ns"))
                if instant <= final:
                    count += (final - instant) // step + 1
        cursor += pd.Timedelta(days=1)
    return count
