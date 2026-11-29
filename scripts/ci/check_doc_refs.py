"""Lint code references in the docs: no line numbers, symbol refs must resolve.

Docs cite code as `` `path/to/file.py::symbol` `` — never `` `file.py:123` ``.
Line numbers rot silently; a symbol reference either resolves or fails this
check, so a renamed or deleted symbol is caught in CI instead of misleading the
next reader. The convention is documented in ``docs/README.md``.

Two rules, both failures:

- ``line-ref``: ``path.ext:<line>`` (``live_runner/daemon.py:615``,
  ``IntradayVolatilityBreakout.mq5:381-395``). Any file extension counts —
  the rot is the same for ``.py``, ``.mq5`` and friends. URLs are stripped
  before matching so ``https://host:8443`` and ``localhost:5556`` do not trip
  it, and the extension must start with a letter so ``127.0.0.1:8080`` and
  ``arXiv:2505.03659`` stay clean.
- ``symbol-ref``: ``path.ext::symbol`` where ``symbol`` is a ``::``/``.``
  separated path (``live_runner/daemon.py::run_daemon``,
  ``tests/test_x.py::TestFoo::test_bar`` — the pytest node-id spelling).
  Resolution never imports project code:

  - ``.py`` files are parsed with :mod:`ast`. The first segment resolves
    when the file has exactly one def/class/assignment/import with that
    name — module-level or nested, so ``adapter.py::connect`` may name a
    method. A name defined twice must be qualified
    (``file.py::Class::name``); pytest node ids like
    ``tests/test_x.py::TestFoo::test_bar`` resolve the same way.
  - Other extensions (``.mq5``, ``.sh``, ...) resolve by file existence plus
    a word-boundary search for the last segment — enough to catch a renamed
    or deleted symbol without pretending to parse the language.

Scope: ``docs/**/*.md`` (except ``docs/adr/**`` — ADRs are historical records
and keep whatever citations they were written with), ``AGENTS.md``,
``CLAUDE.md`` and ``.agents/skills/**/*.md``.

Placeholder paths of the form ``path/to/...`` are exempt from both rules:
skill templates use them to illustrate formats, and they can never resolve.
"""

from __future__ import annotations

import argparse
import ast
import re
import sys
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]

#: Markdown files the check scans, relative to the repo root.
DOC_GLOBS = (
    "docs/**/*.md",
    "AGENTS.md",
    "CLAUDE.md",
    ".agents/skills/**/*.md",
)

#: Historical records: citations in ADRs describe the code as it was.
EXEMPT_PREFIXES = ("docs/adr/",)

#: Illustrative placeholder paths in skill/report templates (e.g.
#: ``path/to/file.py:123``) can never resolve; they are format examples, not
#: references.
PLACEHOLDER_PREFIX = "path/to/"

#: Extensions a ``::`` symbol reference may point at. ``.py`` gets the ast
#: resolver; the rest get the word-search fallback.
SYMBOL_EXTENSIONS = frozenset(
    {"py", "mq5", "mqh", "ts", "tsx", "js", "jsx", "sh", "sql", "yaml", "yml", "toml"}
)

_URL_RE = re.compile(r"https?://\S+|www\.\S+")

#: ``path.ext:<line>`` — the extension must start with a letter so IPs
#: (``127.0.0.1:8080``), versions (``v1.7.12``) and arXiv ids do not match.
_PATH_PREFIX = r"(?:\.\./)*[A-Za-z0-9_](?:[A-Za-z0-9_./-]*[A-Za-z0-9_])?"

_LINE_REF_RE = re.compile(
    rf"(?<![\w/.-])"
    rf"(?P<path>{_PATH_PREFIX}"
    r"\.[A-Za-z][A-Za-z0-9]*)"
    r":(?P<line>\d+)(?:-\d+)?"
)

#: ``path.ext::symbol`` — the symbol is ``::``/``.`` separated segments of
#: identifiers (pytest node ids use ``::`` throughout).
_SYMBOL_REF_RE = re.compile(
    rf"(?<![\w/.-])"
    rf"(?P<path>{_PATH_PREFIX}"
    r"\.(?P<ext>[A-Za-z][A-Za-z0-9]*))"
    r"::(?P<symbol>[A-Za-z_][A-Za-z0-9_]*(?:(?:::|\.)[A-Za-z_][A-Za-z0-9_]*)*)"
)


@dataclass(frozen=True)
class Violation:
    """One offending reference in one document."""

    doc: str  # repo-relative posix path of the markdown file
    line: int  # 1-based line number in the markdown file
    kind: str  # "line-ref" or "symbol-ref"
    ref: str  # the offending reference text
    detail: str  # why it failed


def iter_doc_files(root: Path) -> list[Path]:
    """Every scanned markdown file under ``root``, sorted."""
    files: set[Path] = set()
    for pattern in DOC_GLOBS:
        for path in root.glob(pattern):
            rel = path.relative_to(root).as_posix()
            if rel.startswith(EXEMPT_PREFIXES):
                continue
            if path.is_file():
                files.add(path)
    return sorted(files)


def _is_placeholder(path: str) -> bool:
    return path.startswith(PLACEHOLDER_PREFIX) or path.startswith("./" + PLACEHOLDER_PREFIX)


def _norm_ref_path(path: str) -> str:
    return path[2:] if path.startswith("./") else path


def _bind_target(target: ast.expr, names: dict[str, ast.AST]) -> None:
    """Record the names an assignment target binds at module/class scope."""
    if isinstance(target, ast.Name):
        names[target.id] = target
    elif isinstance(target, (ast.Tuple, ast.List)):
        for elt in target.elts:
            _bind_target(elt, names)
    elif isinstance(target, ast.Starred):
        _bind_target(target.value, names)


def _scope_names(body: list[ast.stmt]) -> dict[str, ast.AST]:
    """Names bound directly in one statement list (module, class or function body).

    Compound statements (``if``/``try``/``for`` ...) are transparent: a def or
    assignment inside them still binds in the enclosing scope. Function and
    class bodies are *not* entered — they are separate scopes resolved on
    demand.
    """
    names: dict[str, ast.AST] = {}
    for node in body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names[node.name] = node
        elif isinstance(node, ast.Assign):
            for target in node.targets:
                _bind_target(target, names)
        elif isinstance(node, ast.AnnAssign):
            _bind_target(node.target, names)
        elif isinstance(node, ast.Import):
            for alias in node.names:
                names[alias.asname or alias.name.split(".", 1)[0]] = node
        elif isinstance(node, ast.ImportFrom):
            for alias in node.names:
                if alias.name != "*":
                    names[alias.asname or alias.name] = node
        elif isinstance(node, ast.If):
            names.update(_scope_names(node.body))
            names.update(_scope_names(node.orelse))
        elif isinstance(node, (ast.Try, ast.TryStar)):
            names.update(_scope_names(node.body))
            names.update(_scope_names(node.orelse))
            names.update(_scope_names(node.finalbody))
            for handler in node.handlers:
                names.update(_scope_names(handler.body))
        elif isinstance(node, (ast.For, ast.AsyncFor, ast.While)):
            names.update(_scope_names(node.body))
            names.update(_scope_names(node.orelse))
        elif isinstance(node, (ast.With, ast.AsyncWith)):
            names.update(_scope_names(node.body))
        elif isinstance(node, ast.Match):
            for case in node.cases:
                names.update(_scope_names(case.body))
    return names


def _child_body(node: ast.AST) -> list[ast.stmt] | None:
    """The statement body a def/class node owns, for scope descent."""
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
        return node.body
    return None


def _iter_def_nodes(
    body: list[ast.stmt], prefix: tuple[str, ...] = ()
) -> Iterator[tuple[tuple[str, ...], ast.stmt]]:
    """Every ``def``/``class`` node at any depth below ``body``.

    Yields ``(scope_path, node)`` where ``scope_path`` is the chain of
    enclosing def/class names (empty at module level). Unlike
    :func:`_scope_names` this enters function and class bodies too — it
    backs the unqualified ``file.py::name`` lookup, where ``name`` may be a
    method or a nested helper rather than a module-level symbol.
    """
    for node in body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            yield prefix, node
            yield from _iter_def_nodes(node.body, (*prefix, node.name))
            continue
        for field in ("body", "orelse", "finalbody"):
            sub = getattr(node, field, None)
            if isinstance(sub, list):
                yield from _iter_def_nodes(
                    [s for s in sub if isinstance(s, ast.stmt)], prefix
                )
        for handler in getattr(node, "handlers", None) or []:
            yield from _iter_def_nodes(handler.body, prefix)
        for case in getattr(node, "cases", None) or []:
            yield from _iter_def_nodes(case.body, prefix)


class _PythonResolver:
    """ast-based symbol resolution for one ``.py`` file (parsed lazily)."""

    def __init__(self, path: Path) -> None:
        self._path = path
        self._tree: ast.Module | None = None
        self._parse_error: str | None = None
        self._scopes: dict[int, dict[str, ast.AST]] = {}

    def _module(self) -> ast.Module | None:
        if self._tree is None and self._parse_error is None:
            try:
                self._tree = ast.parse(self._path.read_text(encoding="utf-8"))
            except (OSError, SyntaxError, UnicodeDecodeError) as exc:
                self._parse_error = f"{type(exc).__name__}: {exc}"
        return self._tree

    def _names(self, owner: ast.AST, body: list[ast.stmt]) -> dict[str, ast.AST]:
        key = id(owner)
        if key not in self._scopes:
            self._scopes[key] = _scope_names(body)
        return self._scopes[key]

    def resolve(self, symbol: str) -> str | None:
        """``None`` when every segment resolves, else the failure detail."""
        tree = self._module()
        if tree is None:
            return f"cannot parse: {self._parse_error}"
        segments = [seg for seg in re.split(r"::|\.", symbol) if seg]
        if not segments:
            return "empty symbol"
        first = segments[0]

        # First segment: resolves only when the file has exactly one bearer
        # of the name. Methods and nested helpers are valid unqualified
        # targets (``adapter.py::connect``), but a name defined twice — e.g.
        # two ``stop`` methods — must be qualified as ``file.py::Class::name``
        # instead of resolving silently to one of them.
        candidates: list[tuple[tuple[str, ...], ast.AST]] = [
            (path, n)
            for path, n in _iter_def_nodes(tree.body)
            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
            and n.name == first
        ]
        module_binding = self._names(tree, tree.body).get(first)
        if module_binding is not None and _child_body(module_binding) is None:
            # A module-level constant or import: a leaf binding, counted
            # once (def/class bindings are already in ``candidates``).
            module_scope: tuple[str, ...] = ()
            candidates.append((module_scope, module_binding))
        if not candidates:
            return f"no symbol '{first}' in module"
        if len(candidates) > 1:
            scopes = sorted(
                "::".join((*path, first)) for path, _ in candidates
            )
            return (
                f"'{first}' is ambiguous ({len(candidates)} definitions: "
                + ", ".join(scopes)
                + "); qualify it"
            )
        node: ast.AST = candidates[0][1]
        body = _child_body(node)
        if body is None:
            if len(segments) > 1:
                return f"'{first}' is not a scope; cannot resolve '{segments[1]}'"
            return None

        for index, segment in enumerate(segments[1:], start=1):
            found = self._names(node, body).get(segment)
            if found is None:
                return f"no symbol '{segment}' in {'::'.join(segments[:index])}"
            child = _child_body(found)
            if child is None:
                if index < len(segments) - 1:
                    return f"'{segment}' is not a scope; cannot resolve '{segments[index + 1]}'"
                return None
            node, body = found, child
        return None


class _TextResolver:
    """Word-search fallback for non-Python files."""

    def __init__(self, path: Path) -> None:
        self._path = path
        self._text: str | None = None

    def resolve(self, symbol: str) -> str | None:
        if self._text is None:
            try:
                self._text = self._path.read_text(encoding="utf-8", errors="replace")
            except OSError as exc:
                return f"cannot read: {exc}"
        last = [seg for seg in re.split(r"::|\.", symbol) if seg][-1]
        if re.search(rf"\b{re.escape(last)}\b", self._text):
            return None
        return f"no symbol '{last}' in file"


def check_text(text: str, doc: str, root: Path) -> list[Violation]:
    """All violations in one markdown document's text."""
    violations: list[Violation] = []
    py_resolvers: dict[str, _PythonResolver] = {}
    text_resolvers: dict[str, _TextResolver] = {}

    for line_no, raw_line in enumerate(text.splitlines(), start=1):
        line = _URL_RE.sub(" ", raw_line)
        for match in _LINE_REF_RE.finditer(line):
            ref_path = _norm_ref_path(match.group("path"))
            if _is_placeholder(ref_path):
                continue
            violations.append(
                Violation(
                    doc=doc,
                    line=line_no,
                    kind="line-ref",
                    ref=match.group(0),
                    detail="line numbers are forbidden in docs; "
                    "reference the symbol as `path.py::symbol`",
                )
            )
        for match in _SYMBOL_REF_RE.finditer(line):
            ref_path = _norm_ref_path(match.group("path"))
            if _is_placeholder(ref_path):
                continue
            # ``::`` symbol refs are only meaningful for the extensions the
            # convention covers; other ``x::y`` uses are ignored.
            if match.group("ext") not in SYMBOL_EXTENSIONS:
                continue
            symbol = match.group("symbol")
            target = (root / ref_path).resolve()
            try:
                target.relative_to(root.resolve())
            except ValueError:
                violations.append(
                    Violation(doc, line_no, "symbol-ref", match.group(0),
                              f"path '{ref_path}' escapes the repo root")
                )
                continue
            if not target.is_file():
                violations.append(
                    Violation(doc, line_no, "symbol-ref", match.group(0),
                              f"file '{ref_path}' does not exist")
                )
                continue
            key = ref_path
            failure: str | None
            if match.group("ext") == "py":
                py_resolver = py_resolvers.get(key)
                if py_resolver is None:
                    py_resolver = _PythonResolver(target)
                    py_resolvers[key] = py_resolver
                failure = py_resolver.resolve(symbol)
            else:
                text_resolver = text_resolvers.get(key)
                if text_resolver is None:
                    text_resolver = _TextResolver(target)
                    text_resolvers[key] = text_resolver
                failure = text_resolver.resolve(symbol)
            if failure is not None:
                violations.append(
                    Violation(doc, line_no, "symbol-ref", match.group(0), failure)
                )
    return violations


def check_file(path: Path, root: Path) -> list[Violation]:
    """Violations in one markdown file (``path`` under ``root``)."""
    rel = path.relative_to(root).as_posix()
    if rel.startswith(EXEMPT_PREFIXES):
        return []
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        return [Violation(rel, 0, "read", str(path), f"cannot read: {exc}")]
    return check_text(text, rel, root)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--root",
        type=Path,
        default=REPO_ROOT,
        help="repository root to scan (default: this checkout)",
    )
    args = parser.parse_args(argv)
    root = args.root.resolve()

    violations: list[Violation] = []
    for doc in iter_doc_files(root):
        violations.extend(check_file(doc, root))

    for v in violations:
        print(f"{v.doc}:{v.line}: {v.kind} `{v.ref}` — {v.detail}", file=sys.stderr)
    if violations:
        print(
            f"check_doc_refs: {len(violations)} bad code reference(s) "
            "(see docs/README.md for the `path.py::symbol` convention)",
            file=sys.stderr,
        )
        return 1
    print("check_doc_refs: all doc code references resolve")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
