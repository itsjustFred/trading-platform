"""Tests for scripts/agents/wait_for_checks.py, the bounded wait for PR checks."""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

import pytest

from scripts.agents import wait_for_checks as wfc

REQUIRED = "Python ubuntu-latest"
OTHER_REQUIRED = ("Frontend focused checks", "gitleaks")


class _World:
    """A clock that only moves when the code sleeps, and a scripted ``gh``."""

    def __init__(self, *reads: Any) -> None:
        self.reads = list(reads)
        self.now = 0.0
        self.lines: list[str] = []

    def read(self) -> tuple[str, list[wfc.Check]]:
        item = self.reads.pop(0) if len(self.reads) > 1 else self.reads[0]
        if isinstance(item, Exception):
            raise item
        return item

    def sleep(self, seconds: float) -> None:
        assert seconds >= 0
        self.now += seconds

    def wait(self, **kwargs: Any) -> int:
        options: dict[str, Any] = {"timeout": 540.0, "interval": 15.0, **kwargs}
        return wfc.wait(
            self.read, sleep=self.sleep, clock=lambda: self.now, say=self.lines.append, **options
        )

    @property
    def output(self) -> str:
        return "\n".join(self.lines)


def _state(head: str = "a" * 40, **checks: str | None) -> tuple[str, list[wfc.Check]]:
    """Checks by name; ``required`` names one required check and passes the others."""
    named = {REQUIRED if name == "required" else name: value for name, value in checks.items()}
    if "required" in checks:
        named.update(dict.fromkeys(OTHER_REQUIRED, "SUCCESS"))
    return head, [wfc.Check(name, value) for name, value in named.items()]


GREEN = _state(required="SUCCESS", review="SKIPPED", scan="NEUTRAL")


def test_returns_green_once_two_reads_agree() -> None:
    world = _World(GREEN)
    assert world.wait() == wfc.EXIT_GREEN
    assert world.now == 15.0
    assert "GREEN: 5 checks" in world.output


def test_a_failure_ends_the_wait_while_other_checks_still_run() -> None:
    world = _World(_state(required=None), _state(required=None, lint="FAILURE"))
    assert world.wait() == wfc.EXIT_FAILED
    assert world.now == 15.0
    assert "lint: FAILURE" in world.output
    assert f"still running: {REQUIRED}" in world.output


def test_keep_going_reports_the_failure_only_when_all_have_finished() -> None:
    running = _state(required=None, lint="FAILURE")
    done = _state(required="FAILURE", lint="FAILURE")
    world = _World(running, running, done)
    assert world.wait(keep_going=True) == wfc.EXIT_FAILED
    assert world.now == 45.0
    assert f"{REQUIRED}: FAILURE" in world.output


@pytest.mark.parametrize("conclusion", ["CANCELLED", "TIMED_OUT", "ACTION_REQUIRED", "UNKNOWN"])
def test_anything_but_a_pass_is_a_failure(conclusion: str) -> None:
    assert _World(_state(required="SUCCESS", x=conclusion)).wait() == wfc.EXIT_FAILED


def test_a_missing_required_check_is_never_green() -> None:
    world = _World(_state(tests="SUCCESS"))
    assert world.wait() == wfc.EXIT_STILL_RUNNING
    assert f"{REQUIRED} (not started)" in world.output


@pytest.mark.parametrize("missing", [REQUIRED, *OTHER_REQUIRED])
def test_every_check_the_ruleset_requires_is_waited_for(missing: str) -> None:
    head, checks = GREEN
    world = _World((head, [check for check in checks if check.name != missing]))
    assert world.wait() == wfc.EXIT_STILL_RUNNING
    assert f"{missing} (not started)" in world.output


def test_no_checks_at_all_is_never_green() -> None:
    assert _World(_state()).wait(required=()) != wfc.EXIT_FAILED
    assert _World(_state()).wait() == wfc.EXIT_STILL_RUNNING


def test_a_job_that_appears_after_the_first_finished_read_is_waited_for() -> None:
    late = _state(required="SUCCESS", mutation=None)
    done = _state(required="SUCCESS", mutation="SUCCESS")
    world = _World(_state(required="SUCCESS"), late, late, done)
    assert world.wait() == wfc.EXIT_GREEN
    assert world.now == 60.0


def test_the_wait_is_bounded_and_names_what_is_left() -> None:
    world = _World(_state(required="SUCCESS", mutation=None))
    assert world.wait(timeout=100.0) == wfc.EXIT_STILL_RUNNING
    assert world.now == 100.0
    assert "waiting for: mutation" in world.output


def test_a_moved_head_voids_the_answer() -> None:
    world = _World(_state(required=None), _state(head="b" * 40, required="SUCCESS"))
    assert world.wait() == wfc.EXIT_NO_ANSWER
    assert "head moved" in world.output


def test_a_single_gh_error_is_retried_but_a_series_is_not() -> None:
    error = subprocess.CalledProcessError(1, ["gh"], stderr="HTTP 502")
    assert _World(error, GREEN).wait() == wfc.EXIT_GREEN
    world = _World(error)
    assert world.wait() == wfc.EXIT_NO_ANSWER
    assert "HTTP 502" in world.output


def test_the_fifth_gh_error_in_a_row_ends_the_wait() -> None:
    error = subprocess.CalledProcessError(1, ["gh"], stderr="HTTP 502")
    assert _World(*[error] * 4, GREEN).wait() == wfc.EXIT_GREEN
    world = _World(*[error] * 5, GREEN)
    assert world.wait() == wfc.EXIT_NO_ANSWER
    assert world.now == 60.0


def test_a_gh_error_between_two_finished_reads_restarts_the_confirmation() -> None:
    """Green needs two finished reads in a row; one before an error does not count."""
    error = subprocess.CalledProcessError(1, ["gh"], stderr="HTTP 502")
    world = _World(GREEN, error, GREEN, GREEN)
    assert world.wait() == wfc.EXIT_GREEN
    assert world.now == 45.0


def test_parse_reads_both_kinds_and_keeps_the_newest_run() -> None:
    def run(name: str, started: str, status: str, conclusion: str) -> dict[str, str]:
        return {
            "__typename": "CheckRun",
            "workflowName": "ci",
            "name": name,
            "startedAt": started,
            "status": status,
            "conclusion": conclusion,
        }

    checks = wfc.parse_checks(
        [
            run("lint", "2026-01-01T00:05:00Z", "COMPLETED", "SUCCESS"),
            run("lint", "2026-01-01T00:00:00Z", "COMPLETED", "CANCELLED"),
            run("tests", "2026-01-01T00:00:00Z", "IN_PROGRESS", ""),
            run("odd", "2026-01-01T00:00:00Z", "COMPLETED", ""),
            {"__typename": "StatusContext", "context": "sonar", "state": "PENDING"},
            {"__typename": "StatusContext", "context": "rabbit", "state": "ERROR"},
        ]
    )
    assert {check.name: check.conclusion for check in checks} == {
        "lint": "SUCCESS",
        "tests": None,
        "odd": "UNKNOWN",
        "sonar": None,
        "rabbit": "ERROR",
    }


def _run(conclusion: str | None, started: str | None) -> dict[str, Any]:
    return {
        "__typename": "CheckRun",
        "name": "mutate",
        "workflowName": "Agent Mutation Testing",
        "status": "COMPLETED" if conclusion else "QUEUED",
        "conclusion": conclusion or "",
        "startedAt": started,
    }


@pytest.mark.parametrize("newest_first", [False, True])
@pytest.mark.parametrize(
    ("older", "newer", "expected"),
    [
        # A label event starts the workflow again and skips its jobs. That run has not
        # looked at the code, so it must not hide the one that has.
        (("FAILURE", "2026-12-27T19:53:48Z"), ("SKIPPED", "2026-12-27T20:01:28Z"), "FAILURE"),
        ((None, "2026-12-27T19:53:48Z"), ("SKIPPED", "2026-12-27T20:01:28Z"), None),
        # A real rerun does replace the older result.
        (("FAILURE", "2026-12-27T19:53:48Z"), ("SUCCESS", "2026-12-27T20:01:28Z"), "SUCCESS"),
        # Same second: the result that needs action wins, whatever the order.
        (("FAILURE", "2026-12-27T19:53:48Z"), ("SUCCESS", "2026-12-27T19:53:48Z"), "FAILURE"),
        # Queued runs may have no start time yet; they are the newest.
        (("SUCCESS", "2026-12-27T19:53:48Z"), (None, None), None),
        (("SUCCESS", "2026-12-27T19:53:48Z"), (None, "0001-01-01T00:00:00Z"), None),
    ],
)
def test_parse_picks_the_run_that_counts(
    older: tuple[str | None, str | None],
    newer: tuple[str | None, str | None],
    expected: str | None,
    newest_first: bool,
) -> None:
    rollup = [_run(*older), _run(*newer)]
    if newest_first:
        rollup.reverse()
    assert wfc.parse_checks(rollup) == [wfc.Check("mutate", expected)]


def test_the_required_checks_exist_in_the_workflows() -> None:
    workflows = Path(__file__).resolve().parents[1] / ".github" / "workflows"
    text = "\n".join(path.read_text(encoding="utf-8") for path in workflows.glob("*.yml"))
    for name in wfc.REQUIRED_CHECKS:
        assert f"name: {name}\n" in text


def test_the_default_timeout_fits_a_foreground_tool_call(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, Any] = {}

    def fake_wait(_read: Any, **kwargs: Any) -> int:
        seen.update(kwargs)
        return 0

    monkeypatch.setattr(wfc, "wait", fake_wait)
    assert wfc.main(["12"]) == 0
    assert seen["timeout"] < 600


@pytest.mark.parametrize("arguments", [["--timeout", "-1"], ["--interval", "0"]])
def test_main_rejects_a_wait_that_cannot_work(
    arguments: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(wfc, "wait", lambda *args, **kwargs: wfc.EXIT_GREEN)
    with pytest.raises(SystemExit) as error:
        wfc.main(["123", *arguments])
    assert error.value.code == 2
