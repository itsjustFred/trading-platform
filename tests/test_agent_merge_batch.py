"""Tests for scripts/agents/merge_batch.py: PRs tested together, merged one by one.

Git is real (a repository in ``tmp_path``), GitHub is a small model of one.
"""

from __future__ import annotations

import json
import subprocess
from dataclasses import replace
from itertools import pairwise
from pathlib import Path
from typing import Any

import pytest

from scripts.agents import merge_batch as mb
from scripts.agents.wait_for_checks import EXIT_STILL_RUNNING, Check
from tests.conftest import sandboxed_env

GREEN = tuple(Check(name, "SUCCESS") for name in mb.BATCH_CHECKS)


def _git(directory: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@invalid", *args],
        cwd=directory,
        env=sandboxed_env(),
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()


class _GitHub(mb.GitHub):
    """A GitHub whose batch CI fails when the tested files contain all of ``breaking``."""

    def __init__(self, origin: Path) -> None:
        self.origin = origin
        self.prs: dict[int, mb.PullRequest] = {}
        self.batches: dict[int, dict[str, Any]] = {}
        self.merged: dict[int, str] = {}
        self.breaking: set[str] = set()
        self.strict = False
        self.ci_finishes = True
        self.refusals = 0
        self.lose_answer = False
        self.on_ci: list[Any] = []
        self.before_merge: dict[int, Any] = {}

    def git(self, *args: str) -> str:
        return _git(self.origin, *args)

    def commit_file(self, parent: str, name: str, text: str = "x\n") -> str:
        """A commit on top of *parent* that sets one file."""
        self.git("checkout", "-q", "--detach", parent)
        (self.origin / name).write_text(text, encoding="utf-8")
        self.git("add", name)
        self.git("commit", "-q", "-m", name)
        return self.git("rev-parse", "HEAD")

    def set_main(self, sha: str) -> None:
        self.git("update-ref", "refs/heads/main", sha)

    def move_main(self) -> None:
        self.set_main(self.commit_file(self.main_sha(), "other"))

    def add_pr(self, number: int, name: str = "", text: str = "x\n", **fields: Any) -> None:
        head = self.commit_file(self.main_sha(), name or f"f{number}", text)
        self.git("update-ref", f"refs/heads/pr{number}", head)
        pr = mb.PullRequest(
            number=number,
            title=f"fix: pr {number}",
            head=head,
            state="OPEN",
            draft=False,
            base="main",
            fork=False,
            labels=frozenset({"pr-verify-pass"}),
            checks=GREEN,
            verify_comments=(f"{mb.VERIFY_MARKER}\n**Verified head:** `{head}`",),
        )
        self.prs[number] = replace(pr, **fields)

    def main_sha(self) -> str:
        return self.git("rev-parse", "refs/heads/main")

    def files(self, ref: str = "refs/heads/main") -> set[str]:
        return set(self.git("ls-tree", "--name-only", ref).split())

    def merges_only_updated_branches(self) -> bool:
        return self.strict

    def pull_request(self, number: int) -> mb.PullRequest:
        pr = self.prs[number]
        return replace(pr, state="MERGED") if number in self.merged else pr

    def find_batch_pr(self, branch: str) -> mb.BatchPr | None:
        for number, batch in self.batches.items():
            if batch["branch"] == branch:
                return mb.BatchPr(number, batch["head"], batch["open"])
        return None

    def stale_batch_prs(self, main: str) -> list[tuple[int, str]]:
        return [
            (number, batch["branch"])
            for number, batch in self.batches.items()
            if batch["open"] and main not in batch["body"]
        ]

    def create_batch_pr(self, branch: str, title: str, body: str) -> int:
        number = 1000 + len(self.batches)
        head = self.git("rev-parse", f"refs/heads/{branch}")
        self.batches[number] = {"branch": branch, "body": body, "head": head, "open": True}
        return number

    def batch_checks(self, number: int) -> tuple[str, list[Check]]:
        if self.on_ci:
            self.on_ci.pop(0)()
        head = self.batches[number]["head"]
        if not self.ci_finishes:
            return head, [replace(check, conclusion=None) for check in GREEN]
        if self.breaking and self.breaking <= self.files(head):
            return head, [replace(GREEN[0], conclusion="FAILURE"), *GREEN[1:]]
        return head, list(GREEN)

    def close_batch_pr(self, number: int, branch: str) -> None:
        assert self.batches[number]["open"]
        self.batches[number]["open"] = False
        self.git("update-ref", "-d", f"refs/heads/{branch}")

    def squash_merge(self, pr: mb.PullRequest) -> str:
        if self.refusals:
            self.refusals -= 1
            raise subprocess.CalledProcessError(1, ["gh"], "", "Base branch was modified")
        if pr.number in self.before_merge:
            self.before_merge.pop(pr.number)()
        main = self.main_sha()
        tree = self.git("merge-tree", "--write-tree", main, pr.head)
        commit = self.git("commit-tree", tree, "-p", main, "-m", pr.title)
        self.set_main(commit)
        self.merged[pr.number] = commit
        if self.lose_answer:
            raise subprocess.TimeoutExpired(["gh"], 1)
        return commit

    def merged_as(self, number: int) -> str | None:
        return self.merged.get(number)

    def commit(self, sha: str) -> tuple[str, list[str]]:
        parents = self.git("show", "-s", "--format=%P", sha).split()
        return self.git("rev-parse", f"{sha}^{{tree}}"), parents


class _World:
    def __init__(self, tmp_path: Path) -> None:
        origin = tmp_path / "origin"
        origin.mkdir()
        _git(origin, "init", "-q", "-b", "main")
        _git(origin, "config", "uploadpack.allowAnySHA1InWant", "true")
        (origin / "base").write_text("base\n", encoding="utf-8")
        _git(origin, "add", "base")
        _git(origin, "commit", "-q", "-m", "base")
        self.clone = tmp_path / "clone"
        _git(tmp_path, "clone", "-q", str(origin), str(self.clone))
        self.github = _GitHub(origin)
        self.now = 0.0
        self.lines: list[str] = []

    def sleep(self, seconds: float) -> None:
        self.now += seconds

    def merger(self, **options: Any) -> mb.Merger:
        return mb.Merger(
            self.github,
            mb.Git(self.clone),
            sleep=self.sleep,
            clock=lambda: self.now,
            say=self.lines.append,
            **options,
        )

    def run(self, *numbers: int, **options: Any) -> int:
        return self.merger(**options).run(list(numbers))

    @property
    def output(self) -> str:
        return "\n".join(self.lines)


@pytest.fixture
def world(tmp_path: Path) -> _World:
    return _World(tmp_path)


def test_green_prs_are_tested_once_and_merged_one_by_one(world: _World) -> None:
    github = world.github
    for number in (1, 2, 3):
        github.add_pr(number)
    assert world.run(1, 2, 3) == 0
    assert list(github.merged) == [1, 2, 3]
    assert len(github.batches) == 1
    (batch,) = github.batches.values()
    assert github.files(batch["head"]) == {"base", "f1", "f2", "f3"}
    # Main ends with exactly the tested files, so ci-main can reuse the batch's run.
    assert github.commit(github.main_sha())[0] == github.commit(batch["head"])[0]
    assert not batch["open"]
    assert batch["branch"] not in github.git("branch", "--list")


def test_the_local_checkout_is_left_alone(world: _World) -> None:
    def state() -> tuple[str, str]:
        return _git(world.clone, "rev-parse", "HEAD"), _git(world.clone, "for-each-ref")

    before = state()
    world.github.add_pr(1)
    assert world.run(1) == 0
    assert state() == before
    assert _git(world.clone, "status", "--porcelain") == ""


def test_the_pr_that_fails_is_found_and_the_others_are_merged(world: _World) -> None:
    for number in (1, 2, 3, 4):
        world.github.add_pr(number)
    world.github.breaking = {"f3"}
    assert world.run(1, 2, 3, 4) == mb.EXIT_LEFT_OUT
    assert list(world.github.merged) == [1, 2, 4]
    assert "LEFT OUT #3: checks fail" in world.output
    assert not any(batch["open"] for batch in world.github.batches.values())


def test_prs_that_only_fail_together_do_not_both_land(world: _World) -> None:
    world.github.add_pr(1)
    world.github.add_pr(2)
    world.github.breaking = {"f1", "f2"}
    assert world.run(1, 2) == mb.EXIT_LEFT_OUT
    assert list(world.github.merged) == [1]


def test_a_conflicting_pr_is_left_out(world: _World) -> None:
    world.github.add_pr(1, "same", "one\n")
    world.github.add_pr(2, "same", "two\n")
    world.github.add_pr(3)
    assert world.run(1, 2, 3) == mb.EXIT_LEFT_OUT
    assert list(world.github.merged) == [1, 3]
    assert "LEFT OUT #2: conflicts" in world.output


def test_main_moving_during_ci_means_a_new_test(world: _World) -> None:
    github = world.github
    github.add_pr(1)
    github.on_ci = [github.move_main]
    assert world.run(1) == 0
    assert [github.files(batch["head"]) for batch in github.batches.values()] == [
        {"base", "f1"},
        {"base", "f1", "other"},
    ]


def test_a_push_to_a_pr_during_ci_stops_the_merge(world: _World) -> None:
    github = world.github
    github.add_pr(1)

    def push() -> None:
        head = github.commit_file(github.prs[1].head, "late")
        github.prs[1] = replace(github.prs[1], head=head)

    github.on_ci = [push]
    with pytest.raises(mb.Stop, match="no verify comment for its head"):
        world.run(1)
    assert not github.merged


def test_a_verified_push_during_ci_means_a_new_test(world: _World) -> None:
    github = world.github
    github.add_pr(1)

    def push() -> None:
        head = github.commit_file(github.prs[1].head, "late")
        comment = f"{mb.VERIFY_MARKER} {head}"
        github.prs[1] = replace(github.prs[1], head=head, verify_comments=(comment,))

    github.on_ci = [push]
    assert world.run(1) == 0
    assert len(github.batches) == 2
    assert "late" in github.files()


def test_a_merge_by_someone_else_in_between_stops_the_rest(world: _World) -> None:
    github = world.github
    for number in (1, 2, 3):
        github.add_pr(number)
    github.before_merge[2] = github.move_main
    with pytest.raises(mb.Stop, match="main does not hold the tested files"):
        world.run(1, 2, 3)
    assert list(github.merged) == [1, 2]


def test_running_ci_is_picked_up_by_the_next_run(world: _World) -> None:
    world.github.add_pr(1)
    world.github.ci_finishes = False
    assert world.run(1) == EXIT_STILL_RUNNING
    assert not world.github.merged
    world.github.ci_finishes = True
    assert world.run(1) == 0
    assert len(world.github.batches) == 1


def test_a_finished_result_is_used_again(world: _World) -> None:
    """A run that was killed after CI, before the merges, does not test again."""
    world.github.add_pr(1)
    assert world.run(1, merge=False) == 0
    assert not world.github.merged
    assert world.run(1) == 0
    assert len(world.github.batches) == 1


def test_a_batch_left_behind_on_an_older_main_is_closed(world: _World) -> None:
    github = world.github
    github.add_pr(1)
    github.ci_finishes = False
    assert world.run(1) == EXIT_STILL_RUNNING
    github.move_main()
    github.ci_finishes = True
    assert world.run(1) == 0
    assert [batch["open"] for batch in github.batches.values()] == [False, False]


def test_the_timeout_covers_the_whole_run(world: _World) -> None:
    for number in (1, 2):
        world.github.add_pr(number)
    world.github.breaking = {"f1", "f2"}
    world.github.on_ci = [lambda: world.sleep(600)]
    assert world.run(1, 2, timeout=540.0) == EXIT_STILL_RUNNING
    assert world.run(1, 2) == mb.EXIT_LEFT_OUT


def test_merged_prs_are_skipped(world: _World) -> None:
    for number in (1, 2):
        world.github.add_pr(number)
    assert world.run(1) == 0
    assert world.run(1, 2) == 0
    assert list(world.github.merged) == [1, 2]


def test_a_refused_merge_is_tried_again(world: _World) -> None:
    world.github.add_pr(1)
    world.github.refusals = 2
    assert world.run(1) == 0


def test_a_merge_that_stays_refused_stops(world: _World) -> None:
    world.github.add_pr(1)
    world.github.refusals = 100
    with pytest.raises(mb.Stop, match="Base branch was modified"):
        world.run(1)


def test_a_lost_answer_does_not_hide_the_merge(world: _World) -> None:
    for number in (1, 2):
        world.github.add_pr(number)
    world.github.lose_answer = True
    assert world.run(1, 2) == 0
    assert list(world.github.merged) == [1, 2]


def test_the_strict_ruleset_stops_before_anything_is_pushed(world: _World) -> None:
    world.github.add_pr(1)
    world.github.strict = True
    with pytest.raises(mb.Stop, match="up to date"):
        world.run(1)
    assert not world.github.batches
    assert world.run(1, merge=False) == 0


def test_dry_run_changes_nothing(world: _World) -> None:
    world.github.add_pr(1, "same", "one\n")
    world.github.add_pr(2, "same", "two\n")
    assert world.merger().dry_run([1]) == 0
    assert world.merger().dry_run([1, 2]) == mb.EXIT_LEFT_OUT
    assert not world.github.batches
    assert not world.github.merged


@pytest.mark.parametrize(
    ("fields", "problem"),
    [
        ({"state": "CLOSED"}, "is closed"),
        ({"draft": True}, "is a draft"),
        ({"base": "other"}, "is based on other"),
        ({"fork": True}, "comes from a fork"),
        ({"labels": frozenset()}, "no pr-verify-pass"),
        ({"labels": frozenset({"pr-verify-pass", "ready-for-human"})}, "--human-approved 1"),
        ({"checks": GREEN[1:]}, "no green Python ubuntu-latest"),
        ({"checks": (Check(GREEN[0].name, None), *GREEN[1:])}, "no green Python"),
        ({"checks": (Check(GREEN[0].name, "FAILURE"), *GREEN[1:])}, "no green Python"),
        ({"verify_comments": ()}, "no verify comment"),
        ({"verify_comments": ("verified " + "0" * 40,)}, "no verify comment"),
    ],
)
def test_a_pr_that_is_not_ready_stops_the_whole_batch(
    world: _World, fields: dict[str, Any], problem: str
) -> None:
    world.github.add_pr(1, **fields)
    world.github.add_pr(2)
    with pytest.raises(mb.Stop, match=problem):
        world.run(1, 2)
    assert not world.github.batches


def test_an_approved_ready_for_human_pr_is_merged(world: _World) -> None:
    world.github.add_pr(1, labels=frozenset({"pr-verify-pass", "ready-for-human"}))
    assert world.run(1, human_approved=[1]) == 0


def _answers(monkeypatch: pytest.MonkeyPatch, payload: Any) -> mb.GitHub:
    monkeypatch.setattr(mb.GitHub, "_run", staticmethod(lambda *args: json.dumps(payload)))
    return mb.GitHub("o/r")


def test_only_verify_comments_of_maintainers_count(monkeypatch: pytest.MonkeyPatch) -> None:
    mine = f"{mb.VERIFY_MARKER} ok"
    payload = {
        "number": 1,
        "title": "t",
        "headRefOid": "a" * 40,
        "state": "OPEN",
        "isDraft": False,
        "baseRefName": "main",
        "isCrossRepository": False,
        "labels": [{"name": "bug"}],
        "statusCheckRollup": [],
        "comments": [
            {"body": mine, "authorAssociation": "OWNER"},
            {"body": mine + "!", "authorAssociation": "NONE"},
            {"body": "hello", "authorAssociation": "OWNER"},
        ],
    }
    pr = _answers(monkeypatch, payload).pull_request(1)
    assert pr.verify_comments == (mine,)
    assert pr.labels == {"bug"}


def test_review_bots_do_not_decide_about_a_batch(monkeypatch: pytest.MonkeyPatch) -> None:
    def run(workflow: str, name: str, conclusion: str) -> dict[str, str]:
        return {
            "__typename": "CheckRun",
            "workflowName": workflow,
            "name": name,
            "status": "COMPLETED",
            "conclusion": conclusion,
            "startedAt": "2027-01-01T00:00:00Z",
        }

    payload = {
        "headRefOid": "a" * 40,
        "statusCheckRollup": [
            run("", "SonarCloud Code Analysis", "FAILURE"),
            run("ci", "Workflow lint", "FAILURE"),
            run("Secret scan", "gitleaks", "SUCCESS"),
        ],
    }
    _, checks = _answers(monkeypatch, payload).batch_checks(1)
    assert checks == [Check("Workflow lint", "FAILURE"), Check("gitleaks", "SUCCESS")]


def test_only_own_batches_on_another_main_are_stale(monkeypatch: pytest.MonkeyPatch) -> None:
    def pr(number: int, branch: str, body: str, fork: bool = False) -> dict[str, Any]:
        return {
            "number": number,
            "headRefName": branch,
            "isCrossRepository": fork,
            "body": body,
        }

    payload = [
        pr(1, "batch/a", "On main old."),
        pr(2, "batch/b", "On main new."),
        pr(3, "feat/batch", "On main old."),
        pr(4, "batch/c", "On main old.", fork=True),
    ]
    assert _answers(monkeypatch, payload).stale_batch_prs("new") == [(1, "batch/a")]


@pytest.mark.parametrize("strict", [True, False])
def test_the_ruleset_is_read(monkeypatch: pytest.MonkeyPatch, strict: bool) -> None:
    rules = [
        {"type": "deletion"},
        {"parameters": {"strict_required_status_checks_policy": strict}},
    ]
    assert _answers(monkeypatch, rules).merges_only_updated_branches() is strict


def test_the_merge_is_bound_to_the_tested_head(monkeypatch: pytest.MonkeyPatch) -> None:
    """GitHub refuses the merge if the head is no longer the ``sha`` it is given."""
    calls: list[tuple[str, ...]] = []

    def run(*args: str) -> str:
        calls.append(args)
        return json.dumps({"sha": "c" * 40, "merged": True})

    monkeypatch.setattr(mb.GitHub, "_run", staticmethod(run))
    pr = mb.PullRequest(
        number=7,
        title="fix: x",
        head="a" * 40,
        state="OPEN",
        draft=False,
        base="main",
        fork=False,
        labels=frozenset(),
        checks=(),
        verify_comments=(),
    )
    assert mb.GitHub("o/r").squash_merge(pr) == "c" * 40
    (call,) = calls
    assert call[:4] == ("api", "-X", "PUT", "repos/o/r/pulls/7/merge")
    fields = {value for flag, value in pairwise(call) if flag == "-f"}
    assert fields == {"merge_method=squash", f"sha={'a' * 40}", "commit_title=fix: x (#7)"}


def test_a_batch_pr_with_another_head_is_not_trusted(world: _World) -> None:
    github = world.github
    github.add_pr(1)
    assert world.run(1, merge=False) == 0
    (batch,) = github.batches.values()
    batch["head"] = github.main_sha()
    with pytest.raises(mb.Stop, match="does not hold the commit that was built"):
        world.run(1)
    assert not github.merged


def test_a_skipped_required_check_counts_as_green(world: _World) -> None:
    """Like in GitHub's ruleset."""
    world.github.add_pr(1, checks=(Check(GREEN[0].name, "SKIPPED"), *GREEN[1:]))
    assert world.run(1) == 0


def test_every_workflow_that_tests_the_files_decides_about_a_batch() -> None:
    assert mb.BATCH_WORKFLOWS == {"ci", "Secret scan", "ohlcv-data-tests"}
    assert set(mb.BATCH_CHECKS) == {
        "Python ubuntu-latest",
        "Frontend focused checks",
        "gitleaks",
        "OHLCV data tests",
    }


def test_the_batch_workflows_exist_under_these_names() -> None:
    """A renamed workflow or job would leave every batch waiting for it."""
    workflows = Path(__file__).resolve().parents[1] / ".github" / "workflows"
    texts = [path.read_text(encoding="utf-8") for path in workflows.glob("*.yml")]
    for name in mb.BATCH_WORKFLOWS:
        assert any(f"name: {name}\n" in text for text in texts), name
    for name in mb.BATCH_CHECKS:
        assert any(f"    name: {name}\n" in text or f"  {name}:\n" in text for text in texts), name


@pytest.mark.parametrize("argv", [["1", "1"], ["1", "--human-approved", "2"]])
def test_wrong_arguments_are_refused(argv: list[str]) -> None:
    with pytest.raises(SystemExit) as stopped:
        mb.main(argv)
    assert stopped.value.code == 2
