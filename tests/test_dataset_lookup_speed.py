"""Looking up one symbol must not build the entries of the whole store."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import pytest

from shared import ohlcv_store
from shared.ohlcv_store import DatasetEntry


@pytest.fixture(autouse=True)
def _empty_caches(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ohlcv_store, "_LIST_DATASETS_CACHE", {})
    monkeypatch.setattr(ohlcv_store, "_UNMANIFESTED_CHECKED", {}, raising=False)


def _meta(symbol: str, timeframes: tuple[str, ...], asset_class: str) -> dict[str, Any]:
    return {
        "asset_class": asset_class,
        "files": {
            f"{symbol}_{ohlcv_store.tf_token(timeframe)}.parquet": {
                "rows": 10,
                "first": "2024-01-01T00:00:00+00:00",
                "last": "2024-01-02T00:00:00+00:00",
            }
            for timeframe in timeframes
        },
    }


def _manifest(root: Path, source: str, payload: dict[str, Any]) -> None:
    ohlcv_store.write_manifest(root, source, payload)


@pytest.fixture
def store(tmp_path: Path) -> Path:
    many = {f"S{n:04d}": _meta(f"S{n:04d}", ("1h", "1d"), "equity") for n in range(300)}
    _manifest(tmp_path, "alpha", many | {"EURUSD": _meta("EURUSD", ("1h",), "forex")})
    _manifest(
        tmp_path,
        "beta",
        {
            "S0007": _meta("S0007", ("1h",), "equity"),
            # Two spellings of one symbol, and an entry that is not an object.
            "eurusd": _meta("eurusd", ("1h", "1d"), "forex"),
            "S0008": "broken",
            "\u00b5coin": _meta("\u00b5coin", ("1d",), "crypto"),
        },
    )
    return tmp_path


def _filtered(entries: list[DatasetEntry], symbol: str, timeframe: str) -> list[DatasetEntry]:
    """What the lookup did before: build everything, then filter."""
    return [
        entry
        for entry in entries
        if entry.symbol.upper() == symbol.strip().upper()
        and (not timeframe or entry.timeframe == timeframe)
    ]


@pytest.mark.parametrize("source", ["", "alpha", "beta"])
@pytest.mark.parametrize("timeframe", ["", "1h", "1d", "1w"])
@pytest.mark.parametrize(
    "symbol", ["S0007", "s0007", " S0007 ", "EURUSD", "eurusd", "S0008", "\u00b5coin", "NOPE"]
)
def test_same_entries_as_filtering_the_whole_store(
    store: Path, symbol: str, timeframe: str, source: str
) -> None:
    everything = ohlcv_store.list_datasets(store, source=source)
    found = ohlcv_store.list_datasets(store, source=source, symbol=symbol, timeframe=timeframe)
    assert found == _filtered(everything, symbol, timeframe)


def test_a_lookup_builds_only_the_entries_of_its_symbol(
    store: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    built: list[str] = []
    build = ohlcv_store._dataset_entries_for_symbol

    def recording(src: str, symbol: str, *args: Any, **kwargs: Any) -> list[DatasetEntry]:
        built.append(symbol)
        return build(src, symbol, *args, **kwargs)

    monkeypatch.setattr(ohlcv_store, "_dataset_entries_for_symbol", recording)
    entry = ohlcv_store.find_dataset(store, "S0007", "1h")
    assert entry is not None
    assert built == ["S0007", "S0007"]  # one per source that has it


def test_a_changed_manifest_is_seen_by_the_next_lookup(store: Path) -> None:
    assert ohlcv_store.find_dataset(store, "NEW", "1h") is None
    path = ohlcv_store.manifest_path(store, "beta")
    payload = json.loads(path.read_text(encoding="utf-8"))
    _manifest(store, "beta", payload | {"NEW": _meta("NEW", ("1h",), "equity")})
    found = ohlcv_store.find_dataset(store, "NEW", "1h")
    assert found is not None
    assert found.source == "beta"
    _manifest(store, "beta", payload)
    assert ohlcv_store.find_dataset(store, "NEW", "1h") is None


def test_undeclared_files_are_counted_once_per_manifest_state(
    store: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    stray = ohlcv_store.data_path(store, "beta", "STRAY", "1h")
    stray.parent.mkdir(parents=True)
    stray.touch()
    counted: list[str] = []
    count = ohlcv_store._unmanifested_file_count
    monkeypatch.setattr(
        ohlcv_store,
        "_unmanifested_file_count",
        lambda root, source: counted.append(source) or count(root, source),
    )
    with caplog.at_level("WARNING"):
        for number in range(5):
            ohlcv_store.find_dataset(store, f"S{number:04d}", "1h")
        assert sorted(counted) == ["alpha", "beta"]
        assert sum("not in" in record.message for record in caplog.records) == 1
        path = ohlcv_store.manifest_path(store, "beta")
        stat = path.stat()
        os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000))
        ohlcv_store.find_dataset(store, "S0100", "1h")
    assert sorted(counted) == ["alpha", "beta", "beta"]
    assert sum("not in" in record.message for record in caplog.records) == 2


def test_a_source_without_a_manifest_is_counted_every_time(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    stray = ohlcv_store.data_path(tmp_path, "bare", "STRAY", "1h")
    stray.parent.mkdir(parents=True)
    stray.touch()
    with caplog.at_level("WARNING"):
        for symbol in ("AAA", "BBB"):
            assert ohlcv_store.list_datasets(tmp_path, symbol=symbol) == []
    assert sum("not in" in record.message for record in caplog.records) == 2


def test_symbol_lookups_do_not_push_out_the_full_listing(
    store: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    listed: list[str] = []
    build = ohlcv_store._dataset_entries_for_source
    monkeypatch.setattr(
        ohlcv_store,
        "_dataset_entries_for_source",
        lambda root, source: listed.append(source) or build(root, source),
    )
    for number in range(3 * ohlcv_store._LIST_CACHE_LIMIT):
        ohlcv_store.list_datasets(store)
        ohlcv_store.find_dataset(store, f"S{number:04d}", "1h")
    assert listed == ["alpha", "beta"]
    assert len(ohlcv_store._LIST_DATASETS_CACHE) <= ohlcv_store._LIST_CACHE_LIMIT
