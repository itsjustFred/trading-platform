from __future__ import annotations

import sys
import types
from pathlib import Path
from threading import Event

import pandas as pd


def test_native_downloader_accepts_control_events_and_reports_progress(
    monkeypatch, tmp_path: Path
):
    import data_tools.dukascopy.native as native

    monkeypatch.setattr(native, "DATA_DIR", tmp_path)
    monkeypatch.setattr(native, "SOURCE_META_PATH", tmp_path / "source_meta.json")
    monkeypatch.setattr(native, "GENESIS_PATH", tmp_path / "dukascopy_genesis.json")
    monkeypatch.setattr(native, "_load_genesis_index", lambda: {})
    monkeypatch.setattr(native, "_load_source_meta_index", lambda: {})
    monkeypatch.setattr(native, "_write_source_meta_index", lambda payload: None)
    monkeypatch.setattr(
        native,
        "generate_minute_urls",
        lambda instrument, start_dt, end_dt, price_type="bid": [(start_dt, "https://example.com/test.bi5")],
    )

    seen: dict[str, object] = {}
    progress_updates: list[tuple[float, str]] = []

    async def fake_download_bi5_files(
        urls,
        batch_size=10,
        max_retries=3,
        *,
        pipeline_batches=1,
        pause_ms=1000,
        report_progress=None,
        progress_unit="files",
        stop_event=None,
        pause_event=None,
        log_callback=None,
    ):
        seen["urls"] = urls
        seen["stop_event"] = stop_event
        seen["pause_event"] = pause_event
        seen["batch_size"] = batch_size
        seen["pipeline_batches"] = pipeline_batches
        seen["pause_ms"] = pause_ms
        seen["progress_unit"] = progress_unit
        if report_progress is not None:
            report_progress(50.0, "Halfway there")
        return [(urls[0][0], b"placeholder")]

    monkeypatch.setattr(native, "download_bi5_files", fake_download_bi5_files)
    monkeypatch.setattr(
        native,
        "_assemble_candle_dataframe",
        lambda results, decimal_factor: pd.DataFrame(
            {
                "timestamp": pd.to_datetime(["2024-01-01T00:00:00Z", "2024-01-01T00:01:00Z"], utc=True),
                "open": [1.1, 1.2],
                "high": [1.2, 1.3],
                "low": [1.0, 1.1],
                "close": [1.15, 1.25],
                "volume": [10.0, 12.0],
            }
        ),
    )

    downloader = native.DukascopyDownloader()
    pause_event = Event()
    stop_event = Event()

    result = downloader.download(
        "EURUSD",
        "m1",
        tmp_path,
        start="2024-01-01",
        end="2024-01-01",
        pause_event=pause_event,
        stop_event=stop_event,
        report_progress=lambda pct, msg: progress_updates.append((pct, msg)),
        pipeline_batches=3,
    )

    assert result.symbol == "EURUSD"
    assert seen["pause_event"] is pause_event
    assert seen["stop_event"] is stop_event
    assert seen["batch_size"] == 10
    assert seen["pipeline_batches"] == 3
    assert seen["pause_ms"] == 1000
    assert seen["progress_unit"] == "days"
    assert any(pct == 0.0 for pct, _ in progress_updates)
    assert any("Halfway there" in msg for _, msg in progress_updates)
    assert progress_updates[-1][0] == 100.0


def test_download_bi5_files_batches_and_increases_pause_on_throttle(monkeypatch):
    import data_tools.dukascopy.native as native

    class FakeConnector:
        def __init__(self, *args, **kwargs):
            self.args = args
            self.kwargs = kwargs

    class FakeTimeout:
        def __init__(self, *args, **kwargs):
            self.args = args
            self.kwargs = kwargs

    class FakeClientSession:
        def __init__(self, *args, **kwargs):
            self.args = args
            self.kwargs = kwargs

        async def __aenter__(self):
            return object()

        async def __aexit__(self, exc_type, exc, tb):
            return False

    fake_aiohttp = types.SimpleNamespace(
        TCPConnector=FakeConnector,
        ClientTimeout=FakeTimeout,
        ClientSession=FakeClientSession,
    )
    monkeypatch.setitem(sys.modules, "aiohttp", fake_aiohttp)

    sleep_calls: list[float] = []
    log_lines: list[str] = []
    fetch_calls: list[str] = []

    async def fake_fetch_one(
        session,
        dt,
        url,
        semaphore,
        max_retries=3,
        *,
        pause_event=None,
        stop_event=None,
    ):
        fetch_calls.append(url)
        return native.FetchResult(
            dt=dt,
            data=url.encode("utf-8"),
            throttle_signal=url == "u2",
        )

    async def fake_sleep_with_control(delay_seconds, pause_event, stop_event):
        sleep_calls.append(delay_seconds)

    monkeypatch.setattr(native, "_fetch_one", fake_fetch_one)
    monkeypatch.setattr(native, "_sleep_with_control", fake_sleep_with_control)

    start = pd.Timestamp("2024-01-01T00:00:00Z").to_pydatetime()
    urls = [
        (start, "u1"),
        (start, "u2"),
        (start, "u3"),
    ]

    results = native.asyncio.run(
        native.download_bi5_files(
            urls,
            batch_size=2,
            pause_ms=1000,
            log_callback=log_lines.append,
        )
    )

    assert fetch_calls == ["u1", "u2", "u3"]
    assert results == [
        (start, b"u1"),
        (start, b"u2"),
        (start, b"u3"),
    ]
    assert sleep_calls == [2.0]
    assert any("increasing pause to 2000 ms" in line for line in log_lines)


def test_download_bi5_files_reports_custom_progress_unit(monkeypatch):
    import data_tools.dukascopy.native as native

    class FakeConnector:
        def __init__(self, *args, **kwargs):
            self.args = args
            self.kwargs = kwargs

    class FakeTimeout:
        def __init__(self, *args, **kwargs):
            self.args = args
            self.kwargs = kwargs

    class FakeClientSession:
        def __init__(self, *args, **kwargs):
            self.args = args
            self.kwargs = kwargs

        async def __aenter__(self):
            return object()

        async def __aexit__(self, exc_type, exc, tb):
            return False

    fake_aiohttp = types.SimpleNamespace(
        TCPConnector=FakeConnector,
        ClientTimeout=FakeTimeout,
        ClientSession=FakeClientSession,
    )
    monkeypatch.setitem(sys.modules, "aiohttp", fake_aiohttp)

    async def fake_fetch_one(
        session,
        dt,
        url,
        semaphore,
        max_retries=3,
        *,
        pause_event=None,
        stop_event=None,
    ):
        del session, semaphore, max_retries, pause_event, stop_event
        return native.FetchResult(dt=dt, data=url.encode("utf-8"))

    async def fake_sleep_with_control(delay_seconds, pause_event, stop_event):
        del delay_seconds, pause_event, stop_event
        return None

    monkeypatch.setattr(native, "_fetch_one", fake_fetch_one)
    monkeypatch.setattr(native, "_sleep_with_control", fake_sleep_with_control)

    start = pd.Timestamp("2024-01-01T00:00:00Z").to_pydatetime()
    urls = [(start, "u1"), (start, "u2")]
    updates: list[tuple[float, str]] = []

    native.asyncio.run(
        native.download_bi5_files(
            urls,
            batch_size=2,
            pause_ms=0,
            progress_unit="days",
            report_progress=lambda pct, msg: updates.append((pct, msg)),
        )
    )

    assert updates[-1] == (100.0, "Downloaded 2/2 days")


def test_download_bi5_files_pipelines_multiple_batches_before_pause(monkeypatch):
    import data_tools.dukascopy.native as native

    class FakeConnector:
        def __init__(self, *args, **kwargs):
            self.args = args
            self.kwargs = kwargs

    class FakeTimeout:
        def __init__(self, *args, **kwargs):
            self.args = args
            self.kwargs = kwargs

    class FakeClientSession:
        def __init__(self, *args, **kwargs):
            self.args = args
            self.kwargs = kwargs

        async def __aenter__(self):
            return object()

        async def __aexit__(self, exc_type, exc, tb):
            return False

    fake_aiohttp = types.SimpleNamespace(
        TCPConnector=FakeConnector,
        ClientTimeout=FakeTimeout,
        ClientSession=FakeClientSession,
    )
    monkeypatch.setitem(sys.modules, "aiohttp", fake_aiohttp)

    fetch_calls: list[str] = []
    sleep_calls: list[float] = []

    async def fake_fetch_one(
        session,
        dt,
        url,
        semaphore,
        max_retries=3,
        *,
        pause_event=None,
        stop_event=None,
    ):
        del session, semaphore, max_retries, pause_event, stop_event
        fetch_calls.append(url)
        return native.FetchResult(dt=dt, data=url.encode("utf-8"))

    async def fake_sleep_with_control(delay_seconds, pause_event, stop_event):
        del pause_event, stop_event
        sleep_calls.append(delay_seconds)

    monkeypatch.setattr(native, "_fetch_one", fake_fetch_one)
    monkeypatch.setattr(native, "_sleep_with_control", fake_sleep_with_control)

    start = pd.Timestamp("2024-01-01T00:00:00Z").to_pydatetime()
    urls = [(start, f"u{i}") for i in range(1, 5)]

    results = native.asyncio.run(
        native.download_bi5_files(
            urls,
            batch_size=1,
            pipeline_batches=2,
            pause_ms=500,
        )
    )

    assert [data.decode("utf-8") for _, data in results] == ["u1", "u2", "u3", "u4"]
    assert fetch_calls == ["u1", "u2", "u3", "u4"]
    assert sleep_calls == [0.5]


def test_download_bi5_files_caps_backoff_and_resets_after_cooldown(monkeypatch):
    import data_tools.dukascopy.native as native

    class FakeConnector:
        def __init__(self, *args, **kwargs):
            self.args = args
            self.kwargs = kwargs

    class FakeTimeout:
        def __init__(self, *args, **kwargs):
            self.args = args
            self.kwargs = kwargs

    class FakeClientSession:
        def __init__(self, *args, **kwargs):
            self.args = args
            self.kwargs = kwargs

        async def __aenter__(self):
            return object()

        async def __aexit__(self, exc_type, exc, tb):
            return False

    fake_aiohttp = types.SimpleNamespace(
        TCPConnector=FakeConnector,
        ClientTimeout=FakeTimeout,
        ClientSession=FakeClientSession,
    )
    monkeypatch.setitem(sys.modules, "aiohttp", fake_aiohttp)

    sleep_calls: list[float] = []
    log_lines: list[str] = []

    async def fake_fetch_one(
        session,
        dt,
        url,
        semaphore,
        max_retries=3,
        *,
        pause_event=None,
        stop_event=None,
    ):
        if url == "u1":
            return native.FetchResult(dt=dt, data=b"ok", throttle_signal=True)
        if url == "u2":
            return native.FetchResult(dt=dt, data=b"ok", throttle_signal=True)
        if url == "u3":
            return native.FetchResult(dt=dt, data=b"", throttle_signal=True, cooldown_required=True)
        return native.FetchResult(dt=dt, data=b"ok")

    async def fake_sleep_with_control(delay_seconds, pause_event, stop_event):
        sleep_calls.append(delay_seconds)

    monkeypatch.setattr(native, "_fetch_one", fake_fetch_one)
    monkeypatch.setattr(native, "_sleep_with_control", fake_sleep_with_control)

    start = pd.Timestamp("2024-01-01T00:00:00Z").to_pydatetime()
    urls = [(start, "u1"), (start, "u2"), (start, "u3"), (start, "u4")]

    results = native.asyncio.run(
        native.download_bi5_files(
            urls,
            batch_size=2,
            pause_ms=8000,
            log_callback=log_lines.append,
        )
    )

    assert results == [
        (start, b"ok"),
        (start, b"ok"),
        (start, b""),
        (start, b"ok"),
    ]
    assert sleep_calls == [10.0, 15.0]
    assert any("backoff cap reached at 10000 ms" in line for line in log_lines)
    assert any("starting 15s cooldown and resetting pause" in line for line in log_lines)


def test_zero_volume_buckets_kept_and_flagged() -> None:
    """C5: illiquid time stays visible (flagged), never filtered invisible."""
    import pandas as pd

    from data_tools.dukascopy.native import _ticks_to_ohlcv

    ticks = pd.DataFrame(
        {
            "timestamp": pd.to_datetime(
                ["2024-01-01T00:00:30Z", "2024-01-01T00:01:30Z"], utc=True
            ),
            "bid": [1.0, 1.0],
            "ask": [1.1, 1.1],
            "bid_vol": [0.0, 5.0],
            "ask_vol": [0.0, 5.0],
        }
    )
    out = _ticks_to_ohlcv(ticks, "m1", price_type="bid")
    assert len(out) == 2
    assert "zero_volume_bar" in out.columns
    assert out["zero_volume_bar"].tolist() == [True, False]


def test_get_decimal_factor_rounds_float_factors() -> None:
    """The instruments JSON stores some factors as ``999999.9999999999``;
    ``int()`` truncates them to a non-power-of-ten while ``round()``
    recovers the intended 1000000 (#488 review; mirrors
    ``instruments.registry()`` and the pipeline powers-of-ten test)."""
    import data_tools.dukascopy.native as native

    for instrument in ("audcnh", "czkthb", "czktry", "mxnczk", "mxnthb"):
        assert native.get_decimal_factor(instrument) == 1000000, instrument
    assert native.get_decimal_factor("EURUSD") == 100000
    assert native.get_decimal_factor("NOSUCHINSTRUMENT") == 1
