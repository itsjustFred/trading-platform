"""The patch guard's on-disk scan cache must never change an answer, only its cost."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from tests import conftest
from tests import live_patch_guard as guard

_REAL_CACHE_DIR = guard._cache_dir


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A two-module repository the guard scans instead of the real one."""
    root = tmp_path / "repo"
    (root / "live_runner").mkdir(parents=True)
    (root / "live_runner" / "daemon.py").write_text("def a():\n    pass\n", encoding="utf-8")
    (root / "runner").mkdir()
    (root / "runner" / "use.py").write_text(
        "from live_runner import daemon\n\n\ndef f():\n    return daemon.a()\n", encoding="utf-8"
    )
    monkeypatch.setattr(guard, "_REPO_ROOT", root)
    monkeypatch.setattr(guard, "_cache_dir", lambda: tmp_path / "cache")
    monkeypatch.setattr(guard, "_MODULE_ATTR_ALIASES", {})
    monkeypatch.setattr(guard, "_UNPARSEABLE", frozenset())
    monkeypatch.delenv(guard._RESCAN_ENV, raising=False)
    return root


def _reads(monkeypatch: pytest.MonkeyPatch) -> tuple[frozenset[str], list[str]]:
    """The attribute reads of a fresh process, and the files it had to scan."""
    scanned: list[str] = []
    real_scan = guard._scan_file

    def _recording_scan(path: Path):
        scanned.append(path.name)
        return real_scan(path)

    with monkeypatch.context() as patch:
        patch.setattr(guard, "_REPO_READS", None)
        patch.setattr(guard, "_scan_file", _recording_scan)
        return guard._repo_reads()[0], scanned


def test_a_second_process_scans_nothing_and_answers_the_same(repo, monkeypatch) -> None:
    first, scanned = _reads(monkeypatch)
    assert "live_runner.daemon.a" in first
    assert sorted(scanned) == ["daemon.py", "use.py"]
    assert _reads(monkeypatch) == (first, [])


def test_an_edited_file_is_scanned_again_and_only_that_file(repo, monkeypatch) -> None:
    _reads(monkeypatch)
    (repo / "runner" / "use.py").write_text(
        "from live_runner import daemon\n\n\ndef f():\n    return daemon.b()\n", encoding="utf-8"
    )
    reads, scanned = _reads(monkeypatch)
    assert scanned == ["use.py"]
    assert "live_runner.daemon.b" in reads
    assert "live_runner.daemon.a" not in reads


def test_a_new_or_removed_file_invalidates_everything(repo, monkeypatch) -> None:
    """Whether a dotted name is a module depends on which files exist."""
    _reads(monkeypatch)
    extra = repo / "live_runner" / "extra.py"
    extra.write_text("", encoding="utf-8")
    assert sorted(_reads(monkeypatch)[1]) == ["daemon.py", "extra.py", "use.py"]
    extra.unlink()
    (repo / "runner" / "use.py").unlink()
    reads, scanned = _reads(monkeypatch)
    assert scanned == ["daemon.py"]
    assert "live_runner.daemon.a" not in reads


def test_changed_aliases_invalidate_the_reads(repo, monkeypatch) -> None:
    """Another file's alias decides which module a read is attributed to."""
    (repo / "live_runner" / "other.py").write_text("def a():\n    pass\n", encoding="utf-8")
    hub = repo / "live_runner" / "hub.py"
    hub.write_text("from live_runner import daemon as target\n", encoding="utf-8")
    (repo / "runner" / "use.py").write_text(
        "from live_runner import hub\n\n\ndef f():\n    return hub.target.a()\n", encoding="utf-8"
    )
    assert "live_runner.daemon.a" in _reads(monkeypatch)[0]
    hub.write_text("from live_runner import other as target\n", encoding="utf-8")
    reads, scanned = _reads(monkeypatch)
    assert "use.py" in scanned
    assert "live_runner.other.a" in reads
    assert "live_runner.daemon.a" not in reads


def test_an_unparseable_file_warns_on_every_run(repo, monkeypatch) -> None:
    (repo / "runner" / "broken.py").write_text("def (:\n", encoding="utf-8")
    for _ in range(2):
        with pytest.warns(UserWarning, match=r"cannot parse .*broken\.py"):
            _reads(monkeypatch)
        assert guard._UNPARSEABLE == {str(repo / "runner" / "broken.py")}


@pytest.mark.parametrize("content", ["", "[]", '{"runner/use.py": 1}', '{"runner/use.py": []}'])
def test_a_damaged_cache_means_a_fresh_scan(repo, monkeypatch, content: str) -> None:
    expected, _ = _reads(monkeypatch)
    for path in guard._cache_dir().iterdir():
        path.write_text(content, encoding="utf-8")
    reads, scanned = _reads(monkeypatch)
    assert reads == expected
    assert "use.py" in scanned


def test_an_unwritable_cache_is_not_an_error(repo, monkeypatch) -> None:
    guard._cache_dir().write_text("", encoding="utf-8")
    assert "live_runner.daemon.a" in _reads(monkeypatch)[0]


def test_a_forced_rescan_ignores_the_cache(repo, monkeypatch) -> None:
    _reads(monkeypatch)
    monkeypatch.setenv(guard._RESCAN_ENV, "1")
    assert sorted(_reads(monkeypatch)[1]) == ["daemon.py", "use.py"]


def test_the_cache_leaves_no_temporary_files(repo, monkeypatch) -> None:
    _reads(monkeypatch)
    files = sorted(guard._cache_dir().iterdir())
    assert files
    assert {path.suffix for path in files} == {".json"}
    for path in files:
        json.loads(path.read_text(encoding="utf-8"))


def test_the_cache_lives_outside_the_checkout() -> None:
    """A checkout can lie inside the real DATA_DIR, where the sandbox refuses every write."""
    assert not guard._cache_dir().is_relative_to(guard._REPO_ROOT)


def test_a_cache_inside_the_real_data_dir_is_not_touched(repo, monkeypatch) -> None:
    """Even a refused write fails the session, so there must be no attempt."""
    monkeypatch.setattr(conftest, "_REAL_DATA_DIRS", frozenset({guard._cache_dir()}))
    seen = len(conftest._REAL_DATA_DIR_VIOLATIONS)
    try:
        for _ in range(2):
            reads, scanned = _reads(monkeypatch)
            assert "live_runner.daemon.a" in reads
            assert sorted(scanned) == ["daemon.py", "use.py"]
        assert len(conftest._REAL_DATA_DIR_VIOLATIONS) == seen
    finally:
        del conftest._REAL_DATA_DIR_VIOLATIONS[seen:]
    assert not guard._cache_dir().exists()


def test_a_user_without_a_home_directory_gets_a_fresh_scan(repo, monkeypatch) -> None:
    """A container can run under a uid that the user database does not know."""

    def _unknown(uid: int) -> None:
        raise KeyError(f"getpwuid(): uid not found: {uid}")

    monkeypatch.setattr(guard, "_cache_dir", _REAL_CACHE_DIR)
    monkeypatch.setattr(guard.pwd, "getpwuid", _unknown)
    for _ in range(2):
        reads, scanned = _reads(monkeypatch)
        assert "live_runner.daemon.a" in reads
        assert sorted(scanned) == ["daemon.py", "use.py"]
