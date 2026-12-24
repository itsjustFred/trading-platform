"""Which repository modules a Python file executes when it is loaded.

The promotion gate (``runner/promotion_enforcement.py``) and the grid identity
(``runner/grid_identity.py``) both bind a strategy to the code it imports.
Imports are read statically; nothing is executed. Standard library only.
"""

from __future__ import annotations

import ast
import hashlib
import sys
from collections.abc import Mapping
from pathlib import Path


class ImportClosureError(ValueError):
    """The repository modules a file imports could not be resolved."""


def _sha256_of(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _module_file(name: str, repo_root: Path) -> Path | None:
    """The repository file that defines dotted module ``name``, if there is one.

    A regular package wins over a module of the same name, as in the import system.
    """
    parts = name.split(".")
    if not all(parts):
        return None
    for candidate in (
        repo_root.joinpath(*parts, "__init__.py"),
        repo_root.joinpath(*parts).with_suffix(".py"),
    ):
        if candidate.is_file():
            return candidate
    return None


def _parent_names(dotted: str) -> list[str]:
    """``a.b.c`` -> ``["a", "a.b", "a.b.c"]``: every package Python executes to load it."""
    parts = dotted.split(".")
    return [".".join(parts[: index + 1]) for index in range(len(parts))]


#: One import statement: (level, module, imported names, is_from_import).
_ImportStatement = tuple[int, str, tuple[str, ...], bool]
#: Parsed import statements keyed by the SHA256 of the source they came from.
#: Imports depend only on the content, so a changed file is a new key.
_IMPORTS_BY_DIGEST: dict[str, tuple[_ImportStatement, ...]] = {}
_IMPORTS_CACHE_LIMIT = 1024


def _import_statements(source: bytes, digest: str, filename: str) -> tuple[_ImportStatement, ...]:
    cached = _IMPORTS_BY_DIGEST.get(digest)
    if cached is not None:
        return cached
    tree = ast.parse(source.decode("utf-8"), filename=filename)
    statements: list[_ImportStatement] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            statements.append((0, "", tuple(alias.name for alias in node.names), False))
        elif isinstance(node, ast.ImportFrom):
            statements.append(
                (
                    node.level,
                    node.module or "",
                    tuple(alias.name for alias in node.names),
                    True,
                )
            )
    if len(_IMPORTS_BY_DIGEST) >= _IMPORTS_CACHE_LIMIT:
        _IMPORTS_BY_DIGEST.clear()
    result = tuple(statements)
    _IMPORTS_BY_DIGEST[digest] = result
    return result


def _star_import_submodules(package: str, repo_root: Path) -> set[str]:
    """Submodules ``from package import *`` may load.

    Python imports every submodule that the package's ``__all__`` names. The list
    can be built at run time, so a package that mentions ``__all__`` binds all its
    direct submodules rather than only those that can be read from the source.
    """
    init = repo_root.joinpath(*package.split("."), "__init__.py")
    if not init.is_file() or b"__all__" not in init.read_bytes():
        return set()
    names = {path.stem for path in init.parent.glob("*.py") if path != init}
    names |= {path.parent.name for path in init.parent.glob("*/__init__.py")}
    return {f"{package}.{name}" for name in names}


def _imported_names(
    statement: _ImportStatement, *, package: str | None, repo_root: Path
) -> set[str]:
    """Dotted names one import statement may load. ``package`` is None outside the repo."""
    level, module, names, is_from = statement
    if not is_from:
        return set(names)
    if level:
        if package is None:
            raise ImportClosureError("a relative import outside the repository cannot be bound")
        parts = package.split(".") if package else []
        if level - 1 > len(parts):
            raise ImportClosureError("a relative import reaches above the repository root")
        base_parts = parts[: len(parts) - (level - 1)]
    else:
        base_parts = []
    base = ".".join([*base_parts, *([module] if module else [])])
    result = {base} if base else set()
    for name in names:
        if name == "*":
            if base:
                result |= _star_import_submodules(base, repo_root)
        else:
            result.add(".".join(part for part in (base, name) if part))
    return result


def repository_import_closure(
    start: Path, *, repo_root: Path, start_packages: bool = True
) -> dict[str, str]:
    """SHA256 of every repository module that importing ``start`` executes.

    Walks the static ``import`` / ``from ... import`` statements of ``start``
    and of each repository module it reaches. A dotted name binds every file
    Python would execute to load it: the module itself and each parent package
    ``__init__.py``; the parent packages of ``start`` itself are seeded the
    same way, unless ``start_packages`` is False (a file loaded by path does not
    execute them). ``from package import *`` also binds the submodules that
    ``__all__`` may name. Only files under ``repo_root`` are returned, keyed by their
    POSIX path relative to it. ``start`` itself is not included: the caller
    binds it by its own SHA256. Standard-library and third-party names
    resolve to nothing under the repository and are skipped.

    Dynamic imports (``importlib``, ``__import__``) are not visible to this walk.
    """
    root = repo_root.resolve()
    start_resolved = start.resolve()
    seen: set[Path] = {start_resolved}
    todo: list[Path] = [start_resolved]
    found: dict[str, str] = {}
    resolved_names: dict[str, Path | None] = {}
    if start_packages and start_resolved.is_relative_to(root):
        # Importing start executes every parent package __init__.py first.
        package_dirs = start_resolved.relative_to(root).parent.parts
        for depth in range(1, len(package_dirs) + 1):
            init = root.joinpath(*package_dirs[:depth], "__init__.py")
            if init.is_file() and init.resolve() not in seen:
                resolved = init.resolve()
                seen.add(resolved)
                todo.append(resolved)
                found[_repository_key(resolved, root)] = _sha256_of(resolved)
    while todo:
        current = todo.pop()
        try:
            source = current.read_bytes()
            statements = _import_statements(
                source, hashlib.sha256(source).hexdigest(), str(current)
            )
        except (OSError, UnicodeError, SyntaxError) as exc:
            raise ImportClosureError(
                f"imports of {current.name} cannot be read: {exc}"
            ) from exc
        package: str | None = None
        if current.is_relative_to(root):
            # The package a module's relative imports resolve against.
            package = ".".join(current.relative_to(root).parent.parts)
        for statement in statements:
            for name in _imported_names(statement, package=package, repo_root=root):
                for dotted in _parent_names(name):
                    if dotted not in resolved_names:
                        module = _module_file(dotted, root)
                        resolved_names[dotted] = module.resolve() if module else None
                    resolved_module = resolved_names[dotted]
                    if resolved_module is None or resolved_module in seen:
                        continue
                    seen.add(resolved_module)
                    todo.append(resolved_module)
                    found[_repository_key(resolved_module, root)] = _sha256_of(resolved_module)
    return dict(sorted(found.items()))


def _repository_key(resolved: Path, root: Path) -> str:
    """POSIX path of ``resolved`` relative to the repository, or refuse it.

    A module that resolves outside the repository (e.g. a symlink to an external file)
    cannot be bound by the repository's hashes, so it is refused instead of
    escaping as a bare ``ValueError``.
    """
    if not resolved.is_relative_to(root):
        raise ImportClosureError(
            f"{resolved} resolves outside the repository and cannot be bound"
        )
    return resolved.relative_to(root).as_posix()


def refuse_bare_folder_imports(
    path: Path, closure: Mapping[str, str], *, repo_root: Path
) -> None:
    """Refuse ``import helper`` for a file beside the strategy.

    A strategy is loaded by path, so its folder is not importable. Such an
    import only works if something adds the folder to ``sys.path``, and the
    closure, which resolves from the repository root, would not bind the file.
    """
    root = repo_root.resolve()
    folder = path.resolve().parent
    bound = (root / relative for relative in closure)
    for current in [path.resolve(), *(item for item in bound if item.is_relative_to(folder))]:
        source = current.read_bytes()
        statements = _import_statements(source, hashlib.sha256(source).hexdigest(), str(current))
        for level, module, names, is_from in statements:
            if level:
                continue
            for name in (module,) if is_from else names:
                top = name.split(".")[0]
                if top in sys.stdlib_module_names or (root / top).exists():
                    continue
                if _module_file(top, root) is not None:
                    continue
                for beside in (current.parent, folder):
                    if (beside / f"{top}.py").is_file() or any((beside / top).rglob("*.py")):
                        raise ImportClosureError(
                            f"'{top}' imported by {current.name} is a file beside the "
                            "strategy and cannot be bound; import it by its full "
                            "name (strategies.<name>.<module>)"
                        )
