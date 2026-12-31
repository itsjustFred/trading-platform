"""Characterization tests for ``viewer.state`` (S07 part 2).

``viewer.main`` moved its process-global caches, locks, flags and the
live-stream broker into ``viewer.state``. Readers and writers use
``viewer.state._X`` attribute access; ``viewer.main`` no longer carries
the moved names, so a stale old-spelling read or patch fails loudly with
``AttributeError`` instead of silently shadowing the real state.
"""

# Scalars that were rebound via ``global`` in the pre-move ``viewer.main``.
# They must only be touched as ``viewer.state._X`` attribute access:
# ``from viewer.state import <scalar>`` freezes the value at import time and
# ``global <scalar>`` in another module writes that module's own globals.
# Locks, caches and classes are shared objects and may be imported by value.
_REBOUND_STATE_SCALARS = (
    "_BACKTEST_META_CACHE_SOURCE_MTIME_NS",
    "_DATA_VIEWS_PREWARM_DONE",
    "_JSON_MIGRATION_STATUS",
    "_LEGACY_HOOKS_INSTALLED",
    "_PORTFOLIO_META_CACHE_WARMED",
    "_TASK_CACHE_HYDRATED",
)


def _state_module_global_names() -> set[str]:
    """Top-level names ``viewer.state`` defines, parsed from source."""
    import ast
    from pathlib import Path

    import viewer.state as viewer_state

    tree = ast.parse(Path(viewer_state.__file__).read_text(encoding="utf-8"))
    defined = set()
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            defined.add(node.name)
        elif isinstance(node, ast.Assign):
            defined.update(t.id for t in node.targets if isinstance(t, ast.Name))
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            defined.add(node.target.id)
    return defined


def _first_party_trees_naming(repo_root, names):
    """``(path, syntax tree)`` of every first-party file that contains one of ``names``.

    Both scans below look for uses of a name, so a file without any of them has
    nothing to report. Parsing the whole repo takes seconds, looking for the
    names does not.
    """
    import ast
    import os
    import re
    import unicodedata
    from pathlib import Path

    any_name = re.compile("|".join(map(re.escape, sorted(names))))
    for directory, dirnames, filenames in os.walk(repo_root):
        dirnames[:] = [
            name for name in dirnames if not name.startswith(".") and name != "__pycache__"
        ]
        for filename in filenames:
            if not filename.endswith(".py") or filename.startswith("."):
                continue
            path = Path(directory, filename)
            try:
                source = path.read_text(encoding="utf-8")
                # Python accepts other spellings of the same letters in a name.
                plain = source if source.isascii() else unicodedata.normalize("NFKC", source)
                if any_name.search(plain):
                    yield path, ast.parse(source)
            except (OSError, UnicodeDecodeError, SyntaxError):
                continue


def test_rebound_state_scalars_never_imported_or_globalized_by_value():
    """Rebound ``viewer.state`` scalars must be attribute-accessed only.

    Static scan (ast) over first-party sources forbids the two ways a
    reader/writer could bypass the live binding:

    - ``from viewer.state import <scalar>`` — freezes the value at import
      time (``viewer.state`` has no public by-value API for these);
    - ``global <scalar>`` — ``STORE_GLOBAL`` writes the scanning module's
      own globals, silently shadowing ``viewer.state``.

    ``viewer/state.py`` itself is exempt from the ``global`` check: its own
    rebinds are the canonical writes.
    """
    import ast
    from pathlib import Path

    repo_root = Path(__file__).resolve().parent.parent
    state_path = repo_root / "viewer" / "state.py"
    offenders = []
    for path, tree in _first_party_trees_naming(repo_root, _REBOUND_STATE_SCALARS):
        rel_parts = path.relative_to(repo_root).parts
        rel = path.relative_to(repo_root)
        in_viewer_pkg = rel_parts[0] == "viewer"
        is_state_module = path == state_path
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                module = node.module or ""
                is_state_import = module == "viewer.state" or (
                    node.level > 0 and module == "state" and in_viewer_pkg
                )
                if is_state_import:
                    offenders.extend(
                        f"{rel}:{node.lineno} from viewer.state import {alias.name}"
                        for alias in node.names
                        if alias.name in _REBOUND_STATE_SCALARS
                    )
            elif isinstance(node, ast.Global) and not is_state_module:
                offenders.extend(
                    f"{rel}:{node.lineno} global {name}"
                    for name in node.names
                    if name in _REBOUND_STATE_SCALARS
                )
    assert not offenders, offenders


def _module_defined_names(path) -> set[str]:
    """Top-level names a module defines (assignments, defs, classes)."""
    import ast
    from pathlib import Path

    tree = ast.parse(Path(path).read_text(encoding="utf-8"))
    defined = set()
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            defined.add(node.name)
        elif isinstance(node, ast.Assign):
            defined.update(t.id for t in node.targets if isinstance(t, ast.Name))
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            defined.add(node.target.id)
    return defined


def test_viewer_main_does_not_rebind_moved_names():
    """``viewer.main`` must not re-bind names owned by ``http_helpers``/routers.

    Every moved name has exactly one patch site — the module that owns it.
    A re-export on ``viewer.main`` gives tests two namespaces to patch and
    lets a stale ``viewer.main.X`` patch silently miss the real reader.
    ``PROJECT_ROOT``/``DATA_DIR``/``LOG_DIR``/``logger`` are exempt: they are
    ``main``'s own bootstrap bindings, resolved before the heavy imports.
    """
    from pathlib import Path

    import viewer.main as viewer_main

    repo_root = Path(__file__).resolve().parent.parent
    owned: set[str] = set()
    for path in [repo_root / "viewer" / "http_helpers.py", *sorted(
        (repo_root / "viewer" / "routers").glob("*.py")
    )]:
        owned |= _module_defined_names(path)
    owned -= {"PROJECT_ROOT", "DATA_DIR", "LOG_DIR", "logger"}

    rebound = sorted(name for name in owned if hasattr(viewer_main, name))
    assert not rebound, f"viewer.main re-binds moved names: {rebound}"


def test_state_names_never_assigned_on_other_modules():
    """No ``<module>._<state name> = ...`` outside ``viewer.state``.

    ``viewer.main`` no longer carries the moved names, so an attribute
    store like ``viewer.main._TASK_CACHE_HYDRATED = ...`` would silently
    create a dead attribute instead of rebinding ``viewer.state``.
    ``monkeypatch.setattr`` already fails loudly on the missing name; this
    scan covers plain assignment and ``del``. Writes on ``viewer.state``
    aliases (``state_module``, ``viewer_state``, ``viewer.state._X`` …)
    are the canonical form and are allowed.
    """
    import ast
    from pathlib import Path

    moved = _state_module_global_names() - {"_main"}
    repo_root = Path(__file__).resolve().parent.parent
    offenders = []
    for path, tree in _first_party_trees_naming(repo_root, moved):
        state_aliases = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name == "viewer.state":
                        state_aliases.add(alias.asname or "viewer")
            elif isinstance(node, ast.ImportFrom):
                if node.module == "viewer":
                    for alias in node.names:
                        if alias.name == "state":
                            state_aliases.add(alias.asname or "state")
                elif node.module == "viewer.state" or (
                    node.level and node.module == "state"
                ):
                    state_aliases.update(alias.asname or alias.name for alias in node.names)
        for node in ast.walk(tree):
            if not (
                isinstance(node, ast.Attribute)
                and isinstance(node.ctx, (ast.Store, ast.Del))
                and node.attr in moved
            ):
                continue
            value = node.value
            is_state_access = (
                isinstance(value, ast.Name) and value.id in state_aliases
            ) or (
                isinstance(value, ast.Attribute) and value.attr == "state"
            )
            if not is_state_access:
                rel = path.relative_to(repo_root)
                offenders.append(f"{rel}:{node.lineno} {node.attr} ({type(node.ctx).__name__})")
    assert not offenders, offenders
