"""Differential tests for ``_find_gaps_inside_file``.

The function was rewritten from per-value ``pd.Timestamp`` objects to a
vectorised unique/sort/diff pipeline. Its output must stay bit-identical:
every ``InternalGap`` field (including ``start_ts``/``end_ts`` sub-second
digits) and the gap ordering, including the stable order of equal-length
gaps. ``_find_gaps_inside_file_reference`` below is a frozen copy of the
pre-change implementation; every seeded file must produce the same result
(or the same exception type) from both.
"""

from __future__ import annotations

import random
from pathlib import Path

import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from data_tools import auto_download
from data_tools.auto_download import InternalGap


def _find_gaps_inside_file_reference(
    path: Path, *, threshold_days: float = auto_download.INTERNAL_GAP_WARN_DAYS
) -> list[InternalGap]:
    """Frozen copy of the implementation before the vectorisation change."""
    try:
        parquet_file = pq.ParquetFile(path)
    except Exception as exc:
        import logging

        logging.getLogger("data_tools.auto_download").warning(
            "Could not inspect %s for internal gaps: %s", path, exc
        )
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
        parsed = pd.to_datetime(
            group.column(0).to_pandas(), utc=True, errors="coerce"
        ).dropna()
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

    return sorted(gaps, key=lambda gap: gap.gap_days, reverse=True)


def _outcome(fn, path: Path, threshold_days: float):
    """Run ``fn`` and normalise the outcome for comparison."""
    try:
        return ("ok", fn(path, threshold_days=threshold_days))
    except Exception as exc:  # noqa: BLE001 - comparing exception identity is the point
        return ("err", type(exc).__name__)


def _assert_same(path: Path, threshold_days: float = 1.0) -> None:
    expected = _outcome(_find_gaps_inside_file_reference, path, threshold_days)
    actual = _outcome(auto_download._find_gaps_inside_file, path, threshold_days)
    assert actual == expected, f"divergence on {path} (threshold={threshold_days})"


def _write_pandas(path: Path, values, *, column: str = "timestamp", **kwargs) -> None:
    frame = pd.DataFrame({column: values})
    frame.to_parquet(path, index=False, **kwargs)


def _write_table(path: Path, table: pa.Table, *, row_group_size: int | None = None) -> None:
    if row_group_size is None:
        pq.write_table(table, path)
    else:
        pq.write_table(table, path, row_group_size=row_group_size)


def _ts(values) -> pd.Series:
    return pd.Series(pd.to_datetime(values, utc=True))


class TestDifferential:
    def test_sorted_clean_series(self, tmp_path):
        path = tmp_path / "sorted.parquet"
        stamps = pd.date_range("2024-01-01", periods=50, freq="h", tz="UTC")
        _write_pandas(path, stamps)
        _assert_same(path)

    def test_unsorted_rows(self, tmp_path):
        path = tmp_path / "unsorted.parquet"
        stamps = list(pd.date_range("2024-01-01", periods=30, freq="h", tz="UTC"))
        rng = random.Random(11)
        rng.shuffle(stamps)
        _write_pandas(path, stamps)
        _assert_same(path)

    def test_duplicate_timestamps(self, tmp_path):
        path = tmp_path / "dupes.parquet"
        stamps = ["2024-01-01T00:00:00Z"] * 5 + ["2024-01-01T01:00:00Z"] * 3
        stamps += ["2024-01-05T00:00:00Z", "2024-01-05T01:00:00Z"]
        _write_pandas(path, _ts(stamps))
        _assert_same(path)

    def test_nat_and_unparseable_text(self, tmp_path):
        path = tmp_path / "nat_text.parquet"
        values = [
            "2024-01-01T00:00:00Z",
            "not-a-timestamp",
            None,
            "2024-01-01T01:00:00Z",
            "garbage!!",
            "2024-01-04T00:00:00Z",
            "2024-01-04T01:00:00Z",
        ]
        _write_pandas(path, values)
        _assert_same(path)

    def test_all_unparseable(self, tmp_path):
        path = tmp_path / "all_bad.parquet"
        _write_pandas(path, ["nope", "nah", "2024-13-99"])
        _assert_same(path)

    def test_naive_timestamps(self, tmp_path):
        path = tmp_path / "naive.parquet"
        naive = pd.date_range("2024-01-01", periods=10, freq="h")  # no tz
        frame = pd.DataFrame({"timestamp": naive, "close": 1.0})
        frame.to_parquet(path, index=False)
        _assert_same(path)

    def test_tz_aware_non_utc(self, tmp_path):
        path = tmp_path / "eastern.parquet"
        eastern = pd.date_range(
            "2024-01-01", periods=10, freq="h", tz="US/Eastern"
        )
        frame = pd.DataFrame({"timestamp": eastern, "close": 1.0})
        frame.to_parquet(path, index=False)
        _assert_same(path)

    def test_mixed_offset_strings(self, tmp_path):
        path = tmp_path / "offsets.parquet"
        values = [
            "2024-01-01T00:00:00+02:00",
            "2024-01-01T05:00:00Z",  # same instant as above -> duplicate
            "2024-01-01T10:00:00-05:00",
            "2024-01-06T00:00:00+09:00",
            "2024-01-06T01:00:00Z",
        ]
        _write_pandas(path, values)
        _assert_same(path)

    @pytest.mark.parametrize("unit", ["s", "ms", "us", "ns"])
    def test_arrow_timestamp_units(self, tmp_path, unit):
        path = tmp_path / f"unit_{unit}.parquet"
        base = pd.Timestamp("2024-01-01", tz="UTC")
        deltas = [0, 3600, 7200, 5 * 86400, 5 * 86400 + 3600]
        values = [base + pd.Timedelta(seconds=d) for d in deltas]
        arr = pa.array(
            [v.to_pydatetime() for v in values], type=pa.timestamp(unit, tz="UTC")
        )
        _write_table(path, pa.table({"timestamp": arr}))
        _assert_same(path)

    def test_string_timestamps(self, tmp_path):
        path = tmp_path / "strings.parquet"
        values = [
            "2024-01-01 00:00:00",
            "2024-01-01 01:00:00",
            "2024-01-03 12:30:00",
            "2024-01-03 13:00:00",
        ]
        _write_pandas(path, pd.Series(values, dtype="string"))
        _assert_same(path)

    def test_integer_timestamps(self, tmp_path):
        path = tmp_path / "ints.parquet"
        _write_pandas(path, pd.Series([1_700_000_000, 1_700_000_060, 1_700_400_000]))
        _assert_same(path)

    def test_uppercase_column_name(self, tmp_path):
        path = tmp_path / "upper.parquet"
        _write_pandas(path, _ts(["2024-01-01", "2024-01-02", "2024-01-06"]), column="TIMESTAMP")
        _assert_same(path)

    def test_mixed_case_column_name(self, tmp_path):
        path = tmp_path / "mixed.parquet"
        _write_pandas(
            path,
            _ts(["2024-01-01", "2024-01-02", "2024-01-06"]),
            column="TimeStamp",
        )
        _assert_same(path)

    def test_one_row(self, tmp_path):
        path = tmp_path / "one.parquet"
        _write_pandas(path, _ts(["2024-01-01"]))
        _assert_same(path)

    def test_two_identical_rows(self, tmp_path):
        path = tmp_path / "two_same.parquet"
        _write_pandas(path, _ts(["2024-01-01", "2024-01-01"]))
        _assert_same(path)

    def test_zero_rows(self, tmp_path):
        path = tmp_path / "zero.parquet"
        empty = pd.DataFrame(
            {"timestamp": pd.Series(dtype="datetime64[ns, UTC]"), "close": []}
        )
        empty.to_parquet(path, index=False)
        _assert_same(path)

    def test_several_row_groups(self, tmp_path):
        path = tmp_path / "groups.parquet"
        stamps = pd.date_range("2024-01-01", periods=97, freq="h", tz="UTC")
        _write_pandas(path, stamps)
        # rewrite with explicit row groups via pyarrow
        table = pa.Table.from_pandas(
            pd.DataFrame({"timestamp": stamps, "close": 1.0}), preserve_index=False
        )
        pq.write_table(table, path, row_group_size=10)
        _assert_same(path)

    def test_row_group_with_only_nulls(self, tmp_path):
        path = tmp_path / "null_group.parquet"
        g1 = pa.table(
            {
                "timestamp": pa.array(
                    [pd.Timestamp("2024-01-01", tz="UTC").to_pydatetime()],
                    type=pa.timestamp("us", tz="UTC"),
                )
            }
        )
        g2 = pa.table({"timestamp": pa.array([None, None], type=pa.timestamp("us", tz="UTC"))})
        g3 = pa.table(
            {
                "timestamp": pa.array(
                    [
                        pd.Timestamp("2024-01-01T01:00", tz="UTC").to_pydatetime(),
                        pd.Timestamp("2024-01-06", tz="UTC").to_pydatetime(),
                    ],
                    type=pa.timestamp("us", tz="UTC"),
                )
            }
        )
        writer = pq.ParquetWriter(path, pa.schema([("timestamp", pa.timestamp("us", tz="UTC"))]))
        for group in (g1, g2, g3):
            writer.write_table(group)
        writer.close()
        _assert_same(path)

    def test_gaps_of_equal_length_keep_time_order(self, tmp_path):
        """Two holes of identical length: stable sort keeps file order."""
        path = tmp_path / "equal_gaps.parquet"
        # Holes of exactly equal length (4d23h each) must keep time order:
        # the final sort is stable, so equal gap_days stay in scan order.
        stamps = [
            "2024-01-01T00:00:00Z",
            "2024-01-01T01:00:00Z",
            "2024-01-05T00:00:00Z",
            "2024-01-05T01:00:00Z",
            "2024-01-10T00:00:00Z",
            "2024-01-10T01:00:00Z",
            "2024-01-15T00:00:00Z",
            "2024-01-15T01:00:00Z",
        ]
        _write_pandas(path, _ts(stamps))
        _assert_same(path)
        expected = _find_gaps_inside_file_reference(path, threshold_days=1.0)
        # Three holes: 3d23h, then two of exactly 4d23h. The equal pair must
        # keep scan (time) order after the stable largest-first sort.
        assert len(expected) == 3
        assert expected[0].gap_days == expected[1].gap_days
        assert expected[0].start_ts < expected[1].start_ts
        assert expected[2].gap_days < expected[0].gap_days

    def test_gap_exactly_at_threshold_is_not_reported(self, tmp_path):
        path = tmp_path / "threshold.parquet"
        stamps = _ts(["2024-01-01T00:00:00Z", "2024-01-02T00:00:00Z", "2024-01-02T01:00:00Z"])
        _write_pandas(path, stamps)
        # exactly 1.0 day hole with threshold 1.0 -> `>` excludes it
        _assert_same(path, threshold_days=1.0)
        assert auto_download._find_gaps_inside_file(
            path, threshold_days=1.0
        ) == _find_gaps_inside_file_reference(path, threshold_days=1.0)
        # just below threshold -> reported
        _assert_same(path, threshold_days=0.5)
        assert auto_download._find_gaps_inside_file(path, threshold_days=0.5)

    def test_subsecond_gaps_and_iso_digits(self, tmp_path):
        path = tmp_path / "subsec.parquet"
        stamps = [
            "2024-01-01T00:00:00.123456789Z",
            "2024-01-01T00:00:01.123456789Z",
            "2024-01-04T00:00:00.000000001Z",
            "2024-01-04T00:00:01.000000001Z",
        ]
        table = pa.table(
            {
                "timestamp": pa.array(
                    [pd.Timestamp(s) for s in stamps],
                    type=pa.timestamp("ns", tz="UTC"),
                )
            }
        )
        _write_table(path, table)
        _assert_same(path)

    def test_float_threshold(self, tmp_path):
        path = tmp_path / "float_thr.parquet"
        _write_pandas(
            path,
            _ts(
                [
                    "2024-01-01T00:00:00Z",
                    "2024-01-01T12:00:00Z",
                    "2024-01-08T00:00:00Z",
                    "2024-01-08T12:00:00Z",
                ]
            ),
        )
        _assert_same(path, threshold_days=2.5)
        _assert_same(path, threshold_days=6.9)

    def test_missing_timestamp_column(self, tmp_path):
        path = tmp_path / "no_ts.parquet"
        _write_pandas(path, pd.Series([1, 2, 3]), column="close")
        _assert_same(path)

    def test_no_timestamp_variant(self, tmp_path):
        path = tmp_path / "notparquet.parquet"
        path.write_bytes(b"this is not a parquet file")
        _assert_same(path)

    def test_truncated_file(self, tmp_path):
        path = tmp_path / "trunc.parquet"
        stamps = pd.date_range("2024-01-01", periods=200, freq="min", tz="UTC")
        frame = pd.DataFrame({"timestamp": stamps, "close": 1.0})
        frame.to_parquet(path, index=False)
        raw = path.read_bytes()
        for keep in (len(raw) // 2, len(raw) - 8, 64):
            trunc = tmp_path / f"trunc_{keep}.parquet"
            trunc.write_bytes(raw[:keep])
            _assert_same(trunc)

    def test_corrupt_middle_row_group(self, tmp_path):
        """Flip bytes inside a row group: open may succeed, read must match."""
        path = tmp_path / "corrupt.parquet"
        stamps = pd.date_range("2024-01-01", periods=500, freq="min", tz="UTC")
        table = pa.Table.from_pandas(
            pd.DataFrame({"timestamp": stamps, "close": 1.0}), preserve_index=False
        )
        pq.write_table(table, path, row_group_size=100)
        raw = bytearray(path.read_bytes())
        for pos in (len(raw) // 3, len(raw) // 2, len(raw) - 100):
            raw[pos] ^= 0xFF
        bad = tmp_path / "corrupt_mid.parquet"
        bad.write_bytes(bytes(raw))
        _assert_same(bad)

    def test_seeded_random_fuzz(self, tmp_path):
        """Random mixes of valid/invalid/duplicate stamps across row groups."""
        rng = random.Random(20261227)
        for case in range(6):
            path = tmp_path / f"fuzz_{case}.parquet"
            base = pd.Timestamp("2023-06-01", tz="UTC")
            values = []
            for _ in range(rng.randint(0, 60)):
                roll = rng.random()
                if roll < 0.08:
                    values.append(None)
                elif roll < 0.14:
                    values.append("bogus")
                elif roll < 0.2:
                    values.append(rng.choice(values) if values else base)
                else:
                    values.append(
                        (base + pd.Timedelta(seconds=rng.randint(0, 10**7))).isoformat()
                    )
            if values:
                _write_pandas(path, pd.Series(values, dtype=object))
            else:
                _write_pandas(path, pd.Series([], dtype=object))
            threshold = rng.choice([0.5, 1.0, 1.0, 2.0, 3.5])
            _assert_same(path, threshold_days=threshold)
