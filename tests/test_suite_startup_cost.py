"""A test that never touches the viewer must not pay for importing it.

``tests/conftest.py`` stubs the viewer's task-resume step for every test. Importing
``viewer.main`` to do so cost each one-file run several seconds. The stub now goes on
when a test imports the viewer itself, so both halves are pinned here: no import without
a use, and no viewer lifespan without the stub.

Both run in a pytest process of their own: whether ``viewer.main`` is loaded in this one
depends on which tests ran before. What the stub does during a lifespan is covered by every
viewer test that enters one; here it only matters that it is in place.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

from tests.conftest import sandboxed_env

REPO_ROOT = Path(__file__).resolve().parents[1]

_CHILD_TESTS = '''
import sys


def test_the_viewer_is_not_imported_for_a_test_that_does_not_use_it():
    assert "viewer.main" not in sys.modules


def test_a_late_viewer_import_still_gets_the_resume_stub():
    assert "viewer.main" not in sys.modules
    _assert_stubbed()


def test_the_stub_is_reapplied_once_the_viewer_is_loaded():
    assert "viewer.main" in sys.modules
    _assert_stubbed()


def test_a_reimported_viewer_gets_the_stub_too(monkeypatch):
    first = sys.modules["viewer.main"].app
    monkeypatch.delitem(sys.modules, "viewer.main")
    import viewer.main

    assert viewer.main.app is not first
    _assert_stubbed()


def _assert_stubbed():
    from viewer.main import app

    wrapper = app.router.lifespan_context
    assert wrapper.__qualname__.startswith("_no_viewer_interrupted_task_resume.")
'''


_CHILD_THAT_DROPS_THE_HOOK = '''
import sys


def test_drops_the_import_hook(monkeypatch):
    kept = [f for f in sys.meta_path if type(f).__name__ != "_ViewerMainImportHook"]
    assert len(kept) == len(sys.meta_path) - 1
    monkeypatch.setattr(sys, "meta_path", kept)
    import viewer.main  # noqa: F401
'''


def _run_child(tmp_path: Path, source: str) -> subprocess.CompletedProcess[str]:
    child = tmp_path / "test_child.py"
    child.write_text(source, encoding="utf-8")
    return subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-q",
            "-p",
            "no:cacheprovider",
            "-p",
            "tests.conftest",
            "-c",
            str(REPO_ROOT / "pytest.ini"),
            f"--rootdir={tmp_path}",
            str(child),
        ],
        cwd=REPO_ROOT,
        # A pytest child builds its own sandbox instead of sharing this session's.
        env=sandboxed_env(shares_sandbox=False),
        capture_output=True,
        text=True,
        timeout=170,
        check=False,
    )


def test_the_viewer_is_imported_only_by_tests_that_use_it(tmp_path: Path) -> None:
    result = _run_child(tmp_path, _CHILD_TESTS)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "4 passed" in result.stdout


def test_a_viewer_imported_past_the_hook_fails_the_test(tmp_path: Path) -> None:
    result = _run_child(tmp_path, _CHILD_THAT_DROPS_THE_HOOK)
    assert result.returncode == 1, result.stdout + result.stderr
    assert "imported without the task-resume stub" in result.stdout
