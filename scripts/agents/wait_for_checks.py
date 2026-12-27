#!/usr/bin/env python3
"""Wait for a PR's checks and return the moment there is something to act on.

Usage::

    python scripts/agents/wait_for_checks.py 123
    python scripts/agents/wait_for_checks.py 123 --timeout 540 --keep-going

Use it instead of ``sleep 240; gh pr checks 123`` (sleeps on after the last check has
finished, or wakes up too early to learn anything) and instead of
``gh pr checks 123 --watch`` (no upper bound: watches have outlived their session).

Exit codes:

- 0: every check on the head commit finished and none failed;
- 1: a check failed. Reported at once, without waiting for the others, unless
  ``--keep-going`` is given;
- 2: no answer: ``gh`` kept failing, or the PR's head moved while waiting;
- 3: checks are still running after ``--timeout`` seconds. The output names them;
  run the same command again to go on waiting.

The default timeout stays below the 600 s after which agent harnesses cut a
foreground command off.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

EXIT_GREEN = 0
EXIT_FAILED = 1
EXIT_NO_ANSWER = 2
EXIT_STILL_RUNNING = 3

#: The checks the ruleset on main requires (``gh api repos/OWNER/REPO/rules/branches/main``).
#: The Python one starts only after the other Python jobs, so it is missing from the list
#: until then: "nothing is running" does not mean "finished" while one has not reported.
REQUIRED_CHECKS = ("Python ubuntu-latest", "Frontend focused checks", "gitleaks")

_PASSING = frozenset({"SUCCESS", "NEUTRAL", "SKIPPED"})
_RUNNING_STATES = frozenset({"PENDING", "EXPECTED"})
_MAX_GH_ERRORS = 5
_GH_TIMEOUT_SECONDS = 60


@dataclass(frozen=True)
class Check:
    name: str
    #: ``None`` while the check has not finished.
    conclusion: str | None

    @property
    def failed(self) -> bool:
        return self.conclusion is not None and self.conclusion not in _PASSING


def parse_checks(rollup: list[dict[str, Any]]) -> list[Check]:
    """The run that counts for every check in a ``statusCheckRollup``, by name.

    That is the newest one that was not skipped: a label event starts the agent workflows
    again and skips their jobs, which must not hide the result of the run before.
    """
    chosen: dict[tuple[str, str], tuple[tuple[bool, str, int], Check]] = {}
    for item in rollup:
        if item.get("__typename") == "StatusContext" or "context" in item:
            name = str(item.get("context") or "?")
            state = str(item.get("state") or "PENDING").upper()
            check = Check(name, None if state in _RUNNING_STATES else state)
        else:
            name = str(item.get("name") or "?")
            done = str(item.get("status") or "").upper() == "COMPLETED"
            conclusion = str(item.get("conclusion") or "").upper()
            # A finished run without a conclusion is no pass.
            check = Check(name, (conclusion or "UNKNOWN") if done else None)
        key = (str(item.get("workflowName") or ""), name)
        started = str(item.get("startedAt") or "")
        if check.conclusion is None and (not started or started.startswith("0001-")):
            started = "9999"  # queued, no start time yet: newer than any that has one
        # In the same second a failure outranks a running check, and that one a pass.
        urgency = 2 if check.failed else int(check.conclusion is None)
        rank = (check.conclusion != "SKIPPED", started, urgency)
        if key not in chosen or rank > chosen[key][0]:
            chosen[key] = (rank, check)
    return sorted((check for _, check in chosen.values()), key=lambda c: c.name)


def read_pr(pr: str, repo: str | None) -> tuple[str, list[Check]]:
    """The PR's head SHA and the checks reported for it."""
    command = ["gh", "pr", "view", pr, "--json", "headRefOid,statusCheckRollup"]
    if repo:
        command += ["--repo", repo]
    result = subprocess.run(
        command, capture_output=True, text=True, timeout=_GH_TIMEOUT_SECONDS, check=True
    )
    payload = json.loads(result.stdout)
    return str(payload["headRefOid"]), parse_checks(payload.get("statusCheckRollup") or [])


def wait(
    read: Callable[[], tuple[str, list[Check]]],
    *,
    timeout: float,
    interval: float,
    keep_going: bool = False,
    required: tuple[str, ...] = REQUIRED_CHECKS,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
    say: Callable[[str], None] = print,
) -> int:
    deadline = clock() + timeout
    head: str | None = None
    errors = 0
    finished_reads = 0
    while True:
        waiting_for: list[str] = []
        try:
            current, checks = read()
        except (subprocess.SubprocessError, OSError, ValueError, KeyError) as exc:
            errors += 1
            finished_reads = 0
            detail = (getattr(exc, "stderr", None) or str(exc)).strip()
            if errors >= _MAX_GH_ERRORS:
                say(f"NO ANSWER: gh failed {errors} times in a row: {detail}")
                return EXIT_NO_ANSWER
            waiting_for = [f"an answer from gh ({detail})"]
        else:
            errors = 0
            if head is not None and current != head:
                say(f"NO ANSWER: the head moved from {head[:9]} to {current[:9]} while waiting")
                return EXIT_NO_ANSWER
            head = current
            failed = [check for check in checks if check.failed]
            running = [check.name for check in checks if check.conclusion is None]
            names = {check.name for check in checks}
            waiting_for = running + [
                f"{name} (not started)" for name in required if name not in names
            ]
            finished_reads = 0 if waiting_for else finished_reads + 1
            if failed and (not keep_going or finished_reads >= 2):
                say(f"FAILED on {head[:9]}:")
                for check in failed:
                    say(f"  {check.name}: {check.conclusion}")
                if running:
                    say(f"still running: {', '.join(running)}")
                return EXIT_FAILED
            # Twice, because a workflow's next job shows up only some seconds after the
            # one it needs has finished.
            if finished_reads >= 2:
                say(f"GREEN: {len(checks)} checks finished on {head[:9]}")
                return EXIT_GREEN
        left = deadline - clock()
        if left <= 0:
            what = ", ".join(waiting_for) or "a second look that confirms the result"
            say(f"STILL RUNNING after {timeout:g} s, waiting for: {what}")
            return EXIT_STILL_RUNNING
        sleep(min(interval, left))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("pr", help="PR number or URL")
    parser.add_argument("--repo", help="OWNER/REPO (default: the current checkout's)")
    parser.add_argument("--timeout", type=float, default=540.0, help="seconds (default 540)")
    parser.add_argument("--interval", type=float, default=15.0, help="seconds (default 15)")
    parser.add_argument(
        "--keep-going", action="store_true", help="wait for every check even after one failed"
    )
    args = parser.parse_args(argv)
    if args.timeout < 0 or args.interval <= 0:
        parser.error("--timeout must be at least 0 and --interval greater than 0")
    return wait(
        lambda: read_pr(args.pr, args.repo),
        timeout=args.timeout,
        interval=args.interval,
        keep_going=args.keep_going,
        say=lambda line: print(line, flush=True),
    )


if __name__ == "__main__":
    sys.exit(main())
