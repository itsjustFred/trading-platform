import pandas as pd
import pytest

from data_tools.auto_download import (
    _build_requirements,
    _download_dukascopy_pipeline_missing,
    _uses_us_equity_calendar,
    auto_download_source,
    is_forex_symbol,
    is_us_intraday_stock,
)


def test_index_cfd_aliases_use_dukascopy_source():
    assert auto_download_source("SP500", "1m") == "dukascopy"
    assert auto_download_source("NAS100", "15m") == "dukascopy"
    assert auto_download_source("US100", "15m") == "dukascopy"


def test_us_stock_intraday_still_uses_intraday_stock_plan():
    assert auto_download_source("AAPL", "1h") == "huggingface"


def test_build_requirements_canonicalizes_dukascopy_aliases():
    requirements = _build_requirements(
        symbols=["US100", "EURUSD"],
        timeframe="1h",
        start="2024-01-01",
        end="2024-01-31",
        modeling_resolution="main_timeframe",
    )
    by_symbol = {requirement.symbol for requirement in requirements}
    # The pipeline stores US100 under its canonical name NAS100; coverage
    # checks and downloads must target that dataset (#488).
    assert by_symbol == {"NAS100", "EURUSD"}


def test_unserved_forex_pair_does_not_route_to_dukascopy():
    """Forex pairs outside the pipeline's instrument set must not route to
    Dukascopy; they fall through to the generic vendors (#488). EURRUB is a
    real pair the feed no longer lists, so it exercises the unserved path."""
    assert auto_download_source("EURRUB", "1h") == "yfinance"
    # Served crosses route to the pipeline now that the registry covers the
    # full instrument set (#488).
    assert auto_download_source("EURGBP", "1h") == "dukascopy"


def test_us_equity_calendar_rejects_dukascopy_aliases(tmp_path):
    """Legacy spellings must stay recognized as Dukascopy symbols so they do
    not fall through to the US-equity venue calendar (#488)."""
    for alias in ("US100", "USTEC", "US500", "USOIL", "UKOIL"):
        assert _uses_us_equity_calendar(alias, "1h", data_dir=tmp_path) is False


def test_exotic_currency_pairs_stay_forex_not_us_equity(tmp_path):
    """Pairs quoting a currency outside ``FX_CURRENCY_CODES`` (BDT, XOF) are
    still forex. The strict both-halves ISO check must not re-admit them as
    US-equity tickers: the stock pattern accepts any 6-letter symbol, so a
    False here silently applies the US calendar to forex coverage (#488)."""
    for pair in ("USDBDT", "EURXOF"):
        assert is_forex_symbol(pair) is True
        assert _uses_us_equity_calendar(pair, "1h", data_dir=tmp_path) is False
        assert is_us_intraday_stock(pair, "1h") is False
    # A six-letter equity ticker with no currency-code half stays out of the
    # forex bucket - that strictness is what keeps NVIDIA/GOLD out.
    assert is_forex_symbol("NVIDIA") is False


def test_currency_half_symbol_without_metadata_is_forex_not_equity():
    """Pin the accepted ambiguity in ``is_forex_symbol``: a six-letter
    all-alpha symbol with ONE ISO currency half and no venue metadata is
    classed forex, because exotic pairs like ``USDBDT``/``EURXOF`` are NOT
    in the Dukascopy registry and would otherwise be misread as US stocks.
    A real equity in this shape is indistinguishable by symbol alone - the
    disambiguator is ``_segment_venue_metadata``, which ``_uses_us_equity_
    calendar`` consults BEFORE this heuristic, and the yfinance fallback in
    ``auto_download_source`` for whatever is left (#488 pre-mortem)."""
    for symbol in ("EURXYZ", "ABCGBP"):
        assert is_forex_symbol(symbol) is True
        assert is_us_intraday_stock(symbol, "1h") is False
        assert auto_download_source(symbol, "1h") == "yfinance"


def test_mn1_coverage_surrogate_is_not_public():
    """The 30-day ``mn1`` spacing surrogate is coverage math only — monthly
    bars are 28-31 days and must never act as a bar length on execution
    paths. It stays private so no other module can import it as one (#488
    pre-mortem)."""
    import data_tools.auto_download as auto_download

    assert not hasattr(auto_download, "MN1_NOMINAL_MINUTES")
    # The public mapping still carries it for coverage/density callers.
    assert auto_download.TIMEFRAME_MINUTES["mn1"] == 43200.0


def test_download_dukascopy_pipeline_missing_rejects_unsupported_timeframe(tmp_path):
    """The auto-download route must refuse timeframes the pipeline does not
    publish instead of letting them reach ``update_dataset`` (#488)."""
    for timeframe in ("2h", "12h", "bogus"):
        with pytest.raises(ValueError, match="does not provide timeframe"):
            _download_dukascopy_pipeline_missing(
                data_root=tmp_path,
                symbol="EURUSD",
                timeframe=timeframe,
                start=None,
                end=None,
            )


def test_download_dukascopy_pipeline_missing_rejects_unserved_symbol(tmp_path):
    """Symbols outside the pipeline's instrument set fail before any fetch
    (#488)."""
    with pytest.raises(ValueError, match="does not serve symbol 'EURRUB'"):
        _download_dukascopy_pipeline_missing(
            data_root=tmp_path,
            symbol="EURRUB",
            timeframe="1h",
            start=None,
            end=None,
        )


def test_download_dukascopy_pipeline_missing_calls_update_dataset(
    tmp_path, monkeypatch
):
    """The helper routes to ``pipeline.update_dataset`` with the canonical
    symbol, the requested start, and an exclusive end derived from the
    inclusive caller-facing bound (#488)."""
    from data_tools.dukascopy import pipeline as dukascopy_pipeline

    calls: list[dict] = []

    def fake_update_dataset(data_root, **kwargs):
        calls.append({"data_root": data_root, **kwargs})
        return dukascopy_pipeline.UpdateReport(root=data_root)

    monkeypatch.setattr(
        dukascopy_pipeline, "update_dataset", fake_update_dataset
    )

    _download_dukascopy_pipeline_missing(
        data_root=tmp_path,
        symbol="US100",
        timeframe="1h",
        start="2024-01-01",
        end="2024-01-31",
    )

    assert calls == [
        {
            "data_root": tmp_path,
            "symbols": ["NAS100"],
            "timeframes": ["1h"],
            "start": "2024-01-01",
            "end": "2024-02-01",
        }
    ]


def test_download_dukascopy_pipeline_missing_open_ended_end(tmp_path, monkeypatch):
    """A missing end stays open-ended (pipeline default: last complete UTC
    day) rather than being fabricated (#488)."""
    from data_tools.dukascopy import pipeline as dukascopy_pipeline

    calls: list[dict] = []

    def fake_update_dataset(data_root, **kwargs):
        calls.append(kwargs)
        return dukascopy_pipeline.UpdateReport(root=data_root)

    monkeypatch.setattr(
        dukascopy_pipeline, "update_dataset", fake_update_dataset
    )

    _download_dukascopy_pipeline_missing(
        data_root=tmp_path,
        symbol="EURUSD",
        timeframe="1h",
        start=None,
        end=None,
    )

    assert calls[0]["end"] is None
    assert calls[0]["start"] is None


def test_mn1_coverage_entries_use_nominal_month_spacing():
    """Monthly coverage math runs on a nominal 30-day spacing (real months
    vary 28-31d); pinning the value keeps a silent edit from flipping
    auto-download coverage verdicts (#488)."""
    from data_tools import auto_download

    assert "mn1" in auto_download.TIMEFRAME_ORDER
    assert auto_download.TIMEFRAME_ORDER[-1] == "mn1"
    assert auto_download.TIMEFRAME_MINUTES["mn1"] == 43200.0
    # Pin every nominal spacing, not just the key set: the import-time
    # assert only proves coverage, so a wrong VALUE would slip through and
    # silently skew gap/density verdicts (#488 pre-mortem).
    assert auto_download.TIMEFRAME_MINUTES == {
        "1m": 1.0,
        "5m": 5.0,
        "15m": 15.0,
        "30m": 30.0,
        "1h": 60.0,
        "4h": 240.0,
        "1d": 1440.0,
        "1w": 10080.0,
        "mn1": 43200.0,
    }


def test_every_store_timeframe_has_explicit_nominal_days():
    """``timeframe_nominal_days`` must size EVERY store timeframe
    explicitly — a future unit-first label (like ``mn1`` was) that misses
    its branch falls through to the 1.0-day default and silently skews
    gap/coverage math (#489 pre-mortem)."""
    from data_tools import auto_download
    from shared.constants import STORE_TIMEFRAMES

    expected = {
        "tick": 1.0 / 86_400.0,
        "s1": 1.0 / 86_400.0,
        "1m": 1.0 / 1440.0,
        "5m": 5.0 / 1440.0,
        "15m": 15.0 / 1440.0,
        "30m": 30.0 / 1440.0,
        "1h": 1.0 / 24.0,
        "4h": 4.0 / 24.0,
        "1d": 1.0,
        "1w": 7.0,
        "mn1": 30.0,
    }
    assert set(expected) == set(STORE_TIMEFRAMES)
    for tf in STORE_TIMEFRAMES:
        assert auto_download.timeframe_nominal_days(tf) == expected[tf], tf


def test_download_dukascopy_pipeline_missing_accepts_genesis_timeframe(
    tmp_path, monkeypatch
):
    """Genesis spellings (``m5``, ``h4`` …) normalize onto the platform
    tokens the pipeline whitelist serves (#488)."""
    from data_tools.dukascopy import pipeline as dukascopy_pipeline

    calls: list[dict] = []

    def fake_update_dataset(data_root, **kwargs):
        calls.append(kwargs)
        return dukascopy_pipeline.UpdateReport(root=data_root)

    monkeypatch.setattr(
        dukascopy_pipeline, "update_dataset", fake_update_dataset
    )

    _download_dukascopy_pipeline_missing(
        data_root=tmp_path,
        symbol="EURUSD",
        timeframe="m5",
        start=None,
        end=None,
    )

    assert calls[0]["timeframes"] == ["5m"]


class TestParquetTimestampBounds:
    """The shared boundary-reader contract, pinned per caller.

    ``_parquet_timestamp_bounds`` is what coverage checks use to decide what
    is already stored, so the files-without-statistics rule and the I/O
    pattern of the statistics path are both load-bearing (DV-B17).
    """

    @staticmethod
    def _multi_group_file(path, *, write_statistics: bool):
        import pyarrow as pa
        import pyarrow.parquet as pq

        table = pa.Table.from_pandas(
            pd.DataFrame(
                {
                    "timestamp": pd.to_datetime(
                        ["2024-01-01T00:00Z", "2024-01-02T00:00Z",
                         "2024-06-01T00:00Z", "2024-06-30T00:00Z"],
                        utc=True,
                    ),
                    "close": [1.0, 2.0, 3.0, 4.0],
                }
            ),
            preserve_index=False,
        )
        pq.write_table(
            table, path, row_group_size=2, write_statistics=write_statistics
        )

    def test_without_statistics_uses_boundary_rows(self, tmp_path):
        """A file written without statistics still gets bounds — from the
        first row of the first row group and the last row of the last."""
        from data_tools.auto_download import _parquet_timestamp_bounds

        path = tmp_path / "1m.parquet"
        self._multi_group_file(path, write_statistics=False)

        bounds = _parquet_timestamp_bounds(path)
        assert bounds == (
            pd.Timestamp("2024-01-01T00:00Z"),
            pd.Timestamp("2024-06-30T00:00Z"),
        )

    def test_with_statistics_reads_only_the_last_row_group(self, tmp_path, monkeypatch):
        """The stale-statistics risk lives at the tail: with complete
        statistics the leading row group must not be read."""
        import pyarrow.parquet as pq

        from data_tools.auto_download import _parquet_timestamp_bounds

        path = tmp_path / "1m.parquet"
        self._multi_group_file(path, write_statistics=True)
        real = pq.ParquetFile(str(path))
        assert real.metadata.num_row_groups > 1
        reads: list[int] = []

        class _RecordingParquetFile:
            def __init__(self):
                self._real = real
                self.metadata = real.metadata
                self.schema_arrow = real.schema_arrow

            def read_row_group(self, index, columns=None):
                reads.append(index)
                return self._real.read_row_group(index, columns=columns)

        monkeypatch.setattr(
            pq, "ParquetFile", lambda path, *a, **kw: _RecordingParquetFile()
        )

        bounds = _parquet_timestamp_bounds(path)
        assert bounds == (
            pd.Timestamp("2024-01-01T00:00Z"),
            pd.Timestamp("2024-06-30T00:00Z"),
        )
        assert reads == [real.metadata.num_row_groups - 1]

    def test_unreadable_file_raises_no_coverage_error(self, tmp_path, caplog):
        """An unreadable file is a warning plus ``None`` — the coverage check
        must degrade, not crash the download run."""
        from data_tools.auto_download import _parquet_timestamp_bounds

        path = tmp_path / "corrupt.parquet"
        path.write_bytes(b"not a parquet file")

        with caplog.at_level("WARNING", logger="data_tools.auto_download"):
            bounds = _parquet_timestamp_bounds(path)

        assert bounds is None
        assert any(
            "Could not inspect OHLCV timestamps" in record.getMessage()
            for record in caplog.records
        )
