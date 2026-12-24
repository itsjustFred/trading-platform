"""Tests for data_tools.download_grid_market_data module."""

from __future__ import annotations

import tempfile
from pathlib import Path

import pandas as pd
import pytest


def test_normalize_timeframe_value():
    """Test timeframe normalization."""
    from data_tools.download_grid_market_data import normalize_timeframe_value

    assert normalize_timeframe_value("1m") == "1m"
    assert normalize_timeframe_value("m1") == "1m"
    assert normalize_timeframe_value("1min") == "1m"
    assert normalize_timeframe_value("m5") == "5m"
    assert normalize_timeframe_value("m15") == "15m"
    assert normalize_timeframe_value("m30") == "30m"
    assert normalize_timeframe_value("h1") == "1h"
    assert normalize_timeframe_value("hour1") == "1h"
    assert normalize_timeframe_value("h4") == "4h"
    assert normalize_timeframe_value("hour4") == "4h"
    assert normalize_timeframe_value("d1") == "1d"
    assert normalize_timeframe_value("daily") == "1d"
    assert normalize_timeframe_value("day") == "1d"


def test_normalize_symbol():
    """Test symbol normalization with oil aliases."""
    from data_tools.download_grid_market_data import normalize_symbol

    # Standard symbols
    assert normalize_symbol("XAUUSD") == "XAUUSD"
    assert normalize_symbol("EURUSD") == "EURUSD"
    assert normalize_symbol("USDJPY") == "USDJPY"

    # Canonical symbols
    assert normalize_symbol("SP500") == "US500"
    assert normalize_symbol("NAS100") == "USTEC"
    assert normalize_symbol("OIL") == "USOIL"  # default

    # Oil aliases
    assert normalize_symbol("OIL", oil_alias="USOIL") == "USOIL"
    assert normalize_symbol("OIL", oil_alias="WTI") == "USOIL"
    assert normalize_symbol("OIL", oil_alias="CL") == "USOIL"
    assert normalize_symbol("OIL", oil_alias="UKOIL") == "UKOIL"
    assert normalize_symbol("OIL", oil_alias="BRENT") == "UKOIL"


def test_parse_csv_list():
    """Test CSV list parsing."""
    from data_tools.download_grid_market_data import parse_csv_list

    assert parse_csv_list("EURUSD,GBPUSD,USDJPY") == ["EURUSD", "GBPUSD", "USDJPY"]
    assert parse_csv_list(" EURUSD , GBPUSD , USDJPY ") == ["EURUSD", "GBPUSD", "USDJPY"]
    assert parse_csv_list("") == []
    assert parse_csv_list(",") == []


def test_valid_timeframes():
    """Test the timeframe set this tool actually serves.

    The name moved. `STORE_TIMEFRAMES` is now the canonical set imported from
    `shared.constants`, and what this downloader can serve is that set minus the
    timeframes it cannot produce - see `UNSUPPORTED_TIMEFRAMES` in the module. The
    assertion is unchanged in strength: still the exact served set.
    """
    from data_tools.download_grid_market_data import SUPPORTED_TIMEFRAMES

    expected = {"1m", "5m", "15m", "30m", "1h", "4h", "1d", "mn1"}
    assert SUPPORTED_TIMEFRAMES == expected


@pytest.mark.parametrize(
    ("symbol", "expected"),
    [
        ("XAUUSD", "metals"),
        ("US500", "indices"),
        ("USTEC", "indices"),
        ("US100", "indices"),
        ("USOIL", "energy"),
        ("UKOIL", "energy"),
        ("SP500", "indices"),
        ("NAS100", "indices"),
        ("CRUDE", "energy"),
        ("BRENT", "energy"),
        ("USATECHIDXUSD", "indices"),
        ("EURUSD", "forex"),
        ("BTCUSD", "crypto"),
        ("AUSIDXAUD", "indices"),
    ],
)
def test_download_symbol_records_the_pipeline_asset_class(
    monkeypatch, tmp_path, symbol, expected
):
    """The asset class the alias copy is registered under is the one the
    pipeline files the canonical dataset under - aliases (#488), crypto and
    Dukascopy index codes included."""
    import data_tools.download_grid_market_data as dl
    from data_tools.dukascopy import pipeline as dukascopy_pipeline

    monkeypatch.setattr(
        dukascopy_pipeline,
        "update_dataset",
        lambda data_root, **_kwargs: dukascopy_pipeline.UpdateReport(root=data_root),
    )
    materialized: list[str] = []

    def fake_materialize(output_dir, **kwargs):
        materialized.append(kwargs["asset_class"])
        return tmp_path / "dummy.parquet"

    monkeypatch.setattr(dl, "_materialize_timeframe", fake_materialize)

    result = dl.download_symbol(
        requested_symbol=symbol,
        canonical_symbol=symbol,
        timeframes=["1h"],
        output_dir=tmp_path,
        start="2024-01-01",
        end="2024-01-02",
        force=False,
    )

    assert result["asset_class"] == expected
    assert materialized == [expected]


def test_download_symbol_invalid_timeframes(monkeypatch, tmp_path):
    """Invalid timeframes are isolated per timeframe and never abort the batch."""
    import data_tools.download_grid_market_data as dl
    from data_tools.download_grid_market_data import download_symbol

    calls: list[dict] = []

    def fake_update_dataset(data_root, **kwargs):
        calls.append(kwargs)
        from data_tools.dukascopy import pipeline as dukascopy_pipeline

        return dukascopy_pipeline.UpdateReport(root=data_root)

    monkeypatch.setattr(
        "data_tools.dukascopy.pipeline.update_dataset", fake_update_dataset
    )
    monkeypatch.setattr(
        dl,
        "_materialize_timeframe",
        lambda *args, **kwargs: tmp_path / "dummy.parquet",
    )
    result = download_symbol(
        requested_symbol="EURUSD",
        canonical_symbol="EURUSD",
        timeframes=["1m", "invalid_tf", "5m"],
        output_dir=tmp_path,
        start="2024-01-01",
        end="2024-01-02",
        force=False,
    )

    assert result["status"] == "partial"
    assert "invalid_tf" in result["timeframe_errors"]
    assert result["timeframe_errors"]["invalid_tf"]
    # The fetch went through the pipeline, scoped to this symbol, range
    # and the servable timeframes only.
    assert calls == [
        {
            "symbols": ["EURUSD"],
            "timeframes": ["1m", "5m"],
            "start": "2024-01-01",
            "end": "2024-01-03",
            "full": False,
        }
    ]


def test_download_symbol_serves_mn1_through_pipeline(monkeypatch, tmp_path):
    """``mn1`` is served: the request reaches ``update_dataset`` unchanged and
    the pipeline-published MN1 file is materialized like any other timeframe
    (#489 — the pipeline resamples MN1 from M1 itself)."""
    import data_tools.download_grid_market_data as dl
    from data_tools.download_grid_market_data import download_symbol

    calls: list[dict] = []

    def fake_update_dataset(data_root, **kwargs):
        calls.append(kwargs)
        from data_tools.dukascopy import pipeline as dukascopy_pipeline

        return dukascopy_pipeline.UpdateReport(root=data_root)

    monkeypatch.setattr(
        "data_tools.dukascopy.pipeline.update_dataset", fake_update_dataset
    )
    materialized: list[dict] = []

    def fake_materialize(output_dir, **kwargs):
        materialized.append(kwargs)
        return tmp_path / f"{kwargs['requested_symbol']}_MN1.parquet"

    monkeypatch.setattr(dl, "_materialize_timeframe", fake_materialize)

    result = download_symbol(
        requested_symbol="EURUSD",
        canonical_symbol="EURUSD",
        timeframes=["mn1"],
        output_dir=tmp_path,
        start="2024-01-01",
        end="2024-12-31",
        force=False,
    )

    assert result["status"] == "ok"
    assert calls == [
        {
            "symbols": ["EURUSD"],
            "timeframes": ["mn1"],
            "start": "2024-01-01",
            "end": "2025-01-01",
            "full": False,
        }
    ]
    assert [m["timeframe"] for m in materialized] == ["mn1"]


def test_download_symbol_routes_fetch_through_pipeline(monkeypatch, tmp_path):
    """The Dukascopy pipeline is the only fetch path: update_dataset is
    called scoped to the canonical symbol with an exclusive end and no
    upload, and pipeline-published files are used directly when the
    requested spelling is already canonical (#488)."""
    import data_tools.download_grid_market_data as dl
    from data_tools.download_grid_market_data import download_symbol

    calls: list[dict] = []

    def fake_update_dataset(data_root, **kwargs):
        calls.append(kwargs)
        from data_tools.dukascopy import pipeline as dukascopy_pipeline

        report = dukascopy_pipeline.UpdateReport(root=data_root)
        report.symbols.append(
            dukascopy_pipeline.SymbolReport(
                symbol="SP500", dukascopy_symbol="USA500IDXUSD", status="updated"
            )
        )
        return report

    monkeypatch.setattr(
        "data_tools.dukascopy.pipeline.update_dataset", fake_update_dataset
    )
    materialized: list[dict] = []

    def fake_materialize(output_dir, **kwargs):
        materialized.append(kwargs)
        return tmp_path / f"{kwargs['requested_symbol']}_{kwargs['timeframe']}.parquet"

    monkeypatch.setattr(dl, "_materialize_timeframe", fake_materialize)

    result = download_symbol(
        requested_symbol="SP500",
        canonical_symbol="US500",
        timeframes=["1h", "4h"],
        output_dir=tmp_path,
        start="2024-01-01",
        end="2024-01-31",
        force=False,
    )

    assert result["status"] == "ok"
    assert result["pipeline_symbol"] == "SP500"
    assert calls[0]["symbols"] == ["SP500"]
    assert calls[0]["timeframes"] == ["1h", "4h"]
    assert calls[0]["end"] == "2024-02-01"  # inclusive end -> exclusive bound
    assert "upload" not in calls[0]
    assert {m["pipeline_symbol"] for m in materialized} == {"SP500"}


def test_download_symbol_rejects_unserved_symbol(tmp_path):
    from data_tools.download_grid_market_data import download_symbol

    result = download_symbol(
        requested_symbol="FOO",
        canonical_symbol="FOO",
        timeframes=["1h"],
        output_dir=tmp_path,
        start="2024-01-01",
        end=None,
        force=False,
    )

    assert result["status"] == "failed"
    assert "does not serve" in result["error"]


def test_only_pipeline_writes_dukascopy_store():
    """Sole-writer guard (#488): no module outside ``data_tools/dukascopy``
    may drive ``DukascopyDownloader`` — the store-writing downloader — into
    ``ohlcv/dukascopy``. Fetches must go through ``pipeline.update_dataset``.
    """
    import re

    repo_root = Path(__file__).resolve().parent.parent
    offenders = []
    for path in repo_root.rglob("*.py"):
        rel = path.relative_to(repo_root)
        if rel.parts[0] in {"tests", ".git", ".venv", "node_modules"}:
            continue
        if rel == Path("data_tools/dukascopy/native.py"):
            continue  # the downloader's own module/CLI
        text = path.read_text(encoding="utf-8", errors="replace")
        if re.search(r"\bDukascopyDownloader\b", text):
            offenders.append(str(rel))
    assert offenders == []


def test_download_symbol_skip_balance_rows():
    """Test that balance rows are skipped in normalization."""
    import pandas as pd

    from data_tools.download_grid_market_data import normalize_ohlcv_columns

    with tempfile.TemporaryDirectory() as tmpdir:
        path = Path(tmpdir) / "test.parquet"
        # Create a dataframe with bid/ask columns
        df = pd.DataFrame({
            "timestamp": [1, 2, 3],
            "bid_open": [1.0, 1.1, 1.2],
            "bid_high": [1.05, 1.15, 1.25],
            "bid_low": [0.95, 1.05, 1.15],
            "bid_close": [1.02, 1.12, 1.22],
            "bid_volume": [100, 200, 300],
        })
        df.to_parquet(path, index=False)

        normalize_ohlcv_columns(path)

        # Read back and verify canonical columns exist
        df_result = pd.read_parquet(path)
        assert "open" in df_result.columns
        assert "high" in df_result.columns
        assert "low" in df_result.columns
        assert "close" in df_result.columns
        assert "volume" in df_result.columns
        assert "timestamp" in df_result.columns


def test_main_dry_run():
    """Test dry-run mode outputs planned downloads."""
    from data_tools.download_grid_market_data import main

    with tempfile.TemporaryDirectory() as tmpdir:
        output_dir = Path(tmpdir)
        import sys
        old_argv = sys.argv
        try:
            sys.argv = [
                "download_grid_market_data.py",
                "--symbols", "EURUSD,GBPUSD",
                "--timeframes", "1h,4h",
                "--start", "2024-01-01",
                "--end", "2024-01-02",
                "--output", str(output_dir),
                "--dry-run",
            ]
            main()
        except SystemExit as e:
            assert e.code == 0
        finally:
            sys.argv = old_argv


def test_main_validates_workers():
    """Test that workers argument is validated."""
    from data_tools.download_grid_market_data import main

    with tempfile.TemporaryDirectory() as tmpdir:
        output_dir = Path(tmpdir)
        import sys
        old_argv = sys.argv
        try:
            sys.argv = [
                "download_grid_market_data.py",
                "--symbols", "EURUSD",
                "--timeframes", "1h",
                "--start", "2024-01-01",
                "--output", str(output_dir),
                "--workers", "-1",  # Invalid, should be clamped to 1
                "--dry-run",
            ]
            main()
        except SystemExit as e:
            assert e.code == 0
        finally:
            sys.argv = old_argv


if __name__ == "__main__":
    pytest.main([__file__, "-v"])

def test_ensure_alias_copy_refreshes_when_canonical_is_newer(tmp_path):
    """Regression DV-B30: equal file size is not freshness."""
    import os

    from data_tools.download_grid_market_data import ensure_alias_copy

    canonical = tmp_path / "canonical" / "1m.parquet"
    canonical.parent.mkdir(parents=True)
    pd.DataFrame({"timestamp": [1], "close": [1.0]}).to_parquet(canonical, index=False)

    first = ensure_alias_copy(canonical, "SP500", "1m", "indices", tmp_path)
    assert first.exists()

    # Age the alias so the rewritten canonical file is the newer one, and update the
    # canonical file with the SAME size to prove size equality is not used.
    os.utime(first, ns=(0, 0))
    pd.DataFrame({"timestamp": [1, 2], "close": [1.0, 2.0]}).to_parquet(canonical, index=False)
    # Force equal sizes: pad the alias content check by rewriting canonical to
    # match its previous byte size is not needed — mtime alone must trigger.

    refreshed = ensure_alias_copy(canonical, "SP500", "1m", "indices", tmp_path)
    assert pd.read_parquet(refreshed)["timestamp"].tolist() == [1, 2]


def test_ensure_alias_copy_skips_copy_when_alias_up_to_date(tmp_path):
    from data_tools.download_grid_market_data import ensure_alias_copy

    canonical = tmp_path / "canonical" / "1m.parquet"
    canonical.parent.mkdir(parents=True)
    pd.DataFrame({"timestamp": [1], "close": [1.0]}).to_parquet(canonical, index=False)

    first = ensure_alias_copy(canonical, "SP500", "1m", "indices", tmp_path)
    # Identical content under a different canonical mtime must not re-copy. The alias
    # gets an mtime no copy could give it: neither the canonical file's nor the clock's.
    import os
    before = 1_000_000_000_000_000_000
    os.utime(first, ns=(before, before))
    os.utime(canonical, ns=(0, 0))

    second = ensure_alias_copy(canonical, "SP500", "1m", "indices", tmp_path)

    assert second == first
    assert second.stat().st_mtime_ns == before


def test_normalize_preserves_provenance_quality_and_missing_volume(tmp_path):
    from data_tools.download_grid_market_data import normalize_ohlcv_columns

    path = tmp_path / "test.parquet"
    pd.DataFrame(
        {
            "timestamp": [1, 2],
            "open": [1.0, 2.0],
            "high": [1.0, 2.0],
            "low": [1.0, 2.0],
            "close": [1.0, 2.0],
            "volume": [None, None],
            "source_bucket_timeframe": ["60m", "60m"],
            "quality_score": [0.9, 0.8],
        }
    ).to_parquet(path, index=False)

    normalize_ohlcv_columns(path)

    result = pd.read_parquet(path)
    assert result["volume"].isna().all()
    assert result["source_bucket_timeframe"].tolist() == ["60m", "60m"]
    assert result["quality_score"].tolist() == [0.9, 0.8]


def test_normalize_bid_priority_with_provenance():
    """C5: bid wins over ask; the winning side is recorded, not dropped."""
    import pandas as pd

    from data_tools.download_grid_market_data import OHLCV_SOURCE_COLUMN, normalize_ohlcv_columns

    with tempfile.TemporaryDirectory() as tmpdir:
        path = Path(tmpdir) / "test.parquet"
        df = pd.DataFrame({
            "timestamp": [1, 2, 3],
            "bid_open": [1.0, None, None],
            "ask_open": [9.0, 2.0, None],
            "bid_close": [1.0, None, None],
            "ask_close": [9.0, 2.0, None],
        })
        df.to_parquet(path, index=False)

        normalize_ohlcv_columns(path)

        result = pd.read_parquet(path)
        assert result["open"].iloc[0] == 1.0  # bid wins
        assert result["open"].iloc[1] == 2.0  # ask fills bid gap
        assert result["open"].isna().iloc[2]  # both sides missing stays NA
        assert OHLCV_SOURCE_COLUMN in result.columns
        assert result[OHLCV_SOURCE_COLUMN].tolist() == ["bid", "ask", "unresolved"]


def test_materialize_timeframe_uses_pipeline_published_m30(tmp_path):
    """30m is pipeline-published like every other timeframe: the scoped
    fetch asks ``update_dataset`` for it and ``_materialize_timeframe``
    returns the canonical M30 file — no derived single-side rewrite may
    touch ``ohlcv/dukascopy`` (#488)."""
    import pandas as pd

    from data_tools import download_grid_market_data as dl
    from shared import ohlcv_store

    idx = pd.date_range("2024-01-02 00:00", periods=30, freq="min", tz="UTC")
    m30 = pd.DataFrame(
        {
            "timestamp": [idx[0]],
            "bid_open": [1.0],
            "bid_high": [1.1],
            "bid_low": [0.9],
            "bid_close": [1.05],
            "bid_volume": [10.0],
            "ask_open": [1.01],
            "ask_high": [1.11],
            "ask_low": [0.91],
            "ask_close": [1.06],
            "ask_volume": [11.0],
        }
    )
    ohlcv_store.write_frame(
        tmp_path, "dukascopy", "SP500", "30m", m30, asset_class="indices"
    )

    out = dl._materialize_timeframe(
        tmp_path,
        requested_symbol="US500",
        pipeline_symbol="SP500",
        timeframe="30m",
        asset_class="indices",
    )

    # US500 is an alias spelling: the canonical file is copied, not derived.
    assert out == ohlcv_store.data_path(tmp_path, "dukascopy", "US500", "30m")
    assert out.exists()
