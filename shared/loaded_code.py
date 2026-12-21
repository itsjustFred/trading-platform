"""Which source bytes this process is actually running (#736).

The promotion gate hashes files on disk, but a long-running process executes
what it imported. :func:`install` records the SHA256 of every repository module
as it is loaded, so the gate can tell the two apart
(:func:`stale_files`).

A recorded hash is the hash of the bytes that were compiled: recorded modules
are compiled from source, never from a ``__pycache__`` entry, which can be
older than the file beside it.

Standard library only: ``live_runner/__init__.py`` installs this before
anything else of the platform is imported.
"""

from __future__ import annotations

import hashlib
import importlib.abc
import importlib.machinery
import importlib.util
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from types import CodeType, ModuleType

#: Modules under this directory are recorded as they are imported.
REPOSITORY_ROOT = Path(__file__).resolve().parent.parent
#: Directory names below the root that never hold platform code.
_SKIPPED_PARTS = frozenset({".venv", "venv", "site-packages", "node_modules", "tests"})

#: Resolved source path -> the SHA256 values this process is running it as.
_LOADED: dict[str, set[str]] = {}


class _RecordingLoader(importlib.machinery.SourceFileLoader):
    """Compile a source file from its bytes and remember their hash."""

    def get_code(self, fullname: str) -> CodeType:
        data = self.get_data(self.path)
        self._sha256 = hashlib.sha256(data).hexdigest()
        return compile(data, self.path, "exec", dont_inherit=True)

    def exec_module(self, module: ModuleType) -> None:
        super().exec_module(module)
        # Only a load that succeeded replaces or adds to what is running.
        _LOADED.setdefault(str(Path(self.path).resolve()), set()).add(self._sha256)


class _RepositoryFinder(importlib.abc.MetaPathFinder):
    def find_spec(
        self,
        fullname: str,
        path: Sequence[str] | None,
        target: ModuleType | None = None,
    ) -> importlib.machinery.ModuleSpec | None:
        spec = importlib.machinery.PathFinder.find_spec(fullname, path, target)
        if spec is None or type(spec.loader) is not importlib.machinery.SourceFileLoader:
            return None
        origin = Path(spec.origin or "").resolve()
        if not origin.is_relative_to(REPOSITORY_ROOT):
            return None
        if _SKIPPED_PARTS.intersection(origin.relative_to(REPOSITORY_ROOT).parts):
            return None
        spec.loader = _RecordingLoader(fullname, spec.loader.path)
        return spec


def _imported_files() -> dict[str, Path]:
    """Source files of the modules in ``sys.modules``, keyed by resolved path."""
    files: dict[str, Path] = {}
    for module in list(sys.modules.values()):
        origin = getattr(module, "__file__", None)
        if isinstance(origin, str) and origin.endswith(".py"):
            resolved = Path(origin).resolve()
            files[str(resolved)] = resolved
    return files


def install() -> None:
    """Start recording. Idempotent.

    Repository modules that are already imported are recorded with their
    current file content, so this belongs as early in the process as possible.
    """
    if any(isinstance(finder, _RepositoryFinder) for finder in sys.meta_path):
        return
    for key, path in _imported_files().items():
        if path.is_relative_to(REPOSITORY_ROOT) and path.is_file():
            _LOADED.setdefault(key, set()).add(hashlib.sha256(path.read_bytes()).hexdigest())
    try:
        position = sys.meta_path.index(importlib.machinery.PathFinder)
    except ValueError:
        position = len(sys.meta_path)
    sys.meta_path.insert(position, _RepositoryFinder())


def load_file(module_name: str, path: Path | str) -> ModuleType:
    """Execute the file at ``path`` as a fresh module and record its hash.

    For files loaded by path (strategies), which are re-loaded when they change:
    the newest successful load replaces what was recorded for the file.
    """
    loader = _RecordingLoader(module_name, str(path))
    spec = importlib.util.spec_from_file_location(module_name, str(path), loader=loader)
    if spec is None:
        raise ImportError(f"Could not load module from {path}")
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    _LOADED[str(Path(path).resolve())] = {loader._sha256}
    return module


def loaded_sha256(path: Path | str) -> frozenset[str]:
    """The hashes this process is running ``path`` as; empty if never recorded."""
    return frozenset(_LOADED.get(str(Path(path).resolve()), ()))


def stale_files(current: Mapping[Path, str]) -> list[Path]:
    """The files of ``current`` (path -> SHA256 on disk) running as other bytes.

    A file that was never loaded is not stale: it will be read from disk. One
    that is imported without a record cannot be proven current and counts.
    """
    unrecorded = None
    stale: list[Path] = []
    for path, digest in current.items():
        key = str(path.resolve())
        recorded = _LOADED.get(key)
        if recorded is None:
            if unrecorded is None:
                unrecorded = _imported_files()
            if key in unrecorded:
                stale.append(path)
        elif recorded != {digest}:
            stale.append(path)
    return stale
