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
    _module_attr_aliases_of,
    _recorded_delattr,
    _recorded_patch,
    _scan_file,
    patch_target_is_live,
    session_guard,
    unparseable_scanned_files,
)


@pytest.fixture
def live_runner_patch_guard() -> LiveRunnerPatchGuard:
    """The session-level guard installed by ``pytest_configure``."""
    return session_guard()


def _probe_module(
    tmp_path: Path, body: str, module_name: str = "live_runner._guard_probe"
) -> types.ModuleType:
    """A synthetic guarded module backed by a real source file."""
    file_path = tmp_path / "_guard_probe.py"
    file_path.write_text(body, encoding="utf-8")
    module = types.ModuleType(module_name)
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


def test_module_level_names_on_synthetic_module(tmp_path: Path) -> None:
    """A name the module's own source never loads is dead unless a *scanned*
    (non-test) repo file reads ``<module>.<name>``; a repo read alone keeps it
    live. Synthetic module so the test does not depend on which names happen
    to be dead in ``live_runner.daemon`` today."""
    module = _probe_module(tmp_path, "DEAD_NAME = 1\nIMPL_NAME = 2\n")
    empty = (frozenset(), frozenset(), frozenset())
    assert not patch_target_is_live(module, "DEAD_NAME", empty)
    assert not patch_target_is_live(module, "IMPL_NAME", empty)
    reads = (
        frozenset({"live_runner._guard_probe.IMPL_NAME"}),
        frozenset(),
        frozenset(),
    )
    assert patch_target_is_live(module, "IMPL_NAME", reads)
    assert not patch_target_is_live(module, "DEAD_NAME", reads)


def test_module_level_name_loads_do_not_keep_patch_live(tmp_path: Path) -> None:
    """``viewer.main.DATA_DIR``-style module-level loads must not count.

    ``viewer/main.py`` reads ``DATA_DIR`` only inside
    ``os.environ.setdefault("DATA_DIR", str(DATA_DIR))`` at import time, so a
    patch on ``viewer.main.DATA_DIR`` is dead - but ``_module_own_reads``
    counted every ``ast.Name`` load and passed it. Only function/lambda
    bodies count now; decorators and defaults stay counted (conservative).
    """
    module = _probe_module(
        tmp_path,
        "import os\n"
        "DATA_DIR = '/tmp/x'\n"
        "SNAPSHOT_ONLY = DATA_DIR\n"
        "os.environ.setdefault('DATA_DIR', str(DATA_DIR))\n"
        "LIVE_NAME = 2\n"
        "DEFAULTED = 3\n"
        "def uses_default(x=DEFAULTED):\n"
        "    return x\n"
        "def reader():\n"
        "    return LIVE_NAME\n",
        module_name="viewer.main",
    )
    empty = (frozenset(), frozenset(), frozenset())
    assert not patch_target_is_live(module, "DATA_DIR", empty)
    assert not patch_target_is_live(module, "SNAPSHOT_ONLY", empty)
    assert patch_target_is_live(module, "LIVE_NAME", empty)
    assert patch_target_is_live(module, "DEFAULTED", empty)


def test_viewer_dir_fixtures_patch_exactly_the_live_names() -> None:
    """The viewer dir fixtures must patch every bound dir name the guard
    calls live, and no dead one.

    ``patch_viewer_dir_constants`` omits ``viewer.core.LOG_DIR`` because the
    guard proves it dead; if ``viewer/core.py`` ever reads ``LOG_DIR`` at
    call time (or a new dir binding appears), this fails instead of letting
    the fixtures silently run against the suite sandbox.
    """
    import viewer.core
    import viewer.http_helpers
    import viewer.routers.optimizations
    from tests.conftest import VIEWER_DIR_NAMES, viewer_dir_patch_specs

    patched = {module.__name__: set(names) for module, names in viewer_dir_patch_specs()}
    for module in (viewer.http_helpers, viewer.routers.optimizations, viewer.core):
        for name in VIEWER_DIR_NAMES:
            live = patch_target_is_live(module, name)
            is_patched = name in patched[module.__name__]
            assert live == is_patched, (
                f"{module.__name__}.{name}: guard says "
                f"{'live' if live else 'dead'} but the fixture patch is "
                f"{'present' if is_patched else 'absent'}"
            )


def test_daemon_caps_timeout_patch_stays_live_via_entry_gate() -> None:
    """``daemon.PRE_SUBMIT_CAPS_FETCH_TIMEOUT_SECONDS`` is read at call time
    only through ``live_runner/entry_gate.py``'s ``daemon.<name>`` attribute
    form - the owner module itself loads it only at import. Pin both halves
    so the live-sizing timeout override cannot silently become a dead patch.
    """
    import live_runner.daemon as daemon

    repo_root = Path(__file__).resolve().parents[1]
    attribute_reads, _nested, _opaque = _scan_file(repo_root / "live_runner" / "entry_gate.py")
    assert "live_runner.daemon.PRE_SUBMIT_CAPS_FETCH_TIMEOUT_SECONDS" in attribute_reads
    assert patch_target_is_live(daemon, "PRE_SUBMIT_CAPS_FETCH_TIMEOUT_SECONDS")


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


def test_scan_file_rewrites_module_attribute_aliases(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``owner.alias.attr`` reads resolve to the alias target's owner.

    The viewer split binds sibling modules as attributes
    (``http_helpers.legacy_viewer`` IS ``viewer.core``), so
    ``_vh.legacy_viewer._load_ohlcv_df`` must record a read of
    ``viewer.core._load_ohlcv_df`` - not of the alias path, which no patch
    ever targets.
    """
    import tests.live_patch_guard as guard

    monkeypatch.setattr(
        guard,
        "_MODULE_ATTR_ALIASES",
        {"viewer.http_helpers.legacy_viewer": "viewer.core"},
    )
    source = tmp_path / "probe_alias_reader.py"
    source.write_text(
        "import viewer.http_helpers as _vh\n"
        "def f():\n"
        "    return _vh.legacy_viewer._load_ohlcv_df\n",
        encoding="utf-8",
    )
    attribute_reads, _nested, _opaque = _scan_file(source)
    assert "viewer.core._load_ohlcv_df" in attribute_reads
    assert "viewer.http_helpers.legacy_viewer._load_ohlcv_df" not in attribute_reads


def test_scan_file_counts_module_getter_calls(tmp_path: Path) -> None:
    """``_helpers()._foo`` reads ``_foo`` on the module the getter returns.

    The split's lazy getters (``_helpers()``, ``_live_router()``) exist so
    monkeypatches keep propagating; a call-result attribute read is a real
    read of the returned module's namespace.
    """
    source = tmp_path / "probe_getter_reader.py"
    source.write_text(
        "import viewer.http_helpers\n"
        "def _helpers():\n"
        "    return viewer.http_helpers\n"
        "def f():\n"
        "    return _helpers()._contains_executable_command\n",
        encoding="utf-8",
    )
    attribute_reads, _nested, _opaque = _scan_file(source)
    assert "viewer.http_helpers._contains_executable_command" in attribute_reads


def test_scan_file_ignores_module_level_rebind_reads(tmp_path: Path) -> None:
    """``X = module.attr`` at module scope is an import-time snapshot.

    The rebound local is what call sites use, so the RHS must not count as a
    read of ``module.attr`` - the same rule that excludes top-level
    from-imports. Function-level assignments still evaluate per call and DO
    count.
    """
    source = tmp_path / "probe_rebind_reader.py"
    source.write_text(
        "import viewer.core as legacy_viewer\n"
        "SNAPSHOT = legacy_viewer._load_ohlcv_df\n"
        "def f():\n"
        "    local = legacy_viewer._collect_log_entries\n"
        "    return local\n",
        encoding="utf-8",
    )
    attribute_reads, _nested, _opaque = _scan_file(source)
    assert "viewer.core._load_ohlcv_df" not in attribute_reads
    assert "viewer.core._collect_log_entries" in attribute_reads


def test_module_attr_aliases_cover_viewer_split_bindings() -> None:
    """The real alias map must contain the split's module-object bindings.

    If alias collection silently loses a key, every alias-routed ``viewer.*``
    patch is misjudged - pin the entries the router split depends on.
    """
    from tests.live_patch_guard import _collect_module_attr_aliases

    aliases = _collect_module_attr_aliases()
    assert aliases["viewer.http_helpers.legacy_viewer"] == "viewer.core"
    assert aliases["viewer.http_helpers._viewer_state"] == "viewer.state"
    assert aliases["viewer.http_helpers._task_recovery"] == "viewer.tasks.recovery"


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


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        pytest.param(
            "import viewer.core as v\nX = lambda: v.late\n", {"viewer.core.late"},
            id="a lambda in a module-level value runs at call time",
        ),
        pytest.param(
            "import viewer.core as v\nX = f(v.now)[v.a:v.b] + v.c\nX += v.d\nY: int = v.e\n", set(),
            id="nothing else in a module-level value counts",
        ),
        pytest.param(
            "import viewer.core as v\nclass C:\n    x = v.now\n    def m(self): self.y = v.late\n",
            {"viewer.core.late"},
            id="a class body is module level, its methods are not",
        ),
        pytest.param(
            "import viewer.tasks as v\nimport viewer.core as v\ndef f(): return v.x\n",
            {"viewer.core.x"},
            id="the later import of a name wins",
        ),
        pytest.param(
            "import viewer.state as s, viewer.core as c\n"
            "def outer():\n    def inner(): return s\n    inner()\n    return c\n"
            "def use(): outer().a; inner().b\n",
            {"viewer.core.a", "viewer.state.b"},
            id="a return belongs to the innermost function",
        ),
        pytest.param(
            "import \uff56iewer.core as v\ndef f(): return v.x\n", {"viewer.core.x"},
            id="Python reads other forms of a letter as the same name",
        ),
        pytest.param("import other.core as v\ndef f(): return v.x\n", set(), id="unguarded"),
    ],
)
def test_scan_file_finds_exactly_the_call_time_reads(
    tmp_path: Path, source: str, expected: set[str]
) -> None:
    path = tmp_path / "probe.py"
    path.write_text(source, encoding="utf-8")
    assert _scan_file(path) == (expected, set(), set())


def test_module_aliases_are_found_inside_every_kind_of_block(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("tests.live_patch_guard._REPO_ROOT", tmp_path)
    package = tmp_path / "viewer"
    package.mkdir()
    for name in ("a", "b", "c"):
        (package / f"{name}.py").write_text("", encoding="utf-8")
    path = package / "owner.py"
    path.write_text(
        "import sys\n"
        "if sys.path:\n    import viewer.a as in_if\n"
        "try:\n    pass\nexcept ImportError:\n    from . import b as in_except\n"
        "match sys.argv:\n    case []:\n        from . import c as in_match\n"
        "def f():\n    with open('x'):\n        in_with = in_if\n",
        encoding="utf-8",
    )
    assert _module_attr_aliases_of(path, "viewer.owner") == {
        "viewer.owner.in_if": "viewer.a",
        "viewer.owner.in_except": "viewer.b",
        "viewer.owner.in_match": "viewer.c",
        "viewer.owner.in_with": "viewer.a",
    }


def test_scan_file_reads_a_guarded_package_that_only_imports_relatively(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Its files need not name the package anywhere in their text."""
    monkeypatch.setattr("tests.live_patch_guard._REPO_ROOT", tmp_path)
    path = tmp_path / "viewer" / "probe.py"
    path.parent.mkdir()
    path.write_text("from . import core\ndef f(): return core.x\n", encoding="utf-8")
    assert _scan_file(path) == ({"viewer.core.x"}, set(), set())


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


def test_scan_dirs_cover_every_non_test_python_dir() -> None:
    """``_top_level_source_dirs`` must return every top-level directory that
    contains Python sources *except* ``tests`` (test files are recording
    scope, not readers - see the module docstring), or reads of
    ``live_runner.*`` names there would be invisible."""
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
    } - {"tests"}
    assert set(guard._top_level_source_dirs()) == expected
    assert "tests" not in guard._top_level_source_dirs()


def test_facade_reexport_patch_is_dead_without_production_reader(
    tmp_path: Path,
) -> None:
    """The #283 split scenario: ``live_runner._probe_pkg/__init__.py`` does
    ``from ._impl import foo`` while ``_impl`` calls its own global ``foo``.
    A patch on ``facade.foo`` is dead unless a *scanned* file reads
    ``live_runner._probe_pkg.foo`` - reads inside ``tests/`` no longer count,
    which is what keeps the guard honest after the split."""
    pkg = tmp_path / "_probe_pkg"
    pkg.mkdir()
    init = pkg / "__init__.py"
    init.write_text("from ._impl import foo\n", encoding="utf-8")
    (pkg / "_impl.py").write_text(
        "def foo():\n    return 1\n\ndef caller():\n    return foo()\n",
        encoding="utf-8",
    )
    facade = types.ModuleType("live_runner._probe_pkg")
    facade.__file__ = str(init)
    facade.__package__ = "live_runner._probe_pkg"

    empty = (frozenset(), frozenset(), frozenset())
    assert not patch_target_is_live(facade, "foo", empty)
    production_reads = (
        frozenset({"live_runner._probe_pkg.foo"}),
        frozenset(),
        frozenset(),
    )
    assert patch_target_is_live(facade, "foo", production_reads)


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
        live_runner_patch_guard.report(live_runner_patch_guard.records)  # live name: must not raise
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
        live_runner_patch_guard.report(live_runner_patch_guard.records)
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
            live_runner_patch_guard.report(live_runner_patch_guard.records)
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
        live_runner_patch_guard.report(live_runner_patch_guard.records)  # must not raise
    finally:
        live_runner_patch_guard.records.clear()
        sys.modules.pop("live_runner._guard_probe", None)


def test_report_requires_an_explicit_records_argument(
    live_runner_patch_guard: LiveRunnerPatchGuard,
) -> None:
    """A bare ``report()`` after ``end_test()`` would read the empty pending
    list and silently check nothing; the signature must keep forcing callers
    to pass ``end_test()``'s return value or ``self.records``."""
    with pytest.raises(TypeError):
        live_runner_patch_guard.report()  # type: ignore[call-arg]


def test_autouse_fixture_patches_are_recorded(
    live_runner_patch_guard: LiveRunnerPatchGuard,
) -> None:
    """Runtime proof the session-level install sees OTHER autouse fixtures'
    ``MonkeyPatch`` calls: ``_isolate_daemon_runtime`` and
    ``_isolate_loss_breaker_accounts_env`` patch ``live_runner`` names for
    every test, and a test requesting nothing must still find those records
    in its collection (the fixture-order bug this rework fixes)."""
    recorded = set(live_runner_patch_guard.records)
    assert ("live_runner.runtime", "_RUNTIME") in recorded
    assert ("live_runner.loss_breaker", "_ACCOUNTS_ENV_OVERRIDE") in recorded


def test_end_test_requires_a_matching_begin_test() -> None:
    """If the conftest begin/end pairing ever breaks, ``end_test`` must fail
    loudly - a silent ``[]`` would let every dead patch slip through."""
    guard = LiveRunnerPatchGuard()
    with pytest.raises(RuntimeError, match="without a matching begin_test"):
        guard.end_test()
    guard.begin_test()
    guard.end_test()
    with pytest.raises(RuntimeError, match="without a matching begin_test"):
        guard.end_test()


def test_no_scanned_source_file_is_unparseable() -> None:
    """An unparseable scanned file disables the guard (every patch counts as
    live), so the suite fails here instead of silently losing coverage."""
    assert unparseable_scanned_files() == frozenset()
