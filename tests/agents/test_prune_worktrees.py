"""A worktree is removed only when nothing in it can be lost."""

from __future__ import annotations

import os
import subprocess
import time
from pathlib import Path

import pytest

from scripts.agents import prune_worktrees as prune
from tests.conftest import sandboxed_env

DAY = 86400.0


def _git(cwd: Path, *args: str) -> str:
    identity = ("-c", "user.name=t", "-c", "user.email=t@example.invalid")
    return subprocess.run(
        ["git", *identity, *args],
        cwd=cwd,
        env=sandboxed_env(),
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A main checkout with an ``origin/main`` and one finished worktree ``wt``."""
    origin, main = tmp_path / "origin.git", tmp_path / "main"
    _git(tmp_path, "init", "-q", "--bare", "-b", "main", str(origin))
    _git(tmp_path, "init", "-q", "-b", "main", str(main))
    (main / ".gitignore").write_text("data/\n__pycache__/\n", encoding="utf-8")
    _git(main, "add", ".gitignore")
    _git(main, "commit", "-qm", "base")
    _git(main, "remote", "add", "origin", str(origin))
    _git(main, "push", "-q", "origin", "main")
    _git(main, "fetch", "-q", "origin")
    _git(main, "worktree", "add", "-q", "-b", "work", str(tmp_path / "wt"))
    monkeypatch.chdir(main)
    return main


def _reason(repo: Path, *, later: float = 2 * DAY, busy: set[Path] | None = None) -> str | None:
    [tree] = prune.linked_worktrees(repo)
    return prune.reason_to_keep(tree, idle_hours=24, busy=busy or set(), now=time.time() + later)


def _pulls(monkeypatch: pytest.MonkeyPatch, answer: str | Exception) -> None:
    real = prune._run

    def run(args: list[str], cwd: Path) -> str:
        if args[0] != "gh":
            return real(args, cwd)
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(prune, "_run", run)


def _commit(worktree: Path) -> str:
    (worktree / "new.txt").write_text("x", encoding="utf-8")
    _git(worktree, "add", "new.txt")
    _git(worktree, "commit", "-qm", "work")
    return _git(worktree, "rev-parse", "HEAD")


def test_a_merged_clean_idle_worktree_is_done(repo: Path) -> None:
    assert _reason(repo) is None


def test_the_main_checkout_is_never_listed(repo: Path) -> None:
    assert [tree.path.name for tree in prune.linked_worktrees(repo)] == ["wt"]


def test_recent_use_keeps_it(repo: Path) -> None:
    assert "h ago" in (_reason(repo, later=0) or "")


def test_a_status_call_is_not_use(repo: Path) -> None:
    [tree] = prune.linked_worktrees(repo)
    git_dir = Path(_git(tree.path, "rev-parse", "--absolute-git-dir"))
    now = time.time() + 2 * DAY
    os.utime(git_dir / "index", (now, now))
    assert prune.reason_to_keep(tree, idle_hours=24, busy=set(), now=now) is None


def test_a_process_inside_keeps_it(repo: Path) -> None:
    assert _reason(repo, busy={(repo.parent / "wt" / "sub").resolve()}) == "a process works in it"


def test_the_process_scan_sees_this_process() -> None:
    assert Path.cwd().resolve() in prune._busy_directories()


def test_a_lock_keeps_it(repo: Path) -> None:
    _git(repo, "worktree", "lock", "--reason", "in use", str(repo.parent / "wt"))
    assert _reason(repo) == "is locked"


@pytest.mark.parametrize("name", ["untracked.txt", ".gitignore"])
def test_uncommitted_work_keeps_it(repo: Path, name: str) -> None:
    (repo.parent / "wt" / name).write_text("changed", encoding="utf-8")
    assert "uncommitted work" in (_reason(repo) or "")


def test_ignored_results_keep_it_but_caches_do_not(repo: Path) -> None:
    worktree = repo.parent / "wt"
    (worktree / "pkg" / "__pycache__").mkdir(parents=True)
    (worktree / "pkg" / "__pycache__" / "a.pyc").write_bytes(b"x")
    assert _reason(repo) is None
    (worktree / "data").mkdir()
    (worktree / "data" / "result.json").write_text("{}", encoding="utf-8")
    assert "ignored files" in (_reason(repo) or "")


def test_a_commit_that_was_never_pushed_keeps_it(repo: Path, monkeypatch) -> None:
    _commit(repo.parent / "wt")
    _pulls(monkeypatch, prune.Unknown("`gh api` failed: gh: No commit found for SHA"))
    assert _reason(repo) == "its commit is not merged"


@pytest.mark.parametrize(
    ("merged_at", "same_head", "done"),
    [('"2026-12-01T00:00:00Z"', True, True), ("null", True, False),
     ('"2026-12-01T00:00:00Z"', False, False)],
)
def test_only_the_exact_head_of_a_merged_pull_request_is_done(
    repo: Path, monkeypatch, merged_at: str, same_head: bool, done: bool
) -> None:
    head = _commit(repo.parent / "wt") if same_head else (_commit(repo.parent / "wt"), "0" * 40)[1]
    _pulls(monkeypatch, f'[{{"merged_at": {merged_at}, "head": {{"sha": "{head}"}}}}]')
    assert (_reason(repo) is None) is done


def test_an_unanswered_question_keeps_it(repo: Path, monkeypatch) -> None:
    _commit(repo.parent / "wt")
    _pulls(monkeypatch, prune.Unknown("`gh api` failed: no network"))
    assert "no network" in (_reason(repo) or "")


def test_the_report_removes_nothing_and_apply_removes_only_what_is_done(
    repo: Path, monkeypatch, capsys
) -> None:
    monkeypatch.setattr(prune, "_busy_directories", set)
    worktree = repo.parent / "wt"
    assert prune.main(["--idle-hours", "0"]) == 0
    assert "done" in capsys.readouterr().out
    assert worktree.is_dir()

    (worktree / "untracked.txt").write_text("x", encoding="utf-8")
    assert prune.main(["--idle-hours", "0", "--apply"]) == 0
    assert worktree.is_dir()

    os.unlink(worktree / "untracked.txt")
    assert prune.main(["--idle-hours", "0", "--apply"]) == 0
    assert not worktree.exists()
    assert _git(repo, "branch", "--list", "work"), "the branch stays"


def test_a_process_that_arrives_after_the_scan_keeps_the_worktree(
    repo: Path, monkeypatch, capsys
) -> None:
    worktree = repo.parent / "wt"
    scans = iter([set(), {worktree.resolve()}])
    monkeypatch.setattr(prune, "_busy_directories", lambda: next(scans))
    assert prune.main(["--idle-hours", "0", "--apply"]) == 0
    assert worktree.is_dir()
    assert "a process works in it" in capsys.readouterr().out


def test_a_worktree_without_a_trace_of_its_last_use_is_kept(
    repo: Path, tmp_path: Path, monkeypatch
) -> None:
    empty = tmp_path / "empty"
    empty.mkdir()
    real = prune._run
    monkeypatch.setattr(
        prune,
        "_run",
        lambda args, cwd: str(empty) if "--absolute-git-dir" in args else real(args, cwd),
    )
    assert "cannot tell when it was last used" in (_reason(repo) or "")


def test_git_refuses_work_that_appears_after_the_last_check(
    repo: Path, monkeypatch, capsys
) -> None:
    worktree = repo.parent / "wt"
    (worktree / "new.py").write_text("work", encoding="utf-8")
    monkeypatch.setattr(prune, "reason_to_keep", lambda tree, **_: None)
    assert prune.main(["--apply"]) == 1
    assert (worktree / "new.py").is_file()
    assert "keep " in capsys.readouterr().out
