"""Find the pull request run that already tested exactly the checked-out files.

If a branch is up to date when it is merged, the commit that lands on main has
the same git tree as the pull request CI just tested. The same goes for the last
merge of a tested batch (``scripts/agents/merge_batch.py``).
Running the same checks on the same files again tells nothing new.

A test job uploads an artifact named ``<prefix>-<tree hash>`` once its tests
passed. This script looks for that artifact and accepts the run behind it only
if the run

* belongs to the given workflow and was triggered by a pull request,
* came from a branch of this repository (a fork could name its artifact freely),
* finished with the conclusion ``success``, so every job in it passed, and
* tested a pull request head that has this very tree.

It prints the run and writes its id to ``$GITHUB_OUTPUT`` as ``run_id``. In
every other case, including any error, ``run_id`` stays empty and the caller
runs all the tests: not knowing costs time, never a check.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from collections.abc import Callable
from typing import Any

#: The JSON GitHub answers for an API path.
Fetch = Callable[[str], Any]

_TREE = re.compile(r"[0-9a-f]{40}")


def _gh(path: str) -> Any:
    result = subprocess.run(
        ["gh", "api", path], capture_output=True, text=True, timeout=30, check=True
    )
    return json.loads(result.stdout)


def head_tree() -> str:
    """The hash of all files in the checked-out commit."""
    result = subprocess.run(
        ["git", "rev-parse", "HEAD^{tree}"],
        capture_output=True,
        text=True,
        timeout=30,
        check=True,
    )
    return result.stdout.strip()


def find_run(fetch: Fetch, *, repository: str, workflow: str, prefix: str, tree: str) -> int | None:
    """The id of a passed pull request run of *workflow* on *tree*, if there is one."""
    if _TREE.fullmatch(tree) is None:
        raise ValueError(f"not a tree hash: {tree!r}")
    name = f"{prefix}-{tree}"
    listing = fetch(f"repos/{repository}/actions/artifacts?name={name}&per_page=20")
    for artifact in listing["artifacts"]:
        if artifact["name"] != name:
            continue
        # The schema allows `workflow_run` to be null; skip such an artifact
        # instead of aborting the search for a later, valid one.
        workflow_run = (artifact.get("workflow_run") or {}).get("id")
        if workflow_run is None:
            continue
        run = fetch(f"repos/{repository}/actions/runs/{int(workflow_run)}")
        if (
            run["path"] == f".github/workflows/{workflow}"
            and run["event"] == "pull_request"
            and run["status"] == "completed"
            and run["conclusion"] == "success"
            and (run["head_repository"] or {}).get("full_name") == repository
            and (run["head_commit"] or {}).get("tree_id") == tree
        ):
            return int(run["id"])
    return None


def main(argv: list[str] | None = None, *, fetch: Fetch = _gh) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--workflow", required=True, help="file name, e.g. ci.yml")
    parser.add_argument("--prefix", required=True, help="artifact name before the tree hash")
    args = parser.parse_args(argv)

    repository = os.environ["GITHUB_REPOSITORY"]
    run_id: int | None = None
    try:
        tree = head_tree()
        run_id = find_run(
            fetch, repository=repository, workflow=args.workflow, prefix=args.prefix, tree=tree
        )
    # Deliberately broad: whatever went wrong, the answer is "run the tests".
    except Exception as exc:
        message = " ".join(str(exc).split())
        print(f"::warning::Lookup failed, running everything: {type(exc).__name__}: {message}")
    else:
        if run_id is None:
            print(f"No passed {args.workflow} run has tested tree {tree}; running everything.")
        else:
            url = f"https://github.com/{repository}/actions/runs/{run_id}"
            print(f"::notice::Tree {tree} already passed {args.workflow} in {url}")
    with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
        output.write(f"run_id={run_id or ''}\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
