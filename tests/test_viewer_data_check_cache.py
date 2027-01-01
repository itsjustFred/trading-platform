"""The run form's data check builds the availability index once per store state."""

from __future__ import annotations

import asyncio
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import pandas as pd
import pytest

import viewer.http_helpers as helpers
from shared import ohlcv_store
from viewer.routers import data as data_router


def _write(root: Path, symbol: str, days: int, start: str = "2024-01-01") -> None:
    stamps = pd.date_range(start, periods=days, freq="D", tz="UTC")
    frame = pd.DataFrame(
        {"timestamp": stamps, "open": 1.0, "high": 2.0, "low": 0.5, "close": 1.5, "volume": 1.0}
    )
    ohlcv_store.write_frame(root, "testsrc", symbol, "1d", frame, asset_class="equity")


@pytest.fixture
def store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(helpers, "DATA_DIR", tmp_path)
    helpers._invalidate_data_views_cache()
    _write(tmp_path, "AAA", 60)
    return tmp_path


@pytest.fixture
def builds(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Names of the threads that built an index."""
    threads: list[str] = []
    build = helpers._build_ohlcv_availability_index

    def recording() -> dict[tuple[str, str], dict[str, Any]]:
        threads.append(threading.current_thread().name)
        return build()

    monkeypatch.setattr(helpers, "_build_ohlcv_availability_index", recording)
    return threads


def _check(symbol: str, start: str = "2024-01-05", end: str = "2024-01-20") -> dict[str, Any]:
    return asyncio.run(data_router.data_check(symbol, "1d", start, end))


def test_checks_of_an_unchanged_store_build_one_index(store: Path, builds: list[str]) -> None:
    _write(store, "BBB", 10)
    fresh = helpers._build_ohlcv_availability_index()
    builds.clear()
    for _ in range(3):
        for symbol, start, end in (
            ("AAA", "2024-01-05", "2024-01-20"),
            ("BBB", "2024-01-05", "2024-01-20"),
            ("CCC", "2024-01-05", "2024-01-20"),
            ("AAA", "", ""),
        ):
            uncached = helpers._data_check_result(
                symbol=symbol,
                timeframe="1d",
                start=start,
                end=end,
                availability_index=fresh,
            )
            assert _check(symbol, start, end) == uncached
    assert _check("AAA")["available"] is True
    assert _check("BBB")["missing_range"] == {"start": "2024-01-10", "end": "2024-01-20"}
    assert _check("CCC")["available"] is False
    assert len(builds) == 1


def test_a_changed_store_is_seen_by_the_next_check(store: Path) -> None:
    assert _check("NEW")["available"] is False
    _write(store, "NEW", 60)
    assert _check("NEW")["available"] is True
    manifest = ohlcv_store.read_manifest(store, "testsrc")
    del manifest["NEW"]
    ohlcv_store.write_manifest(store, "testsrc", manifest)
    assert _check("NEW")["available"] is False


def test_dropping_the_data_views_drops_the_index(store: Path, builds: list[str]) -> None:
    _check("AAA")
    helpers._invalidate_data_views_cache()
    _check("AAA")
    assert len(builds) == 2


def test_parallel_checks_wait_for_one_build(
    store: Path, builds: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    entries = helpers._cached_catalog_ohlcv_entries

    def slow() -> list[dict[str, Any]]:
        time.sleep(0.2)
        return entries()

    monkeypatch.setattr(helpers, "_cached_catalog_ohlcv_entries", slow)
    with ThreadPoolExecutor(8) as pool:
        indexes = list(pool.map(lambda _n: helpers._cached_ohlcv_availability_index(), range(8)))
    assert len(builds) == 1
    assert all(index is indexes[0] for index in indexes)


def test_the_index_is_not_built_on_the_event_loop(store: Path, builds: list[str]) -> None:
    _check("AAA")
    assert builds
    assert threading.current_thread().name not in builds


def test_a_change_during_the_build_is_seen_next_time(
    store: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    build = helpers._build_ohlcv_availability_index
    changed = False

    def changing() -> dict[tuple[str, str], dict[str, Any]]:
        nonlocal changed
        index = build()
        if not changed:
            changed = True
            _write(store, "LATE", 60)
        return index

    monkeypatch.setattr(helpers, "_build_ohlcv_availability_index", changing)
    assert _check("LATE")["available"] is False
    assert _check("LATE")["available"] is True


def test_a_failed_build_is_not_remembered(store: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    with monkeypatch.context() as patch:

        def broken() -> dict[tuple[str, str], dict[str, Any]]:
            raise OSError("disk gone")

        patch.setattr(helpers, "_build_ohlcv_availability_index", broken)
        with pytest.raises(OSError, match="disk gone"):
            _check("AAA")
    assert _check("AAA")["available"] is True


def test_dropping_the_data_views_does_not_wait_for_a_build(
    store: Path, builds: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Routes drop them on the event loop, which must not stand still for a build."""
    build = helpers._build_ohlcv_availability_index
    started, finish = threading.Event(), threading.Event()

    def held() -> dict[tuple[str, str], dict[str, Any]]:
        started.set()
        assert finish.wait(30)
        return build()

    monkeypatch.setattr(helpers, "_build_ohlcv_availability_index", held)
    with ThreadPoolExecutor(2) as pool:
        try:
            check = pool.submit(helpers._cached_ohlcv_availability_index)
            assert started.wait(30)
            pool.submit(helpers._invalidate_data_views_cache).result(timeout=5)
            assert not check.done()
        finally:
            finish.set()
        assert check.result(timeout=30)
    # The build began before the drop, so its result is not kept.
    helpers._cached_ohlcv_availability_index()
    assert len(builds) == 2


def test_an_empty_index_is_not_remembered(store: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The scan turns a passing disk error into an empty listing."""
    with monkeypatch.context() as patch:

        def broken(*_args: Any, **_kwargs: Any) -> list[Any]:
            raise OSError("too many open files")

        patch.setattr(ohlcv_store, "list_datasets", broken)
        assert _check("AAA")["available"] is False
    assert _check("AAA")["available"] is True
