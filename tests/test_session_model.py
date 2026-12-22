"""Characterization tests for the ``data_tools`` session-window models.

These pin the behaviour that existed before the session-model refactor: the
downloader-side policy raises on malformed clocks and uses edge-aware observed
windows, while the validator reports malformed sessions and classifies gaps
with its own median-of-days observed window. They must pass unchanged on both
sides of the refactor.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import date
from enum import Enum
from typing import cast

import pandas as pd
import pytest

from data_tools import auto_download, session_model, validate


def _ts(value: str) -> pd.Timestamp:
    return pd.Timestamp(value)


def _foreign_status_resolution() -> session_model.SessionWindowResolution:
    """A stand-in for a future fourth ``SessionWindowStatus`` member."""
    future = Enum("FutureSessionWindowStatus", "SOMETHING_NEW")
    return session_model.SessionWindowResolution(
        status=cast(session_model.SessionWindowStatus, future.SOMETHING_NEW)
    )


def _valid_without_window_resolution() -> session_model.SessionWindowResolution:
    return session_model.SessionWindowResolution(
        status=session_model.SessionWindowStatus.VALID, window=None
    )


class TestSessionClockParsing:
    @pytest.mark.parametrize("value", ["25:00", "9-17"])
    def test_malformed_clock_is_none_and_raises_for_the_downloader(
        self, value: str
    ) -> None:
        assert session_model.parse_session_clock(value) is None
        with pytest.raises(ValueError, match="invalid session clock"):
            auto_download._explicit_session_window(
                {"start": value, "end": "16:00"}, None, None
            )

    @pytest.mark.parametrize("value", [None, "", "   "])
    def test_empty_clock_is_none(self, value: object) -> None:
        assert session_model.parse_session_clock(value) is None

    @pytest.mark.parametrize("value", ["", "   "])
    def test_empty_clock_raises_for_the_downloader(self, value: object) -> None:
        with pytest.raises(ValueError, match="session clock must not be empty"):
            auto_download._explicit_session_window(None, value, "16:00")

    def test_numeric_zero_clock_keeps_each_tools_pre_refactor_reason(self) -> None:
        # YAML parses an unquoted `00:00` as the int 0. Both tools reject it,
        # each with its pre-refactor reason: the validator parsed `str(0)` to
        # NaT (INVALID_CLOCK, then its MALFORMED sentinel), the downloader used
        # `value or ""` and so reports an empty clock (PR #670 review).
        assert pd.isna(pd.to_datetime("2000-01-01 0", errors="coerce"))
        assert session_model.parse_session_clock(0) is None
        resolution = session_model.resolve_session_window({"start": 0, "end": "24:00"})
        assert resolution.reason is session_model.SessionWindowReason.INVALID_CLOCK
        assert validate._session_window({"start": 0, "end": "24:00"}) is (
            validate.MALFORMED_SESSION
        )
        with pytest.raises(ValueError, match="session clock must not be empty"):
            auto_download._explicit_session_window(
                {"start": 0, "end": "24:00"}, None, None
            )

    @pytest.mark.parametrize("value,expected", [("09:30", 570), ("24:00", 1440)])
    def test_valid_clock_agrees(self, value: str, expected: int) -> None:
        assert session_model.parse_session_clock(value) == expected


class TestExplicitSessionWindow:
    def test_auto_download_accepts_mapping_and_pair_and_ignores_string_config(self) -> None:
        assert auto_download._explicit_session_window(
            {"start": "09:30", "end": "16:00"}, None, None
        ) == (570, 960)
        assert auto_download._explicit_session_window(("09:30", "16:00"), None, None) == (
            570,
            960,
        )
        assert auto_download._explicit_session_window(None, None, None) is None
        # The downloader policy has never accepted the validator's "HH:MM-HH:MM"
        # string form; pinning that keeps the shared parser from widening it.
        assert auto_download._explicit_session_window("09:30-16:00", None, None) is None

    @pytest.mark.parametrize(
        "session,start,end,message",
        [
            ({"start": "25:00", "end": "16:00"}, None, None, "invalid session clock"),
            ({"start": "09:30", "end": "later"}, None, None, "invalid session clock"),
            (None, "", "16:00", "session clock must not be empty"),
            ({"start": "09:30"}, None, None, "session requires both start and end"),
            (
                {"start": "18:00", "end": "17:00"},
                None,
                None,
                "session end must be after session start",
            ),
        ],
    )
    def test_auto_download_raises_on_malformed_window(
        self, session: object, start: object, end: object, message: str
    ) -> None:
        with pytest.raises(ValueError, match=message):
            auto_download._explicit_session_window(session, start, end)

    def test_no_separator_reason_names_the_string_form(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # NO_SEPARATOR cannot be produced by resolve_explicit_session_window
        # today (string config resolves absent); pin the dedicated message so
        # widening that input policy cannot drop a no-separator string into
        # the generic error (PR #670 pre-mortem).
        resolution = session_model.SessionWindowResolution(
            status=session_model.SessionWindowStatus.MALFORMED,
            reason=session_model.SessionWindowReason.NO_SEPARATOR,
            detail="09:30 16:00",
        )
        monkeypatch.setattr(
            session_model,
            "resolve_explicit_session_window",
            lambda *args: resolution,
        )
        with pytest.raises(ValueError, match="session string form is not accepted"):
            auto_download._explicit_session_window("09:30 16:00", None, None)

    def test_mapping_alias_precedence_differs_between_the_two_policies(self) -> None:
        # The two tools historically resolved mapping aliases in different
        # orders; the shared module keeps both, deliberately. A mapping that
        # carries more than one start (or end) alias therefore resolves to
        # different windows on the two sides - this test pins that divergence
        # so any change to either order is a deliberate, visible decision.
        assert session_model.VALIDATOR_START_ALIASES == ("start", "open", "session_start")
        assert session_model.VALIDATOR_END_ALIASES == ("end", "close", "session_end")
        assert session_model.DOWNLOADER_START_ALIASES == (
            "start",
            "session_start",
            "open",
        )
        assert session_model.DOWNLOADER_END_ALIASES == ("end", "session_end", "close")
        start_aliases = {"open": "10:00", "session_start": "09:30", "end": "16:00"}
        end_aliases = {"start": "09:30", "close": "15:00", "session_end": "17:00"}

        # validate: start > open > session_start, end > close > session_end.
        assert validate._session_window(start_aliases) == (600, 960)
        assert validate._session_window(end_aliases) == (570, 900)
        # auto_download: start > session_start > open, end > session_end > close.
        assert auto_download._explicit_session_window(start_aliases, None, None) == (
            570,
            960,
        )
        assert auto_download._explicit_session_window(end_aliases, None, None) == (
            570,
            1020,
        )

    def test_validate_distinguishes_absent_malformed_and_valid_windows(self) -> None:
        assert validate._session_window(None) is None
        assert validate._session_window("") is None
        assert validate._session_window("   ") is None
        assert validate._session_window({"start": None, "end": None}) is None
        assert validate._session_window((None, None)) is None

        for malformed in (
            "25:00-16:00",
            "9-17",
            {"start": "09:30", "end": "later"},
            ("09:30", "later"),
            "garbage",
        ):
            assert validate._session_window(malformed) is validate.MALFORMED_SESSION

        assert validate._session_window("09:30-16:00") == (570, 960)
        assert validate._session_window("18:00 to 17:00") == (1080, 2460)
        assert validate._session_window({"start": "18:00", "end": "17:00"}) == (1080, 2460)

    def test_validate_wraps_inverted_or_equal_clocks_as_preexisting_behavior(self) -> None:
        # Pre-refactor validate wrapped end <= start by adding 1440 minutes
        # (overnight-session convention). This is preserved as-is for
        # no-behavior-change; a transposed/equal clock therefore resolves to a
        # wrapped window rather than MALFORMED_SESSION. Pinning the current
        # output makes the (debatable) behavior explicit.
        assert validate._session_window("16:00 to 09:30") == (960, 2010)
        assert validate._session_window("16:00 to 16:00") == (960, 2400)


class TestObservedSessionWindow:
    def test_validate_uses_median_of_days_including_partial_edges(self) -> None:
        stamps = [
            *pd.date_range("2024-01-02T11:00", periods=2, freq="1h", tz="UTC"),
            *pd.date_range("2024-01-03T09:00", periods=3, freq="1h", tz="UTC"),
            *pd.date_range("2024-01-04T09:00", periods=3, freq="1h", tz="UTC"),
            *pd.date_range("2024-01-05T09:00", periods=2, freq="1h", tz="UTC"),
        ]

        assert validate._observed_session_window(stamps, "1h") == (540, 720)

    def test_auto_download_uses_edge_aware_first_and_last_partial_days(self) -> None:
        first_partial = [
            *pd.date_range("2024-01-02T11:00", periods=5, freq="1h", tz="UTC"),
            *pd.date_range("2024-01-03T09:00", periods=7, freq="1h", tz="UTC"),
            *pd.date_range("2024-01-04T09:00", periods=7, freq="1h", tz="UTC"),
        ]
        last_partial = [
            *pd.date_range("2024-01-02T09:00", periods=7, freq="1h", tz="UTC"),
            *pd.date_range("2024-01-03T09:00", periods=7, freq="1h", tz="UTC"),
            *pd.date_range("2024-01-04T09:00", periods=3, freq="1h", tz="UTC"),
        ]

        assert auto_download._observed_session_window(
            first_partial,
            60.0,
            start_ts=_ts("2024-01-02T11:30:00Z"),
            end_ts=_ts("2024-01-04T16:00:00Z"),
        ) == (540, 960)
        assert auto_download._observed_session_window(
            last_partial,
            60.0,
            start_ts=_ts("2024-01-02T09:00:00Z"),
            end_ts=_ts("2024-01-04T11:00:00Z"),
        ) == (540, 960)

    def test_auto_download_still_refuses_unbounded_mixed_windows(self) -> None:
        stamps = [
            *pd.date_range("2024-01-02T09:00", periods=5, freq="1h", tz="UTC"),
            *pd.date_range("2024-01-03T10:00", periods=5, freq="1h", tz="UTC"),
        ]

        assert auto_download._observed_session_window(stamps, 60.0) is None

    def test_the_two_observed_window_algorithms_can_disagree(self) -> None:
        # The maintainer's option-b decision keeps the two algorithms as
        # separate functions because they are not provably identical. On a
        # two-day fixture the median-of-days window is dragged by the
        # truncated first day, while the edge-aware one recovers the un-cut
        # edge. This test fails if the two are silently unified (PR #670
        # pre-mortem).
        stamps = [
            *pd.date_range("2024-01-02T11:00", periods=5, freq="1h", tz="UTC"),
            *pd.date_range("2024-01-03T09:00", periods=7, freq="1h", tz="UTC"),
        ]

        median = validate._observed_session_window(stamps, "1h")
        edge = auto_download._observed_session_window(
            stamps,
            60.0,
            start_ts=_ts("2024-01-02T11:00:00Z"),
            end_ts=_ts("2024-01-03T16:00:00Z"),
        )

        assert median == (660, 960)
        assert edge == (540, 960)
        assert median != edge


class TestTradingMinutesAndBars:
    _SESSION = (540, 1020)  # 09:00-17:00 on the timestamp's own day grid.

    def test_session_trading_minutes_excludes_weekend_and_holiday(self) -> None:
        weekday = auto_download._session_trading_minutes_between(
            _ts("2024-01-02T12:00:00Z"), _ts("2024-01-04T10:00:00Z"), self._SESSION
        )
        holiday = auto_download._session_trading_minutes_between(
            _ts("2024-01-02T12:00:00Z"),
            _ts("2024-01-04T10:00:00Z"),
            self._SESSION,
            frozenset({date(2024, 1, 3)}),
        )
        weekend = auto_download._session_trading_minutes_between(
            _ts("2024-01-05T12:00:00Z"), _ts("2024-01-08T10:00:00Z"), self._SESSION
        )

        assert weekday == 840.0
        assert holiday == 360.0
        assert weekend == 360.0

    def test_expected_trading_bars_distinguishes_session_and_plain_grid(self) -> None:
        start = _ts("2024-01-02T09:00:00Z")
        end = _ts("2024-01-04T10:00:00Z")
        holidays = frozenset({date(2024, 1, 3)})

        assert auto_download._expected_trading_bars(start, end, 60.0, self._SESSION) == 18
        assert (
            auto_download._expected_trading_bars(start, end, 60.0, self._SESSION, holidays)
            == 10
        )
        assert auto_download._expected_trading_bars(start, end, 60.0) == 50
        assert auto_download._expected_trading_bars(start, end, 60.0, None, holidays) == 26

    def test_wall_clock_trading_minutes_subtracts_weekend_and_holiday(self) -> None:
        weekday = session_model.wall_clock_trading_minutes_between(
            _ts("2024-01-02T12:00:00Z"), _ts("2024-01-04T10:00:00Z")
        )
        holiday = session_model.wall_clock_trading_minutes_between(
            _ts("2024-01-02T12:00:00Z"),
            _ts("2024-01-04T10:00:00Z"),
            frozenset({date(2024, 1, 3)}),
        )
        weekend = session_model.wall_clock_trading_minutes_between(
            _ts("2024-01-05T12:00:00Z"), _ts("2024-01-08T10:00:00Z")
        )

        assert weekday == 2760.0
        assert holiday == 1320.0
        assert weekend == 1320.0


class TestGapClassification:
    def test_weekend_holiday_overnight_and_no_session_classifications(self) -> None:
        assert validate._gap_classification(
            _ts("2024-01-05T22:00:00Z"), _ts("2024-01-08T00:00:00Z"), "forex", "1h"
        ) == "weekend"
        assert validate._gap_classification(
            _ts("2024-07-03T16:00:00Z"),
            _ts("2024-07-05T09:30:00Z"),
            "equity",
            "1h",
            session={"start": "09:30", "end": "16:00"},
        ) == "holiday"
        assert validate._gap_classification(
            _ts("2024-07-03T16:00:00Z"), _ts("2024-07-05T09:30:00Z"), "forex", "1h"
        ) == "data"
        assert validate._gap_classification(
            _ts("2024-01-09T16:00:00Z"), _ts("2024-01-10T09:30:00Z"), "forex", "1h"
        ) == "data"

    def test_overnight_session_crossing_midnight(self) -> None:
        session = {"start": "18:00", "end": "17:00"}
        assert validate._session_window(session) == (1080, 2460)
        assert validate._gap_classification(
            _ts("2024-01-09T20:00:00Z"),
            _ts("2024-01-10T02:00:00Z"),
            "futures",
            "1h",
            session=session,
        ) == "session"
        assert validate._gap_classification(
            _ts("2024-01-09T17:00:00Z"),
            _ts("2024-01-09T18:00:00Z"),
            "futures",
            "1h",
            session=session,
        ) == "overnight"
        with pytest.raises(ValueError, match="session end must be after session start"):
            auto_download._explicit_session_window(session, None, None)

    @pytest.mark.parametrize(
        "session",
        ["25:00-16:00", "9-17", {"start": "09:30", "end": "later"}],
    )
    def test_malformed_session_is_reported_and_classifies_like_absent(
        self, session: object
    ) -> None:
        validate.reset_malformed_session_warnings()
        start = _ts("2026-09-08T15:00:00Z")
        end = _ts("2026-09-08T15:30:00Z")
        observed = (13 * 60 + 30, 20 * 60)

        absent = validate._gap_classification(
            start, end, "equity", "1m", observed_session=observed
        )
        malformed = validate._gap_classification(
            start,
            end,
            "equity",
            "1m",
            session=session,
            observed_session=observed,
        )

        assert validate._session_window(session) is validate.MALFORMED_SESSION
        assert absent == "session"
        assert malformed == absent


class TestSharedSessionModel:
    def test_resolve_session_window_returns_explicit_states(self) -> None:
        assert (
            session_model.resolve_session_window(None).status
            is session_model.SessionWindowStatus.ABSENT
        )
        malformed = session_model.resolve_session_window("25:00-16:00")
        assert malformed.status is session_model.SessionWindowStatus.MALFORMED
        assert malformed.window is None
        valid = session_model.resolve_session_window("18:00 to 17:00")
        assert valid.status is session_model.SessionWindowStatus.VALID
        assert valid.window == (1080, 2460)

    def test_resolve_explicit_session_window_returns_explicit_states(self) -> None:
        assert (
            session_model.resolve_explicit_session_window(None, None, None).status
            is session_model.SessionWindowStatus.ABSENT
        )
        # The downloader policy does not accept the validator's string form.
        assert (
            session_model.resolve_explicit_session_window("09:30-16:00", None, None).status
            is session_model.SessionWindowStatus.ABSENT
        )
        malformed = session_model.resolve_explicit_session_window(
            {"start": "18:00", "end": "17:00"}, None, None
        )
        assert malformed.status is session_model.SessionWindowStatus.MALFORMED
        assert malformed.reason is session_model.SessionWindowReason.END_NOT_AFTER_START
        valid = session_model.resolve_explicit_session_window(
            {"start": "09:30", "end": "16:00"}, None, None
        )
        assert valid.status is session_model.SessionWindowStatus.VALID
        assert valid.window == (570, 960)

    def test_parse_session_clock_never_raises(self) -> None:
        assert session_model.parse_session_clock("25:00") is None
        assert session_model.parse_session_clock("9-17") is None
        assert session_model.parse_session_clock("") is None
        assert session_model.parse_session_clock("24:00") == 1440
        assert session_model.parse_session_clock("09:30") == 570

    def test_blank_and_invalid_clocks_report_distinct_reasons(self) -> None:
        # Both resolvers must agree on the reason, so a config's diagnostic
        # does not depend on which tool read it (PR #670 review).
        blank = session_model.resolve_session_window({"start": "", "end": "16:00"})
        assert blank.status is session_model.SessionWindowStatus.MALFORMED
        assert blank.reason is session_model.SessionWindowReason.EMPTY_CLOCK

        invalid = session_model.resolve_session_window({"start": "25:00", "end": "16:00"})
        assert invalid.status is session_model.SessionWindowStatus.MALFORMED
        assert invalid.reason is session_model.SessionWindowReason.INVALID_CLOCK
        assert invalid.detail == "25:00"

    def test_nyse_holidays_delegate_to_market_calendar(self) -> None:
        holidays = session_model.nyse_holidays(2024)
        # The downloader consumes these by date membership, so the element
        # type is load-bearing: an ISO string (the old return type) would
        # silently never match (PR #670 pre-mortem).
        assert all(type(day) is date for day in holidays)
        assert date(2024, 7, 4) in holidays
        assert date(2024, 7, 6) not in holidays


class TestDownloaderDayGridInvariant:
    """``session_trading_minutes_between``/``expected_trading_bars`` walk one
    calendar day at a time, so a window from the validator's overnight
    convention (``end > 1440``) would silently count next-day minutes as
    same-day session time. The two conventions must not meet silently
    (PR #670 pre-mortem): anything that is not a same-day day-grid window is
    refused loudly.
    """

    @pytest.mark.parametrize(
        "window",
        [
            (1080, 2460),  # the validator's 18:00->17:00 overnight wrap
            (960, 540),  # end not after start
            (-30, 600),  # negative start
            (0, 1441),  # end past midnight
        ],
    )
    def test_grid_math_rejects_non_day_grid_windows(
        self, window: tuple[int, int]
    ) -> None:
        start = _ts("2024-01-09T20:00:00Z")
        end = _ts("2024-01-10T02:00:00Z")

        with pytest.raises(session_model.SessionGridWindowError, match="day-grid"):
            session_model.session_trading_minutes_between(start, end, window)
        with pytest.raises(session_model.SessionGridWindowError, match="day-grid"):
            session_model.expected_trading_bars(start, end, 60.0, window)

    def test_full_day_window_remains_accepted(self) -> None:
        # (0, 1440) is the widest legal day-grid window and must keep working.
        minutes = session_model.session_trading_minutes_between(
            _ts("2024-01-09T00:00:00Z"), _ts("2024-01-09T23:59:00Z"), (0, 1440)
        )
        assert minutes == 1439.0

    def test_coverage_gate_fails_closed_on_non_day_grid_window(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # If an explicit window outside the downloader's day-grid convention
        # ever reaches the coverage gate (e.g. a future input policy accepts
        # the validator's overnight form), the segment must read as unknown
        # instead of aborting the caller's study with a traceback (PR #670
        # pre-mortem).
        stamps = list(pd.date_range("2024-01-02T09:00", periods=4, freq="1h", tz="UTC"))
        monkeypatch.setattr(
            auto_download, "_explicit_session_window", lambda *args: (1080, 2460)
        )
        monkeypatch.setattr(auto_download, "_expected_us_equity_holidays", lambda *a: frozenset())
        monkeypatch.setattr(auto_download, "_segment_dataset_entries", lambda *args: [])
        monkeypatch.setattr(auto_download, "_timestamps_in_entries", lambda *args: stamps)

        assert (
            auto_download.has_sufficient_segment_coverage(
                symbol="EURUSD",
                timeframe="1h",
                start="2024-01-02T09:00:00Z",
                end="2024-01-02T12:00:00Z",
            )
            is False
        )

    def test_coverage_gate_refuses_an_inverted_session(self) -> None:
        # No monkeypatching: the resolver itself refuses end <= start, so the
        # gate fails closed even if the day-grid guard were ever relaxed
        # (PR #670 pre-mortem).
        assert (
            auto_download.has_sufficient_segment_coverage(
                symbol="EURUSD",
                timeframe="1h",
                start="2024-01-02T09:00:00Z",
                end="2024-01-02T12:00:00Z",
                session={"start": "16:00", "end": "09:30"},
            )
            is False
        )

    def test_coverage_gate_resolves_the_downloader_alias_order(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # The optimizer forwards a stored session mapping straight into the
        # gate, so the gate must use the downloader's alias order, not the
        # validator's (PR #670 pre-mortem). A mapping with open !=
        # session_start and no start resolves to (570, 960) here.
        captured: dict[str, tuple[int, int] | None] = {}
        stamps = list(pd.date_range("2024-01-02T09:00", periods=4, freq="1h", tz="UTC"))

        def _capture(start, end, step, window=None, holidays=frozenset()):  # noqa: ANN001
            captured["window"] = window
            return 1

        monkeypatch.setattr(auto_download, "_expected_trading_bars", _capture)
        monkeypatch.setattr(auto_download, "_expected_us_equity_holidays", lambda *a: frozenset())
        monkeypatch.setattr(auto_download, "_segment_dataset_entries", lambda *args: [])
        monkeypatch.setattr(auto_download, "_timestamps_in_entries", lambda *args: stamps)

        auto_download.has_sufficient_segment_coverage(
            symbol="EURUSD",
            timeframe="1h",
            start="2024-01-02T09:00:00Z",
            end="2024-01-02T12:00:00Z",
            session={"open": "10:00", "session_start": "09:30", "end": "16:00"},
        )

        assert captured["window"] == (570, 960)

    def test_coverage_gate_logs_a_rejected_session(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        # The gate collapses the resolver's reason to a bool; the warning is
        # the only signal that a config typo, not missing data, refused the
        # segment (PR #670 pre-mortem).
        with caplog.at_level(logging.WARNING):
            assert (
                auto_download.has_sufficient_segment_coverage(
                    symbol="EURUSD",
                    timeframe="1h",
                    start="2024-01-02T09:00:00Z",
                    end="2024-01-02T12:00:00Z",
                    session={"start": "25:00", "end": "16:00"},
                )
                is False
            )
        assert "Session config rejected" in caplog.text

    def test_coverage_gate_refuses_a_session_of_one_bar(
        self, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # #679 option 1: a configured session no longer than one bar of the
        # data's step makes expected_trading_bars count ~one bar a day, so
        # density passes while real holes inside the window measure zero.
        # The gate must refuse the configuration, fail closed, with a clear
        # reason — not silently accept holey data.
        stamps = list(pd.date_range("2024-01-02T09:00", periods=4, freq="1h", tz="UTC"))
        monkeypatch.setattr(auto_download, "_segment_dataset_entries", lambda *args: [])
        monkeypatch.setattr(auto_download, "_timestamps_in_entries", lambda *args: stamps)
        with caplog.at_level(logging.WARNING):
            assert (
                auto_download.has_sufficient_segment_coverage(
                    symbol="EURUSD",
                    timeframe="1h",
                    start="2024-01-02T09:00:00Z",
                    end="2024-01-02T12:00:00Z",
                    session={"start": "09:30", "end": "10:30"},  # one 60m bar
                )
                is False
            )
        assert "holds only one 1h bar" in caplog.text

    def test_coverage_gate_refuses_a_session_of_one_bar_15m(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # The same refusal on a finer step: 15 minutes is one 15m bar, not
        # two, so the window cannot prove coverage.
        stamps = list(
            pd.date_range("2024-01-02T09:00", periods=16, freq="15min", tz="UTC")
        )
        monkeypatch.setattr(auto_download, "_segment_dataset_entries", lambda *args: [])
        monkeypatch.setattr(auto_download, "_timestamps_in_entries", lambda *args: stamps)
        assert (
            auto_download.has_sufficient_segment_coverage(
                symbol="EURUSD",
                timeframe="15m",
                start="2024-01-02T09:00:00Z",
                end="2024-01-02T12:00:00Z",
                session={"start": "09:30", "end": "09:45"},  # one 15m bar
            )
            is False
        )

    @pytest.mark.parametrize(("days_missing", "accepted"), [(0, True), (3, False)])
    def test_coverage_gate_accepts_a_us_session_of_two_4h_bars(
        self, monkeypatch: pytest.MonkeyPatch, days_missing: int, accepted: bool
    ) -> None:
        # 09:30-16:00 is shorter than two 4h steps but holds two bars a day,
        # so a hole of several days still shows. The year keeps the density
        # above its limit: only the width of the hole can refuse it.
        days = pd.bdate_range("2024-01-02", "2024-12-20", tz="UTC")
        days = days[:100].append(days[100 + days_missing :])
        stamps = [d + pd.Timedelta(minutes=m) for d in days for m in (570, 810)]
        monkeypatch.setattr(auto_download, "_expected_us_equity_holidays", lambda *a: frozenset())
        monkeypatch.setattr(auto_download, "_segment_dataset_entries", lambda *args: [])
        monkeypatch.setattr(auto_download, "_timestamps_in_entries", lambda *args: stamps)
        assert (
            auto_download.has_sufficient_segment_coverage(
                symbol="AAPL",
                timeframe="4h",
                start="2024-01-02T00:00:00Z",
                end="2024-12-20T23:00:00Z",
                session={"start": "09:30", "end": "16:00"},
            )
            is accepted
        )

    def test_coverage_gate_accepts_a_session_of_exactly_two_bars(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # The gate must not refuse a window of exactly two bars, and the
        # resolved window must reach the bar math unchanged.
        captured: dict[str, tuple[int, int] | None] = {}
        stamps = list(pd.date_range("2024-01-02T09:00", periods=4, freq="1h", tz="UTC"))

        def _capture(start, end, step, window=None, holidays=frozenset()):  # noqa: ANN001
            captured["window"] = window
            return 1

        monkeypatch.setattr(auto_download, "_expected_trading_bars", _capture)
        monkeypatch.setattr(auto_download, "_expected_us_equity_holidays", lambda *a: frozenset())
        monkeypatch.setattr(auto_download, "_segment_dataset_entries", lambda *args: [])
        monkeypatch.setattr(auto_download, "_timestamps_in_entries", lambda *args: stamps)

        assert (
            auto_download.has_sufficient_segment_coverage(
                symbol="EURUSD",
                timeframe="1h",
                start="2024-01-02T09:00:00Z",
                end="2024-01-02T12:00:00Z",
                session={"start": "09:30", "end": "11:30"},  # exactly 2 x 60m
            )
            is True
        )
        assert captured["window"] == (570, 690)


class TestUnexpectedResolutionStatusFailsClosed:
    """A resolution status the current callers cannot know (a future fourth
    ``SessionWindowStatus``, or ``VALID`` without a window) must fail closed
    on both sides: the downloader raises, and the validator reports malformed
    rather than returning a window. The branches were made explicit in
    f87f45f1; these tests pin them so the asymmetry stays a documented policy
    (PR #670 pre-mortem).
    """

    @pytest.mark.parametrize(
        "resolution_factory",
        [_foreign_status_resolution, _valid_without_window_resolution],
        ids=["foreign-status", "valid-without-window"],
    )
    def test_downloader_raises_and_validator_reports_malformed(
        self,
        resolution_factory: Callable[[], session_model.SessionWindowResolution],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        resolution = resolution_factory()
        monkeypatch.setattr(
            session_model,
            "resolve_session_window",
            lambda value: resolution,
        )
        monkeypatch.setattr(
            session_model,
            "resolve_explicit_session_window",
            lambda *args: resolution,
        )

        assert validate._session_window("09:30-16:00") is validate.MALFORMED_SESSION
        with pytest.raises(ValueError, match="unexpected session resolution status"):
            auto_download._explicit_session_window(
                {"start": "09:30", "end": "16:00"}, None, None
            )


class TestCharacterizationBoundaries:
    """Boundaries the mutation run found unpinned on PR #670 (each assertion is
    main's behaviour; a moved comparison or precedence fails one of them)."""

    def test_downloader_refuses_equal_clocks(self) -> None:
        with pytest.raises(ValueError, match="session end must be after session start"):
            auto_download._explicit_session_window(None, "09:30", "09:30")

    def test_edge_aware_window_two_steps_wide_is_too_narrow(self) -> None:
        stamps = [
            pd.Timestamp(f"2024-01-0{day} {clock}")
            for day in (2, 3)
            for clock in ("09:00", "09:30")
        ]
        assert session_model.observed_session_window_edge_aware(stamps, 30.0) is None

    def test_dash_separator_wins_over_to(self) -> None:
        # Split on "-": "09:30 to 16:00" is not a clock, so the session is
        # malformed. Splitting on " to " first would accept "16:00-05:00".
        resolution = session_model.resolve_session_window("09:30 to 16:00-05:00")
        assert resolution.status is session_model.SessionWindowStatus.MALFORMED
        assert validate._session_window("09:30 to 16:00-05:00") is (
            validate.MALFORMED_SESSION
        )

    def test_daily_bars_skip_weekends_without_a_session(self) -> None:
        friday, monday = pd.Timestamp("2024-01-05"), pd.Timestamp("2024-01-08")
        assert session_model.expected_trading_bars(friday, monday, 1440.0) == 2

    def test_weekly_bars_count_every_instant_without_a_session(self) -> None:
        saturday = pd.Timestamp("2024-01-06")
        end = saturday + pd.Timedelta(weeks=2)
        assert session_model.expected_trading_bars(saturday, end, 10080.0) == 3

    def test_median_of_days_needs_only_two_stamps(self) -> None:
        stamps = [pd.Timestamp("2024-01-02 09:00"), pd.Timestamp("2024-01-02 10:00")]
        assert session_model.observed_session_window_median_of_days(stamps, 60.0) == (
            540,
            660,
        )
