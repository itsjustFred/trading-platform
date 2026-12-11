"""Parquet-file stand-ins for pinning boundary-reader I/O contracts.

A boundary reader has two observable things: the bounds it returns and the
row-group data it reads to get them. These probes make the second one
assertable — one fails loudly on any row-group read, one records which
groups were read — so the "cheap" callers (catalog summaries, coverage
checks) cannot silently regress into reading boundary rows.
"""

from __future__ import annotations

from typing import Any


class NoRowGroupReadsParquetFile:
    """Delegates metadata and schema; fails loudly if data is read."""

    def __init__(self, parquet: Any):
        self._parquet = parquet
        self.metadata = parquet.metadata
        self.schema_arrow = parquet.schema_arrow

    def read_row_group(self, *args: Any, **kwargs: Any):
        raise AssertionError("this mode must not read row-group data")


class RecordingParquetFile:
    """Delegates metadata and schema; records every row group read."""

    def __init__(self, parquet: Any):
        self._parquet = parquet
        self.metadata = parquet.metadata
        self.schema_arrow = parquet.schema_arrow
        self.reads: list[int] = []

    def read_row_group(self, index: int, columns: Any = None):
        self.reads.append(index)
        return self._parquet.read_row_group(index, columns=columns)


def patch_parquet_file(monkeypatch, parquet: Any) -> None:
    """Point ``pyarrow.parquet.ParquetFile`` at ``parquet``.

    ``parquet`` is a stand-in wrapping the real file, so path-level readers
    (which construct ``ParquetFile`` themselves) go through the probe. The
    readers resolve the module attribute at call time, so patching the
    module is enough.
    """
    import pyarrow.parquet as pq

    monkeypatch.setattr(pq, "ParquetFile", lambda *args, **kwargs: parquet)
