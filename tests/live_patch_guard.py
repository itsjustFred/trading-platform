"""Guard against ``monkeypatch.setattr`` patches that can never take effect.

Improvement-run proposal G28, part 1. ``live_runner.daemon`` is patched ~150
times across the suite; once the module is split (#283) a patch can keep
"passing" while silently hitting a name the code under test no longer reads.
``raising=True`` already fails a patch whose attribute does not exist - this
guard covers the other half: the attribute exists but *nothing reads it*, so
the patch is dead on arrival.

Mechanism (the cheapest reliable one): a patch is live when the name is
provably observable through the module, checked statically -

* the module's own source loads the name as a global (``ast.Name`` in ``Load``
  context: every function reads module globals this way), or the name appears
  as a string constant there (``globals()["x"]``, ``getattr``-style access);
* any file in the repo reads ``<module>.<name>`` as an attribute
  (``daemon._foo(...)``), imports it inside a function
  (``from live_runner.daemon import _foo`` resolves the attribute at call
  time), or reads it through ``getattr``/``hasattr``/``__dict__[...]``.

A top-level ``from live_runner.daemon import _foo`` does *not* count: it binds
the object at import time, so patching ``daemon._foo`` afterwards cannot reach
it - exactly the silent dead patch this guard exists to catch.

The check is deliberately conservative: anything it cannot resolve statically
(a ``getattr`` with a computed attribute name, ``import_module`` with a
computed module name, an unparseable module) counts as live, so the guard only
fails a patch it can prove is unread. It cannot prove the opposite - a name
loaded in a code path the test never executes, or bound only as a local
variable, still counts as live.

Covered mutators: ``MonkeyPatch.setattr`` and ``MonkeyPatch.delattr``. The
dict mutators (``setitem``/``delitem`` on ``module.__dict__``) are not
recorded - their target is a plain dict with no link back to the module.

The repo-wide read set is computed once per process and assumes sources do
not change mid-session, which holds for the test suite.
"""

from __future__ import annotations

import ast
import functools
import importlib
import sys
import warnings
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
from _pytest.compat import NOTSET as _OMITTED

_LIVE_RUNNER_PREFIX = "live_runner."
_OPAQUE_ALL: Any = object()  # sentinel: an unparseable reader could read anything
# Test-data directories that are never readers of live_runner names (Pine
# scripts, intentional syntax errors). Helper code must not live under these.
_FIXTURE_DIRS = (("tests", "fixtures"), ("tests", "parity", "fixtures"))
_REPO_ROOT = Path(__file__).resolve().parents[1]
_SCAN_DIRS = (
    "data_tools",
    "live_runner",
    "risk",
    "runner",
    "scheduler",
    "scripts",
    "shared",
    "signal_bots",
    "strategies",
    "tests",
    "validation",
    "viewer",
)
_FUNCTION_NODES = (ast.FunctionDef, ast.AsyncFunctionDef)


def _iter_source_files() -> list[Path]:
    files: list[Path] = []
    for dirname in _SCAN_DIRS:
        root = _REPO_ROOT / dirname
        if root.is_dir():
            files.extend(
                path
                for path in root.rglob("*.py")
                if not any(
                    path.relative_to(_REPO_ROOT).parts[: len(prefix)] == prefix
                    for prefix in _FIXTURE_DIRS
                )
            )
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


def _collect_imports(tree: ast.AST, package: str) -> dict[str, str]:
    """``local name -> absolute module path`` for every import in the file.

    Function-scoped imports are included on purpose: treating them as
    file-wide aliases can only over-approximate (mark more patches live),
    never hide a real read.
    """
    aliases: dict[str, str] = {}

    def abs_module(module: str | None, level: int) -> str:
        if not level:
            return module or ""
        base = package.split(".")
        keep = len(base) - (level - 1)
        parts = base[: max(keep, 0)]
        if module:
            parts += module.split(".")
        return ".".join(parts)

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.asname:
                    aliases[alias.asname] = alias.name
                else:
                    # ``import a.b.c`` binds ``a``; Attribute chains resolve
                    # the rest, so only the root needs an entry.
                    aliases.setdefault(alias.name.split(".")[0], alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom):
            module = abs_module(node.module, node.level)
            for alias in node.names:
                if alias.name == "*":
                    continue
                absolute = f"{module}.{alias.name}" if module else alias.name
                aliases[alias.asname or alias.name] = absolute
    return aliases


def _nested_from_imports(tree: ast.AST, package: str) -> tuple[set[str], set[str]]:
    """(reads, opaque) for ``from X import Y`` inside function bodies.

    A from-import at module level binds at import time, so patching the source
    module afterwards cannot reach it. Inside a function the attribute is
    resolved at call time - that IS a read of ``X.Y``.
    """
    reads: set[str] = set()
    opaque: set[str] = set()

    def abs_module(module: str | None, level: int) -> str:
        if not level:
            return module or ""
        base = package.split(".")
        keep = len(base) - (level - 1)
        parts = base[: max(keep, 0)]
        if module:
            parts += module.split(".")
        return ".".join(parts)

    def visit(node: ast.AST, in_function: bool) -> None:
        if isinstance(node, _FUNCTION_NODES):
            in_function = True
        elif isinstance(node, ast.ImportFrom) and in_function:
            module = abs_module(node.module, node.level)
            for alias in node.names:
                if alias.name == "*":
                    if module.startswith(_LIVE_RUNNER_PREFIX):
                        opaque.add(module)
                    continue
                absolute = f"{module}.{alias.name}" if module else alias.name
                if absolute.startswith(_LIVE_RUNNER_PREFIX):
                    reads.add(absolute)
        for child in ast.iter_child_nodes(node):
            visit(child, in_function)

    visit(tree, False)
    return reads, opaque


def _call_target_name(func: ast.expr) -> str:
    if isinstance(func, ast.Name):
        return func.id
    if isinstance(func, ast.Attribute):
        return func.attr
    return ""


def _is_live_runner_module(module_name: str) -> bool:
    return module_name == "live_runner" or module_name.startswith(_LIVE_RUNNER_PREFIX)


def _scan_file(path: Path) -> tuple[set[str], set[str], set[str]]:
    """Return (attribute reads, nested-from reads, opaque modules) for one file."""
    attribute_reads: set[str] = set()
    nested_from_reads: set[str] = set()
    opaque: set[str] = set()
    try:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    except (OSError, SyntaxError, ValueError) as exc:
        # An unreadable reader could read any live_runner name: treat the
        # whole guard as unable to prove anything rather than report false
        # dead patches off an empty read set, and say which file did it.
        warnings.warn(
            f"live_patch_guard: cannot parse {path} ({exc}); "
            "treating every live_runner patch as live",
            stacklevel=2,
        )
        return attribute_reads, nested_from_reads, {_OPAQUE_ALL}

    package = _package_of(path)
    aliases = _collect_imports(tree, package)
    nested_from_reads, star_opaque = _nested_from_imports(tree, package)
    opaque |= star_opaque

    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute):
            dotted = _resolve_dotted(node, aliases)
            if dotted and dotted.startswith(_LIVE_RUNNER_PREFIX):
                attribute_reads.add(dotted)
        elif isinstance(node, ast.Subscript):
            # ``module.__dict__["name"]``-style reads.
            value = _resolve_dotted(node.value, aliases)
            if value and value.startswith(_LIVE_RUNNER_PREFIX):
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
                if target and target.startswith(_LIVE_RUNNER_PREFIX):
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
                    and first.value.startswith(_LIVE_RUNNER_PREFIX)
                ):
                    # The returned module's later attribute reads are
                    # unresolvable statically: treat it as opaque.
                    opaque.add(first.value)
    return attribute_reads, nested_from_reads, opaque


@functools.lru_cache(maxsize=1)
def _repo_reads() -> tuple[frozenset[str], frozenset[str], frozenset[str]]:
    """Every attribute read of a ``live_runner.*`` name anywhere in the repo."""
    attribute_reads: set[str] = set()
    nested_from_reads: set[str] = set()
    opaque: set[str] = set()
    for path in _iter_source_files():
        reads, from_reads, op = _scan_file(path)
        attribute_reads |= reads
        nested_from_reads |= from_reads
        opaque |= op
    return frozenset(attribute_reads), frozenset(nested_from_reads), frozenset(opaque)


@functools.lru_cache(maxsize=None)
def _module_own_reads(
    file_path: str, mtime_ns: int
) -> tuple[frozenset[str], frozenset[str]] | None:
    """Names the module itself loads plus its string constants; None if unreadable."""
    path = Path(file_path)
    try:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=file_path)
    except (OSError, SyntaxError, ValueError):
        return None
    loaded: set[str] = set()
    docstring_ids: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load):
            loaded.add(node.id)
        if isinstance(node, (ast.Module, *_FUNCTION_NODES, ast.ClassDef)) and node.body:
            # Only a real docstring (a plain string constant) is excluded;
            # an f-string first statement is an expression, not a docstring.
            first = node.body[0]
            if ast.get_docstring(node) is not None and isinstance(first, ast.Expr):
                docstring_ids.add(id(first.value))
    strings = {
        node.value
        for node in ast.walk(tree)
        if isinstance(node, ast.Constant)
        and isinstance(node.value, str)
        and id(node) not in docstring_ids
    }
    return frozenset(loaded), frozenset(strings)


def _module_file(module: ModuleType) -> Path | None:
    file_path = getattr(module, "__file__", None)
    if not file_path:
        return None
    path = Path(file_path)
    return path if path.suffix == ".py" and path.is_file() else None


def patch_target_is_live(module: ModuleType, name: str) -> bool:
    """True unless the patch on ``module.name`` is provably never read."""
    module_name = getattr(module, "__name__", "") or ""
    if not _is_live_runner_module(module_name):
        return True
    attribute_reads, nested_from_reads, opaque = _repo_reads()
    if _OPAQUE_ALL in opaque:
        return True
    key = f"{module_name}.{name}"
    if key in attribute_reads or key in nested_from_reads:
        return True
    if module_name in opaque or any(
        module_name.startswith(op + ".") for op in opaque
    ):
        return True
    path = _module_file(module)
    if path is None:
        return True
    try:
        own = _module_own_reads(str(path), path.stat().st_mtime_ns)
    except OSError:
        return True
    if own is None:
        return True
    loaded, strings = own
    return name in loaded or name in strings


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
        return None
    if isinstance(target, ModuleType) and isinstance(name, str) and value is not _OMITTED:
        return getattr(target, "__name__", "") or "", name
    return None


def _recorded_delattr(target: Any, name: Any) -> tuple[str, str] | None:
    """The (module path, attribute) a MonkeyPatch.delattr call targets, if any.

    Same shapes as ``setattr`` minus the value: ``delattr("pkg.mod.attr")`` or
    ``delattr(module, "attr")``. A deletion nothing reads is as dead as a set.
    """
    if isinstance(target, str) and "." in target and not isinstance(name, str):
        module_path, _, attr = target.rpartition(".")
        return module_path, attr
    if isinstance(target, ModuleType) and isinstance(name, str):
        return getattr(target, "__name__", "") or "", name
    return None


class LiveRunnerPatchGuard:
    """Records ``MonkeyPatch.setattr``/``delattr`` calls on ``live_runner.*`` modules.

    Installed for the duration of one test; ``report()`` fails the test when a
    recorded patch names an attribute nothing can read (see module docstring).
    """

    def __init__(self) -> None:
        self.records: list[tuple[str, str]] = []
        self._original_setattr: Any = None
        self._original_delattr: Any = None

    def install(self) -> None:
        self._original_setattr = pytest.MonkeyPatch.setattr
        self._original_delattr = pytest.MonkeyPatch.delattr
        records = self.records
        original_setattr = self._original_setattr
        original_delattr = self._original_delattr

        def _guarded_setattr(mp_self: pytest.MonkeyPatch, *args: Any, **kwargs: Any) -> None:
            target = args[0] if args else kwargs.get("target")
            name = args[1] if len(args) > 1 else kwargs.get("name")
            value = args[2] if len(args) > 2 else kwargs.get("value", _OMITTED)
            recorded = _recorded_patch(target, name, value)
            if recorded is not None and _is_live_runner_module(recorded[0]):
                records.append(recorded)
            return original_setattr(mp_self, *args, **kwargs)

        def _guarded_delattr(mp_self: pytest.MonkeyPatch, *args: Any, **kwargs: Any) -> None:
            target = args[0] if args else kwargs.get("target")
            name = args[1] if len(args) > 1 else kwargs.get("name", _OMITTED)
            recorded = _recorded_delattr(target, name)
            if recorded is not None and _is_live_runner_module(recorded[0]):
                records.append(recorded)
            return original_delattr(mp_self, *args, **kwargs)

        pytest.MonkeyPatch.setattr = _guarded_setattr  # type: ignore[assignment]
        pytest.MonkeyPatch.delattr = _guarded_delattr  # type: ignore[assignment]

    def uninstall(self) -> None:
        if self._original_setattr is not None:
            pytest.MonkeyPatch.setattr = self._original_setattr  # type: ignore[method-assign]
            self._original_setattr = None
        if self._original_delattr is not None:
            pytest.MonkeyPatch.delattr = self._original_delattr  # type: ignore[method-assign]
            self._original_delattr = None

    def report(self) -> None:
        """Fail listing every recorded patch that nothing reads."""
        dead: list[str] = []
        seen: set[tuple[str, str]] = set()
        for module_path, name in self.records:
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
                    # A skipped inspection must be visible: a dead patch here
                    # would survive silently otherwise.
                    warnings.warn(
                        f"live_patch_guard: cannot inspect {module_path} "
                        f"({exc}); its recorded patches go unchecked",
                        stacklevel=2,
                    )
                    continue
            if not patch_target_is_live(module, name):
                dead.append(f"{module_path}.{name}")
        if dead:
            pytest.fail(
                "monkeypatch.setattr patched live_runner names that nothing reads "
                "(dead patches - after the #283 split these would hit nothing):\n  "
                + "\n  ".join(sorted(dead))
            )
