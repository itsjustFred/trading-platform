"""The weekly R2 upload must land where the CI sync reads (#861).

``data_tools/dukascopy/upload.py`` writes the ``tp-ohlcv`` mirror and
``scripts/ci/fetch_ohlcv.py`` reads it. Each side has its own unit tests, and
both passed while they used different key prefixes: the upload reported
success and CI kept reading a copy it never refreshed. These tests run both
sides against one in-memory bucket. No network, no credentials.
"""

from __future__ import annotations

import fnmatch
import hashlib
import json
from pathlib import Path

import pandas as pd
import pytest

from data_tools.dukascopy import convert, upload
from scripts.ci import fetch_ohlcv
from shared import ohlcv_store

BUCKET = "tp-ohlcv"
PAIRS = [("EURUSD", "1h"), ("XAUUSD", "1m"), ("XAUUSD", "tick")]
FILES = {
    "EURUSD": ["EURUSD_H1.parquet"],
    "XAUUSD": ["XAUUSD_M1.parquet", "XAUUSD_TICK_2026_01.parquet"],
}


class FakeBucket:
    """In-memory bucket: the upload client's PUT/HEAD plus the CLI's reads."""

    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}
        self.puts: list[str] = []

    def put_file(self, local_path: Path, key: str) -> int:
        self.puts.append(key)
        self.objects[key] = local_path.read_bytes()
        return len(self.objects[key])

    def head(self, key: str) -> tuple[int | None, str | None]:
        data = self.objects.get(key)
        if data is None:
            return None, None
        return len(data), hashlib.md5(data, usedforsecurity=False).hexdigest()

    def run_aws(self, args: list[str], *, env, endpoint) -> None:
        """Stand-in for ``fetch_ohlcv._run_aws`` (``s3 sync`` / ``s3 cp``)."""
        _s3, command, url, local = args[:4]
        key = url.removeprefix(f"s3://{BUCKET}/")
        assert key != url, f"unexpected bucket in {url}"
        if command == "cp":
            if key not in self.objects:
                raise RuntimeError(f"404: {key}")
            Path(local).write_bytes(self.objects[key])
            return
        includes = [
            args[i + 1] for i, arg in enumerate(args) if arg == "--include"
        ]
        for name, data in self.objects.items():
            relative = name.removeprefix(key)
            if name.startswith(key) and any(
                fnmatch.fnmatchcase(relative, pattern) for pattern in includes
            ):
                (Path(local) / relative).write_bytes(data)


@pytest.fixture
def dataset(tmp_path: Path) -> Path:
    """``<data_root>`` with a small published ``dukascopy`` source."""
    data_root = tmp_path / "data"
    src_dir = ohlcv_store.source_dir(data_root, "dukascopy")
    # Real parquet: the sync compares each file with its manifest entry (#864).
    frame = pd.DataFrame(
        {"timestamp": pd.date_range("2026-01-01", periods=3, freq="h", tz="UTC")}
    )
    manifest = {}
    for symbol, names in FILES.items():
        (src_dir / symbol).mkdir(parents=True)
        for name in names:
            frame.to_parquet(src_dir / symbol / name, index=False)
        manifest[symbol] = {"files": {n: convert.file_entry(frame) for n in names}}
    (src_dir / "manifest.json").write_text(json.dumps(manifest))
    return data_root


def test_upload_writes_every_key_the_ci_fetch_reads(dataset: Path) -> None:
    bucket = FakeBucket()

    uploaded = upload.upload_dataset(
        ohlcv_store.source_dir(dataset, "dukascopy"), client=bucket
    )

    plan = fetch_ohlcv.fetch_plan_pairs("dukascopy", PAIRS)
    # Spelled out on purpose: the layout of the existing bucket is a contract
    # with stored data, not only between the two modules.
    assert plan.manifest_key == "dukascopy/manifest.json"
    assert set(uploaded) == {
        "dukascopy/EURUSD/EURUSD_H1.parquet",
        "dukascopy/XAUUSD/XAUUSD_M1.parquet",
        "dukascopy/XAUUSD/XAUUSD_TICK_2026_01.parquet",
        plan.manifest_key,
    }
    assert uploaded[-1] == plan.manifest_key
    assert bucket.puts == uploaded


def test_ci_fetch_reproduces_the_uploaded_files(
    dataset: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bucket = FakeBucket()
    src_dir = ohlcv_store.source_dir(dataset, "dukascopy")
    upload.upload_dataset(src_dir, client=bucket)
    monkeypatch.setattr(fetch_ohlcv, "_run_aws", bucket.run_aws)

    dest = fetch_ohlcv.fetch(
        dest=tmp_path / "ci",
        plan=fetch_ohlcv.fetch_plan_pairs("dukascopy", PAIRS),
        bucket=BUCKET,
        endpoint="https://example.invalid",
        env={},
    )

    fetched_dir = ohlcv_store.source_dir(dest, "dukascopy")

    def tree(root: Path) -> dict[str, bytes]:
        return {
            path.relative_to(root).as_posix(): path.read_bytes()
            for path in root.rglob("*")
            if path.is_file()
        }

    assert tree(fetched_dir) == tree(src_dir)


def test_upload_refreshes_the_stale_ci_copy_and_ignores_root_leftovers(
    dataset: Path,
) -> None:
    """The first run after #861: matching objects at the bucket root must not
    count as uploaded, and the old copy below the prefix is replaced."""
    bucket = FakeBucket()
    src_dir = ohlcv_store.source_dir(dataset, "dukascopy")
    leftovers = {
        path.relative_to(src_dir).as_posix(): path.read_bytes()
        for path in src_dir.rglob("*")
        if path.is_file()
    }
    bucket.objects.update(leftovers)
    bucket.objects["dukascopy/EURUSD/EURUSD_H1.parquet"] = b"last month"
    bucket.objects["dukascopy/manifest.json"] = b"{}"

    upload.upload_dataset(src_dir, client=bucket)

    for name, data in leftovers.items():
        assert bucket.objects[f"dukascopy/{name}"] == data
    assert not set(bucket.puts) & set(leftovers)

    # Rerun: only the manifest commit point is sent again.
    bucket.puts.clear()
    upload.upload_dataset(src_dir, client=bucket)
    assert bucket.puts == ["dukascopy/manifest.json"]


def test_upload_fails_when_the_stored_bytes_differ_at_the_same_size(
    dataset: Path,
) -> None:
    """The check after the PUT compares content, not only the size."""

    class CorruptingBucket(FakeBucket):
        def put_file(self, local_path: Path, key: str) -> int:
            size = super().put_file(local_path, key)
            self.objects[key] = b"x" * size
            return size

    bucket = CorruptingBucket()
    with pytest.raises(RuntimeError, match="etag mismatch for dukascopy/EURUSD"):
        upload.upload_dataset(
            ohlcv_store.source_dir(dataset, "dukascopy"), client=bucket
        )
    assert "dukascopy/manifest.json" not in bucket.objects


def test_the_fetch_reads_below_the_prefix_of_the_requested_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert ohlcv_store.mirror_prefix("Dukascopy") == "dukascopy/"
    bucket = FakeBucket()
    bucket.objects = {
        "other/EURUSD/EURUSD_H1.parquet": b"other bars",
        "other/manifest.json": b"{}",
        "dukascopy/EURUSD/EURUSD_H1.parquet": b"dukascopy bars",
        "dukascopy/manifest.json": b"{}",
    }
    monkeypatch.setattr(fetch_ohlcv, "_run_aws", bucket.run_aws)

    dest = fetch_ohlcv.fetch(
        dest=tmp_path / "ci",
        plan=fetch_ohlcv.fetch_plan_pairs("Other", [("EURUSD", "1h")]),
        bucket=BUCKET,
        endpoint="https://example.invalid",
        env={},
    )

    fetched = ohlcv_store.source_dir(dest, "other") / "EURUSD" / "EURUSD_H1.parquet"
    assert fetched.read_bytes() == b"other bars"
