#!/usr/bin/env python3
"""Test several PRs together in one CI run, then squash-merge each of them.

Usage::

    python scripts/agents/merge_batch.py 546 556 564 567
    python scripts/agents/merge_batch.py 546 556 --dry-run
    python scripts/agents/merge_batch.py 546 556 --human-approved 556

It merges the PRs on top of the current main, pushes the result as a temporary
``batch/...`` branch with a draft PR, and waits for the CI of that draft. The PR branches
themselves stay as they are, so no review bot runs again and ``pr-verify-pass`` stays
valid. Then:

- green: every PR is squash-merged on its own, in the given order. After each merge the
  files on main are compared with the files that were tested;
- red: the batch is split in half and each half is tested, until the PR that fails is
  found. The others are merged;
- main moved while CI ran: the PRs are tested again on the new main.

A PR must be open, no draft, based on main, and have green required checks and
``pr-verify-pass`` with a verify comment that names its current head. A PR with
``ready-for-human`` also needs ``--human-approved <number>``: pass it only when the
maintainer said so. A PR that conflicts with main or with a PR before it is left out.

There is no state file: what was tested is read from the batch PRs on GitHub, so the
same command can simply be run again.

Exit codes:

- 0: every PR is merged (with ``--no-merge`` or ``--dry-run``: would be);
- 1: at least one PR was left out, because of a conflict or failed checks;
- 2: stopped: a precondition does not hold, or GitHub gave no usable answer;
- 3: CI is still running after ``--timeout`` seconds: run the same command again.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from scripts.agents.wait_for_checks import (
    EXIT_FAILED,
    EXIT_GREEN,
    REQUIRED_CHECKS,
    Check,
    parse_checks,
    wait,
)

EXIT_LEFT_OUT = 1
EXIT_STOPPED = 2

#: The workflows that decide about a batch. Review bots and SonarCloud judged each PR
#: already, and their findings may have been accepted there.
BATCH_WORKFLOWS = frozenset({"ci", "Secret scan", "ohlcv-data-tests"})
BATCH_CHECKS = (*REQUIRED_CHECKS, "OHLCV data tests")

BRANCH_PREFIX = "batch/"
VERIFY_MARKER = "<!-- platform-pr-verify -->"
_TRUSTED = frozenset({"OWNER", "MEMBER", "COLLABORATOR"})
_SUBPROCESS_TIMEOUT_SECONDS = 120
_MERGE_ATTEMPTS = 6


class Stop(Exception):
    """Nothing more can be done safely; the message says why."""


@dataclass(frozen=True)
class PullRequest:
    number: int
    title: str
    head: str
    state: str
    draft: bool
    base: str
    fork: bool
    labels: frozenset[str]
    checks: tuple[Check, ...]
    #: The verify comments written by people with access to the repository.
    verify_comments: tuple[str, ...]


@dataclass(frozen=True)
class BatchPr:
    number: int
    head: str
    open: bool


@dataclass(frozen=True)
class Batch:
    """Main with the PRs merged on top, one commit per PR."""

    main: str
    prs: tuple[PullRequest, ...]
    #: The tree of main after each of ``prs`` is merged.
    trees: tuple[str, ...]
    tip: str

    @property
    def branch(self) -> str:
        return f"{BRANCH_PREFIX}{self.tip[:16]}"


def problems(pr: PullRequest, human_approved: Iterable[int]) -> list[str]:
    """Why *pr* may not be merged; empty if it may."""
    found = []
    if pr.state != "OPEN":
        found.append(f"is {pr.state.lower()}")
    if pr.draft:
        found.append("is a draft")
    if pr.base != "main":
        found.append(f"is based on {pr.base}, not main")
    if pr.fork:
        found.append("comes from a fork")
    passed = {check.name for check in pr.checks if check.conclusion and not check.failed}
    missing = [name for name in REQUIRED_CHECKS if name not in passed]
    if missing:
        found.append(f"has no green {', '.join(missing)}")
    if "pr-verify-pass" not in pr.labels:
        found.append("has no pr-verify-pass label")
    elif not any(
        pr.head.startswith(sha)
        for comment in pr.verify_comments
        for sha in re.findall(r"\b[0-9a-f]{7,40}\b", comment)
    ):
        found.append(f"has no verify comment for its head {pr.head[:9]}")
    if "ready-for-human" in pr.labels and pr.number not in human_approved:
        found.append(
            "is ready-for-human: once the maintainer approved it, "
            f"pass --human-approved {pr.number}"
        )
    return found


class GitHub:
    """The calls to GitHub, through ``gh``."""

    def __init__(self, repo: str | None = None) -> None:
        self.repo = repo or self._json("repo", "view", "--json", "nameWithOwner")["nameWithOwner"]

    @staticmethod
    def _run(*args: str) -> str:
        return subprocess.run(
            ["gh", *args],
            capture_output=True,
            text=True,
            timeout=_SUBPROCESS_TIMEOUT_SECONDS,
            check=True,
        ).stdout

    def _json(self, *args: str) -> Any:
        return json.loads(self._run(*args))

    def main_sha(self) -> str:
        return str(self._json("api", f"repos/{self.repo}/git/ref/heads/main")["object"]["sha"])

    def merges_only_updated_branches(self) -> bool:
        return any(
            (rule.get("parameters") or {}).get("strict_required_status_checks_policy")
            for rule in self._json("api", f"repos/{self.repo}/rules/branches/main")
        )

    def pull_request(self, number: int) -> PullRequest:
        fields = (
            "number,title,headRefOid,state,isDraft,baseRefName,isCrossRepository,"
            "labels,statusCheckRollup,comments"
        )
        data = self._json("pr", "view", str(number), "--repo", self.repo, "--json", fields)
        return PullRequest(
            number=data["number"],
            title=data["title"],
            head=data["headRefOid"],
            state=data["state"],
            draft=data["isDraft"],
            base=data["baseRefName"],
            fork=data["isCrossRepository"],
            labels=frozenset(label["name"] for label in data["labels"]),
            checks=tuple(parse_checks(data["statusCheckRollup"] or [])),
            verify_comments=tuple(
                comment["body"]
                for comment in data["comments"]
                if comment["body"].startswith(VERIFY_MARKER)
                and comment["authorAssociation"] in _TRUSTED
            ),
        )

    def find_batch_pr(self, branch: str) -> BatchPr | None:
        """The batch PR of *branch*, also if it is closed already."""
        listing = self._json(
            *("pr", "list", "--repo", self.repo, "--head", branch, "--state", "all"),
            *("--json", "number,headRefOid,state,isCrossRepository"),
        )
        for item in listing:
            if not item["isCrossRepository"]:
                return BatchPr(item["number"], item["headRefOid"], item["state"] == "OPEN")
        return None

    def stale_batch_prs(self, main: str) -> list[tuple[int, str]]:
        """Number and branch of the open batch PRs that test on another main than *main*."""
        listing = self._json(
            *("pr", "list", "--repo", self.repo, "--state", "open", "--limit", "200"),
            *("--json", "number,headRefName,isCrossRepository,body"),
        )
        return [
            (item["number"], item["headRefName"])
            for item in listing
            if item["headRefName"].startswith(BRANCH_PREFIX)
            and not item["isCrossRepository"]
            and _on_main(main) not in item["body"]
        ]

    def create_batch_pr(self, branch: str, title: str, body: str) -> int:
        # A draft, so the agent workflows do not spend quota on it.
        url = self._run(
            *("pr", "create", "--repo", self.repo, "--draft", "--base", "main"),
            *("--head", branch, "--title", title, "--body", body),
        )
        return int(url.strip().rsplit("/", 1)[1])

    def batch_checks(self, number: int) -> tuple[str, list[Check]]:
        data = self._json(
            *("pr", "view", str(number), "--repo", self.repo),
            *("--json", "headRefOid,statusCheckRollup"),
        )
        rollup = [
            item
            for item in data["statusCheckRollup"] or []
            if item.get("workflowName") in BATCH_WORKFLOWS
        ]
        return str(data["headRefOid"]), parse_checks(rollup)

    def close_batch_pr(self, number: int, branch: str) -> None:
        self._run("pr", "close", str(number), "--repo", self.repo)
        self._run("api", "-X", "DELETE", f"repos/{self.repo}/git/refs/heads/{branch}")

    def squash_merge(self, pr: PullRequest) -> str:
        """Merge *pr* if its head is still the tested one; the new commit on main."""
        answer = self._json(
            *("api", "-X", "PUT", f"repos/{self.repo}/pulls/{pr.number}/merge"),
            *("-f", "merge_method=squash", "-f", f"sha={pr.head}"),
            *("-f", f"commit_title={pr.title} (#{pr.number})"),
        )
        return str(answer["sha"])

    def merged_as(self, number: int) -> str | None:
        """The commit on main that merged the PR, or None if it is not merged."""
        data = self._json("api", f"repos/{self.repo}/pulls/{number}")
        return str(data["merge_commit_sha"]) if data["merged"] else None

    def commit(self, sha: str) -> tuple[str, list[str]]:
        """The tree and the parents of a commit."""
        data = self._json("api", f"repos/{self.repo}/git/commits/{sha}")
        return data["tree"]["sha"], [parent["sha"] for parent in data["parents"]]


class Git:
    """Builds the batch from git objects alone: no checkout, branch or index changes."""

    def __init__(self, directory: Path | None = None) -> None:
        self.directory = directory

    def _run(self, *args: str, ok: tuple[int, ...] = (0,), **env: str) -> tuple[int, str]:
        command = ["git", *args]
        result = subprocess.run(
            command,
            cwd=self.directory,
            env={**os.environ, **env},
            capture_output=True,
            text=True,
            timeout=_SUBPROCESS_TIMEOUT_SECONDS,
            check=False,
        )
        if result.returncode not in ok:
            raise subprocess.CalledProcessError(
                result.returncode, command, result.stdout, result.stderr
            )
        return result.returncode, result.stdout.strip()

    def build(self, main: str, prs: list[PullRequest]) -> tuple[Batch, list[PullRequest]]:
        """The batch of all *prs* that merge cleanly in this order, and those that do not."""
        self._run("fetch", "-q", "--no-tags", "origin", main, *(pr.head for pr in prs))
        # The same main and heads must give the same commit ids on every run: that is how
        # a later run finds the batch PR again. Hence a fixed author and date.
        _, date = self._run("show", "-s", "--format=%cI", main)
        who = {
            f"GIT_{role}_{key}": value
            for role in ("AUTHOR", "COMMITTER")
            for key, value in (("NAME", "merge-batch"), ("EMAIL", "merge-batch@invalid"))
        }
        dates = {"GIT_AUTHOR_DATE": date, "GIT_COMMITTER_DATE": date}
        tip = main
        merged, trees, conflicting = [], [], []
        for pr in prs:
            code, out = self._run("merge-tree", "--write-tree", tip, pr.head, ok=(0, 1))
            if code:
                conflicting.append(pr)
                continue
            tree = out.splitlines()[0]
            message = f"batch: PR {pr.number} at {pr.head}"
            _, tip = self._run(
                *("-c", "commit.gpgSign=false", "commit-tree", tree),
                *("-p", tip, "-p", pr.head, "-m", message),
                **who,
                **dates,
            )
            merged.append(pr)
            trees.append(tree)
        return Batch(main, tuple(merged), tuple(trees), tip), conflicting

    def push(self, batch: Batch) -> None:
        self._run("push", "-q", "origin", f"{batch.tip}:refs/heads/{batch.branch}")
        # The push also left a remote-tracking ref, which would outlive the branch.
        self._run("update-ref", "-d", f"refs/remotes/origin/{batch.branch}")


def _on_main(main: str) -> str:
    return f"On main {main}."


def _names(prs: Iterable[PullRequest]) -> str:
    return ", ".join(f"#{pr.number}" for pr in prs)


class Merger:
    def __init__(
        self,
        github: GitHub,
        git: Git,
        *,
        human_approved: Iterable[int] = (),
        merge: bool = True,
        timeout: float = 540.0,
        interval: float = 15.0,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
        say: Callable[[str], None] = print,
    ) -> None:
        self.github = github
        self.git = git
        self.human_approved = frozenset(human_approved)
        self.merge = merge
        self.interval = interval
        self.sleep = sleep
        self.clock = clock
        self.say = say
        self.deadline = clock() + timeout
        self.left_out: list[str] = []

    def load(self, numbers: Iterable[int]) -> list[PullRequest]:
        """The PRs that are still to be merged; stops if one of them may not be."""
        todo, refused = [], []
        for number in numbers:
            pr = self.github.pull_request(number)
            if pr.state == "MERGED":
                self.say(f"#{number} is merged already")
                continue
            todo.append(pr)
            refused += [f"  #{number} {problem}" for problem in problems(pr, self.human_approved)]
        if refused:
            raise Stop("\n".join(["these PRs cannot be merged:", *refused]))
        return todo

    def dry_run(self, numbers: list[int]) -> int:
        batch, conflicting = self.git.build(self.github.main_sha(), self.load(numbers))
        self.say(f"would test together on main {batch.main[:9]}: {_names(batch.prs) or 'nothing'}")
        if conflicting:
            self.say(f"left out, conflict: {_names(conflicting)}")
        return EXIT_LEFT_OUT if conflicting else 0

    def run(self, numbers: list[int]) -> int:
        if self.merge and self.github.merges_only_updated_branches():
            raise Stop(
                "the ruleset on main still merges only branches that are up to date, which "
                "blocks every PR after the first. Turn that option off, or use --no-merge."
            )
        # Left behind by a run that ended while CI was running, before main moved on.
        for number, branch in self.github.stale_batch_prs(self.github.main_sha()):
            self.github.close_batch_pr(number, branch)
            self.say(f"closed #{number}, a batch on an older main")
        groups = [numbers]
        while groups:
            code, rest = self._round(groups[0])
            if code not in (EXIT_GREEN, EXIT_FAILED):
                return code
            groups[0:1] = rest
        for line in self.left_out:
            self.say(f"LEFT OUT {line}")
        return EXIT_LEFT_OUT if self.left_out else 0

    def _round(self, numbers: list[int]) -> tuple[int, list[list[int]]]:
        """Test one group of PRs and act on the result.

        Returns the exit code of ``wait`` and the groups that are still to be tested.
        """
        batch, conflicting = self.git.build(self.github.main_sha(), self.load(numbers))
        self.left_out += [
            f"#{pr.number}: conflicts with main or with a PR before it" for pr in conflicting
        ]
        if not batch.prs:
            return EXIT_GREEN, []
        numbers = [pr.number for pr in batch.prs]
        code, batch_pr = self._test(batch)
        if code == EXIT_GREEN:
            if self.merge:
                return code, [] if self._merge(batch) else [numbers]
            self.say(f"green together: {_names(batch.prs)}")
            return code, []
        if code == EXIT_FAILED:
            if len(numbers) == 1:
                self.left_out.append(f"#{numbers[0]}: checks fail, see #{batch_pr}")
                return code, []
            self.say("splitting the batch to find the PR that fails")
            half = (len(numbers) + 1) // 2
            return code, [numbers[:half], numbers[half:]]
        return code, [numbers]

    def _test(self, batch: Batch) -> tuple[int, int]:
        """The result of the batch's CI, as an exit code of ``wait``, and its PR."""
        found = self.github.find_batch_pr(batch.branch)
        if found is None:
            self.git.push(batch)
            numbers = " ".join(f"#{pr.number}" for pr in batch.prs)
            heads = "\n".join(f"- #{pr.number} at {pr.head}" for pr in batch.prs)
            number = self.github.create_batch_pr(
                batch.branch,
                f"batch: {numbers}",
                "Temporary PR of `scripts/agents/merge_batch.py`: CI tests these PRs together. "
                f"Do not merge it; it closes itself.\n\n{heads}\n\n{_on_main(batch.main)}\n",
            )
        elif found.head != batch.tip:
            raise Stop(f"the batch PR #{found.number} does not hold the commit that was built")
        else:
            number = found.number
        self.say(f"testing {_names(batch.prs)} on main {batch.main[:9]} in #{number}")

        code = wait(
            lambda: self.github.batch_checks(number),
            timeout=max(0.0, self.deadline - self.clock()),
            interval=self.interval,
            required=BATCH_CHECKS,
            sleep=self.sleep,
            clock=self.clock,
            say=self.say,
        )
        if code in (EXIT_GREEN, EXIT_FAILED) and (found is None or found.open):
            self.github.close_batch_pr(number, batch.branch)
        return code, number

    def _merge(self, batch: Batch) -> bool:
        """Merge the tested PRs. False if main moved before the first one."""
        current = self.load(pr.number for pr in batch.prs)
        if [(pr.number, pr.head) for pr in current] != [(pr.number, pr.head) for pr in batch.prs]:
            self.say("a PR changed while CI ran, testing again")
            return False
        if self.github.main_sha() != batch.main:
            self.say("main moved while CI ran, testing again on the new main")
            return False
        main = batch.main
        for pr, tree in zip(batch.prs, batch.trees, strict=True):
            commit = self._merge_one(pr, main)
            actual, parents = self.github.commit(commit)
            if actual != tree or parents != [main]:
                raise Stop(
                    f"#{pr.number} is merged as {commit[:9]}, but main does not hold the tested "
                    "files: something else was merged in between. Check the ci-main run of that "
                    "commit, then run this command again for the remaining PRs."
                )
            self.say(f"merged #{pr.number} as {commit[:9]}")
            main = commit
        return True

    def _merge_one(self, pr: PullRequest, main: str) -> str:
        # Right after a merge GitHub still works out whether the next PR can be merged and
        # refuses it for some seconds.
        for attempt in range(1, _MERGE_ATTEMPTS + 1):
            if self.github.main_sha() != main:
                # GitHub may show the previous merge late, and an unanswered request may
                # have merged this PR after all.
                error = "main is not at the commit this batch was tested on"
            else:
                try:
                    return self.github.squash_merge(pr)
                except (subprocess.SubprocessError, ValueError, KeyError) as exc:
                    error = _detail(exc)
            merged = self.github.merged_as(pr.number)
            if merged is not None:
                return merged
            if attempt < _MERGE_ATTEMPTS:
                self.sleep(5)
        raise Stop(f"#{pr.number} was not merged: {error}")


def _detail(exc: Exception) -> str:
    return (getattr(exc, "stderr", None) or str(exc)).strip()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("prs", type=int, nargs="+", metavar="PR", help="in merge order")
    parser.add_argument(
        "--human-approved",
        type=int,
        action="append",
        default=[],
        metavar="PR",
        help="a ready-for-human PR the maintainer approved (repeatable)",
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="only check the PRs and conflicts")
    mode.add_argument("--no-merge", action="store_true", help="test together, do not merge")
    parser.add_argument("--timeout", type=float, default=540.0, help="seconds (default 540)")
    args = parser.parse_args(argv)
    if len(set(args.prs)) != len(args.prs):
        parser.error("a PR is named twice")
    unknown = set(args.human_approved) - set(args.prs)
    if unknown:
        parser.error(f"--human-approved names PRs that are not in the batch: {sorted(unknown)}")

    def say(line: str) -> None:
        print(line, flush=True)

    try:
        merger = Merger(
            GitHub(),
            Git(),
            human_approved=args.human_approved,
            merge=not args.no_merge,
            timeout=args.timeout,
            say=say,
        )
        return merger.dry_run(args.prs) if args.dry_run else merger.run(args.prs)
    except Stop as exc:
        say(f"STOPPED: {exc}")
    except (subprocess.SubprocessError, OSError, ValueError, KeyError) as exc:
        say(f"STOPPED: {type(exc).__name__}: {_detail(exc)}")
    return EXIT_STOPPED


if __name__ == "__main__":
    sys.exit(main())
