"""Atomic filesystem writes for shared data artifacts.

Every canonical data file (parquet, catalog.json, source_meta.json) is read by
other processes while downloads run. Writing such a file in place means a
crash mid-write truncates data that readers treat as authoritative. These
helpers stage the write in a temporary file inside the target directory and
commit it with :func:`os.replace`, which is atomic on POSIX and Windows.
:func:`replace_directory_atomically` does the same for a whole directory whose
files only make sense together (a ``run_job`` output directory).
"""

from __future__ import annotations

import errno
import hashlib
import logging
import os
import shutil
import uuid
from pathlib import Path
from typing import Callable, TypeVar

T = TypeVar("T")

logger = logging.getLogger(__name__)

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


_DIRECTORY_SWAP_ATTEMPTS = 3


def _directory_swap_prefix(resolved: Path) -> str:
    """Hidden sibling-name prefix for ``resolved``'s staging/parked directories.

    A short digest of the target name rather than the name itself, so the
    sibling names stay well under NAME_MAX whatever the target's length
    (job directory names may already sit close to it).
    """
    digest = hashlib.sha256(resolved.name.encode("utf-8")).hexdigest()[:12]
    return f".swap-{digest}-"


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return True
    return True


def _sweep_dead_swap_siblings(resolved: Path) -> None:
    """Delete staging/parked siblings of ``resolved`` left by a killed writer.

    A process killed between parking the old generation and swapping the new
    one in leaves both as hidden siblings. Their names carry the writer's
    pid; a sibling whose pid is no longer alive is removed. A recycled pid
    only delays the sweep to a later call.
    """
    prefix = _directory_swap_prefix(resolved)
    try:
        siblings = list(resolved.parent.iterdir())
    except FileNotFoundError:
        return
    for sibling in siblings:
        name = sibling.name
        if not name.startswith(prefix):
            continue
        pid_text = name[len(prefix):].split("-", 1)[0]
        if not pid_text.isdigit() or _pid_alive(int(pid_text)):
            continue
        logger.warning("removing leftover directory-swap sibling %s of a dead writer", sibling)
        if sibling.is_symlink() or not sibling.is_dir():
            sibling.unlink(missing_ok=True)
        else:
            shutil.rmtree(sibling, ignore_errors=True)


def replace_directory_atomically(path: Path, writer: Callable[[Path], T]) -> T:
    """Fill a staging directory with ``writer``, then swap it onto ``path``.

    Use this for a directory whose files only make sense together. A writer
    failure leaves the previous generation at ``path`` untouched; a
    completed call leaves exactly ``writer``'s files there. Files of an
    older generation never mix with new ones.

    The staging directory is a hidden sibling of ``path``, so every rename
    stays on one filesystem. POSIX cannot ``os.replace`` a directory onto a
    non-empty one, so an existing generation is first parked under a hidden
    sibling name, the staging directory is renamed onto ``path``, and only
    then is the parked generation deleted. If that rename fails, the parked
    generation is moved back. If even that fails, a WARNING names where
    the previous generation was preserved and the original error is raised.

    A process killed between the park and the swap leaves no directory at
    ``path`` and both generations as hidden siblings
    (``.swap-<digest>-<pid>-…``). The next call for the same target removes
    siblings whose writer pid is no longer alive.

    Concurrent writers of the same target are last-writer-wins: a writer
    whose swap finds another writer's generation already in place drops the
    generation it parked and retries (up to ``_DIRECTORY_SWAP_ATTEMPTS``).
    Whatever sits at ``path`` is always one writer's complete generation.

    The target is validated like :func:`atomic_replace`: anchored, no ``..``
    traversal, no symlinked parent. A symlink at ``path`` (dangling or not)
    is refused with :class:`ValueError`, and an existing non-directory with
    :class:`NotADirectoryError`, both before ``writer`` runs.
    """
    resolved = _validated_target(path)
    if resolved.is_symlink():
        raise ValueError(f"atomic directory target must not be a symlink: {resolved}")
    if resolved.exists() and not resolved.is_dir():
        raise NotADirectoryError(f"atomic directory target is not a directory: {resolved}")
    resolved.parent.mkdir(parents=True, exist_ok=True)
    _sweep_dead_swap_siblings(resolved)
    prefix = _directory_swap_prefix(resolved)
    token = f"{os.getpid()}-{uuid.uuid4().hex[:8]}"
    staging = resolved.with_name(f"{prefix}{token}.staging")
    parked = resolved.with_name(f"{prefix}{token}.old")
    staging.mkdir()
    try:
        result = writer(staging)
        _swap_in(staging, resolved, parked)
    except BaseException:
        shutil.rmtree(staging, ignore_errors=True)
        raise
    shutil.rmtree(parked, ignore_errors=True)
    return result


def _swap_in(staging: Path, resolved: Path, parked: Path) -> None:
    """Park any generation at ``resolved`` and rename ``staging`` onto it."""
    for attempt in range(_DIRECTORY_SWAP_ATTEMPTS):
        had_previous = False
        if resolved.exists():
            try:
                os.replace(resolved, parked)
                had_previous = True
            except FileNotFoundError:
                # Another writer parked it between the check and the rename.
                pass
        try:
            os.replace(staging, resolved)
            return
        except OSError as exc:
            lost_race = exc.errno in (errno.ENOTEMPTY, errno.EEXIST)
            if lost_race and attempt + 1 < _DIRECTORY_SWAP_ATTEMPTS:
                # Another writer swapped a complete generation in after our
                # park: ours is newer, so drop what we parked (an older
                # generation) and retry the swap (last writer wins).
                if had_previous:
                    shutil.rmtree(parked, ignore_errors=True)
                continue
            if had_previous:
                try:
                    os.replace(parked, resolved)
                except OSError:
                    logger.warning(
                        "could not restore the previous generation of %s; it is preserved at %s",
                        resolved,
                        parked,
                    )
            raise
        except BaseException:
            if had_previous:
                os.replace(parked, resolved)
            raise


__all__ = [
    "atomic_replace",
    "replace_directory_atomically",
    "write_parquet_atomically",
    "write_text_atomically",
]
