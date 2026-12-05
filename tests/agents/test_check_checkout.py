"""Tests for ``scripts/agents/check_checkout.sh``.

The mutation agent is allowed to edit the checkout while it works; the job's
``Check checkout is unchanged`` step is what decides whether what is left
behind invalidates the result. Issue #568: a run the quota classifier already
ended on "not run: quota" (``steps.run.outputs.quota == 'true'``) may be cut
off mid-mutation, so its leftover edits are reverted and the quota comment
still posts - while a normally finished run that left changes stays a failure.

Uses real temp git repos, like ``test_worktree_preflight.py``.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from tests.conftest import sandboxed_env

REPO_ROOT = Path(__file__).resolve().parents[2]
CHECK = REPO_ROOT / "scripts" / "agents" / "check_checkout.sh"


def _env(repo: Path) -> dict[str, str]:
    return sandboxed_env(HOME=str(repo), TMPDIR=str(repo))


def _git(repo: Path, *args: str) -> None:
    subprocess.run(
        [
            "git",
            "-C",
            str(repo),
            "-c",
            "user.name=test",
            "-c",
            "user.email=test@example.com",
            *args,
        ],
        check=True,
        capture_output=True,
        env=_env(repo),
    )


def _head(repo: Path) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "HEAD"],
        check=True,
        capture_output=True,
        text=True,
        env=_env(repo),
    ).stdout.strip()


def _status(repo: Path) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), "status", "--porcelain"],
        check=True,
        capture_output=True,
        text=True,
        env=_env(repo),
    ).stdout


@pytest.fixture
def checkout(tmp_path: Path) -> tuple[Path, str]:
    """A one-commit repo; returns it with the analysed HEAD sha."""
    repo = tmp_path / "checkout"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    (repo / "mod.py").write_text("x = 1\n", encoding="utf-8")
    _git(repo, "add", "mod.py")
    _git(repo, "commit", "-m", "init")
    return repo, _head(repo)


def _run(repo: Path, head_sha: str, *, quota: str = "") -> subprocess.CompletedProcess[str]:
    env = _env(repo) | {"HEAD_SHA": head_sha}
    if quota:
        env["QUOTA"] = quota
    return subprocess.run(
        ["bash", str(CHECK)],
        capture_output=True,
        text=True,
        cwd=str(repo),
        env=env,  # sandbox-env: _env() is sandboxed_env() plus HEAD_SHA/QUOTA
        timeout=60,
    )


def test_quota_ended_dirty_checkout_is_reverted_and_passes(
    checkout: tuple[Path, str],
) -> None:
    """A run cut off by quota may leave a mutation applied; the step reverts
    it and exits 0 so the 'not run: quota' comment still posts."""
    repo, head_sha = checkout
    (repo / "mod.py").write_text("x = 2  # MUTATION\n", encoding="utf-8")
    (repo / "scratch.py").write_text("leftover\n", encoding="utf-8")
    result = _run(repo, head_sha, quota="true")
    assert result.returncode == 0, result.stderr + result.stdout
    assert (repo / "mod.py").read_text(encoding="utf-8") == "x = 1\n"
    assert not (repo / "scratch.py").exists()
    assert _status(repo) == ""
    assert _head(repo) == head_sha


def test_quota_ended_committed_mutation_is_reverted(
    checkout: tuple[Path, str],
) -> None:
    """A cut-off run that managed to commit still ends on the analysed head."""
    repo, head_sha = checkout
    (repo / "mod.py").write_text("x = 2\n", encoding="utf-8")
    _git(repo, "commit", "-am", "mutate")
    assert _head(repo) != head_sha
    result = _run(repo, head_sha, quota="true")
    assert result.returncode == 0, result.stderr + result.stdout
    assert _head(repo) == head_sha
    assert (repo / "mod.py").read_text(encoding="utf-8") == "x = 1\n"
    assert _status(repo) == ""


def test_normal_finished_dirty_checkout_fails(checkout: tuple[Path, str]) -> None:
    """A run that finished normally but left changes is a genuine agent bug:
    the step fails and leaves the tree for the log."""
    repo, head_sha = checkout
    (repo / "mod.py").write_text("x = 2  # MUTATION\n", encoding="utf-8")
    result = _run(repo, head_sha)
    assert result.returncode == 1
    assert "modified" in result.stderr + result.stdout
    assert (repo / "mod.py").read_text(encoding="utf-8") == "x = 2  # MUTATION\n"


def test_normal_finished_clean_checkout_passes(checkout: tuple[Path, str]) -> None:
    repo, head_sha = checkout
    result = _run(repo, head_sha)
    assert result.returncode == 0, result.stderr + result.stdout


def test_quota_ended_clean_checkout_passes(checkout: tuple[Path, str]) -> None:
    repo, head_sha = checkout
    result = _run(repo, head_sha, quota="true")
    assert result.returncode == 0, result.stderr + result.stdout
