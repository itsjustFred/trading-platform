"""Guard against ``monkeypatch.setattr`` patches that can never take effect.

Improvement-run proposal G28. ``live_runner.daemon`` is patched ~150 times
across the suite (part 1); ``viewer.*`` is covered too since the S07 router
split gave every moved name a single owner module - a patch on the wrong
namespace is dead on arrival there as well. Once a module is split a patch
can keep "passing" while silently hitting a name the code under test no
longer reads. ``raising=True`` already fails a patch whose attribute does not
exist - this guard covers the other half: the attribute exists but *nothing
reads it*, so the patch is dead on arrival.

Mechanism (the cheapest reliable one): a patch is live when the name is
provably observable through the module, checked statically -

* the module's own source loads the name as a global (``ast.Name`` in ``Load``
  context: every function reads module globals this way), or reads it through
  ``globals()``/``vars()`` (``globals()["x"]``, ``globals().get("x")``);
* any non-test file in the repo reads ``<module>.<name>`` as an attribute
  (``daemon._foo(...)``), imports it inside a function
  (``from live_runner.daemon import _foo`` resolves the attribute at call
  time), or reads it through ``getattr``/``hasattr``/``__dict__[...]``.
  Not resolved: ``vars(module)["name"]`` and ``module.__dict__.get("name")``
  subscripts/calls - none exist against the guarded packages today; if one is
  added the patch may be misjudged, so extend the scanner first.

Test files are deliberately *not* readers: after the #283 split a test that
calls ``daemon.foo()`` directly would keep a patch on ``daemon.foo`` "live"
even though the production path reads the moved global instead - exactly the
silent dead patch this guard exists to catch. ``tests/`` stays in the
*recording* scope (patches made there are still checked), just not in the
reader scan.

A top-level ``from live_runner.daemon import _foo`` does *not* count: it binds
the object at import time, so patching ``daemon._foo`` afterwards cannot reach
it - exactly the silent dead patch this guard exists to catch. If production
code is ever refactored to that form the guard fails loudly; the fix is to
repoint the patch (or keep the attribute-access form), not to widen the
reader rule.

The check is deliberately conservative: anything it cannot resolve statically
(a ``getattr`` with a computed attribute name, an ``import_module`` with a
computed module name - only constant ``live_runner.*``/``viewer.*`` strings mark the target
opaque - an unparseable module) counts as live, so the guard only
fails a patch it can prove is unread. It cannot prove the opposite - a name
loaded in a code path the test never executes, or bound only as a local
variable, still counts as live.

Covered mutators: ``MonkeyPatch.setattr``, ``delattr``, ``setitem`` and
``delitem`` (the dict mutators are recorded when the target mapping is a
``live_runner.*`` module's ``__dict__``). Direct assignment
(``daemon.foo = x``) is not a ``MonkeyPatch`` mutator and is outside the
guard's scope. Dunder targets (``__path__``,
``__file__``, ...) are skipped: the import machinery and runtime read them in
ways no static scan can see, so they can never be proven dead.

The repo-wide read set is computed at most once per process, and only for a
patched name its own module does not read: CI never edits sources mid-session,
and re-scanning the repo per test would cost minutes per run.
The accepted assumption is that a source file rewritten mid-session keeps the
old read set until the process restarts - ``TP_LIVE_PATCH_GUARD_RESCAN=1``
forces a re-scan for interactive use.

What one file contributes is also kept on disk between runs (:class:`_ScanCache`),
because parsing and walking the whole repo costs about ten seconds of CPU in every
pytest process that needs it. An entry is used only while the file's content, the set
of source files, the module aliases and this scanner are all unchanged, so a cached
answer equals a fresh one. CI starts without a cache and always scans.
"""

from __future__ import annotations

import ast
import contextlib
import functools
import hashlib
import importlib
import inspect
import json
import os
import pwd
import sys
import tempfile
import time
import unicodedata
import warnings
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
from _pytest.compat import NOTSET as _OMITTED

_GUARDED_PREFIXES = ("live_runner.", "viewer.")
_GUARDED_TOP_LEVEL = {"live_runner", "viewer"}
_RESCAN_ENV = "TP_LIVE_PATCH_GUARD_RESCAN"
_OPAQUE_ALL: Any = object()  # sentinel: an unparseable reader could read anything
_REPO_ROOT = Path(__file__).resolve().parents[1]
# Directories never descended into while probing for Python sources (mirrors
# the coverage test's pruning so vendored/build trees cannot produce phantom
# scan dirs or hide real ones).
_PROBE_SKIP_DIRS = {
    "node_modules",
    "dist",
    "build",
    "__pycache__",
    ".venv",
}


def _top_level_source_dirs() -> tuple[str, ...]:
    """Every top-level directory that contains Python sources, derived from
    the filesystem so a new package is covered without a manual edit.

    Reader scan only: ``tests`` is excluded because test files calling
    ``daemon.foo()`` must not keep a dead patch alive (see module docstring);
    ``tests/`` is still where patches are *recorded*. Hidden directories are
    excluded so ``.venv``/``.git`` cannot leak in."""
    found = []
    for entry in _REPO_ROOT.iterdir():
        if (
            not entry.is_dir()
            or entry.name.startswith(".")
            or entry.name == "tests"
        ):
            continue
        for _dirpath, dirnames, filenames in os.walk(entry):
            dirnames[:] = [
                d
                for d in dirnames
                if not d.startswith(".") and d not in _PROBE_SKIP_DIRS
            ]
            if any(name.endswith(".py") for name in filenames):
                found.append(entry.name)
                break
    return tuple(sorted(found))


_FUNCTION_NODES = (ast.FunctionDef, ast.AsyncFunctionDef)

# Pin the pytest contract the patch recorder's arg parsing depends on: the
# parameter names/order of all four mutators plus ``setattr``'s ``value`` and
# ``delattr``'s ``name`` defaulting to the same ``NOTSET`` sentinel we compare
# against. A pytest upgrade that changes any of these fails loudly here
# instead of silently misclassifying.
_setattr_params = inspect.signature(pytest.MonkeyPatch.setattr).parameters
_delattr_params = inspect.signature(pytest.MonkeyPatch.delattr).parameters
_setitem_params = inspect.signature(pytest.MonkeyPatch.setitem).parameters
_delitem_params = inspect.signature(pytest.MonkeyPatch.delitem).parameters
if (
    tuple(_setattr_params) != ("self", "target", "name", "value", "raising")
    or tuple(_delattr_params) != ("self", "target", "name", "raising")
    or tuple(_setitem_params) != ("self", "dic", "name", "value")
    or tuple(_delitem_params) != ("self", "dic", "name", "raising")
    or _setattr_params["value"].default is not _OMITTED
    or _delattr_params["name"].default is not _OMITTED
):
    raise RuntimeError(
        "pytest MonkeyPatch signature changed; live_patch_guard's "
        "setattr/delattr/setitem/delitem recording no longer matches the "
        "installed pytest"
    )


def _iter_source_files() -> list[Path]:
    files: list[Path] = []
    # Top-level ``*.py`` files count as readers too: none exist today, but a
    # future repo-root script must not be invisible to the read scan. The
    # directory set is derived on every call so ``TP_LIVE_PATCH_GUARD_RESCAN``
    # refreshes discovery as well as contents.
    files.extend(_REPO_ROOT.glob("*.py"))
    for dirname in _top_level_source_dirs():
        root = _REPO_ROOT / dirname
        if root.is_dir():
            files.extend(root.rglob("*.py"))
    return files


def _package_of(path: Path) -> str:
    """The dotted package a source file lives in (``live_runner.signal_sources``)."""
    try:
        parts = list(path.relative_to(_REPO_ROOT).with_suffix("").parts[:-1])
    except ValueError:
        return ""
    return ".".join(parts)


def _resolve_dotted(node: ast.AST, aliases: dict[str, str]) -> str | None:
    """Resolve a Name/Attribute chain to a dotted path through import aliases.

    An unresolvable base falls back to its own name: ``live_runner.daemon.x``
    can only appear in a module that bound ``live_runner`` somehow, and counting
    the read anyway is the conservative direction (it can only mark a patch
    live, never dead).
    """
    if isinstance(node, ast.Name):
        return aliases.get(node.id) or node.id
    if isinstance(node, ast.Attribute):
        base = _resolve_dotted(node.value, aliases)
        return f"{base}.{node.attr}" if base else None
    return None


def _abs_module(module: str | None, level: int, package: str) -> str:
    """Resolve a (possibly relative) import module to its absolute path."""
    if not level:
        return module or ""
    base = package.split(".")
    keep = len(base) - (level - 1)
    parts = base[: max(keep, 0)]
    if module:
        parts += module.split(".")
    return ".".join(parts)


class _Survey:
    """Everything the scan needs from one syntax tree, collected in one walk.

    The walk visits nodes in ``ast.walk`` order, because a later import of the
    same local name replaces an earlier one. ``statements_only`` skips the
    expressions: ``bindings`` is complete, ``reads`` stays empty.
    """

    def __init__(self, tree: ast.AST, *, statements_only: bool = False) -> None:
        walked = _STATEMENT_NODES if statements_only else _WALKED_FIELDS
        #: Imports and single-name assignments, each with "inside a function".
        self.bindings: list[tuple[ast.Import | ast.ImportFrom | ast.Assign, bool]] = []
        #: ``(function name, returned expression)``, by the innermost function.
        self.returns: list[tuple[str, ast.expr]] = []
        #: Possible reads. Left out are the values of assignments outside any
        #: function: ``X = module.attr`` binds the value once at import time -
        #: the same snapshot semantics as a top-level ``from module import
        #: attr``, which ``_nested_from_imports`` excludes. The rebound local is
        #: what call sites use, so such a read must not keep a patch "live". A
        #: ``Lambda`` in the value counts: it runs at call time.
        self.reads: list[ast.Attribute | ast.Subscript | ast.Call] = []

        queue: list[tuple[ast.AST, bool, bool, str | None]] = [(tree, False, False, None)]
        for node, in_function, snapshot, owner in queue:
            snapshot_value = None
            if isinstance(node, _READ_NODES):
                if not snapshot:
                    self.reads.append(node)
            elif isinstance(node, _FUNCTION_NODES):
                in_function, owner = True, node.name
            elif isinstance(node, (ast.Assign, ast.AnnAssign, ast.AugAssign)):
                if not in_function:
                    snapshot_value = node.value
                if (
                    isinstance(node, ast.Assign)
                    and len(node.targets) == 1
                    and isinstance(node.targets[0], ast.Name)
                ):
                    self.bindings.append((node, in_function))
            elif isinstance(node, (ast.Import, ast.ImportFrom)):
                self.bindings.append((node, in_function))
            elif isinstance(node, ast.Return):
                if owner is not None and node.value is not None:
                    self.returns.append((owner, node.value))
            elif isinstance(node, ast.Lambda):
                snapshot = False
            elif isinstance(node, ast.ClassDef):
                owner = None
            for field in _WALKED_FIELDS[type(node)]:
                child = getattr(node, field, None)
                for item in child if type(child) is list else (child,):
                    if type(item) in walked:
                        queue.append(  # noqa: PERF401 - most fields hold one node
                            (item, in_function, snapshot or item is snapshot_value, owner)
                        )


def _node_types(base: type[ast.AST]) -> set[type[ast.AST]]:
    return {base}.union(*(_node_types(kind) for kind in base.__subclasses__()))


_READ_NODES = (ast.Attribute, ast.Subscript, ast.Call)
# Names, constants and the like: nothing below them is of interest.
_LEAF_NODES = (
    ast.Name,
    ast.Constant,
    ast.expr_context,
    ast.operator,
    ast.cmpop,
    ast.boolop,
    ast.unaryop,
)
_WALKED_FIELDS = {
    kind: kind._fields for kind in _node_types(ast.AST) if not issubclass(kind, _LEAF_NODES)
}
_STATEMENT_NODES = frozenset(kind for kind in _WALKED_FIELDS if not issubclass(kind, ast.expr))


def _collect_imports(survey: _Survey, package: str) -> dict[str, str]:
    """``local name -> absolute module path`` for every import in the file.

    Function-scoped imports are included on purpose: treating them as
    file-wide aliases can only over-approximate (mark more patches live),
    never hide a real read.
    """
    aliases: dict[str, str] = {}

    for node, _in_function in survey.bindings:
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.asname:
                    aliases[alias.asname] = alias.name
                else:
                    # ``import a.b.c`` binds ``a``; Attribute chains resolve
                    # the rest, so only the root needs an entry.
                    aliases.setdefault(alias.name.split(".")[0], alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom):
            module = _abs_module(node.module, node.level, package)
            for alias in node.names:
                if alias.name == "*":
                    continue
                absolute = f"{module}.{alias.name}" if module else alias.name
                aliases[alias.asname or alias.name] = absolute
    return aliases


def _nested_from_imports(survey: _Survey, package: str) -> tuple[set[str], set[str]]:
    """(reads, opaque) for ``from X import Y`` inside function bodies.

    A from-import at module level binds at import time, so patching the source
    module afterwards cannot reach it - it must NOT count as a read, which is
    why only ``in_function`` bodies are visited. Inside a function the
    attribute is resolved at call time - that IS a read of ``X.Y``.
    """
    reads: set[str] = set()
    opaque: set[str] = set()

    for node, in_function in survey.bindings:
        if in_function and isinstance(node, ast.ImportFrom):
            module = _abs_module(node.module, node.level, package)
            for alias in node.names:
                if alias.name == "*":
                    if _has_guarded_prefix(module):
                        opaque.add(module)
                    continue
                absolute = f"{module}.{alias.name}" if module else alias.name
                if _has_guarded_prefix(absolute):
                    reads.add(absolute)
    return reads, opaque


def _call_target_name(func: ast.expr) -> str:
    if isinstance(func, ast.Name):
        return func.id
    if isinstance(func, ast.Attribute):
        return func.attr
    return ""


def _module_dotted_name(path: Path) -> str:
    """The dotted module name a source file defines (``viewer.http_helpers``)."""
    parts = list(path.relative_to(_REPO_ROOT).with_suffix("").parts)
    if parts and parts[-1] == "__init__":
        parts = parts[:-1]
    return ".".join(parts)


def _is_module_path(dotted: str) -> bool:
    """True when ``dotted`` resolves to a real module file in the repo."""
    rel = Path(*dotted.split("."))
    return (_REPO_ROOT / rel.with_suffix(".py")).is_file() or (
        _REPO_ROOT / rel / "__init__.py"
    ).is_file()


_CACHE_MAX_AGE_SECONDS = 14 * 24 * 3600


def _cache_dir() -> Path | None:
    # Not in the checkout: agent worktrees can lie inside the real DATA_DIR, where the
    # sandbox refuses every write. The home directory comes from the user database because
    # conftest points HOME at a directory that is thrown away with the session. Checkouts
    # share the cache; every entry is keyed by content, so they cannot mislead each other.
    try:
        home = pwd.getpwuid(os.getuid()).pw_dir
    except KeyError:  # a container uid without a user entry
        return None
    return Path(home) / ".cache" / "tp-live-patch-guard"


def _cache_is_allowed(directory: Path) -> bool:
    """Whether the sandbox lets this process write there; a refused try fails the session."""
    conftest = sys.modules.get("tests.conftest")
    return conftest is None or conftest._real_data_dir_violation(directory) is None


def _file_set_digest(files: list[Path]) -> str:
    """Which source files exist: ``_is_module_path`` answers depend on it."""
    names = sorted(path.relative_to(_REPO_ROOT).as_posix() for path in files)
    return hashlib.sha256("\n".join(names).encode()).hexdigest()


class _ScanCache:
    """Per-file scan results on disk, keyed by everything they depend on.

    ``context`` and this scanner's own source select the cache file; inside it each
    entry carries the content hash of the file it describes.
    Any problem with it - unreadable, malformed, not writable - means a fresh scan,
    never a failure.
    """

    def __init__(self, kind: str, *context: str) -> None:
        digest = hashlib.sha256(Path(__file__).read_bytes())
        for part in (sys.version, *context):
            digest.update(b"\0" + part.encode())
        directory = _cache_dir()
        self._writable = directory is not None and _cache_is_allowed(directory)
        self._path = (directory or Path()) / f"{kind}-{digest.hexdigest()}.json"
        self._entries: dict[str, list[Any]] = {}
        self._hashes: dict[Path, str] = {}
        self._changed = False
        if os.environ.get(_RESCAN_ENV) or not self._writable:
            return
        with contextlib.suppress(OSError, ValueError):
            loaded = json.loads(self._path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                self._entries = loaded

    def _hash(self, path: Path) -> str:
        if path not in self._hashes:
            self._hashes[path] = hashlib.sha256(path.read_bytes()).hexdigest()
        return self._hashes[path]

    def get(self, path: Path) -> list[Any] | None:
        entry = self._entries.get(path.relative_to(_REPO_ROOT).as_posix())
        try:
            if entry is not None and entry[0] == self._hash(path):
                return entry[1]
        except (OSError, LookupError, TypeError):
            pass
        return None

    def put(self, path: Path, result: list[Any]) -> None:
        with contextlib.suppress(OSError):
            self._entries[path.relative_to(_REPO_ROOT).as_posix()] = [self._hash(path), result]
            self._changed = True

    def save(self) -> None:
        """Write new entries atomically: xdist workers write at the same time."""
        if not self._changed or not self._writable:
            return
        with contextlib.suppress(OSError):
            self._path.parent.mkdir(parents=True, exist_ok=True)
            handle, temporary = tempfile.mkstemp(dir=self._path.parent, suffix=".tmp")
            try:
                with os.fdopen(handle, "w", encoding="utf-8") as stream:
                    json.dump(self._entries, stream)
                os.replace(temporary, self._path)
            except BaseException:
                os.unlink(temporary)
                raise
            oldest = time.time() - _CACHE_MAX_AGE_SECONDS
            for stale in self._path.parent.iterdir():
                if stale.stat().st_mtime < oldest:
                    stale.unlink()


# ``{owner_module}.{local_name} -> target module`` for every guarded-module
# attribute that is itself a module object. The router split binds sibling
# modules as attributes (``http_helpers.legacy_viewer`` is ``viewer.core``,
# ``http_helpers._task_recovery`` is ``viewer.tasks.recovery``), so a read
# ``_vh.legacy_viewer._load_ohlcv_df`` resolves statically to
# ``viewer.http_helpers.legacy_viewer._load_ohlcv_df`` - this map rewrites
# the alias prefix back to the real owner before the read is recorded.
_MODULE_ATTR_ALIASES: dict[str, str] = {}


def _collect_module_attr_aliases() -> dict[str, str]:
    """Module-object bindings inside guarded modules' own namespaces.

    Only files that ARE guarded modules contribute: ``viewer.http_helpers``'s
    ``legacy_viewer`` attribute is what other modules read through, and the
    binding lives in ``viewer/http_helpers.py``. Function-scoped imports are
    included for the same over-approximation reason as ``_collect_imports``.
    """
    aliases: dict[str, str] = {}
    files = _iter_source_files()
    cache = _ScanCache("aliases", _file_set_digest(files))
    for path in files:
        try:
            module_name = _module_dotted_name(path)
        except ValueError:
            continue
        if not _is_guarded_module(module_name):
            continue
        cached = cache.get(path)
        if cached is None:
            found = _module_attr_aliases_of(path, module_name)
            if found is None:
                continue  # _scan_file reports the file as opaque anyway
            cached = [found]
            cache.put(path, cached)
        aliases.update(cached[0])
    cache.save()
    return aliases


def _module_attr_aliases_of(path: Path, module_name: str) -> dict[str, str] | None:
    """The aliases one guarded module defines; ``None`` when it cannot be parsed."""
    aliases: dict[str, str] = {}
    package = _package_of(path)
    try:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    except (OSError, SyntaxError, ValueError):
        return None
    survey = _Survey(tree, statements_only=True)
    file_aliases = _collect_imports(survey, package)
    for node, _in_function in survey.bindings:
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.asname:
                    key = f"{module_name}.{alias.asname}"
                    if key != alias.name:
                        aliases[key] = alias.name
        elif isinstance(node, ast.ImportFrom):
            module = _abs_module(node.module, node.level, package)
            for alias in node.names:
                if alias.name == "*":
                    continue
                absolute = f"{module}.{alias.name}" if module else alias.name
                if _is_module_path(absolute):
                    local = alias.asname or alias.name
                    key = f"{module_name}.{local}"
                    if key != absolute:
                        aliases[key] = absolute
        elif isinstance(node.targets[0], ast.Name):
            # ``local = some.module`` binds a module object the same way
            # an import alias does.
            dotted = _resolve_dotted(node.value, file_aliases)
            if dotted and _is_module_path(dotted):
                key = f"{module_name}.{node.targets[0].id}"
                if key != dotted:
                    aliases[key] = dotted
    return aliases


def _rewrite_module_aliases(dotted: str) -> str:
    """Resolve ``owner.alias.attr`` chains through ``_MODULE_ATTR_ALIASES``.

    ``viewer.http_helpers.legacy_viewer._load_ohlcv_df`` becomes
    ``viewer.core._load_ohlcv_df``. Iterates to a fixpoint so chained aliases
    resolve; the cap only guards against a pathological alias cycle. Alias
    keys are all guarded-module attributes, so non-guarded dotted paths can
    never match - skip them before scanning the map.
    """
    if not _has_guarded_prefix(dotted):
        return dotted
    for _ in range(len(_MODULE_ATTR_ALIASES) + 1):
        for key, target in _MODULE_ATTR_ALIASES.items():
            if dotted == key:
                rewritten = target
            elif dotted.startswith(key + "."):
                rewritten = target + dotted[len(key) :]
            else:
                continue
            if rewritten == dotted:
                return dotted
            dotted = rewritten
            break
        else:
            return dotted
    return dotted


def _is_guarded_module(module_name: str) -> bool:
    return module_name in _GUARDED_TOP_LEVEL or module_name.startswith(_GUARDED_PREFIXES)


def _has_guarded_prefix(dotted: str) -> bool:
    """``dotted`` names a ``live_runner.*`` or ``viewer.*`` attribute."""
    return dotted.startswith(_GUARDED_PREFIXES)


def _module_getters(survey: _Survey, aliases: dict[str, str]) -> dict[str, set[str]]:
    """``name -> {module paths}`` for functions returning a guarded module.

    The split's lazy getters (``_helpers()``, ``_live_router()``,
    ``_backtests()``) return ``viewer.*`` modules on every call so patches keep
    propagating; ``_helpers()._foo`` is therefore a real read of
    ``viewer.http_helpers._foo`` that a plain attribute scan cannot see.
    """
    getters: dict[str, set[str]] = {}
    for name, value in survey.returns:
        dotted = _resolve_dotted(value, aliases)
        if dotted:
            dotted = _rewrite_module_aliases(dotted)
            if _has_guarded_prefix(dotted) and _is_module_path(dotted):
                getters.setdefault(name, set()).add(dotted)
    return getters


def _may_name_a_guarded_module(source: str, package: str) -> bool:
    """Whether a file can hold a read at all; most cannot.

    A read is found through the name of a guarded package, so the name has to be
    in the text. Files inside a guarded package can leave it out (relative
    imports). Python also accepts other spellings of the letters in a name.
    """
    if package.split(".")[0] in _GUARDED_TOP_LEVEL:
        return True
    if not source.isascii():
        source = unicodedata.normalize("NFKC", source)
    return any(name in source for name in _GUARDED_TOP_LEVEL)


def _scan_file(path: Path) -> tuple[set[str], set[str], set[str]]:
    """Return (attribute reads, nested-from reads, opaque modules) for one file."""
    attribute_reads: set[str] = set()
    nested_from_reads: set[str] = set()
    opaque: set[str] = set()
    package = _package_of(path)
    try:
        source = path.read_text(encoding="utf-8")
        tree = ast.parse(source, filename=str(path))
    except (OSError, SyntaxError, ValueError) as exc:
        # An unreadable reader could read any guarded name: treat the
        # whole guard as unable to prove anything rather than report false
        # dead patches off an empty read set, and say which file did it.
        warnings.warn(
            f"live_patch_guard: cannot parse {path} ({exc}); "
            "treating every guarded patch as live",
            stacklevel=2,
        )
        return attribute_reads, nested_from_reads, {_OPAQUE_ALL}

    if not _may_name_a_guarded_module(source, package):
        return attribute_reads, nested_from_reads, opaque
    survey = _Survey(tree)
    aliases = _collect_imports(survey, package)
    getters = _module_getters(survey, aliases)
    nested_from_reads, star_opaque = _nested_from_imports(survey, package)
    opaque |= star_opaque

    for node in survey.reads:
        if isinstance(node, ast.Attribute) and isinstance(node.ctx, ast.Load):
            if (
                isinstance(node.value, ast.Call)
                and isinstance(node.value.func, ast.Name)
                and node.value.func.id in getters
            ):
                # ``_helpers()._foo`` reads ``_foo`` on every module the
                # getter can return.
                for module in getters[node.value.func.id]:
                    attribute_reads.add(
                        _rewrite_module_aliases(f"{module}.{node.attr}")
                    )
            dotted = _resolve_dotted(node, aliases)
            if dotted:
                dotted = _rewrite_module_aliases(dotted)
                if _has_guarded_prefix(dotted):
                    attribute_reads.add(dotted)
        elif isinstance(node, ast.Subscript):
            # ``module.__dict__["name"]``-style reads.
            value = _resolve_dotted(node.value, aliases)
            if value:
                value = _rewrite_module_aliases(value)
            if value and _has_guarded_prefix(value):
                base = value[: -len(".__dict__")] if value.endswith(".__dict__") else value
                if isinstance(node.slice, ast.Constant) and isinstance(node.slice.value, str):
                    attribute_reads.add(f"{base}.{node.slice.value}")
                elif value.endswith(".__dict__"):
                    # ``module.__dict__[computed]`` could read any attribute.
                    opaque.add(base)
        elif isinstance(node, ast.Call):
            name = _call_target_name(node.func)
            if name in {"getattr", "hasattr"} and len(node.args) >= 2:
                target = _resolve_dotted(node.args[0], aliases)
                if target:
                    target = _rewrite_module_aliases(target)
                if target and _has_guarded_prefix(target):
                    attr = node.args[1]
                    if isinstance(attr, ast.Constant) and isinstance(attr.value, str):
                        attribute_reads.add(f"{target}.{attr.value}")
                    else:
                        opaque.add(target)
            elif name in {"import_module", "__import__"} and node.args:
                first = node.args[0]
                if (
                    isinstance(first, ast.Constant)
                    and isinstance(first.value, str)
                    and _has_guarded_prefix(first.value)
                ):
                    # The returned module's later attribute reads are
                    # unresolvable statically: treat it as opaque.
                    opaque.add(first.value)
    return attribute_reads, nested_from_reads, opaque


_REPO_READS: tuple[frozenset[str], frozenset[str], frozenset[str]] | None = None
_UNPARSEABLE: frozenset[str] = frozenset()


def _repo_reads() -> tuple[frozenset[str], frozenset[str], frozenset[str]]:
    """Every attribute read of a guarded name in non-test repo code.

    Computed once per process: re-scanning ~700 files per test would cost
    minutes per run, and mid-session source edits are not a realistic CI
    case. ``TP_LIVE_PATCH_GUARD_RESCAN`` forces a fresh scan (interactive
    use). Files that fail to parse are recorded in ``_UNPARSEABLE`` (they
    make every patch count as live via the ``_OPAQUE_ALL`` sentinel).
    """
    global _REPO_READS, _UNPARSEABLE, _MODULE_ATTR_ALIASES
    if _REPO_READS is not None and not os.environ.get(_RESCAN_ENV):
        return _REPO_READS
    _MODULE_ATTR_ALIASES = _collect_module_attr_aliases()
    attribute_reads: set[str] = set()
    nested_from_reads: set[str] = set()
    opaque: set[str] = set()
    unparseable: set[str] = set()
    files = _iter_source_files()
    cache = _ScanCache(
        "reads", _file_set_digest(files), json.dumps(_MODULE_ATTR_ALIASES, sort_keys=True)
    )
    for path in files:
        cached = cache.get(path)
        if cached is not None:
            reads, from_reads, op = (set(names) for names in cached)
        else:
            reads, from_reads, op = _scan_file(path)
            # An unparseable file is never cached: it has to warn on every run.
            if _OPAQUE_ALL not in op:
                cache.put(path, [sorted(reads), sorted(from_reads), sorted(op)])
        attribute_reads |= reads
        nested_from_reads |= from_reads
        opaque |= op
        if _OPAQUE_ALL in op:
            unparseable.add(str(path))
    cache.save()
    _UNPARSEABLE = frozenset(unparseable)
    _REPO_READS = (
        frozenset(attribute_reads),
        frozenset(nested_from_reads),
        frozenset(opaque),
    )
    return _REPO_READS


def unparseable_scanned_files() -> frozenset[str]:
    """Paths of scanned source files that failed to parse.

    Each one forces the guard to treat every patch as live, so a non-empty
    result means the guard currently cannot prove anything is dead.
    """
    _repo_reads()
    return _UNPARSEABLE


def _is_namespace_call(node: ast.AST, in_function: bool) -> bool:
    """``globals()`` anywhere; ``vars()`` only at module level.

    ``globals()`` always returns the module namespace; inside a function
    ``vars()`` returns locals, so it only counts at module scope.
    """
    return (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and not node.args
        and (node.func.id == "globals" or (node.func.id == "vars" and not in_function))
    )


@functools.lru_cache(maxsize=None)
def _module_own_reads(
    file_path: str, mtime_ns: int, size: int
) -> tuple[frozenset[str], frozenset[str], bool] | None:
    """Names the module itself loads at call time, names read via
    ``globals()``/``vars()``, and whether a computed key makes every name
    reachable; None if unreadable.

    A ``Name`` load only counts inside a function or lambda body: a
    module-level load (``LOGS_DIR = LOG_DIR``, ``os.environ.setdefault(
    "DATA_DIR", str(DATA_DIR))``) binds its value once at import - the same
    snapshot rule ``_Survey.reads`` applies to other modules' reads.
    Decorators, bases, defaults and annotations stay counted: they sit on
    the ``def``/``class`` line, so a patch there is ambiguous rather than
    provably dead.

    Assumption: the module was imported before the patch window opened, so
    its module-level loads already ran against the real values. A guarded
    module first imported *inside* a test would evaluate those loads against
    the patch and make it live - no guarded module is imported lazily in
    tests today.

    Keyed on (path, mtime, size) like ``_source_fingerprint``: a rewrite that
    preserves mtime but changes size still misses the cache.
    """
    path = Path(file_path)
    try:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=file_path)
    except (OSError, SyntaxError, ValueError):
        return None
    loaded: set[str] = set()
    dynamic: set[str] = set()
    fully_dynamic = False

    def visit_names(node: ast.AST, counted: bool) -> None:
        if isinstance(node, ast.Name):
            if isinstance(node.ctx, ast.Load) and counted:
                loaded.add(node.id)
            return
        if isinstance(node, _FUNCTION_NODES):
            for decorator in node.decorator_list:
                visit_names(decorator, True)
            visit_names(node.args, True)
            if node.returns is not None:
                visit_names(node.returns, True)
            for stmt in node.body:
                visit_names(stmt, True)
            return
        if isinstance(node, ast.Lambda):
            visit_names(node.args, True)
            visit_names(node.body, True)
            return
        if isinstance(node, ast.ClassDef):
            for decorator in node.decorator_list:
                visit_names(decorator, True)
            for base in node.bases:
                visit_names(base, True)
            for keyword in node.keywords:
                visit_names(keyword, True)
            # A class body runs where the ``class`` statement runs, so it
            # inherits the enclosing level; methods still count via
            # ``_FUNCTION_NODES``.
            for stmt in node.body:
                visit_names(stmt, counted)
            return
        for child in ast.iter_child_nodes(node):
            visit_names(child, counted)

    visit_names(tree, False)

    def visit(node: ast.AST, in_function: bool) -> None:
        nonlocal fully_dynamic
        if isinstance(node, _FUNCTION_NODES):
            in_function = True
        elif isinstance(node, ast.Subscript) and _is_namespace_call(node.value, in_function):
            key = node.slice
            if isinstance(key, ast.Constant) and isinstance(key.value, str):
                dynamic.add(key.value)
            else:
                fully_dynamic = True
        elif (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and _is_namespace_call(node.func.value, in_function)
            and node.args
        ):
            # ``globals().get("x")`` / ``globals().setdefault("x", ...)`` etc.
            key = node.args[0]
            if isinstance(key, ast.Constant) and isinstance(key.value, str):
                dynamic.add(key.value)
            else:
                fully_dynamic = True
        for child in ast.iter_child_nodes(node):
            visit(child, in_function)

    visit(tree, False)
    return frozenset(loaded), frozenset(dynamic), fully_dynamic


def _module_file(module: ModuleType) -> Path | None:
    file_path = getattr(module, "__file__", None)
    if not file_path:
        return None
    path = Path(file_path)
    return path if path.suffix == ".py" and path.is_file() else None


def patch_target_is_live(
    module: ModuleType,
    name: str,
    reads: tuple[frozenset[str], frozenset[str], frozenset[str]] | None = None,
) -> bool:
    """True unless the patch on ``module.name`` is provably never read.

    Any one reader is enough, so the order of the checks cannot change the
    answer. The module's own source is asked first because it is one parse,
    while ``_repo_reads`` parses the whole repo: a process whose patches are all
    read by their own module (the autouse fixtures' are) never pays for the scan.
    """
    module_name = getattr(module, "__name__", "") or ""
    if not _is_guarded_module(module_name):
        return True
    path = _module_file(module)
    if path is None:
        return True
    try:
        stat = path.stat()
        own = _module_own_reads(str(path), stat.st_mtime_ns, stat.st_size)
    except OSError:
        return True
    if own is None:
        return True
    loaded, dynamic, fully_dynamic = own
    if fully_dynamic or name in loaded or name in dynamic:
        return True
    attribute_reads, nested_from_reads, opaque = reads or _repo_reads()
    if _OPAQUE_ALL in opaque:
        return True
    key = f"{module_name}.{name}"
    if key in attribute_reads or key in nested_from_reads:
        return True
    return module_name in opaque or any(module_name.startswith(op + ".") for op in opaque)


def _recorded_patch(target: Any, name: Any, value: Any) -> tuple[str, str] | None:
    """The (module path, attribute) a MonkeyPatch.setattr call patches, if any."""
    if isinstance(target, str) and "." in target:
        if value is _OMITTED or not isinstance(name, str):
            # ``setattr("pkg.mod.attr", value)``: the value arrives in the
            # ``name`` slot positionally. A non-str ``name`` alongside a value
            # is rejected by today's pytest, but recording it keeps the guard
            # correct if a future pytest makes ``name`` optional.
            module_path, _, attr = target.rpartition(".")
            return module_path, attr
        # ``setattr("pkg.mod", "attr", value)``: rejected by today's pytest
        # (``getattr`` on the string target raises), but if a future pytest
        # accepts a module-path target with a separate name, record it.
        return target, name
    if isinstance(target, ModuleType) and isinstance(name, str) and value is not _OMITTED:
        return getattr(target, "__name__", "") or "", name
    return None


def _recorded_delattr(target: Any, name: Any) -> tuple[str, str] | None:
    """The (module path, attribute) a MonkeyPatch.delattr call targets, if any.

    Same shapes as ``setattr`` minus the value: ``delattr("pkg.mod.attr")`` or
    ``delattr(module, "attr")``. A deletion nothing reads is as dead as a set.
    """
    if isinstance(target, str) and "." in target:
        if not isinstance(name, str):
            module_path, _, attr = target.rpartition(".")
            return module_path, attr
        # ``delattr("pkg.mod", "attr")``: rejected/no-op under today's pytest,
        # recorded anyway so a future pytest accepting the shape stays covered.
        return target, name
    if isinstance(target, ModuleType) and isinstance(name, str):
        return getattr(target, "__name__", "") or "", name
    return None


def _recorded_dict_mutation(dic: Any, name: Any) -> tuple[str, str] | None:
    """The (module path, key) a ``setitem``/``delitem`` on a module ``__dict__``
    mutates, if the mapping is a loaded guarded module's namespace."""
    if not isinstance(dic, dict) or not isinstance(name, str):
        return None
    for module in list(sys.modules.values()):
        module_name = getattr(module, "__name__", "") or ""
        if _is_guarded_module(module_name) and module.__dict__ is dic:
            return module_name, name
    return None


class LiveRunnerPatchGuard:
    """Records ``MonkeyPatch`` mutators on guarded (``live_runner.*``/``viewer.*``) modules.

    Installed once per session (see :func:`session_guard`): autouse fixtures
    run in *name* order, so a function-scoped fixture cannot guarantee it
    wraps the other autouse fixtures' ``MonkeyPatch`` calls - the wrapper
    must already be in place before the session's first fixture runs.
    ``begin_test``/``end_test`` bracket each test's record collection, driven
    by the ``pytest_runtest_setup``/``pytest_runtest_teardown`` hooks in
    ``tests/conftest.py``; ``report()`` fails the test when a recorded patch
    names an attribute nothing can read (see module docstring).
    """

    def __init__(self) -> None:
        # ``_current`` collects the in-flight test's records; ``_pending``
        # collects anything patched outside a test (collection time, session
        # fixtures) and folds into the next test's records.
        self._current: list[tuple[str, str]] | None = None
        self._pending: list[tuple[str, str]] = []
        self._begun = False
        self._original_setattr: Any = None
        self._original_delattr: Any = None
        self._original_setitem: Any = None
        self._original_delitem: Any = None

    @property
    def records(self) -> list[tuple[str, str]]:
        """The live record list: the in-flight test's, or the pending one."""
        return self._current if self._current is not None else self._pending

    def begin_test(self) -> None:
        """Start collecting for a test; folds in records made outside tests."""
        self._current = self._pending
        self._pending = []
        self._begun = True

    def end_test(self) -> list[tuple[str, str]]:
        """Stop collecting and return the test's records for ``report()``."""
        if not self._begun:
            # Without the begin/end pairing every record lands in ``_pending``
            # and ``report()`` silently checks nothing - fail loudly instead.
            raise RuntimeError(
                "live_patch_guard.end_test() without a matching begin_test(): "
                "the conftest hook pairing broke and the guard would no-op"
            )
        records = self._current if self._current is not None else []
        self._current = None
        self._begun = False
        return records

    def install(self) -> None:
        self._original_setattr = pytest.MonkeyPatch.setattr
        self._original_delattr = pytest.MonkeyPatch.delattr
        self._original_setitem = pytest.MonkeyPatch.setitem
        self._original_delitem = pytest.MonkeyPatch.delitem
        # Record through ``self.records`` at call time, not a captured list:
        # ``begin_test``/``end_test`` swap the active list per test.
        guard_self = self
        original_setattr = self._original_setattr
        original_delattr = self._original_delattr
        original_setitem = self._original_setitem
        original_delitem = self._original_delitem

        def _guarded_setattr(mp_self: pytest.MonkeyPatch, *args: Any, **kwargs: Any) -> None:
            target = args[0] if args else kwargs.get("target")
            name = args[1] if len(args) > 1 else kwargs.get("name")
            value = args[2] if len(args) > 2 else kwargs.get("value", _OMITTED)
            recorded = _recorded_patch(target, name, value)
            if recorded is not None and _is_guarded_module(recorded[0]):
                guard_self.records.append(recorded)
            return original_setattr(mp_self, *args, **kwargs)

        def _guarded_delattr(mp_self: pytest.MonkeyPatch, *args: Any, **kwargs: Any) -> None:
            target = args[0] if args else kwargs.get("target")
            name = args[1] if len(args) > 1 else kwargs.get("name", _OMITTED)
            recorded = _recorded_delattr(target, name)
            if recorded is not None and _is_guarded_module(recorded[0]):
                guard_self.records.append(recorded)
            return original_delattr(mp_self, *args, **kwargs)

        def _guarded_dict_mutation(
            mp_self: pytest.MonkeyPatch, original: Any, *args: Any, **kwargs: Any
        ) -> None:
            dic = args[0] if args else kwargs.get("dic")
            name = args[1] if len(args) > 1 else kwargs.get("name")
            recorded = _recorded_dict_mutation(dic, name)
            if recorded is not None:
                guard_self.records.append(recorded)
            return original(mp_self, *args, **kwargs)

        def _guarded_setitem(mp_self: pytest.MonkeyPatch, *args: Any, **kwargs: Any) -> None:
            return _guarded_dict_mutation(mp_self, original_setitem, *args, **kwargs)

        def _guarded_delitem(mp_self: pytest.MonkeyPatch, *args: Any, **kwargs: Any) -> None:
            return _guarded_dict_mutation(mp_self, original_delitem, *args, **kwargs)

        pytest.MonkeyPatch.setattr = _guarded_setattr  # type: ignore[assignment]
        pytest.MonkeyPatch.delattr = _guarded_delattr  # type: ignore[assignment]
        pytest.MonkeyPatch.setitem = _guarded_setitem  # type: ignore[assignment]
        pytest.MonkeyPatch.delitem = _guarded_delitem  # type: ignore[assignment]

    def uninstall(self) -> None:
        if self._original_setattr is not None:
            pytest.MonkeyPatch.setattr = self._original_setattr  # type: ignore[method-assign]
            self._original_setattr = None
        if self._original_delattr is not None:
            pytest.MonkeyPatch.delattr = self._original_delattr  # type: ignore[method-assign]
            self._original_delattr = None
        if self._original_setitem is not None:
            pytest.MonkeyPatch.setitem = self._original_setitem  # type: ignore[method-assign]
            self._original_setitem = None
        if self._original_delitem is not None:
            pytest.MonkeyPatch.delitem = self._original_delitem  # type: ignore[method-assign]
            self._original_delitem = None

    def report(self, records: list[tuple[str, str]]) -> None:
        """Fail listing every recorded patch that nothing reads.

        ``records`` is required on purpose: a bare ``report()`` after
        ``end_test()`` would read the empty pending list and silently check
        nothing, so callers must pass either ``end_test()``'s return value
        (the teardown hook) or ``self.records`` mid-test.
        """
        dead: list[str] = []
        uninspectable: list[str] = []
        seen: set[tuple[str, str]] = set()
        for module_path, name in records:
            if name.startswith("__") and name.endswith("__"):
                # Dunders (``__path__``, ``__file__``, ...) are read by the
                # import machinery and runtime, never as AST ``Name`` loads -
                # a static read scan can never see them, so they cannot be
                # proven dead.
                continue
            if (module_path, name) in seen:
                continue
            seen.add((module_path, name))
            module = sys.modules.get(module_path)
            if not isinstance(module, ModuleType):
                try:
                    # A test may have dropped the module from sys.modules
                    # (importlib.reload-style tests do); re-importing is what
                    # the patch itself would have done anyway.
                    module = importlib.import_module(module_path)
                except Exception as exc:
                    uninspectable.append(f"{module_path} ({exc})")
                    continue
            if not patch_target_is_live(module, name):
                dead.append(f"{module_path}.{name}")
        problems: list[str] = []
        if dead:
            problems.append(
                "monkeypatch patched names that nothing reads "
                "(dead patches - after the #283 split these would hit nothing):\n  "
                + "\n  ".join(sorted(dead))
            )
        if uninspectable:
            problems.append(
                "monkeypatch patched guarded modules that cannot be inspected, "
                "so their patches went unchecked:\n  " + "\n  ".join(sorted(uninspectable))
            )
        if problems:
            pytest.fail("\n".join(problems))


_SESSION_GUARD: LiveRunnerPatchGuard | None = None


def session_guard() -> LiveRunnerPatchGuard:
    """The process-wide guard, installed on first use.

    Called from ``pytest_configure`` in ``tests/conftest.py`` so the
    ``MonkeyPatch`` wrapper is in place before any fixture - autouse or not -
    makes its first patch call. Autouse fixtures run in *name* order, so a
    function-scoped fixture cannot guarantee that ordering; installing at
    configure time can.
    """
    global _SESSION_GUARD
    if _SESSION_GUARD is None:
        _SESSION_GUARD = LiveRunnerPatchGuard()
        _SESSION_GUARD.install()
    return _SESSION_GUARD
