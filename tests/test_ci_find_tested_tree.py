"""A push to main may skip its checks only when a pull request run passed on the same files.

A wrong answer here is silent: main would look tested although nothing ran. So every
condition on the reused run has a case that breaks only that condition, and the
workflow tests pin that "not found" and "lookup failed" both run everything.
"""

from __future__ import annotations

import copy
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

from scripts.ci import find_tested_tree
from tests.conftest import sandboxed_env

ROOT = Path(__file__).resolve().parents[1]
REPOSITORY = "owner/repo"
TREE = "a" * 40
ARTIFACT = {"name": f"ci-tested-tree-{TREE}", "workflow_run": {"id": 7}}
RUN: dict[str, Any] = {
    "id": 7,
    "path": ".github/workflows/ci.yml",
    "event": "pull_request",
    "status": "completed",
    "conclusion": "success",
    "head_repository": {"full_name": REPOSITORY},
    "head_commit": {"tree_id": TREE},
}


def _api(runs: list[dict[str, Any]], artifacts: list[dict[str, Any]] | None = None):
    if artifacts is None:
        artifacts = [{**ARTIFACT, "workflow_run": {"id": run["id"]}} for run in runs]

    def fetch(path: str) -> Any:
        if "/actions/artifacts?" in path:
            assert f"name=ci-tested-tree-{TREE}" in path
            return {"artifacts": artifacts}
        [run] = [r for r in runs if path == f"repos/{REPOSITORY}/actions/runs/{r['id']}"]
        return run

    return fetch


def _find(fetch: find_tested_tree.Fetch) -> int | None:
    return find_tested_tree.find_run(
        fetch, repository=REPOSITORY, workflow="ci.yml", prefix="ci-tested-tree", tree=TREE
    )


def test_a_passed_pull_request_run_on_the_same_tree_is_found() -> None:
    assert _find(_api([RUN])) == 7


@pytest.mark.parametrize(
    "difference",
    [
        {"path": ".github/workflows/other.yml"},
        {"event": "push"},
        {"event": "workflow_dispatch"},
        {"status": "in_progress"},
        {"conclusion": None},
        {"conclusion": "failure"},
        {"conclusion": "cancelled"},
        {"conclusion": "skipped"},
        {"head_repository": {"full_name": "fork/repo"}},
        {"head_repository": None},
        {"head_commit": {"tree_id": "b" * 40}},
    ],
    ids=str,
)
def test_a_run_that_differs_in_one_point_is_refused(difference: dict[str, Any]) -> None:
    assert _find(_api([{**copy.deepcopy(RUN), **difference}])) is None


def test_a_later_valid_run_is_found_behind_a_failed_one() -> None:
    failed = {**RUN, "id": 6, "conclusion": "failure"}
    assert _find(_api([failed, RUN])) == 7


def test_an_artifact_without_a_run_does_not_hide_a_later_valid_one() -> None:
    # The API schema allows `workflow_run` to be null; one such artifact must
    # be skipped, not abort the search (which would run everything forever).
    broken = [
        {"name": f"ci-tested-tree-{TREE}", "workflow_run": None},
        {"name": f"ci-tested-tree-{TREE}"},
    ]
    assert _find(_api([RUN], artifacts=[*broken, ARTIFACT])) == 7


def test_a_run_without_a_head_commit_is_refused_not_an_error() -> None:
    assert _find(_api([{**copy.deepcopy(RUN), "head_commit": None}])) is None


def test_no_artifact_and_a_differently_named_artifact_find_nothing() -> None:
    assert _find(_api([RUN], artifacts=[])) is None
    assert _find(_api([RUN], artifacts=[{**ARTIFACT, "name": "ci-tested-tree-"}])) is None


@pytest.mark.parametrize("tree", ["", "HEAD^{tree}", "a" * 39, f"{'a' * 40}&name=x"])
def test_something_that_is_no_tree_hash_is_refused(tree: str) -> None:
    fetch = _api([RUN])
    with pytest.raises(ValueError, match="not a tree hash"):
        find_tested_tree.find_run(
            fetch,
            repository=REPOSITORY,
            workflow="ci.yml",
            prefix="ci-tested-tree",
            tree=tree,
        )


@pytest.fixture
def output(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "output"
    monkeypatch.setenv("GITHUB_OUTPUT", str(path))
    monkeypatch.setenv("GITHUB_REPOSITORY", REPOSITORY)
    monkeypatch.setattr(find_tested_tree, "head_tree", lambda: TREE)
    return path


ARGS = ["--workflow", "ci.yml", "--prefix", "ci-tested-tree"]


def test_the_run_id_is_handed_to_the_workflow(output: Path) -> None:
    assert find_tested_tree.main(ARGS, fetch=_api([RUN])) == 0
    assert output.read_text(encoding="utf-8") == "run_id=7\n"


def _raise(error: Exception) -> find_tested_tree.Fetch:
    def fetch(path: str) -> Any:
        raise error

    return fetch


@pytest.mark.parametrize(
    "fetch",
    [
        _api([]),
        _raise(subprocess.CalledProcessError(1, "gh", stderr="HTTP 403")),
        _raise(subprocess.TimeoutExpired("gh", 30)),
        _raise(FileNotFoundError("gh")),
        lambda path: {"message": "Not Found"},
        lambda path: None,
    ],
    ids=["none", "http error", "timeout", "no gh", "unexpected answer", "null"],
)
def test_without_a_proof_the_run_id_stays_empty(
    output: Path, fetch: find_tested_tree.Fetch
) -> None:
    assert find_tested_tree.main(ARGS, fetch=fetch) == 0
    assert output.read_text(encoding="utf-8") == "run_id=\n"


# --- the workflows ---------------------------------------------------------


def _workflow(name: str) -> dict[Any, Any]:
    text = (ROOT / ".github" / "workflows" / name).read_text(encoding="utf-8")
    return yaml.safe_load(text)


def _on(workflow: dict[Any, Any]) -> dict[str, Any]:
    return workflow.get("on", workflow.get(True))


REUSERS = [
    # file, job that runs the tests, workflow and artifact prefix it looks for
    ("ci-main.yml", "ci", "ci.yml", "ci-tested-tree"),
    ("ohlcv-data-tests.yml", "data-tests", "ohlcv-data-tests.yml", "ohlcv-tested-tree"),
]


@pytest.mark.parametrize(("name", "tests", "looks_for", "prefix"), REUSERS)
def test_everything_runs_unless_a_run_was_found(
    name: str, tests: str, looks_for: str, prefix: str
) -> None:
    workflow = _workflow(name)
    reuse = workflow["jobs"]["reuse"]
    # Only a push looks for a run; the nightly run and pull requests never skip.
    assert reuse["if"] == "github.event_name == 'push'"
    assert reuse["outputs"] == {"run_id": "${{ steps.find.outputs.run_id }}"}
    [step] = [s for s in reuse["steps"] if s.get("id") == "find"]
    assert step["run"].split()[-4:] == ["--workflow", looks_for, "--prefix", prefix]

    # The lookup reads Actions runs and artifacts; grant exactly that, read-only.
    assert reuse["permissions"] == {"contents": "read", "actions": "read"}

    job = workflow["jobs"][tests]
    assert job["needs"] == "reuse"
    # Without a status function a skipped or failed `reuse` would skip the tests.
    assert "!cancelled() && needs.reuse.outputs.run_id == ''" in job["if"]

    on = _on(workflow)
    assert on["push"]["branches"] == ["main"]
    [nightly] = on["schedule"]
    assert nightly["cron"].split()[2:] == ["*", "*", "*"], "the full suite must run every day"


def test_ci_main_runs_the_same_checks_as_a_pull_request() -> None:
    assert _workflow("ci-main.yml")["jobs"]["ci"]["uses"] == "./.github/workflows/ci.yml"
    on = _on(_workflow("ci.yml"))
    assert {"pull_request", "workflow_call"} <= set(on)
    # A push trigger of its own would run everything a second time.
    assert "push" not in on


@pytest.mark.parametrize(
    ("name", "job", "prefix"),
    [
        ("ci.yml", "tests", "ci-tested-tree"),
        ("ohlcv-data-tests.yml", "data-tests", "ohlcv-tested-tree"),
    ],
)
def test_the_tree_is_recorded_only_after_the_tests(name: str, job: str, prefix: str) -> None:
    steps = _workflow(name)["jobs"][job]["steps"]
    record, upload = steps[-2:]
    assert upload["with"]["name"] == f"{prefix}-${{{{ steps.tree.outputs.hash }}}}"
    assert record["id"] == "tree"
    assert any("pytest" in step.get("run", "") for step in steps[:-2])
    for step in (record, upload):
        # These would record a tree whose tests failed.
        assert "always()" not in step.get("if", "")
        assert "failure()" not in step.get("if", "")
        assert "continue-on-error" not in step
    if name == "ci.yml":
        condition = "matrix.part == 1 && steps.fetch-slice.outputs.download_failed != 'true'"
        assert record["if"] == upload["if"] == condition


def test_the_recorded_hash_is_the_one_the_lookup_computes(tmp_path: Path) -> None:
    [record] = [
        s for s in _workflow("ci.yml")["jobs"]["tests"]["steps"] if s.get("id") == "tree"
    ]
    output = tmp_path / "output"
    script = record["run"].replace("tested-tree.txt", str(tmp_path / "tested-tree.txt"))
    subprocess.run(
        ["bash", "-e", "-c", script],
        cwd=ROOT,
        env=sandboxed_env(GITHUB_OUTPUT=str(output)),
        check=True,
        timeout=30,
    )
    assert output.read_text(encoding="utf-8") == f"hash={find_tested_tree.head_tree()}\n"


def test_the_nightly_run_requires_the_real_data_slice() -> None:
    [fetch] = [
        s for s in _workflow("ci.yml")["jobs"]["tests"]["steps"] if s.get("id") == "fetch-slice"
    ]
    skip = fetch["run"].split('"$status" -eq 3', 1)[1].split("; then", 1)[0]
    assert '!= "push"' in skip
    assert '!= "schedule"' in skip
