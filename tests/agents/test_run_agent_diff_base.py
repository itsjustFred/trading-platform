"""Tests for the diff base ``.github/scripts/run_agent.sh`` hands to the agent.

The workflows pass the base branch's *tip*. Compared directly with the PR head
(two dots), the tip makes every commit main gained since the branch point look
like a deletion by the PR: the review of PR #865 blocked it for "deleting" a
guard that was merely newer on main. The script therefore gives the agent the
merge base, so ``git diff <base> <head>`` and ``git diff <base>...<head>`` show
the same diff, while the rules and the comment footer stay on the tip.

Uses real temp git repos and a stub ``opencode``.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path

import pytest

from tests.conftest import sandboxed_env

REPO_ROOT = Path(__file__).resolve().parents[2]
RUN_AGENT = REPO_ROOT / ".github" / "scripts" / "run_agent.sh"
STAGES = ("review", "mutation", "premortem")
# What the prompt says in place of a path when the base branch has no AGENTS.md.
NO_BASE_RULES = "none on the base branch"

# Records what the agent is given, then writes a report every stage accepts.
_STUB_OPENCODE = """#!/usr/bin/env bash
printf '%s' "${@: -1}" > "$STUB_SEEN/prompt"
printf '%s' "${BASE_SHA:-}" > "$STUB_SEEN/base-env"
printf '**Summary:** stub\\n**Verdict: PASS**\\n'
"""


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-c", "user.name=test", "-c", "user.email=test@example.invalid", *args],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
        env=sandboxed_env(HOME=str(repo.parent)),
    ).stdout.strip()


def _commit(repo: Path, message: str, **files: str) -> str:
    for name, text in files.items():
        (repo / f"{name}.md").write_text(text, encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", message)
    return _git(repo, "rev-parse", "HEAD")


@dataclass(frozen=True)
class Moved:
    repo: Path
    fork: str
    tip: str
    head: str


@pytest.fixture
def moved(tmp_path: Path) -> Moved:
    """A PR checkout whose base branch gained a commit after the branch point."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    fork = _commit(repo, "fork point", AGENTS="old rules\n", kept="kept\n")
    _git(repo, "checkout", "-q", "-b", "pr")
    head = _commit(repo, "the PR", AGENTS="rules rewritten by the PR\n", feature="new\n")
    _git(repo, "checkout", "-q", "main")
    tip = _commit(repo, "main moved on", AGENTS="current rules\n", guard="newer on main\n")
    _git(repo, "checkout", "-q", "--detach", head)
    return Moved(repo, fork, tip, head)


@dataclass(frozen=True)
class Run:
    result: subprocess.CompletedProcess[str]
    seen: Path
    out: Path

    @property
    def prompt(self) -> str:
        return (self.seen / "prompt").read_text(encoding="utf-8")

    @property
    def base(self) -> str:
        found = re.search(r"\bbase ([0-9a-f]{40})\b", self.prompt, re.IGNORECASE)
        assert found, f"the prompt names no base commit: {self.prompt!r}"
        return found.group(1)


def _run(tmp_path: Path, stage: str, *, repo: Path, base: str, head: str) -> Run:
    bindir = tmp_path / "bin"
    seen = tmp_path / "seen"
    out = tmp_path / "runner-temp" / stage
    for directory in (bindir, seen, out):
        directory.mkdir(parents=True)
    stub = bindir / "opencode"
    stub.write_text(_STUB_OPENCODE, encoding="utf-8")
    stub.chmod(0o755)
    (out / "meta.json").write_text(
        json.dumps({"number": 7, "title": "t", "body": "b", "base": base, "head": head}),
        encoding="utf-8",
    )
    result = subprocess.run(
        ["bash", str(RUN_AGENT), stage],
        cwd=repo,
        capture_output=True,
        text=True,
        timeout=60,
        env=sandboxed_env(
            # The script's own helpers (parse_verdict.py) run with the system
            # interpreter: stdlib-only, no ``.env`` imports, no network.
            allow_unguarded_child=True,
            HOME=str(tmp_path),
            PATH=os.pathsep.join([str(bindir), os.environ["PATH"]]),
            STUB_SEEN=str(seen),
            RUNNER_TEMP=str(tmp_path / "runner-temp"),
            GITHUB_OUTPUT=str(tmp_path / "github-output"),
            GITHUB_STEP_SUMMARY=str(tmp_path / "step-summary"),
            PR_NUMBER="7",
            BASE_SHA=base,
            HEAD_SHA=head,
            SKILL_SOURCE="base branch",
            SKILL_PATH=f".agents/skills/actions-{stage}/SKILL.md",
            MODEL="opencode/stub",
            VARIANT="",
        ),
    )
    return Run(result, seen, out)


@pytest.mark.parametrize("stage", STAGES)
def test_both_diff_spellings_show_only_the_prs_changes(
    stage: str, moved: Moved, tmp_path: Path
) -> None:
    run = _run(tmp_path, stage, repo=moved.repo, base=moved.tip, head=moved.head)
    assert run.result.returncode == 0, run.result.stdout + run.result.stderr

    two_dots = _git(moved.repo, "diff", "--name-status", run.base, moved.head)
    three_dots = _git(moved.repo, "diff", "--name-status", f"{run.base}...{moved.head}")
    assert two_dots == three_dots == "M\tAGENTS.md\nA\tfeature.md"
    assert run.base == moved.fork


@pytest.mark.parametrize("stage", STAGES)
def test_the_agent_finds_no_other_base_in_its_inputs(
    stage: str, moved: Moved, tmp_path: Path
) -> None:
    """The agent has a shell and reads the metadata: the tip must not be on offer
    there as a second "base"."""
    run = _run(tmp_path, stage, repo=moved.repo, base=moved.tip, head=moved.head)
    assert run.result.returncode == 0, run.result.stdout + run.result.stderr

    assert moved.tip not in run.prompt
    assert (run.seen / "base-env").read_text(encoding="utf-8") == moved.fork
    assert json.loads((run.out / "meta.json").read_text(encoding="utf-8")) == {
        "number": 7,
        "title": "t",
        "body": "b",
        "base": moved.fork,
        "head": moved.head,
    }


@pytest.mark.parametrize("stage", STAGES)
def test_rules_and_footer_stay_on_the_base_tip(stage: str, moved: Moved, tmp_path: Path) -> None:
    run = _run(tmp_path, stage, repo=moved.repo, base=moved.tip, head=moved.head)
    assert run.result.returncode == 0, run.result.stdout + run.result.stderr

    rules = re.search(r"Base-branch AGENTS\.md: (\S+)\. ", run.prompt)
    assert rules, f"the prompt does not name the base branch's rules: {run.prompt!r}"
    assert Path(rules.group(1)).read_text(encoding="utf-8") == "current rules\n"
    if stage == "mutation":
        return  # its footer is written by the workflow's Finish comment step
    footer = f"_Analysed base `{moved.tip[:8]}` ... head `{moved.head[:8]}`._"
    assert footer in (run.out / "comment.md").read_text(encoding="utf-8")


@pytest.mark.parametrize("stage", STAGES)
def test_a_base_without_rules_is_named_as_such(stage: str, moved: Moved, tmp_path: Path) -> None:
    """The PR's own AGENTS.md must not stand in for rules the base does not have."""
    _git(moved.repo, "checkout", "-q", "main")
    _git(moved.repo, "rm", "-q", "AGENTS.md")
    tip = _commit(moved.repo, "main drops its rules", guard="newer\n")
    _git(moved.repo, "checkout", "-q", "--detach", moved.head)
    run = _run(tmp_path, stage, repo=moved.repo, base=tip, head=moved.head)
    assert run.result.returncode == 0, run.result.stdout + run.result.stderr
    assert f"Base-branch AGENTS.md: {NO_BASE_RULES}. " in run.prompt
    assert not (run.out / "base-AGENTS.md").exists()


@pytest.mark.parametrize("skill", ["code-review", "mutation-testing", "pre-mortem"])
def test_the_skill_accepts_a_base_without_rules_and_never_the_prs_copy(skill: str) -> None:
    text = (REPO_ROOT / f".agents/skills/actions-{skill}/SKILL.md").read_text(encoding="utf-8")
    inputs = next(line for line in text.splitlines() if line.startswith("**Inputs.**"))
    assert f"`{NO_BASE_RULES}`" in inputs, "the runner's no-rules value is not a known input"
    assert "never use the checkout's `AGENTS.md`" in text
    assert "read the working copy" not in text


def test_a_branch_that_merged_main_is_compared_with_the_merged_commit(
    moved: Moved, tmp_path: Path
) -> None:
    _git(moved.repo, "merge", "-q", "-s", "ours", "-m", "merge main", moved.tip)
    head = _git(moved.repo, "rev-parse", "HEAD")
    run = _run(tmp_path, "review", repo=moved.repo, base=moved.tip, head=head)
    assert run.result.returncode == 0, run.result.stdout + run.result.stderr
    # This PR's merge really dropped guard.md, so here the deletion must show.
    assert run.base == moved.tip
    assert "D\tguard.md" in _git(moved.repo, "diff", "--name-status", run.base, head)


def _assert_refused(run: Run, reason: str) -> None:
    assert run.result.returncode == 1, run.result.stdout + run.result.stderr
    assert "::error::" in run.result.stdout
    assert reason in run.result.stdout
    assert not (run.seen / "prompt").exists(), "the agent ran without a trustworthy diff base"
    assert not (run.out / "comment.md").exists()


@pytest.mark.parametrize("stage", STAGES)
def test_unrelated_histories_are_refused(stage: str, moved: Moved, tmp_path: Path) -> None:
    _git(moved.repo, "checkout", "-q", "--orphan", "unrelated")
    head = _commit(moved.repo, "unrelated root", other="x\n")
    run = _run(tmp_path, stage, repo=moved.repo, base=moved.tip, head=head)
    _assert_refused(run, "no merge base")


def test_an_unreadable_base_commit_is_refused(moved: Moved, tmp_path: Path) -> None:
    run = _run(tmp_path, "review", repo=moved.repo, base="1" * 40, head=moved.head)
    _assert_refused(run, "no merge base")


def test_a_shallow_checkout_is_refused(moved: Moved, tmp_path: Path) -> None:
    """A cut-off history can hide the real merge base behind an older common
    commit, so even a merge base git does find there is not trusted."""
    shallow = tmp_path / "shallow"
    url = moved.repo.as_uri()
    _git(tmp_path, "clone", "-q", "--depth", "2", "--no-single-branch", url, str(shallow))
    _git(shallow, "checkout", "-q", "--detach", moved.head)
    # Shallow for certain, with every commit this test needs: cut at the fork point.
    (shallow / ".git" / "shallow").write_text(f"{moved.fork}\n", encoding="utf-8")
    assert _git(shallow, "merge-base", moved.tip, moved.head) == moved.fork
    run = _run(tmp_path, "review", repo=shallow, base=moved.tip, head=moved.head)
    _assert_refused(run, "shallow")
