"""Atomic filesystem writes for shared data artifacts.

Every canonical data file (parquet, catalog.json, source_meta.json) is read by
other processes while downloads run. Writing such a file in place means a
crash mid-write truncates data that readers treat as authoritative. These
helpers stage the write in a temporary file inside the target directory and
commit it with :func:`os.replace`, which is atomic on POSIX and Windows.
"""

from __future__ import annotations

import os
import shutil
import uuid
from pathlib import Path
from typing import Callable, TypeVar

T = TypeVar("T")

# Sonar S8707 flags filesystem sinks fed by user-influenced values. The
# validation below is the required "validate the constructed path before
# accessing the file system": an anchored target with no ``..`` components
# and no symlinked ancestor at all. Relative paths are anchored to the
# process working directory (CLI callers such as ``resample --output out/``
# or ``catalog_builder --output catalog.json`` pass relative paths), then
# normalized so crafted components cannot make the write land outside the
# caller's intent.


def _validated_target(path: Path) -> Path:
    """Validate the write target before any filesystem access (Sonar S8707).

    Anchors relative paths against the current working directory, then rejects
    ``..`` traversal components and any symlinked parent, so the write can
    never be redirected away from the directory the caller named.
    """
    raw = Path(path).expanduser()
    resolved = raw if raw.is_absolute() else Path.cwd() / raw
    resolved = Path(os.path.normpath(resolved))
    if ".." in raw.parts or ".." in resolved.parts:
        raise ValueError(f"atomic write target must not traverse upward: {resolved}")
    # A symlinked directory could redirect the write to a different tree than
    # the caller named; the parent must resolve to itself (no symlinked
    # ancestors at all), so a sibling-name trick like outside2 -> outside is
    # rejected as well.
    resolved_parent = resolved.parent
    real_parent = Path(os.path.realpath(resolved_parent))
    if real_parent != resolved_parent:
        raise ValueError(
            f"atomic write target resolves through a symlink outside its parent: {resolved}"
        )
    return resolved


def atomic_replace(path: Path, writer: Callable[[Path], T]) -> T:
    """Run ``writer`` against a temporary path, then atomically move it to ``path``.

    The temporary file lives in the same directory as ``path`` so the rename
    stays on one filesystem. If ``writer`` raises (or the process dies), the
    previous file is untouched and the temporary file is removed.

    The target path is validated (:func:`_validated_target`): anchored and
    normalized, no ``..`` traversal, no symlinked parent redirecting the
    write elsewhere.
    """
    resolved = _validated_target(path)
    resolved.parent.mkdir(parents=True, exist_ok=True)
    # PID alone is not unique across containers sharing a volume (PIDs are
    # per-namespace and get recycled); the uuid suffix prevents two writers
    # from staging into the same temp file.
    temp_path = resolved.with_name(f"{resolved.name}.tmp-{os.getpid()}-{uuid.uuid4().hex[:8]}")
    try:
        result = writer(temp_path)
        os.replace(temp_path, resolved)
        return result
    except BaseException:
        temp_path.unlink(missing_ok=True)
        raise


def write_text_atomically(path: Path, text: str) -> None:
    """Write ``text`` to ``path`` atomically (temp file + os.replace)."""

    def _write(target: Path) -> None:
        target.write_text(text, encoding="utf-8")

    atomic_replace(path, _write)


def write_parquet_atomically(path: Path, frame) -> None:
    """Write a pandas DataFrame to ``path`` as parquet, atomically."""
    atomic_replace(path, lambda target: frame.to_parquet(target, index=False))


def replace_directory_atomically(path: Path, writer: Callable[[Path], T]) -> T:
    """Fill a staging directory with ``writer``, then swap it onto ``path``.

    Use this for a directory whose files only make sense together. A crash
    part-way through writing them leaves either the previous complete
    generation at ``path`` or no directory at all, never new files mixed
    with an older generation's.

    The staging directory is a sibling of ``path``, so every rename stays on
    one filesystem. POSIX cannot ``os.replace`` a directory onto a non-empty
    one, so an existing generation is first parked under a sibling name,
    the staging directory is renamed onto ``path``, and only then is the
    parked generation deleted. If that second rename fails, the parked
    generation is moved back.

    The target is validated like :func:`atomic_replace`: anchored, no ``..``
    traversal, no symlinked parent. An existing non-directory at ``path`` is
    refused with :class:`NotADirectoryError` before ``writer`` runs.
    """
    resolved = _validated_target(path)
    if resolved.exists() and not resolved.is_dir():
        raise NotADirectoryError(f"atomic directory target is not a directory: {resolved}")
    resolved.parent.mkdir(parents=True, exist_ok=True)
    token = f"{os.getpid()}-{uuid.uuid4().hex[:8]}"
    staging = resolved.with_name(f".{resolved.name}.staging-{token}")
    parked = resolved.with_name(f".{resolved.name}.old-{token}")
    staging.mkdir()
    try:
        result = writer(staging)
        had_previous = resolved.exists()
        if had_previous:
            os.replace(resolved, parked)
        try:
            os.replace(staging, resolved)
        except BaseException:
            if had_previous:
                os.replace(parked, resolved)
            raise
    except BaseException:
        shutil.rmtree(staging, ignore_errors=True)
        raise
    if had_previous:
        shutil.rmtree(parked, ignore_errors=True)
    return result


__all__ = [
    "atomic_replace",
    "replace_directory_atomically",
    "write_parquet_atomically",
    "write_text_atomically",
]
