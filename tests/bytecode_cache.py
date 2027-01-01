"""Keep the compiled form of the repo's modules between test runs.

``shared.loaded_code`` compiles every platform module from its source, on purpose: the
promotion gate compares the hash of the bytes a process compiled with the file on disk,
and a ``__pycache__`` entry can be older than its source. For a daemon that starts once a
day that is cheap. Every pytest process paid it again, and pytest rewrites the asserts of
each test file on top whenever the checkout has no ``__pycache__`` for it: in every new
worktree, and always with ``PYTHONDONTWRITEBYTECODE`` set.

An entry is found by the SHA-256 of the source it was compiled from, so it cannot be
older than the source: other bytes are another entry. ``loaded_code`` still reads and
hashes the file itself; only its ``compile`` call is answered from here. Because the path
is not part of the key, all checkouts of a user share the entries and a new worktree
starts warm.

Production never sees this module. A missing, damaged or unwritable cache means a fresh
compile, never a failure.

Standard library only: a sandboxed child loads it before anything else.
"""

from __future__ import annotations

import _imp
import contextlib
import hashlib
import marshal
import os
import sys
import tempfile
import time
from collections.abc import Callable
from pathlib import Path
from types import CodeType, ModuleType

#: An entry nobody read for this long belongs to source that no longer exists.
MAX_IDLE_SECONDS = 14 * 24 * 3600
#: How stale an entry's timestamp may get before a hit renews it, and how often a
#: writing process looks for idle entries.
_REFRESH_SECONDS = 24 * 3600
_DIGEST_BYTES = hashlib.sha256().digest_size
#: Everything about the interpreter that changes what ``compile`` returns.
_INTERPRETER = repr(
    (
        sys.version,
        sys.implementation.cache_tag,
        sys.flags.optimize,
        "no_debug_ranges" in sys._xoptions or bool(os.environ.get("PYTHONNODEBUGRANGES")),
    )
)


class BytecodeCache:
    def __init__(self, directory: Path) -> None:
        self._directory = directory

    def code(self, kind: str, source: bytes, path: str, build: Callable[[], CodeType]) -> CodeType:
        """What ``build()`` returns for ``source``, from an earlier run if there was one."""
        key = hashlib.sha256(f"{_INTERPRETER}\0{kind}\0".encode() + source).hexdigest()
        entry = self._directory / key
        cached = self._read(entry)
        if cached is not None:
            # What importlib does for a moved ``.pyc``: point the code at this checkout.
            _imp._fix_co_filename(cached, path)  # type: ignore[attr-defined]
            return cached
        built = build()
        self._write(entry, built)
        return built

    @staticmethod
    def _read(entry: Path) -> CodeType | None:
        try:
            raw = entry.read_bytes()
            digest, body = raw[:_DIGEST_BYTES], raw[_DIGEST_BYTES:]
            # ``marshal`` may crash the interpreter on damaged input, so it only ever
            # sees bytes that are exactly what was written.
            if hashlib.sha256(body).digest() != digest:
                return None
            code = marshal.loads(body)
        except (OSError, ValueError, EOFError, TypeError):
            return None
        if not isinstance(code, CodeType):
            return None
        with contextlib.suppress(OSError):
            if time.time() - entry.stat().st_mtime > _REFRESH_SECONDS:
                os.utime(entry)
        return code

    def _write(self, entry: Path, code: CodeType) -> None:
        body = marshal.dumps(code)
        temporary = None
        try:
            self._directory.mkdir(mode=0o700, parents=True, exist_ok=True)
            handle, temporary = tempfile.mkstemp(dir=self._directory, prefix="tmp-")
            with os.fdopen(handle, "wb") as stream:
                stream.write(hashlib.sha256(body).digest() + body)
            os.replace(temporary, entry)
            temporary = None
            self._prune()
        except OSError:
            pass  # a full or read-only disk: the next run compiles again
        finally:
            if temporary is not None:
                with contextlib.suppress(OSError):
                    os.unlink(temporary)

    def _prune(self) -> None:
        now = time.time()
        marker = self._directory / "pruned"
        with contextlib.suppress(OSError):
            if now - marker.stat().st_mtime < _REFRESH_SECONDS:
                return
        marker.touch()
        for entry in self._directory.iterdir():
            with contextlib.suppress(OSError):
                if now - entry.stat().st_mtime > MAX_IDLE_SECONDS:
                    entry.unlink()


class _SourceChanged(Exception):
    """pytest compiled other bytes than the ones the entry would be filed under."""


def cache_platform_modules(loaded_code: ModuleType, cache: BytecodeCache) -> None:
    """Answer ``loaded_code``'s ``compile(source, path, "exec", dont_inherit=True)``."""

    def _compile(source: bytes, path: str, mode: str, *, dont_inherit: bool) -> CodeType:
        return cache.code(
            f"module {mode} {dont_inherit}",
            source,
            path,
            lambda: compile(source, path, mode, dont_inherit=dont_inherit),
        )

    loaded_code.compile = _compile  # type: ignore[attr-defined]


def cache_rewritten_asserts(cache: BytecodeCache) -> None:
    """Answer pytest's assert rewriting for a test file it has no ``.pyc`` of."""
    import importlib.util

    import pytest
    from _pytest.assertion import rewrite

    rewrite_test = getattr(rewrite, "_rewrite_test", None)
    if rewrite_test is None:  # another pytest: it rewrites as before
        return

    def _rewrite_test(fn: Path, config: pytest.Config) -> tuple[bytes, CodeType]:
        source = fn.read_bytes()
        source_hash = importlib.util.source_hash(source)

        def _build() -> CodeType:
            built_from, code = rewrite_test(fn, config)
            if built_from != source_hash:
                raise _SourceChanged
            return code

        pass_hook = config.getini("enable_assertion_pass_hook")
        try:
            kind = f"asserts {pytest.__version__} {pass_hook}"
            return source_hash, cache.code(kind, source, str(fn), _build)
        except _SourceChanged:  # edited between the two reads: nothing to keep
            return rewrite_test(fn, config)

    rewrite._rewrite_test = _rewrite_test  # type: ignore[assignment]
