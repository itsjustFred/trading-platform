"""Tests for the G28 live_runner patch guard (tests/live_patch_guard.py)."""

from __future__ import annotations

import os
import sys
import types
from pathlib import Path

import pytest
from _pytest.compat import NOTSET as _OMITTED_SENTINEL
from _pytest.outcomes import Failed

from tests.live_patch_guard import (
    LiveRunnerPatchGuard,
    _recorded_delattr,
    _recorded_patch,
    _scan_file,
    patch_target_is_live,
    unparseable_scanned_files,
)


def _probe_module(tmp_path: Path, body: str) -> types.ModuleType:
    """A synthetic ``live_runner.*`` module backed by a real source file."""
    file_path = tmp_path / "_guard_probe.py"
    file_path.write_text(body, encoding="utf-8")
    module = types.ModuleType("live_runner._guard_probe")
    module.__file__ = str(file_path)
    exec(compile(body, str(file_path), "exec"), module.__dict__)
    return module


def test_live_name_passes_and_unread_name_fails(tmp_path: Path) -> None:
    module = _probe_module(
        tmp_path,
        "DEAD_NAME = 1\n"
        "LIVE_NAME = 2\n"
        "def reader():\n"
        "    return LIVE_NAME\n",
    )
    assert patch_target_is_live(module, "LIVE_NAME")
    assert not patch_target_is_live(module, "DEAD_NAME")


def test_unparseable_module_is_treated_as_live(tmp_path: Path) -> None:
    module = types.ModuleType("live_runner._guard_probe")
    module.__file__ = str(tmp_path / "missing.py")
    assert patch_target_is_live(module, "ANYTHING")


def test_real_daemon_dead_reexport_is_flagged() -> None:
    """``ENTRY_QUOTE_FUTURE_SKEW_SECONDS`` is a write-only alias: defined in
    ``live_runner.daemon`` but read nowhere - a patch on it is dead."""
    import live_runner.daemon as daemon

    assert not patch_target_is_live(daemon, "ENTRY_QUOTE_FUTURE_SKEW_SECONDS")
    assert patch_target_is_live(daemon, "run_daemon")
    assert patch_target_is_live(daemon, "_SHUTDOWN")


def test_non_live_runner_module_is_not_guarded(tmp_path: Path) -> None:
    module = types.ModuleType("shared._probe")
    module.__file__ = str(tmp_path / "x.py")
    assert patch_target_is_live(module, "ANYTHING")


def test_scan_file_counts_function_level_from_import_as_read(tmp_path: Path) -> None:
    source = tmp_path / "probe_reader.py"
    source.write_text(
        "from live_runner.daemon import _foo\n"  # top level: static binding, NOT a read
        "def f():\n"
        "    from live_runner.daemon import _bar\n"  # resolves at call time: a read
        "    return _bar\n"
        "def g(daemon):\n"
        "    return daemon._baz\n",
        encoding="utf-8",
    )
    _attribute_reads, nested_from_reads, _opaque = _scan_file(source)
    assert "live_runner.daemon._bar" in nested_from_reads
    assert "live_runner.daemon._foo" not in nested_from_reads


def test_scan_file_counts_module_attribute_reads(tmp_path: Path) -> None:
    source = tmp_path / "probe_reader2.py"
    source.write_text(
        "import live_runner.daemon as daemon\n"
        "def f():\n"
        "    return daemon._qux, getattr(daemon, '_quux'), daemon.__dict__['_corge']\n",
        encoding="utf-8",
    )
    attribute_reads, _nested, _opaque = _scan_file(source)
    assert "live_runner.daemon._qux" in attribute_reads
    assert "live_runner.daemon._quux" in attribute_reads
    assert "live_runner.daemon._corge" in attribute_reads


def test_recorded_patch_string_and_module_forms() -> None:
    module = types.ModuleType("live_runner.daemon")
    assert _recorded_patch("live_runner.daemon._foo", object(), _OMITTED_SENTINEL) == (
        "live_runner.daemon",
        "_foo",
    )
    assert _recorded_patch(module, "_foo", object()) == ("live_runner.daemon", "_foo")
    assert _recorded_patch(object(), "_foo", object()) is None
    # A dotted-path target with a non-str ``name`` is the same patch shape a
    # future pytest with an optional ``name`` would produce; record it.
    assert _recorded_patch("live_runner.daemon._foo", None, object()) == (
        "live_runner.daemon",
        "_foo",
    )
    # str target + str name + value is rejected by today's pytest, but it is
    # recorded anyway so a future pytest accepting module-path + name stays
    # covered (target is treated as the module path).
    assert _recorded_patch("live_runner.daemon", "_foo", object()) == (
        "live_runner.daemon",
        "_foo",
    )
    # Module target without a value is not a valid setattr call: not recorded.
    assert _recorded_patch(module, "_foo", _OMITTED_SENTINEL) is None


def test_recorded_delattr_forms() -> None:
    module = types.ModuleType("live_runner.daemon")
    assert _recorded_delattr("live_runner.daemon._foo", _OMITTED_SENTINEL) == (
        "live_runner.daemon",
        "_foo",
    )
    assert _recorded_delattr(module, "_foo") == ("live_runner.daemon", "_foo")
    # str target + str name is rejected/no-op under today's pytest, recorded
    # anyway for the same future-pytest reason as setattr.
    assert _recorded_delattr("live_runner.daemon", "_foo") == (
        "live_runner.daemon",
        "_foo",
    )
    assert _recorded_delattr(object(), "_foo") is None


def test_omitted_sentinel_is_pytests_own() -> None:
    """The guard must fail loudly (at import) if pytest ever drops
    ``_pytest.compat.NOTSET`` - a substitute sentinel would silently
    misclassify every string-target patch."""
    import tests.live_patch_guard as guard

    assert guard._OMITTED is _OMITTED_SENTINEL


def test_unparseable_reader_makes_everything_live(tmp_path: Path) -> None:
    """A scanned file that cannot be parsed could read any name, so the guard
    must treat every patch as live rather than report false dead patches."""
    import tests.live_patch_guard as guard

    source = tmp_path / "probe_broken.py"
    source.write_text("def broken(:\n", encoding="utf-8")
    _reads, _from_reads, opaque = _scan_file(source)
    assert guard._OPAQUE_ALL in opaque


def test_scan_file_marks_module_opaque_on_computed_dict_key(tmp_path: Path) -> None:
    source = tmp_path / "probe_dict.py"
    source.write_text(
        "import live_runner.daemon as daemon\n"
        "def f(key):\n"
        "    return daemon.__dict__[key]\n",
        encoding="utf-8",
    )
    _reads, _from_reads, opaque = _scan_file(source)
    assert "live_runner.daemon" in opaque


def test_scan_dirs_cover_every_top_level_python_dir() -> None:
    """``_SCAN_DIRS`` must list every top-level directory that contains Python
    sources, or reads of ``live_runner.*`` names there would be invisible."""
    import tests.live_patch_guard as guard

    root = Path(guard.__file__).resolve().parents[1]

    def contains_py(entry: Path) -> bool:
        for _dirpath, dirnames, filenames in os.walk(entry):
            dirnames[:] = [
                d
                for d in dirnames
                if d not in {"node_modules", ".venv", "dist", "build", "__pycache__"}
            ]
            if any(name.endswith(".py") for name in filenames):
                return True
        return False

    expected = {
        entry.name
        for entry in root.iterdir()
        if entry.is_dir() and not entry.name.startswith(".") and contains_py(entry)
    }
    assert set(guard._SCAN_DIRS) == expected


def test_guard_fixture_is_declared_before_other_autouse_fixtures() -> None:
    """The guard must be installed before any other autouse fixture makes
    ``MonkeyPatch`` calls, or those patches go unrecorded. Fixture order
    follows declaration order, so this pins the conftest layout."""
    import ast

    conftest = Path(__file__).parent / "conftest.py"
    tree = ast.parse(conftest.read_text(encoding="utf-8"))
    autouse: list[str] = []
    for node in tree.body:
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        for decorator in node.decorator_list:
            if not (
                isinstance(decorator, ast.Call)
                and isinstance(decorator.func, ast.Attribute)
                and decorator.func.attr == "fixture"
            ):
                continue
            if any(
                kw.arg == "autouse"
                and isinstance(kw.value, ast.Constant)
                and kw.value.value is True
                for kw in decorator.keywords
            ):
                autouse.append(node.name)
    assert autouse, "no autouse fixtures found in conftest.py"
    assert autouse[0] == "live_runner_patch_guard", (
        f"live_runner_patch_guard must be the first autouse fixture, found order: {autouse}"
    )


def test_string_target_setattr_is_recorded_and_checked(
    live_runner_patch_guard: LiveRunnerPatchGuard, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """End-to-end through the real ``MonkeyPatch.setattr``: the two-arg string
    form ``setattr("pkg.mod.name", value)`` must be recorded by the wrapper and
    pass ``report()`` for a live name - this pins the arg-shape contract
    against the installed pytest, not just ``_recorded_patch`` in isolation."""
    import live_runner

    file_path = tmp_path / "_guard_probe_str.py"
    file_path.write_text("LIVE_NAME = 1\n\ndef reader():\n    return LIVE_NAME\n", encoding="utf-8")
    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.setattr(live_runner, "__path__", [*live_runner.__path__, str(tmp_path)])
    sys.modules.pop("live_runner._guard_probe_str", None)
    try:
        monkeypatch.setattr("live_runner._guard_probe_str.LIVE_NAME", 2)
        assert ("live_runner._guard_probe_str", "LIVE_NAME") in live_runner_patch_guard.records
        live_runner_patch_guard.report()  # live name: must not raise
    finally:
        live_runner_patch_guard.records.clear()
        sys.modules.pop("live_runner._guard_probe_str", None)


def test_guard_report_imports_module_missing_from_sys_modules(
    live_runner_patch_guard: LiveRunnerPatchGuard, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A module dropped from ``sys.modules`` before teardown is re-imported
    for inspection rather than silently skipped."""
    import live_runner

    file_path = tmp_path / "_guard_probe_reimport.py"
    file_path.write_text("DEAD_NAME = 1\n", encoding="utf-8")
    monkeypatch.syspath_prepend(str(tmp_path))
    # ``live_runner._guard_probe_reimport`` resolves through the package's
    # __path__; extend it so the probe is importable without touching the repo.
    monkeypatch.setattr(live_runner, "__path__", [*live_runner.__path__, str(tmp_path)])
    sys.modules.pop("live_runner._guard_probe_reimport", None)
    live_runner_patch_guard.records.append(("live_runner._guard_probe_reimport", "DEAD_NAME"))
    try:
        live_runner_patch_guard.report()
    except Failed as exc:
        # Re-imported and inspected: the unread name must be reported dead.
        assert "live_runner._guard_probe_reimport.DEAD_NAME" in str(exc)
    else:  # pragma: no cover - a skipped module would pass silently
        raise AssertionError("report() skipped a module missing from sys.modules")
    finally:
        live_runner_patch_guard.records.clear()
        sys.modules.pop("live_runner._guard_probe_reimport", None)


def test_guard_records_and_report_fails_on_dead_patch(
    live_runner_patch_guard: LiveRunnerPatchGuard, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A deliberately unread patch must fail: the record is kept and report()
    raises. The records are cleared at the end so this test itself passes."""
    module = _probe_module(tmp_path, "DEAD_NAME = 1\n")
    sys.modules["live_runner._guard_probe"] = module
    try:
        monkeypatch.setattr(module, "DEAD_NAME", 2)
        assert module.DEAD_NAME == 2
        assert ("live_runner._guard_probe", "DEAD_NAME") in live_runner_patch_guard.records
        try:
            live_runner_patch_guard.report()
        except Failed as exc:
            assert "live_runner._guard_probe.DEAD_NAME" in str(exc)
        else:  # pragma: no cover - the guard must fail
            raise AssertionError("report() did not fail on an unread patch")
    finally:
        live_runner_patch_guard.records.clear()
        sys.modules.pop("live_runner._guard_probe", None)


def test_guard_report_passes_on_live_patch(
    live_runner_patch_guard: LiveRunnerPatchGuard, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    module = _probe_module(tmp_path, "LIVE_NAME = 1\n\ndef reader():\n    return LIVE_NAME\n")
    sys.modules["live_runner._guard_probe"] = module
    try:
        monkeypatch.setattr(module, "LIVE_NAME", 2)
        live_runner_patch_guard.report()  # must not raise
    finally:
        live_runner_patch_guard.records.clear()
        sys.modules.pop("live_runner._guard_probe", None)


def test_no_scanned_source_file_is_unparseable() -> None:
    """An unparseable scanned file disables the guard (every patch counts as
    live), so the suite fails here instead of silently losing coverage."""
    assert unparseable_scanned_files() == frozenset()
