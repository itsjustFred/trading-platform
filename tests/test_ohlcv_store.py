"""Tests for ``shared.ohlcv_store`` — the single OHLCV layout owner (#471)."""

from __future__ import annotations

from pathlib import Path

import pandas as pd
import pytest

from shared import ohlcv_store
from shared.constants import STORE_TIMEFRAMES
from shared.ohlcv_store import DatasetEntry


def _frame(
    *,
    periods: int = 4,
    start: str = "2024-01-01",
    freq: str = "h",
    prefix: str = "",
    volume: bool = True,
) -> pd.DataFrame:
    index = pd.date_range(start, periods=periods, freq=freq, tz="UTC")
    data: dict[str, object] = {
        "timestamp": index,
        f"{prefix}open": [float(i) for i in range(periods)],
        f"{prefix}high": [float(i) + 0.5 for i in range(periods)],
        f"{prefix}low": [float(i) - 0.5 for i in range(periods)],
        f"{prefix}close": [float(i) + 0.25 for i in range(periods)],
    }
    if volume:
        data[f"{prefix}volume"] = [100.0] * periods
    return pd.DataFrame(data)


_FRAME_KEYS = {"periods", "start", "freq", "prefix", "volume"}


def _write(
    data_root: Path,
    source: str = "testsrc",
    symbol: str = "TEST",
    timeframe: str = "1h",
    **kwargs,
) -> Path:
    frame_kwargs = {key: kwargs.pop(key) for key in list(kwargs) if key in _FRAME_KEYS}
    kwargs.setdefault("asset_class", "equity")
    return ohlcv_store.write_frame(
        data_root, source, symbol, timeframe, _frame(**frame_kwargs), **kwargs
    )


class TestTimeframeMapping:
    @pytest.mark.parametrize(
        ("platform", "token"),
        [
            ("tick", "TICK"),
            ("s1", "S1"),
            ("1m", "M1"),
            ("5m", "M5"),
            ("15m", "M15"),
            ("30m", "M30"),
            ("1h", "H1"),
            ("4h", "H4"),
            ("1d", "D1"),
            ("1w", "W1"),
            ("mn1", "MN1"),
        ],
    )
    def test_round_trip(self, platform: str, token: str) -> None:
        assert ohlcv_store.tf_token(platform) == token
        assert ohlcv_store.platform_timeframe(token) == platform

    @pytest.mark.parametrize(
        ("alias", "expected"),
        [
            ("m1", "M1"),
            ("h1", "H1"),
            ("d1", "D1"),
            ("M1", "M1"),
            (" 1H ", "H1"),
            ("monthly", "MN1"),
            ("mn1", "MN1"),
        ],
    )
    def test_aliases_accepted(self, alias: str, expected: str) -> None:
        assert ohlcv_store.tf_token(alias) == expected

    @pytest.mark.parametrize("bad", ["", "2h", "bogus", None])
    def test_unknown_raises(self, bad) -> None:
        with pytest.raises(ValueError):
            ohlcv_store.tf_token(bad)  # type: ignore[arg-type]
        with pytest.raises(ValueError):
            ohlcv_store.platform_timeframe(str(bad))

    def test_every_store_timeframe_round_trips(self) -> None:
        """A store timeframe added without a ``tf_token`` case fails here at
        test time rather than mid-publish (#489 pre-mortem)."""
        for tf in STORE_TIMEFRAMES:
            assert (
                ohlcv_store.platform_timeframe(ohlcv_store.tf_token(tf)) == tf
            )


class TestPaths:
    def test_data_path_layout(self, tmp_path: Path) -> None:
        path = ohlcv_store.data_path(tmp_path, "Dukascopy", "EURUSD", "1h")
        assert path == tmp_path / "ohlcv" / "dukascopy" / "EURUSD" / "EURUSD_H1.parquet"

    def test_segment_suffix(self, tmp_path: Path) -> None:
        path = ohlcv_store.data_path(
            tmp_path, "dukascopy", "EURUSD", "tick", segment="2024_01"
        )
        assert path.name == "EURUSD_TICK_2024_01.parquet"

    def test_store_helpers(self, tmp_path: Path) -> None:
        assert ohlcv_store.store_root(tmp_path) == tmp_path / "ohlcv"
        assert ohlcv_store.source_dir(tmp_path, "YFINANCE") == tmp_path / "ohlcv" / "yfinance"
        assert ohlcv_store.manifest_path(tmp_path, "yfinance") == (
            tmp_path / "ohlcv" / "yfinance" / "manifest.json"
        )

    @pytest.mark.parametrize(
        "kwargs",
        [
            {"source": "a/b"},
            {"symbol": ".."},
            {"timeframe": "bogus"},
        ],
    )
    def test_unsafe_components_rejected(self, tmp_path: Path, kwargs: dict) -> None:
        args = {"source": "src", "symbol": "SYM", "timeframe": "1h"}
        args.update(kwargs)
        with pytest.raises(ValueError):
            ohlcv_store.data_path(tmp_path, **args)  # type: ignore[arg-type]

    def test_source_name_normalizes_and_validates(self) -> None:
        """The public twin applies the same _safe_component rules as every
        store path (#546 mutation survivor)."""
        assert ohlcv_store.source_name("Dukascopy") == "dukascopy"
        for bad in ("a/b", "..", "", "  "):
            with pytest.raises(ValueError):
                ohlcv_store.source_name(bad)


class TestManifest:
    def test_write_then_read_roundtrip(self, tmp_path: Path) -> None:
        _write(tmp_path)
        manifest = ohlcv_store.read_manifest(tmp_path, "testsrc")
        assert manifest["TEST"]["asset_class"] == "equity"
        assert manifest["TEST"]["files"]["TEST_H1.parquet"]["rows"] == 4

    def test_missing_manifest_is_empty_dict(self, tmp_path: Path) -> None:
        assert ohlcv_store.read_manifest(tmp_path, "nope") == {}

    def test_corrupt_manifest_fails_loudly(self, tmp_path: Path) -> None:
        """A present-but-corrupt manifest must not read as an empty store:
        every declared dataset would silently vanish and backtests would run
        on missing data."""
        path = ohlcv_store.manifest_path(tmp_path, "testsrc")
        path.parent.mkdir(parents=True)
        path.write_text("{not json", encoding="utf-8")
        with pytest.raises(ValueError, match="manifest"):
            ohlcv_store.read_manifest(tmp_path, "testsrc")
        with pytest.raises(ValueError, match="manifest"):
            ohlcv_store.find_dataset(tmp_path, "TEST", "1h")

    def test_non_object_manifest_fails_loudly(self, tmp_path: Path) -> None:
        path = ohlcv_store.manifest_path(tmp_path, "testsrc")
        path.parent.mkdir(parents=True)
        path.write_text("[1, 2, 3]", encoding="utf-8")
        with pytest.raises(ValueError, match="manifest"):
            ohlcv_store.read_manifest(tmp_path, "testsrc")

    def test_extra_keys_tolerated(self, tmp_path: Path) -> None:
        path = ohlcv_store.write_manifest(
            tmp_path,
            "dukascopy",
            {
                "EURUSD": {
                    "dukascopy_symbol": "EURUSD",
                    "decimal_factor": 5,
                    "surprise": {"nested": True},
                    "files": {"EURUSD_H1.parquet": {"rows": 1}},
                }
            },
        )
        assert path.name == "manifest.json"
        manifest = ohlcv_store.read_manifest(tmp_path, "dukascopy")
        assert manifest["EURUSD"]["dukascopy_symbol"] == "EURUSD"
        assert manifest["EURUSD"]["decimal_factor"] == 5

    def test_source_symbol_fallbacks(self, tmp_path: Path) -> None:
        ohlcv_store.write_manifest(
            tmp_path,
            "dukascopy",
            {
                "EURUSD": {
                    "asset_class": "forex",
                    "dukascopy_symbol": "EURUSD.id",
                    "files": {"EURUSD_H1.parquet": {"rows": 1}},
                },
                "GBPUSD": {
                    "asset_class": "forex",
                    "files": {"GBPUSD_H1.parquet": {"rows": 1}},
                },
            },
        )
        entries = {
            entry.symbol: entry
            for entry in ohlcv_store._dataset_entries_for_source(tmp_path, "dukascopy")
        }
        assert entries["EURUSD"].source_symbol == "EURUSD.id"
        assert entries["GBPUSD"].source_symbol == "GBPUSD"

    def test_asset_class_fallback_table(self, tmp_path: Path) -> None:
        """A manifest without asset_class resolves via the dukascopy defaults."""
        ohlcv_store.write_manifest(
            tmp_path,
            "dukascopy",
            {
                "EURUSD": {"files": {"EURUSD_H1.parquet": {"rows": 1}}},
                "XAUUSD": {"files": {"XAUUSD_H1.parquet": {"rows": 1}}},
                "NAS100": {"files": {"NAS100_H1.parquet": {"rows": 1}}},
                "BRENT": {"files": {"BRENT_H1.parquet": {"rows": 1}}},
                "WEIRDSYM": {"files": {"WEIRDSYM_H1.parquet": {"rows": 1}}},
            },
        )
        classes = {
            entry.symbol: entry.asset_class
            for entry in ohlcv_store._dataset_entries_for_source(tmp_path, "dukascopy")
        }
        assert classes == {
            "EURUSD": "forex",
            "XAUUSD": "metals",
            "NAS100": "indices",
            "BRENT": "energy",
            "WEIRDSYM": "",
        }

    def test_validate_clean_manifest(self, tmp_path: Path) -> None:
        _write(tmp_path)
        assert ohlcv_store.validate_manifest(tmp_path, "testsrc") == []

    def test_validate_missing_manifest(self, tmp_path: Path) -> None:
        problems = ohlcv_store.validate_manifest(tmp_path, "testsrc")
        assert problems == ["testsrc: manifest.json missing"]

    def test_validate_missing_file_and_bad_rows(self, tmp_path: Path) -> None:
        _write(tmp_path)
        manifest = ohlcv_store.read_manifest(tmp_path, "testsrc")
        manifest["TEST"]["files"]["TEST_H1.parquet"]["rows"] = 999
        manifest["TEST"]["files"]["TEST_D1.parquet"] = {
            "rows": 1,
            "first": "2024-01-01 00:00:00+00:00",
            "last": "2024-01-01 00:00:00+00:00",
        }
        ohlcv_store.write_manifest(tmp_path, "testsrc", manifest)
        problems = ohlcv_store.validate_manifest(tmp_path, "testsrc")
        assert any("rows mismatch" in problem for problem in problems)
        assert any("declared file missing" in problem for problem in problems)

    def test_validate_unknown_tf_token(self, tmp_path: Path) -> None:
        ohlcv_store.write_manifest(
            tmp_path,
            "testsrc",
            {"TEST": {"files": {"TEST_X9.parquet": {"rows": 1}}}},
        )
        problems = ohlcv_store.validate_manifest(tmp_path, "testsrc")
        assert any(
            "unparseable" in problem or "unknown TF token" in problem
            for problem in problems
        )


class TestWriteFrame:
    def test_normalize_ohlcv_frame_fills_canonical_columns_from_the_bid_side(
        self,
    ) -> None:
        """C-1: missing canonical values are filled per-value from the
        ``bid_`` counterpart (existing values win), and the input frame is
        never modified in place."""
        frame = pd.DataFrame(
            {
                "timestamp": pd.to_datetime(["2024-01-01T00:00Z"], utc=True),
                "close": [float("nan")],
                "bid_close": [100.0],
                "bid_open": [99.0],
            }
        )
        original = frame.copy()

        normalized = ohlcv_store.normalize_ohlcv_frame(frame)

        assert normalized["close"].iloc[0] == 100.0
        assert normalized["open"].iloc[0] == 99.0
        pd.testing.assert_frame_equal(frame, original)

    def test_dataset_bounds_prefers_the_manifest_over_segment_statistics(
        self, tmp_path: Path
    ) -> None:
        """Manifest ``first``/``last`` win when both are readable: the manifest
        is what every reader was told to trust for this dataset."""
        path = _write(tmp_path, periods=4, freq="D", start="2024-01-01")
        entry = ohlcv_store.entry_for_path(tmp_path, path)
        assert entry is not None
        manifest = ohlcv_store.read_manifest(tmp_path, "testsrc")
        symbol = next(iter(manifest))
        manifest[symbol]["files"][path.name]["first"] = "2020-01-01 00:00:00+00:00"
        manifest[symbol]["files"][path.name]["last"] = "2024-12-31 00:00:00+00:00"
        ohlcv_store.write_manifest(tmp_path, "testsrc", manifest)

        entry = ohlcv_store.entry_for_path(tmp_path, path)
        assert entry is not None
        bounds = ohlcv_store.dataset_bounds(entry)
        assert bounds == (
            pd.Timestamp("2020-01-01", tz="UTC"),
            pd.Timestamp("2024-12-31", tz="UTC"),
        )

    def test_writes_expected_path_and_manifest(self, tmp_path: Path) -> None:
        path = _write(tmp_path, source="dukascopy", symbol="EURUSD", timeframe="4h")
        assert path == (
            tmp_path / "ohlcv" / "dukascopy" / "EURUSD" / "EURUSD_H4.parquet"
        )
        assert path.is_file()
        manifest = ohlcv_store.read_manifest(tmp_path, "dukascopy")
        file_meta = manifest["EURUSD"]["files"]["EURUSD_H4.parquet"]
        assert file_meta["rows"] == 4
        assert file_meta["first"].startswith("2024-01-01")
        assert file_meta["last"].startswith("2024-01-01")

    def test_recomputed_stats_not_caller_supplied(self, tmp_path: Path) -> None:
        _write(tmp_path, periods=7)
        manifest = ohlcv_store.read_manifest(tmp_path, "testsrc")
        assert manifest["TEST"]["files"]["TEST_H1.parquet"]["rows"] == 7

    def test_atomic_write_leaves_no_temp_files(self, tmp_path: Path) -> None:
        _write(tmp_path)
        leftovers = list((tmp_path / "ohlcv").rglob("*.tmp*"))
        assert leftovers == []

    def test_manifest_written_after_data(self, tmp_path: Path) -> None:
        path = _write(tmp_path)
        # The data file exists and the manifest references exactly it.
        manifest = ohlcv_store.read_manifest(tmp_path, "testsrc")
        assert set(manifest["TEST"]["files"]) == {path.name}

    def test_rewrite_updates_manifest_entry(self, tmp_path: Path) -> None:
        _write(tmp_path, periods=4)
        _write(tmp_path, periods=6, start="2024-02-01")
        manifest = ohlcv_store.read_manifest(tmp_path, "testsrc")
        assert manifest["TEST"]["files"]["TEST_H1.parquet"]["rows"] == 6
        assert manifest["TEST"]["files"]["TEST_H1.parquet"]["first"].startswith(
            "2024-02-01"
        )

    def test_extra_meta_lands_on_symbol_entry(self, tmp_path: Path) -> None:
        ohlcv_store.write_frame(
            tmp_path,
            "dukascopy",
            "EURUSD",
            "1h",
            _frame(),
            asset_class="forex",
            extra_meta={"dukascopy_symbol": "EURUSD", "decimal_factor": 5},
        )
        manifest = ohlcv_store.read_manifest(tmp_path, "dukascopy")
        assert manifest["EURUSD"]["dukascopy_symbol"] == "EURUSD"
        assert manifest["EURUSD"]["decimal_factor"] == 5

    @pytest.mark.parametrize(
        "frame",
        [
            pd.DataFrame({"open": [1.0], "high": [1.0], "low": [1.0], "close": [1.0]}),
            _frame(periods=2).iloc[::-1].reset_index(drop=True),
            _frame(periods=3).assign(timestamp=lambda d: d["timestamp"].iloc[0]),
            _frame(periods=3).assign(close=[1.0, float("inf"), 3.0]),
            _frame(periods=3).assign(close=[1.0, float("-inf"), 3.0]),
            _frame(periods=3).assign(close=["1.0", "inf", "3.0"]),
            _frame(periods=3).assign(close=["1.0", "not-a-number", "3.0"]),
            _frame(periods=3).assign(volume=[1.0, float("inf"), 3.0]),
            _frame(periods=3, prefix="bid_").assign(
                ask_volume=[1.0, float("inf"), 3.0]
            ),
        ],
        ids=[
            "no-timestamp",
            "unsorted",
            "duplicate-timestamps",
            "inf-ohlc",
            "neg-inf-ohlc",
            "string-inf-ohlc",
            "non-numeric-ohlc",
            "inf-volume",
            "inf-ask-volume",
        ],
    )
    def test_invalid_frames_rejected(self, tmp_path: Path, frame: pd.DataFrame) -> None:
        with pytest.raises(ValueError):
            ohlcv_store.write_frame(
                tmp_path, "src", "SYM", "1h", frame, asset_class="equity"
            )

    def test_bid_only_frame_accepted(self, tmp_path: Path) -> None:
        path = ohlcv_store.write_frame(
            tmp_path, "src", "SYM", "1h", _frame(prefix="bid_"), asset_class="forex"
        )
        assert path.is_file()

    def test_nan_ohlc_accepted_as_missing_bar(self, tmp_path: Path) -> None:
        """NaN OHLC is the missing-bar convention: engines handle gapped
        and sparse data, so ``write_frame`` stores it — only non-numeric
        and ±inf values are rejected."""
        frame = _frame(periods=3)
        frame.loc[1, "close"] = float("nan")
        path = ohlcv_store.write_frame(
            tmp_path, "src", "SYM", "1h", frame, asset_class="equity"
        )
        assert path.is_file()

    def test_all_nan_auxiliary_side_accepted(self, tmp_path: Path) -> None:
        """An entirely-NaN ask side carries no two-sided information — the
        same convention as absent columns (``single_price``), not a data
        hole."""
        frame = _frame(prefix="bid_")
        for column in ("ask_open", "ask_high", "ask_low", "ask_close"):
            frame[column] = float("nan")
        path = ohlcv_store.write_frame(
            tmp_path, "src", "SYM", "1h", frame, asset_class="forex"
        )
        assert path.is_file()

    def test_symbol_is_stored_uppercased(self, tmp_path: Path) -> None:
        """Writers canonicalize the symbol key: ``spy`` and ``SPY`` are one
        dataset, not two manifest entries ``find_dataset`` could split a
        symbol's coverage across."""
        ohlcv_store.write_frame(
            tmp_path, "src", "spy", "1h", _frame(), asset_class="equity"
        )
        manifest = ohlcv_store.read_manifest(tmp_path, "src")
        assert set(manifest) == {"SPY"}
        assert ohlcv_store.data_path(tmp_path, "src", "SPY", "1h").is_file()
        entries = ohlcv_store.list_datasets(tmp_path, symbol="spy")
        assert len(entries) == 1
        # The other spelling updates the same entry, not a sibling.
        ohlcv_store.write_frame(
            tmp_path, "src", "SPY", "1h", _frame(periods=6), asset_class="equity"
        )
        manifest = ohlcv_store.read_manifest(tmp_path, "src")
        assert set(manifest) == {"SPY"}
        assert manifest["SPY"]["files"]["SPY_H1.parquet"]["rows"] == 6

    def test_manifest_update_waits_on_the_source_lock(
        self, tmp_path: Path
    ) -> None:
        """Manifest updates are read-modify-write: a second writer for the
        same source must serialize behind the per-source lock instead of
        overwriting a stale manifest and dropping the other entry."""
        import fcntl
        import threading

        src_dir = ohlcv_store.source_dir(tmp_path, "src")
        src_dir.mkdir(parents=True)
        lock_path = src_dir / ".manifest.lock"
        done = threading.Event()
        errors: list[BaseException] = []

        def writer() -> None:
            try:
                ohlcv_store.write_frame(
                    tmp_path, "src", "AAA", "1h", _frame(), asset_class="equity"
                )
                done.set()
            except BaseException as exc:  # noqa: BLE001 - test collects it
                errors.append(exc)

        with open(lock_path, "a+b") as handle:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            thread = threading.Thread(target=writer)
            thread.start()
            # While the lock is held the writer must not complete its
            # manifest update.
            assert not done.wait(timeout=2)
        thread.join(timeout=30)
        assert done.is_set()
        assert errors == []
        manifest = ohlcv_store.read_manifest(tmp_path, "src")
        assert set(manifest) == {"AAA"}


class TestListAndFind:
    def test_list_datasets_filters(self, tmp_path: Path) -> None:
        _write(tmp_path, source="alpha", symbol="AAA", timeframe="1h")
        _write(tmp_path, source="beta", symbol="BBB", timeframe="1d")
        _write(tmp_path, source="beta", symbol="AAA", timeframe="1h")
        all_entries = ohlcv_store.list_datasets(tmp_path)
        assert len(all_entries) == 3
        assert {e.source for e in all_entries} == {"alpha", "beta"}
        assert len(ohlcv_store.list_datasets(tmp_path, source="beta")) == 2
        assert len(ohlcv_store.list_datasets(tmp_path, symbol="aaa")) == 2
        assert len(ohlcv_store.list_datasets(tmp_path, timeframe="1h")) == 2
        assert ohlcv_store.list_datasets(tmp_path, timeframe="1w") == []

    def test_unmanifested_files_ignored_with_warning(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        _write(tmp_path, symbol="AAA")
        stray = ohlcv_store.data_path(tmp_path, "testsrc", "STRAY", "1h")
        stray.parent.mkdir(parents=True, exist_ok=True)
        _frame().to_parquet(stray, index=False)
        with caplog.at_level("WARNING"):
            entries = ohlcv_store.list_datasets(tmp_path)
        assert [e.symbol for e in entries] == ["AAA"]
        assert any(
            "not in" in record.message and "manifest" in record.message
            for record in caplog.records
        )

    def test_find_dataset_ranking_prefers_asset_class_then_source(self, tmp_path: Path) -> None:
        # EURUSD is a 6-letter forex-shaped symbol: a "metals"-classed copy
        # must lose to a "forex"-classed one regardless of source name.
        _write(tmp_path, source="zzz", symbol="EURUSD", asset_class="metals")
        _write(tmp_path, source="aaa", symbol="EURUSD", asset_class="forex")
        entry = ohlcv_store.find_dataset(tmp_path, "EURUSD", "1h")
        assert entry is not None
        assert entry.asset_class == "forex"
        assert entry.source == "aaa"

    def test_find_dataset_metal_symbol_prefers_metals_asset_class(
        self, tmp_path: Path
    ) -> None:
        """XAUUSD is metal-shaped: a ``metals``-classed copy must beat a
        ``forex``-classed one — wrong class means FX margin/sizing on a
        metal contract (#546 mutation survivor)."""
        _write(tmp_path, source="zzz", symbol="XAUUSD", asset_class="forex")
        _write(tmp_path, source="aaa", symbol="XAUUSD", asset_class="metals")
        entry = ohlcv_store.find_dataset(tmp_path, "XAUUSD", "1h")
        assert entry is not None
        assert entry.asset_class == "metals"
        assert entry.source == "aaa"

    def test_find_dataset_ranking_treats_index_spellings_as_plausible(
        self, tmp_path: Path
    ) -> None:
        """Index-classed copies must outrank implausible classes like forex.

        NAS100 is index-shaped, not forex-shaped: an ``"indices"`` dataset
        is the plausible one even from a lower-priority source. Without the
        index spellings in the plausible set, the forex copy wins on source
        rank and the run prices an index future with FX assumptions.
        """
        _write(tmp_path, source="huggingface", symbol="NAS100", asset_class="forex")
        _write(tmp_path, source="dukascopy", symbol="NAS100", asset_class="indices")
        entry = ohlcv_store.find_dataset(tmp_path, "NAS100", "1h")
        assert entry is not None
        assert entry.asset_class == "indices"
        assert entry.source == "dukascopy"

    def test_find_dataset_source_priority(self, tmp_path: Path) -> None:
        # Same asset class: huggingface outranks dukascopy outranks yfinance.
        for source in ("yfinance", "dukascopy", "huggingface"):
            _write(tmp_path, source=source, symbol="AAPL", asset_class="equity")
        entry = ohlcv_store.find_dataset(tmp_path, "AAPL", "1h")
        assert entry is not None
        assert entry.source == "huggingface"

    def test_find_dataset_explicit_source(self, tmp_path: Path) -> None:
        _write(tmp_path, source="alpha", symbol="AAA", asset_class="equity")
        _write(tmp_path, source="beta", symbol="AAA", asset_class="equity")
        entry = ohlcv_store.find_dataset(tmp_path, "AAA", "1h", data_source="beta")
        assert entry is not None
        assert entry.source == "beta"
        assert ohlcv_store.find_dataset(tmp_path, "AAA", "1h", data_source="gamma") is None

    def test_find_dataset_data_source_matches_case_insensitively(
        self, tmp_path: Path
    ) -> None:
        """The data_source filter matched lowercased path components under the
        old layout; manifest values keep their case (region "US"), so both
        sides must compare lowercase."""
        _write(tmp_path, source="yfinance", symbol="SPY", asset_class="etf", region="US")
        for requested in ("us", "US", "YFINANCE", "Etf"):
            entry = ohlcv_store.find_dataset(
                tmp_path, "SPY", "1h", data_source=requested
            )
            assert entry is not None, requested

    def test_find_dataset_missing(self, tmp_path: Path) -> None:
        assert ohlcv_store.find_dataset(tmp_path, "NOPE", "1h") is None
        _write(tmp_path, symbol="AAA", timeframe="1h")
        assert ohlcv_store.find_dataset(tmp_path, "AAA", "1d") is None

    def test_find_dataset_timeframe_alias(self, tmp_path: Path) -> None:
        _write(tmp_path, symbol="AAA", timeframe="1h")
        entry = ohlcv_store.find_dataset(tmp_path, "AAA", "h1")
        assert entry is not None
        assert entry.timeframe == "1h"

    @pytest.mark.parametrize("symbol", ["", "   ", None])
    def test_find_dataset_blank_symbol_raises(
        self, tmp_path: Path, symbol: str | None
    ) -> None:
        with pytest.raises(ValueError, match="symbol"):
            ohlcv_store.find_dataset(tmp_path, symbol, "1h")  # type: ignore[arg-type]

    @pytest.mark.parametrize("timeframe", ["", "   ", None])
    def test_find_dataset_blank_timeframe_raises(
        self, tmp_path: Path, timeframe: str | None
    ) -> None:
        with pytest.raises(ValueError, match="timeframe"):
            ohlcv_store.find_dataset(tmp_path, "AAA", timeframe)  # type: ignore[arg-type]

    def test_find_dataset_unknown_timeframe_raises(self, tmp_path: Path) -> None:
        """A timeframe that resolves to no platform timeframe is a caller
        bug, not a miss — like every other store entry point it raises."""
        with pytest.raises(ValueError, match="timeframe"):
            ohlcv_store.find_dataset(tmp_path, "AAA", "bogus")

    def test_find_dataset_unknown_data_source_is_a_miss(self, tmp_path: Path) -> None:
        """SPEC: an unknown data_source filter matches nothing and returns
        None — it is a filter, not a required coordinate."""
        _write(tmp_path, symbol="AAA", timeframe="1h")
        assert (
            ohlcv_store.find_dataset(tmp_path, "AAA", "1h", data_source="nosuch")
            is None
        )

    def test_equity_like_asset_classes_rank_as_plausible(self, tmp_path: Path) -> None:
        """``etf``/``stock`` are equity-like spellings every consumer already
        accepts; the plausibility rank must not penalize them below
        ``equity`` copies regardless of source name."""
        _write(tmp_path, source="zzz", symbol="AAPL", asset_class="equity")
        _write(tmp_path, source="aaa", symbol="AAPL", asset_class="etf")
        entry = ohlcv_store.find_dataset(tmp_path, "AAPL", "1h")
        assert entry is not None
        # Both rank equally plausible → deterministic source/name tie-break.
        assert entry.asset_class == "etf"
        assert entry.source == "aaa"


class TestFindDatasets:
    def test_blank_timeframe_lists_every_timeframe_ranked(
        self, tmp_path: Path
    ) -> None:
        _write(tmp_path, source="beta", symbol="AAA", timeframe="1d")
        _write(tmp_path, source="alpha", symbol="AAA", timeframe="1h")
        entries = ohlcv_store.find_datasets(tmp_path, "AAA")
        assert [entry.timeframe for entry in entries] == ["1h", "1d"]
        assert entries[0].source == "alpha"

    def test_timeframe_filter_and_alias(self, tmp_path: Path) -> None:
        _write(tmp_path, symbol="AAA", timeframe="1h")
        _write(tmp_path, symbol="AAA", timeframe="1d")
        entries = ohlcv_store.find_datasets(tmp_path, "AAA", timeframe="h1")
        assert [entry.timeframe for entry in entries] == ["1h"]

    def test_first_candidate_matches_find_dataset(self, tmp_path: Path) -> None:
        for source in ("yfinance", "dukascopy", "huggingface"):
            _write(tmp_path, source=source, symbol="AAPL", asset_class="equity")
        entries = ohlcv_store.find_datasets(tmp_path, "AAPL", timeframe="1h")
        chosen = ohlcv_store.find_dataset(tmp_path, "AAPL", "1h")
        assert entries[0] == chosen
        assert chosen is not None
        assert chosen.source == "huggingface"

    def test_data_source_filter(self, tmp_path: Path) -> None:
        _write(tmp_path, source="alpha", symbol="AAA", asset_class="equity")
        _write(tmp_path, source="beta", symbol="AAA", asset_class="equity")
        entries = ohlcv_store.find_datasets(
            tmp_path, "AAA", timeframe="1h", data_source="beta"
        )
        assert [entry.source for entry in entries] == ["beta"]
        assert (
            ohlcv_store.find_datasets(
                tmp_path, "AAA", timeframe="1h", data_source="gamma"
            )
            == []
        )

    @pytest.mark.parametrize("symbol", ["", "   ", None])
    def test_blank_symbol_raises(
        self, tmp_path: Path, symbol: str | None
    ) -> None:
        with pytest.raises(ValueError, match="symbol"):
            ohlcv_store.find_datasets(tmp_path, symbol)  # type: ignore[arg-type]

    def test_unknown_timeframe_raises(self, tmp_path: Path) -> None:
        with pytest.raises(ValueError, match="timeframe"):
            ohlcv_store.find_datasets(tmp_path, "AAA", timeframe="bogus")


class TestLoadDataset:
    def test_returns_entry_and_frame(self, tmp_path: Path) -> None:
        _write(tmp_path, symbol="AAA", timeframe="1h", periods=5)
        entry, frame = ohlcv_store.load_dataset(tmp_path, "AAA", "1h")
        assert entry is not None
        assert entry.symbol == "AAA"
        assert len(frame) == 5
        assert "timestamp" in frame.columns
        assert "close" in frame.columns

    def test_miss_returns_none_and_empty_frame(self, tmp_path: Path) -> None:
        entry, frame = ohlcv_store.load_dataset(tmp_path, "NOPE", "1h")
        assert entry is None
        assert frame.empty

    def test_forwards_filters_and_columns(self, tmp_path: Path) -> None:
        _write(
            tmp_path,
            symbol="AAA",
            timeframe="1h",
            periods=4,
            freq="D",
            start="2024-01-01",
        )
        entry, frame = ohlcv_store.load_dataset(
            tmp_path,
            "AAA",
            "1h",
            start="2024-01-02",
            end="2024-01-03",
            columns=["timestamp", "close"],
        )
        assert entry is not None
        assert list(frame.columns) == ["timestamp", "close"]
        assert len(frame) == 2

    def test_data_source_filter_miss(self, tmp_path: Path) -> None:
        _write(tmp_path, source="alpha", symbol="AAA", asset_class="equity")
        entry, frame = ohlcv_store.load_dataset(
            tmp_path, "AAA", "1h", data_source="beta"
        )
        assert entry is None
        assert frame.empty


class TestDateBounds:
    def test_offset_without_time_component_is_still_end_of_day(self) -> None:
        """``2024-01-15+00:00`` carries a zone but no time: it is a date-only
        end bound and must cover the whole day, not truncate at midnight."""
        bound = ohlcv_store.parse_date_bound("2024-01-15+00:00", is_end=True)
        assert bound == pd.Timestamp("2024-01-15T23:59:59.999999Z")

    def test_explicit_time_component_is_not_extended(self) -> None:
        bound = ohlcv_store.parse_date_bound(
            "2024-01-15T10:00:00+00:00", is_end=True
        )
        assert bound == pd.Timestamp("2024-01-15T10:00:00Z")

    def test_apply_date_filter_end_bound_is_inclusive(self) -> None:
        """A bar exactly at the end bound is kept: ``<=``, not ``<``
        (#546 mutation survivor — midnight-only fixtures masked it)."""
        frame = pd.DataFrame(
            {
                "timestamp": pd.to_datetime(
                    ["2024-01-15T10:00:00Z", "2024-01-15T10:00:01Z"]
                )
            }
        )
        out = ohlcv_store.apply_date_filter(
            frame, start=None, end="2024-01-15T10:00:00+00:00"
        )
        assert len(out) == 1
        assert out["timestamp"].iloc[0] == pd.Timestamp("2024-01-15T10:00:00Z")


class TestReadFrame:
    def test_read_frame_basic(self, tmp_path: Path) -> None:
        path = _write(tmp_path, periods=5)
        frame = ohlcv_store.read_frame(path)
        assert list(frame.columns[:6]) == [
            "timestamp", "open", "high", "low", "close", "volume",
        ]
        assert len(frame) == 5
        assert frame["timestamp"].dt.tz is not None

    def test_read_frame_two_sided_bid_fallback(self, tmp_path: Path) -> None:
        frame_in = _frame(prefix="bid_")
        for side in ("ask_",):
            for column in ("open", "high", "low", "close", "volume"):
                frame_in[f"{side}{column}"] = frame_in[f"bid_{column}"] + 0.1
        ohlcv_store.write_frame(
            tmp_path, "dukascopy", "EURUSD", "1h", frame_in, asset_class="forex"
        )
        entry = ohlcv_store.find_dataset(tmp_path, "EURUSD", "1h")
        assert entry is not None
        out = ohlcv_store.read_frame(entry)
        assert out["open"].tolist() == frame_in["bid_open"].tolist()
        assert out["close"].tolist() == frame_in["bid_close"].tolist()
        assert out["volume"].tolist() == frame_in["bid_volume"].tolist()
        assert "ask_open" in out.columns
        assert "bid_open" in out.columns

    def test_read_frame_plain_columns_win_over_bid(self, tmp_path: Path) -> None:
        frame_in = _frame()
        frame_in["bid_close"] = frame_in["close"] + 100.0
        ohlcv_store.write_frame(tmp_path, "src", "SYM", "1h", frame_in, asset_class="equity")
        out = ohlcv_store.read_frame(tmp_path / "ohlcv" / "src" / "SYM" / "SYM_H1.parquet")
        assert out["close"].tolist() == frame_in["close"].tolist()

    def test_read_frame_date_filter_inclusive_end(self, tmp_path: Path) -> None:
        _write(tmp_path, periods=4, freq="D", start="2024-01-01")
        frame = ohlcv_store.read_frame(
            tmp_path / "ohlcv" / "testsrc" / "TEST" / "TEST_H1.parquet",
            start="2024-01-02",
            end="2024-01-03",
        )
        # Date-only end is inclusive of the whole last day (F9 convention).
        assert len(frame) == 2
        assert frame["timestamp"].dt.strftime("%Y-%m-%d").tolist() == [
            "2024-01-02", "2024-01-03",
        ]

    def test_read_frame_columns_subset(self, tmp_path: Path) -> None:
        path = _write(tmp_path)
        frame = ohlcv_store.read_frame(path, columns=["timestamp", "close"])
        assert list(frame.columns) == ["timestamp", "close"]

    def test_read_frame_missing_file_is_empty(self, tmp_path: Path) -> None:
        frame = ohlcv_store.read_frame(tmp_path / "ohlcv" / "src" / "SYM" / "SYM_H1.parquet")
        assert frame.empty

    def test_read_frame_unreadable_segment_fails_loudly(self, tmp_path: Path) -> None:
        """A corrupt segment must not silently shrink a multi-segment frame:
        the remaining rows would produce a wrong backtest."""
        _write(tmp_path, symbol="SYM", timeframe="tick", segment="2024_01", freq="D")
        feb_path = _write(
            tmp_path, symbol="SYM", timeframe="tick", segment="2024_02",
            start="2024-02-01", freq="D",
        )
        feb_path.write_bytes(b"not a parquet")
        entry = ohlcv_store.find_dataset(tmp_path, "SYM", "tick")
        assert entry is not None
        with pytest.raises(ValueError):
            ohlcv_store.read_frame(entry)

    def test_read_frame_missing_segment_fails_loudly(self, tmp_path: Path) -> None:
        """Same for a declared segment absent from disk: partial coverage is
        not a frame."""
        _write(tmp_path, symbol="SYM", timeframe="tick", segment="2024_01", freq="D")
        feb_path = _write(
            tmp_path, symbol="SYM", timeframe="tick", segment="2024_02",
            start="2024-02-01", freq="D",
        )
        feb_path.unlink()
        entry = ohlcv_store.find_dataset(tmp_path, "SYM", "tick")
        assert entry is not None
        with pytest.raises(FileNotFoundError):
            ohlcv_store.read_frame(entry)

    def test_read_frame_missing_declared_file_fails_loudly(
        self, tmp_path: Path
    ) -> None:
        """A manifest-declared file absent from disk is store corruption:
        reading it as an empty frame would silently produce a wrong
        backtest. Only bare-path probes may read a missing file as empty."""
        path = _write(tmp_path, symbol="SYM", timeframe="1h")
        path.unlink()
        entry = ohlcv_store.find_dataset(tmp_path, "SYM", "1h")
        assert entry is not None
        with pytest.raises(FileNotFoundError):
            ohlcv_store.read_frame(entry)

    def test_read_frame_unparseable_timestamps_are_logged(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Rows whose timestamps cannot be parsed are dropped — the drop must
        be visible in the log, not silent."""
        path = _write(tmp_path, periods=3)
        frame = pd.read_parquet(path)
        frame["timestamp"] = frame["timestamp"].astype(str)
        frame.loc[1, "timestamp"] = "not-a-timestamp"
        frame.to_parquet(path, index=False)
        with caplog.at_level("WARNING", logger="shared.ohlcv_store"):
            out = ohlcv_store.read_frame(path)
        assert len(out) == 2
        assert any("unparseable" in record.getMessage() for record in caplog.records)

    def test_read_frame_segments_concatenated_in_order(self, tmp_path: Path) -> None:
        jan = _frame(periods=2, start="2024-01-01", freq="D")
        feb = _frame(periods=2, start="2024-02-01", freq="D")
        ohlcv_store.write_frame(
            tmp_path, "src", "SYM", "tick", jan, asset_class="forex", segment="2024_01"
        )
        ohlcv_store.write_frame(
            tmp_path, "src", "SYM", "tick", feb, asset_class="forex", segment="2024_02"
        )
        entry = ohlcv_store.find_dataset(tmp_path, "SYM", "tick")
        assert entry is not None
        assert len(entry.segments) == 2
        out = ohlcv_store.read_frame(entry)
        assert out["timestamp"].is_monotonic_increasing
        assert len(out) == 4
        assert out["timestamp"].dt.strftime("%Y-%m").tolist() == [
            "2024-01", "2024-01", "2024-02", "2024-02",
        ]

    def test_timestamp_bounds_from_row_groups(self, tmp_path: Path) -> None:
        path = _write(tmp_path, periods=4, freq="D", start="2024-01-01")
        bounds = ohlcv_store.timestamp_bounds(path)
        assert bounds is not None
        first, last = bounds
        assert first == pd.Timestamp("2024-01-01", tz="UTC")
        assert last == pd.Timestamp("2024-01-04", tz="UTC")

    def test_timestamp_bounds_missing_file(self, tmp_path: Path) -> None:
        assert ohlcv_store.timestamp_bounds(tmp_path / "nope.parquet") is None

    def test_parquet_timestamp_bounds_matches_store_wrapper(
        self, tmp_path: Path
    ) -> None:
        import pyarrow.parquet as pq

        path = _write(tmp_path, periods=4, freq="D", start="2024-01-01")
        with pq.ParquetFile(str(path)) as parquet:
            bounds = ohlcv_store.timestamp_bounds_from_parquet(parquet)
        assert bounds == ohlcv_store.timestamp_bounds(path)
        assert bounds is not None
        assert bounds[0] == pd.Timestamp("2024-01-01", tz="UTC")
        assert bounds[1] == pd.Timestamp("2024-01-04", tz="UTC")

    def test_timestamp_bounds_from_parquet_auto_selects_column(
        self, tmp_path: Path
    ) -> None:
        """``timestamp_column=None`` picks the first timestamp-like column,
        like the downloader/catalog readers it replaces."""
        import pyarrow as pa
        import pyarrow.parquet as pq

        path = tmp_path / "bars.parquet"
        table = pa.table(
            {
                "datetime": pd.to_datetime(
                    ["2024-02-01", "2024-02-03"], utc=True
                ),
                "close": [1.0, 2.0],
            }
        )
        pq.write_table(table, path)
        with pq.ParquetFile(str(path)) as parquet:
            bounds = ohlcv_store.timestamp_bounds_from_parquet(
                parquet, timestamp_column=None
            )
        assert bounds is not None
        assert bounds[0] == pd.Timestamp("2024-02-01", tz="UTC")
        assert bounds[1] == pd.Timestamp("2024-02-03", tz="UTC")

    def test_timestamp_bounds_from_parquet_missing_column(self, tmp_path: Path) -> None:
        import pyarrow as pa
        import pyarrow.parquet as pq

        path = tmp_path / "bars.parquet"
        pq.write_table(pa.table({"close": [1.0]}), path)
        with pq.ParquetFile(str(path)) as parquet:
            assert (
                ohlcv_store.timestamp_bounds_from_parquet(
                    parquet, timestamp_column=None
                )
                is None
            )
            assert (
                ohlcv_store.timestamp_bounds_from_parquet(
                    parquet, timestamp_column="timestamp"
                )
                is None
            )

    def test_timestamp_bounds_from_parquet_without_statistics_uses_edges(
        self, tmp_path: Path
    ) -> None:
        """Files written without column statistics still get bounds from the
        boundary rows — the catalog/verify_edges=False contract."""
        import pyarrow as pa
        import pyarrow.parquet as pq

        path = tmp_path / "bars.parquet"
        table = pa.table(
            {
                "timestamp": pd.to_datetime(
                    ["2024-03-01", "2024-03-05"], utc=True
                ),
                "close": [1.0, 2.0],
            }
        )
        pq.write_table(table, path, write_statistics=False)
        for verify_edges in (True, False):
            bounds = ohlcv_store.parquet_timestamp_bounds(
                path, verify_edges=verify_edges
            )
            assert bounds is not None
            assert bounds[0] == pd.Timestamp("2024-03-01", tz="UTC")
            assert bounds[1] == pd.Timestamp("2024-03-05", tz="UTC")

    def test_timestamp_bounds_returns_none_without_statistics(
        self, tmp_path: Path
    ) -> None:
        """The store wrapper keeps its stats-only contract: a file written
        without column statistics yields ``None`` (callers fall back to a real
        read) instead of bounds built from partial statistics."""
        import pyarrow as pa
        import pyarrow.parquet as pq

        path = tmp_path / "bars.parquet"
        table = pa.table(
            {
                "timestamp": pd.to_datetime(
                    ["2024-03-01", "2024-03-05"], utc=True
                ),
                "close": [1.0, 2.0],
            }
        )
        pq.write_table(table, path, write_statistics=False)

        assert ohlcv_store.timestamp_bounds(path) is None

    def test_timestamp_bounds_returns_none_when_any_row_group_lacks_statistics(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        """One row group without statistics is enough to lose the bounds.

        The row-group statistics of every OTHER group stay readable, so this
        pins the "any group missing → None" rule itself rather than an
        everywhere-missing file (that case is
        ``test_timestamp_bounds_returns_none_without_statistics``).
        """
        import pyarrow as pa
        import pyarrow.parquet as pq

        path = tmp_path / "bars.parquet"
        pq.write_table(
            pa.table(
                {
                    "timestamp": pd.date_range("2024-01-01", periods=4, freq="D", tz="UTC"),
                    "close": [1.0, 2.0, 3.0, 4.0],
                }
            ),
            path,
            row_group_size=1,
        )
        real = pq.ParquetFile(str(path))
        assert real.metadata.num_row_groups > 1
        hidden_group = 1

        class _HiddenColumn:
            statistics = None

        class _HiddenRowGroup:
            def __init__(self, group, index):
                self._group = group
                self._index = index

            def __getattr__(self, name):
                return getattr(self._group, name)

            def column(self, column_index):
                if column_index == 0 and self._index == hidden_group:
                    return _HiddenColumn()
                return self._group.column(column_index)

        class _HiddenMetadata:
            def __init__(self, metadata):
                self._metadata = metadata

            def __getattr__(self, name):
                return getattr(self._metadata, name)

            def row_group(self, index):
                return _HiddenRowGroup(self._metadata.row_group(index), index)

        class _PartialStatsParquetFile:
            """One row group has no timestamp statistics; the others do."""

            def __init__(self):
                self._real = real
                self.metadata = _HiddenMetadata(real.metadata)
                self.schema_arrow = real.schema_arrow

            def read_row_group(self, index, columns=None):
                return self._real.read_row_group(index, columns=columns)

        monkeypatch.setattr(
            pq, "ParquetFile", lambda path, *args, **kwargs: _PartialStatsParquetFile()
        )

        assert ohlcv_store.timestamp_bounds(path) is None

    def test_timestamp_bounds_stats_only_does_not_read_row_groups(
        self, tmp_path: Path
    ) -> None:
        """The stats-only rule never reads row-group data: a guard that fails
        on the first read still returns bounds from complete statistics."""
        import pyarrow as pa
        import pyarrow.parquet as pq

        path = tmp_path / "bars.parquet"
        pq.write_table(
            pa.table(
                {
                    "timestamp": pd.date_range("2024-01-01", periods=4, freq="D", tz="UTC"),
                    "close": [1.0, 2.0, 3.0, 4.0],
                }
            ),
            path,
            row_group_size=1,
        )
        real = pq.ParquetFile(str(path))
        assert real.metadata.num_row_groups > 1

        class _NoRowGroupReads:
            """ParquetFile stand-in that fails loudly if data is read."""

            def __init__(self, parquet):
                self._parquet = parquet
                self.metadata = parquet.metadata
                self.schema_arrow = parquet.schema_arrow

            def read_row_group(self, *args, **kwargs):
                raise AssertionError("stats-only mode must not read row groups")

        bounds = ohlcv_store.timestamp_bounds_from_parquet(
            _NoRowGroupReads(real), stats_only=True
        )
        assert bounds == (
            pd.Timestamp("2024-01-01", tz="UTC"),
            pd.Timestamp("2024-01-04", tz="UTC"),
        )

    def test_timestamp_bounds_from_parquet_unparseable_timestamps_return_none(
        self, tmp_path: Path
    ) -> None:
        """A timestamp column that parses to nothing must yield ``None``, not
        ``min() arg is an empty sequence``."""
        import pyarrow as pa
        import pyarrow.parquet as pq

        path = tmp_path / "nulls.parquet"
        pq.write_table(
            pa.table(
                {
                    "timestamp": pa.array([None, None, None], type=pa.timestamp("us", tz="UTC")),
                    "close": [1.0, 2.0, 3.0],
                }
            ),
            path,
            write_statistics=False,
        )
        with pq.ParquetFile(str(path)) as parquet:
            assert (
                ohlcv_store.timestamp_bounds_from_parquet(
                    parquet, verify_edges=False
                )
                is None
            )

    def test_parquet_timestamp_bounds_unreadable_raises(self, tmp_path: Path) -> None:
        """The path-level helper raises on unreadable files; the store-facing
        ``timestamp_bounds`` wrapper is the one that swallows them."""
        missing = tmp_path / "nope.parquet"
        with pytest.raises(OSError):
            ohlcv_store.parquet_timestamp_bounds(missing)


class TestEntryForPath:
    def test_resolves_dataset_for_stored_path(self, tmp_path: Path) -> None:
        path = _write(tmp_path, source="dukascopy", symbol="EURUSD")
        entry = ohlcv_store.entry_for_path(tmp_path, path)
        assert isinstance(entry, DatasetEntry)
        assert entry.source == "dukascopy"
        assert entry.symbol == "EURUSD"
        assert entry.timeframe == "1h"
        assert entry.asset_class == "equity"

    def test_segment_path_resolves_to_dataset(self, tmp_path: Path) -> None:
        path = ohlcv_store.write_frame(
            tmp_path, "src", "SYM", "tick", _frame(), asset_class="forex",
            segment="2024_01",
        )
        entry = ohlcv_store.entry_for_path(tmp_path, path)
        assert entry is not None
        assert entry.timeframe == "tick"
        assert path in entry.segments

    @pytest.mark.parametrize(
        "path",
        [
            "ohlcv/src/SYM/notaparquet.txt",
            "ohlcv/src/SYM/STRAY_H1.parquet",
            "outside/SYM_H1.parquet",
            "ohlcv/src/SYM",
        ],
    )
    def test_unrelated_paths_return_none(self, tmp_path: Path, path: str) -> None:
        _write(tmp_path, source="src", symbol="SYM")
        assert ohlcv_store.entry_for_path(tmp_path, tmp_path / path) is None

    def test_mixed_case_source_and_symbol_dirs_resolve(self, tmp_path: Path) -> None:
        """entry_for_path must match source case-insensitively and symbol
        against the manifest key — the same lookup find_dataset performs —
        so both functions agree on the same file."""
        path = _write(tmp_path, source="dukascopy", symbol="EURUSD")
        mixed = tmp_path / "ohlcv" / "Dukascopy" / "eurusd" / "EURUSD_H1.parquet"
        entry = ohlcv_store.entry_for_path(tmp_path, mixed)
        assert entry is not None
        assert entry.source == "dukascopy"
        assert entry.symbol == "EURUSD"
        assert entry == ohlcv_store.find_dataset(
            tmp_path, "EURUSD", "1h", data_source="dukascopy"
        )
        # The canonical path still resolves identically.
        assert ohlcv_store.entry_for_path(tmp_path, path) == entry


class TestAssetClassNormalization:
    """``asset_class``/``region`` have ONE spelling store-wide: the manifest
    may carry mixed case (hand edits, older writers) but every consumer —
    sizing, slippage, the ``data_source`` filter — sees the lowercase form."""

    def test_write_normalizes_asset_class_and_region(self, tmp_path: Path) -> None:
        _write(tmp_path, asset_class="Equity", region="US")
        manifest = ohlcv_store.read_manifest(tmp_path, "testsrc")
        assert manifest["TEST"]["asset_class"] == "equity"
        assert manifest["TEST"]["region"] == "us"

    def test_read_normalizes_mixed_case_manifest_values(self, tmp_path: Path) -> None:
        ohlcv_store.write_manifest(
            tmp_path,
            "dukascopy",
            {
                "EURUSD": {
                    "asset_class": "Forex",
                    "region": "EMEA",
                    "files": {"EURUSD_H1.parquet": {"rows": 1}},
                }
            },
        )
        entry = ohlcv_store.find_dataset(
            tmp_path, "EURUSD", "1h", data_source="dukascopy"
        )
        assert entry is not None
        assert entry.asset_class == "forex"
        assert entry.region == "emea"

    def test_risk_and_slippage_resolve_the_normalized_asset_class(
        self, tmp_path: Path
    ) -> None:
        """A "Forex"/"Equity" manifest value must reach consumers lowercase:
        ``resolve_max_position_exposure_pct`` compares asset classes without
        lowercasing, so a leaked "Equity" would size like an unknown class."""
        from runner.engines._shared import resolve_max_position_exposure_pct
        from runner.slippage import resolve_slippage_model

        ohlcv_store.write_manifest(
            tmp_path,
            "dukascopy",
            {
                "EURUSD": {
                    "asset_class": "Forex",
                    "files": {"EURUSD_H1.parquet": {"rows": 1}},
                },
                "AAPL": {
                    "asset_class": "Equity",
                    "files": {"AAPL_H1.parquet": {"rows": 1}},
                },
            },
        )
        forex = ohlcv_store.find_dataset(tmp_path, "EURUSD", "1h")
        equity = ohlcv_store.find_dataset(tmp_path, "AAPL", "1h")
        assert forex is not None and equity is not None
        assert forex.asset_class == "forex"
        assert equity.asset_class == "equity"
        assert resolve_max_position_exposure_pct(
            None, equity.asset_class
        ) == resolve_max_position_exposure_pct(None, "equity")
        assert resolve_slippage_model(
            {}, asset_class=forex.asset_class
        ).describe() == resolve_slippage_model({}, asset_class="forex").describe()


class TestSharedManifestPayload:
    """``_manifest_payload`` is cached process-wide; nothing may leak edits.

    ``read_manifest`` hands out a private deep copy, and the manifest
    read-modify-write in ``write_frame``/``register_file`` works on a copy —
    a failed write must leave the shared cache exactly as it was.
    """

    def test_read_manifest_nested_edits_do_not_reach_the_cache(
        self, tmp_path: Path
    ) -> None:
        _write(tmp_path)
        manifest = ohlcv_store.read_manifest(tmp_path, "testsrc")
        files = manifest["TEST"]["files"]
        files["TEST_H1.parquet"]["rows"] = 999
        files["TEST_H1_2024_01.parquet"] = {
            "rows": 7,
            "first": "2024-01-01",
            "last": "2024-01-07",
        }
        manifest["TEST"]["asset_class"] = "crypto"

        entry = ohlcv_store.find_dataset(tmp_path, "TEST", "1h")
        assert entry is not None
        assert entry.rows == 4
        assert entry.asset_class == "equity"
        assert set(entry.file_stats) == {"TEST_H1.parquet"}

        fresh = ohlcv_store.read_manifest(tmp_path, "testsrc")
        assert fresh["TEST"]["files"]["TEST_H1.parquet"]["rows"] == 4
        assert "TEST_H1_2024_01.parquet" not in fresh["TEST"]["files"]
        assert fresh["TEST"]["asset_class"] == "equity"

    def test_failed_write_frame_does_not_corrupt_the_cached_manifest(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The parquet lands before the manifest update; if ``write_manifest``
        then fails, the on-disk manifest (and its cache stamp) is unchanged,
        so the shared payload must not have been edited in place — every
        reader would otherwise see a dataset the manifest never declared."""
        _write(tmp_path)

        def _fail_write(*args, **kwargs):
            raise OSError("simulated manifest write failure")

        monkeypatch.setattr(ohlcv_store, "write_manifest", _fail_write)

        with pytest.raises(OSError, match="simulated"):
            _write(tmp_path, timeframe="1d")

        # The orphaned parquet is on disk but must stay undeclared.
        assert ohlcv_store.find_dataset(tmp_path, "TEST", "1d") is None
        assert ohlcv_store.find_dataset(tmp_path, "TEST", "1h") is not None
        manifest = ohlcv_store.read_manifest(tmp_path, "testsrc")
        assert set(manifest["TEST"]["files"]) == {"TEST_H1.parquet"}

    def test_failed_register_file_does_not_corrupt_the_cached_manifest(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _write(tmp_path)
        target = ohlcv_store.data_path(tmp_path, "testsrc", "TEST", "1d")
        target.parent.mkdir(parents=True, exist_ok=True)
        _frame(freq="D").to_parquet(target, index=False)

        def _fail_write(*args, **kwargs):
            raise OSError("simulated manifest write failure")

        monkeypatch.setattr(ohlcv_store, "write_manifest", _fail_write)

        with pytest.raises(OSError, match="simulated"):
            ohlcv_store.register_file(
                tmp_path, "testsrc", "TEST", "1d", target, asset_class="equity"
            )

        assert ohlcv_store.find_dataset(tmp_path, "TEST", "1d") is None
        manifest = ohlcv_store.read_manifest(tmp_path, "testsrc")
        assert set(manifest["TEST"]["files"]) == {"TEST_H1.parquet"}

    def test_register_file_warns_when_schema_read_fails(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """#514: the swallowed schema-read failure must be visible — a WARNING
        naming the file, not a silent empty column list."""
        _write(tmp_path)
        target = ohlcv_store.data_path(tmp_path, "testsrc", "TEST", "1d")
        target.parent.mkdir(parents=True, exist_ok=True)
        _frame(freq="D").to_parquet(target, index=False)

        import pyarrow.parquet as pq

        real_parquet_file = pq.ParquetFile

        class _SchemalessParquet:
            def __init__(self, path: object) -> None:
                self._inner = real_parquet_file(path)

            @property
            def schema_arrow(self) -> object:
                raise ValueError("simulated schema read failure")

            def __getattr__(self, name: str) -> object:
                return getattr(self._inner, name)

        monkeypatch.setattr(pq, "ParquetFile", _SchemalessParquet)

        with caplog.at_level("WARNING", logger="shared.ohlcv_store"):
            ohlcv_store.register_file(
                tmp_path, "testsrc", "TEST", "1d", target, asset_class="equity"
            )

        assert any(
            "could not read parquet schema" in record.getMessage()
            and str(target) in record.getMessage()
            for record in caplog.records
        )
        # The registration itself still succeeds — schema is advisory.
        assert ohlcv_store.find_dataset(tmp_path, "TEST", "1d") is not None
