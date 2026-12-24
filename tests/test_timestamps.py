"""The platform's timestamp convention: a naive timestamp already is UTC."""

from __future__ import annotations

import pandas as pd

from shared.timestamps import as_utc_timestamp


def test_a_naive_timestamp_is_read_as_utc_not_shifted() -> None:
    assert as_utc_timestamp("2024-01-01 10:00:00") == pd.Timestamp("2024-01-01 10:00:00", tz="UTC")


def test_an_aware_timestamp_keeps_its_instant() -> None:
    converted = as_utc_timestamp("2024-01-01T05:00:00-05:00")
    assert converted == pd.Timestamp("2024-01-01 10:00:00", tz="UTC")
    assert str(converted.tz) == "UTC"
