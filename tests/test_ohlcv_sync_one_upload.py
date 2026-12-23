"""A CI sync ends with files and manifest of ONE upload, or fails (#864).

The weekly upload replaces objects in place and sends ``manifest.json`` last.
These tests run the real ``upload_dataset`` against the real
``fetch_ohlcv.fetch`` over an in-memory bucket with a server clock, and stop
or interleave the upload at the points where the two can mix. The manifest
comes from the writers the pipeline uses (``convert.file_entry``,
``ohlcv_store.register_file``), so its shape is the published one. No
network, no credentials.
"""

from __future__ import annotations

import fnmatch
import hashlib
import json
import os
from collections.abc import Callable
from pathlib import Path

import pandas as pd
import pytest

from data_tools.dukascopy import convert, upload
from scripts.ci import fetch_ohlcv
from shared import ohlcv_store

BUCKET = "tp-ohlcv"
DAY = 86_400
WEEK_1 = 1_780_000_000
WEEK_2 = WEEK_1 + 7 * DAY


class Bucket:
    """In-memory R2: PUT/HEAD for the upload, ``s3 sync``/``s3 cp`` for the CLI.

    Like the AWS CLI, a download sets the local mtime to ``LastModified`` and
    ``sync`` keeps a same-size local file that is not newer than the object,
    unless ``--exact-timestamps`` is given.
    """

    def __init__(self) -> None:
        self.objects: dict[str, tuple[bytes, int]] = {}
        self.now = WEEK_1
        self.fail_before: str | None = None
        self.before_command: list[Callable[[], None]] = []
        self.commands: list[str] = []

    def put_file(self, local_path: Path, key: str) -> int:
        if self.fail_before is not None and key.endswith(self.fail_before):
            raise RuntimeError("connection lost")
        self.now += 1
        self.objects[key] = (local_path.read_bytes(), self.now)
        return local_path.stat().st_size

    def head(self, key: str) -> tuple[int | None, str | None]:
        if key not in self.objects:
            return None, None
        data = self.objects[key][0]
        return len(data), hashlib.md5(data, usedforsecurity=False).hexdigest()

    def _download(self, key: str, target: Path) -> None:
        data, modified = self.objects[key]
        target.write_bytes(data)
        os.utime(target, (modified, modified))

    def run_aws(self, args: list[str], *, env, endpoint) -> None:
        if self.before_command:
            self.before_command.pop(0)()
        command, url, local = args[1:4]
        self.commands.append(command)
        key = url.removeprefix(f"s3://{BUCKET}/")
        if command == "cp":
            self._download(key, Path(local))
            return
        includes = [args[i + 1] for i, a in enumerate(args) if a == "--include"]
        for name, (data, modified) in self.objects.items():
            relative = name.removeprefix(key)
            if not name.startswith(key) or not any(
                fnmatch.fnmatchcase(relative, pattern) for pattern in includes
            ):
                continue
            target = Path(local) / relative
            if target.exists() and target.stat().st_size == len(data):
                local_mtime = int(target.stat().st_mtime)
                exact = "--exact-timestamps" in args
                if local_mtime == modified or (not exact and local_mtime < modified):
                    continue
            self._download(name, target)


def _bars(periods: int, freq: str, *, start: str = "2026-01-01", close: float = 1.0):
    frame = pd.DataFrame(
        {"timestamp": pd.date_range(start, periods=periods, freq=freq, tz="UTC")}
    )
    for side, offset in (("bid", 0.0), ("ask", 0.1)):
        for column in ("open", "high", "low", "close"):
            frame[f"{side}_{column}"] = close + offset
        frame[f"{side}_volume"] = 1.0
    return frame


def _publish(root: Path, symbol: str, name: str, frame: pd.DataFrame) -> None:
    """Write one file and its manifest entry the way the pipeline does."""
    src = ohlcv_store.source_dir(root, "dukascopy")
    (src / symbol).mkdir(parents=True, exist_ok=True)
    frame.to_parquet(src / symbol / name, index=False, compression="zstd")
    manifest = ohlcv_store.read_manifest(root, "dukascopy")
    entry = manifest.setdefault(
        symbol,
        {
            "asset_class": "forex",
            "region": "",
            "source_symbol": symbol,
            "dukascopy_symbol": symbol,
            "decimal_factor": 100000,
            "missing_days_bid": ["2026-01-01"],
            "missing_days_ask": [],
            "files": {},
        },
    )
    entry["files"][name] = convert.file_entry(frame)
    ohlcv_store.write_manifest(root, "dukascopy", manifest)


def _publish_week(root: Path, week: int) -> None:
    hours = 24 * 7 * week
    for symbol in ("EURUSD", "XAUUSD"):
        _publish(root, symbol, f"{symbol}_H1.parquet", _bars(hours, "h"))
        _publish(root, symbol, f"{symbol}_M1.parquet", _bars(hours * 60, "min"))
        # The running month keeps its label, so only the values move.
        _publish(root, symbol, f"{symbol}_MN1.parquet", _bars(1, "MS", close=float(week)))


@pytest.fixture
def store(tmp_path: Path) -> Path:
    root = tmp_path / "data"
    _publish_week(root, 1)
    return root


@pytest.fixture
def bucket(store: Path, monkeypatch: pytest.MonkeyPatch) -> Bucket:
    """The mirror after a complete first upload."""
    remote = Bucket()
    _upload(store, remote)
    monkeypatch.setattr(fetch_ohlcv, "_run_aws", remote.run_aws)
    return remote


def _upload(root: Path, remote: Bucket) -> None:
    upload.upload_dataset(ohlcv_store.source_dir(root, "dukascopy"), client=remote)


def _fetch(dest: Path, *pairs: tuple[str, str]) -> Path:
    fetch_ohlcv.fetch(
        dest=dest,
        plan=fetch_ohlcv.fetch_plan_pairs("dukascopy", list(pairs)),
        bucket=BUCKET,
        endpoint="https://example.invalid",
        env={},
    )
    return ohlcv_store.source_dir(dest, "dukascopy")


def _partial_upload(store: Path, remote: Bucket, *, fail_before: str) -> None:
    remote.now = WEEK_2
    remote.fail_before = fail_before
    with pytest.raises(RuntimeError, match="connection lost"):
        _upload(store, remote)


def test_failed_partial_upload_is_refused(store, bucket, tmp_path) -> None:
    """New files under the old manifest, which stays that way until a rerun."""
    _publish_week(store, 2)
    _partial_upload(store, bucket, fail_before="manifest.json")

    with pytest.raises(RuntimeError, match=r"EURUSD_H1\.parquet.*rows mismatch"):
        _fetch(tmp_path / "ci", ("EURUSD", "1h"))
    # What is left on disk must not read as a usable store.
    assert not ohlcv_store.manifest_path(tmp_path / "ci", "dukascopy").exists()

    # The files the interrupted upload did not reach are still one upload.
    bucket.objects.clear()
    bucket.fail_before = None
    _upload(store, bucket)
    _fetch(tmp_path / "ci", ("EURUSD", "1h"))


def test_partial_upload_leaves_untouched_symbols_usable(store, bucket, tmp_path):
    _publish_week(store, 2)
    _partial_upload(store, bucket, fail_before="XAUUSD_H1.parquet")
    _fetch(tmp_path / "ci", ("XAUUSD", "1h"))


def test_partial_upload_with_equal_shape_is_refused(store, bucket, tmp_path) -> None:
    """Rows, bounds, columns and size agree; only the upload time tells."""
    _publish_week(store, 2)
    _partial_upload(store, bucket, fail_before="manifest.json")
    with pytest.raises(RuntimeError, match=r"EURUSD_MN1\.parquet.*newer than"):
        _fetch(tmp_path / "ci", ("EURUSD", "mn1"))


def test_upload_that_finishes_during_the_sync_is_retried(store, bucket, tmp_path):
    """Old EURUSD, new XAUUSD on the first pass; the second is one upload."""

    def finish_upload() -> None:
        _publish_week(store, 2)
        bucket.now = WEEK_2
        _upload(store, bucket)

    # manifest, EURUSD, then the upload, XAUUSD, manifest.
    bucket.before_command = [lambda: None, lambda: None, finish_upload]
    fetched = _fetch(tmp_path / "ci", ("EURUSD", "mn1"), ("XAUUSD", "mn1"))

    src = ohlcv_store.source_dir(store, "dukascopy")
    for name in (
        "manifest.json",
        "EURUSD/EURUSD_MN1.parquet",
        "XAUUSD/XAUUSD_MN1.parquet",
    ):
        assert (fetched / name).read_bytes() == (src / name).read_bytes(), name


def test_reupload_with_identical_manifest_bytes_is_retried(store, bucket, tmp_path):
    """A price correction keeps the manifest's bytes, not its upload time."""

    def correct_prices() -> None:
        _publish(store, "EURUSD", "EURUSD_MN1.parquet", _bars(1, "MS", close=9.0))
        bucket.now = WEEK_2
        _upload(store, bucket)

    before = bucket.objects["dukascopy/manifest.json"][0]
    bucket.before_command = [lambda: None, lambda: None, correct_prices]
    fetched = _fetch(tmp_path / "ci", ("EURUSD", "mn1"))
    assert bucket.objects["dukascopy/manifest.json"][0] == before
    frame = pd.read_parquet(fetched / "EURUSD" / "EURUSD_MN1.parquet")
    assert frame["bid_close"].tolist() == [9.0]


def test_manifest_that_keeps_changing_fails_after_bounded_retries(
    store, bucket, tmp_path
) -> None:
    def reupload() -> None:
        bucket.now += DAY
        _upload(store, bucket)

    bucket.before_command = [reupload] * 100
    with pytest.raises(RuntimeError, match="changed during each of 3 attempts"):
        _fetch(tmp_path / "ci", ("EURUSD", "1h"))
    assert bucket.commands.count("sync") == 3
    assert not ohlcv_store.manifest_path(tmp_path / "ci", "dukascopy").exists()


def test_listed_file_missing_from_the_mirror_is_refused(store, bucket, tmp_path):
    for month in ("01", "02"):
        _publish(
            store,
            "EURUSD",
            f"EURUSD_TICK_2026_{month}.parquet",
            _bars(50, "s", start=f"2026-{month}-01"),
        )
    _upload(store, bucket)
    del bucket.objects["dukascopy/EURUSD/EURUSD_TICK_2026_02.parquet"]
    with pytest.raises(RuntimeError, match=r"EURUSD_TICK_2026_02\.parquet.*missing"):
        _fetch(tmp_path / "ci", ("EURUSD", "tick"))


def test_unreadable_file_is_refused(store, bucket, tmp_path) -> None:
    key = "dukascopy/EURUSD/EURUSD_H1.parquet"
    bucket.objects[key] = (b"truncated", bucket.objects[key][1])
    with pytest.raises(RuntimeError, match=r"EURUSD_H1\.parquet.*unreadable"):
        _fetch(tmp_path / "ci", ("EURUSD", "1h"))


@pytest.mark.parametrize("payload", [b"not json", b"[]"])
def test_unusable_manifest_is_refused(bucket, tmp_path, payload: bytes) -> None:
    bucket.objects["dukascopy/manifest.json"] = (payload, bucket.now)
    with pytest.raises(RuntimeError, match="manifest"):
        _fetch(tmp_path / "ci", ("EURUSD", "1h"))


def test_healthy_dataset_of_every_published_shape_passes(
    store, bucket, tmp_path, capsys
) -> None:
    """No false alarm on anything a complete upload can contain."""
    src = ohlcv_store.source_dir(store, "dukascopy")
    # Monthly segments, tick timestamps in milliseconds.
    for month in ("01", "02"):
        ticks = _bars(50, "137ms", start=f"2026-{month}-01")
        ticks["timestamp"] = ticks["timestamp"].dt.as_unit("ms")
        _publish(store, "EURUSD", f"EURUSD_TICK_2026_{month}.parquet", ticks)
    # An empty frame is declared as rows only.
    _publish(store, "EURUSD", "EURUSD_S1_2026_01.parquet", _bars(0, "s"))
    # A file another store writer registered: ISO timestamps with a "T".
    m30 = src / "EURUSD" / "EURUSD_M30.parquet"
    _bars(20, "30min").to_parquet(m30, index=False)
    ohlcv_store.register_file(
        store, "dukascopy", "EURUSD", "30m", m30, asset_class="forex"
    )
    # A stored file with plain columns whose entry names the canonical ones:
    # the pipeline skips the rewrite when the values are equal.
    manifest = ohlcv_store.read_manifest(store, "dukascopy")
    manifest["EURUSD"]["files"]["EURUSD_M30.parquet"]["columns"] = ["timestamp"]
    # Hand-kept entries of a symbol the pipeline does not serve.
    manifest["LEGACY"] = {"files": {}}
    ohlcv_store.write_manifest(store, "dukascopy", manifest)
    bucket.now = WEEK_2
    _upload(store, bucket)
    # In the bucket but in no manifest entry: readers ignore it.
    bucket.objects["dukascopy/EURUSD/EURUSD_D1.parquet"] = (b"old", WEEK_2 + DAY)

    fetched = _fetch(
        tmp_path / "ci",
        *[("EURUSD", tf) for tf in ("1m", "30m", "1h", "1d", "mn1", "tick", "s1")],
        ("XAUUSD", "1m"),
    )
    assert json.loads((fetched / "manifest.json").read_text()) == manifest
    assert "EURUSD_D1.parquet" in capsys.readouterr().err


def test_file_slightly_newer_than_the_manifest_passes(bucket, tmp_path) -> None:
    """A copy seeded by a parallel bulk upload has no strict order."""
    key = "dukascopy/EURUSD/EURUSD_H1.parquet"
    manifest_time = bucket.objects["dukascopy/manifest.json"][1]
    limit = fetch_ohlcv.MAX_FILE_LEAD_SECONDS
    bucket.objects[key] = (bucket.objects[key][0], manifest_time + limit)
    _fetch(tmp_path / "ci", ("EURUSD", "1h"))
    bucket.objects[key] = (bucket.objects[key][0], manifest_time + limit + 1)
    with pytest.raises(RuntimeError, match="newer than"):
        _fetch(tmp_path / "ci2", ("EURUSD", "1h"))


def test_a_store_from_an_earlier_sync_does_not_survive_a_failed_one(
    store, bucket, tmp_path
) -> None:
    """Also when the very first download, the manifest's, fails."""
    fetched = _fetch(tmp_path / "ci", ("EURUSD", "1h"))
    assert (fetched / "manifest.json").is_file()

    def connection_lost() -> None:
        raise RuntimeError("connection lost")

    bucket.before_command = [connection_lost]
    with pytest.raises(RuntimeError, match="connection lost"):
        _fetch(tmp_path / "ci", ("EURUSD", "1h"))
    assert not (fetched / "manifest.json").exists()


def test_declared_bounds_are_compared_with_every_row_group(tmp_path) -> None:
    """A bar outside the declared bounds counts in the middle of a file too."""
    frame = _bars(6, "h")
    frame.loc[2, "timestamp"] = pd.Timestamp("2027-01-01", tz="UTC")
    path = tmp_path / "EURUSD_H1.parquet"
    frame.to_parquet(path, index=False, row_group_size=2)
    declared = {
        "rows": 6,
        "first": str(frame["timestamp"].iloc[0]),
        "last": str(frame["timestamp"].iloc[-1]),
    }

    problems = ohlcv_store.declared_stat_problems(path, declared)

    assert len(problems) == 1
    assert problems[0].startswith("last mismatch")
