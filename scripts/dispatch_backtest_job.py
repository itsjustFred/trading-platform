#!/usr/bin/env python3
"""Dispatch a backtest job spec to the ``backtest-job`` GitHub Actions workflow
and download the results into the local results layout (#556).

The spec is validated locally through ``runner.job`` before anything is
dispatched — a spec that would fail on the runner fails here first, for free.
The workflow itself lives at ``.github/workflows/backtest-job.yml``; its
``spec`` input takes inline YAML/JSON or a committed path, and this script
always dispatches the spec *contents* (a ``--spec`` file is read and sent
inline), so the file does not need to be committed to the dispatched ``--ref``.

After ``gh workflow run`` the script waits for the new run, watches it to
completion and downloads the ``backtest-job-results`` artifact into
``--out`` — the same layout ``python -m runner.job run --spec ... --out DIR``
writes locally (job directories plus ``summary.json``). The default ``--out``
is ``<DATA_DIR>/backtest_jobs/<spec-name>``.

Run from the repository root::

    python -m scripts.dispatch_backtest_job --spec specs/my_job.yaml
    python -m scripts.dispatch_backtest_job --spec specs/my_job.yaml --ref main
    python -m scripts.dispatch_backtest_job --spec '{"version": 1, ...}'
"""

from __future__ import annotations

import argparse
import json
import re
import shutil
import subprocess
import sys

# --- import-origin guard ---
# `shared` must resolve to this checkout, not the installed package. The mechanism lives in
# scripts/import_origin.py; only the invocation is per script. scripts/ goes on sys.path - never
# the repo root, which would repair `import shared` and defeat the guard - so a direct run is
# refused (exit 2) instead of reading another tree's code. See
# tests/test_script_import_origin.py; run as:
#     python -m scripts.dispatch_backtest_job
import sys as _sys
import tempfile
import time
from pathlib import Path
from pathlib import Path as _path

_scripts_dir = str(_path(__file__).resolve().parent)
if _scripts_dir not in _sys.path:
    _sys.path.insert(0, _scripts_dir)
import import_origin as _guard

_guard.ensure_own_checkout("dispatch_backtest_job")
# --- end import-origin guard ---
import shared  # noqa: F401,E402
from runner.job import JobSpecError, expand_jobs  # noqa: E402
from scripts.ci import backtest_job_inputs as _inputs  # noqa: E402

WORKFLOW = "backtest-job.yml"
ARTIFACT_NAME = "backtest-job-results"
DEFAULT_REF = "main"

#: How long to wait for the dispatched run to appear in `gh run list`, and
#: how often to ask. GitHub registers a workflow_dispatch run within seconds;
#: the window only has to absorb API lag.
_RUN_APPEAR_POLLS = 60
_RUN_APPEAR_INTERVAL = 3.0

_SAFE_NAME_RE = re.compile(r"[^A-Za-z0-9_.-]+")


def _gh(args: list[str]) -> str:
    """Run ``gh <args>`` and return stdout; raises on non-zero exit."""
    completed = subprocess.run(  # NOSONAR - argv list, no shell; args are literals/validated inputs
        ["gh", *args],
        check=True,
        capture_output=True,
        text=True,
    )
    return completed.stdout


def _repo_args(repo: str) -> list[str]:
    return ["-R", repo] if repo else []


def _dispatch(spec_input: str, ref: str, repo: str) -> None:
    _gh(
        [
            "workflow",
            "run",
            WORKFLOW,
            "--ref",
            ref,
            "-f",
            f"spec={spec_input}",
            *_repo_args(repo),
        ]
    )


def _run_ids(ref: str, repo: str) -> set[int]:
    out = _gh(
        [
            "run",
            "list",
            "--workflow",
            WORKFLOW,
            "--branch",
            ref,
            "--event",
            "workflow_dispatch",
            "--limit",
            "50",
            "--json",
            "databaseId",
            *_repo_args(repo),
        ]
    )
    return {
        int(item["databaseId"])
        for item in json.loads(out or "[]")
        if isinstance(item, dict) and item.get("databaseId") is not None
    }


def _sleep(seconds: float) -> None:
    time.sleep(seconds)


def _wait_for_run(
    before_ids: set[int],
    ref: str,
    repo: str,
    *,
    polls: int = _RUN_APPEAR_POLLS,
    interval: float = _RUN_APPEAR_INTERVAL,
) -> int:
    """Poll ``gh run list`` until a run id appears that was not there before.

    Ids are taken before dispatch so a concurrent or older dispatch of the
    same workflow can never be mistaken for ours; the newest new id wins.
    """
    for _ in range(polls):
        new_ids = _run_ids(ref, repo) - before_ids
        if new_ids:
            return max(new_ids)
        _sleep(interval)
    raise TimeoutError(
        f"no new {WORKFLOW} run appeared on {ref} within "
        f"{polls * interval:.0f}s of dispatch"
    )


def _watch(run_id: int, repo: str) -> None:
    """Block until the run finishes; raises when its conclusion is not success."""
    _gh(["run", "watch", str(run_id), "--exit-status", "--interval", "30", *_repo_args(repo)])


def _find_result_root(base: Path) -> Path | None:
    """The directory inside an extracted artifact that holds ``summary.json``.

    ``upload-artifact`` may or may not keep the ``backtest-results`` top-level
    directory depending on how the path was written, so both layouts resolve.
    """
    if (base / "summary.json").is_file():
        return base
    for child in sorted(base.iterdir()):
        if child.is_dir() and (child / "summary.json").is_file():
            return child
    return None


def _download(run_id: int, out_dir: Path, repo: str) -> Path:
    with tempfile.TemporaryDirectory(prefix="backtest-job-") as tmp:
        _gh(
            [
                "run",
                "download",
                str(run_id),
                "--name",
                ARTIFACT_NAME,
                "--dir",
                tmp,
                *_repo_args(repo),
            ]
        )
        root = _find_result_root(Path(tmp))
        if root is None:
            raise JobSpecError(
                f"artifact {ARTIFACT_NAME!r} of run {run_id} contains no "
                "summary.json — the job produced no result tree"
            )
        # --out is the operator's chosen destination (default under DATA_DIR,
        # legitimately outside the checkout); artifact entry names come from
        # iterdir() and are single path components, so nothing traverses.
        out_dir.mkdir(parents=True, exist_ok=True)  # NOSONAR
        for child in root.iterdir():
            target = out_dir / child.name
            if child.is_dir():
                shutil.copytree(child, target, dirs_exist_ok=True)
            else:
                shutil.copy2(child, target)
    return out_dir


def _default_out(spec_input: str) -> Path:
    from shared import constants as _constants

    name = "inline-spec"
    candidate = Path(spec_input.strip())
    if (
        candidate.suffix.lower() in _inputs.SPEC_FILE_SUFFIXES
        and candidate.is_file()
    ):
        slug = _SAFE_NAME_RE.sub("_", candidate.stem).strip("_")
        if slug:
            name = slug
    return _constants.DATA_DIR / "backtest_jobs" / name


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m scripts.dispatch_backtest_job",
        description="Dispatch a backtest job spec to GitHub Actions and "
        "download the results (#556).",
    )
    parser.add_argument(
        "--spec",
        required=True,
        help="Job spec: path to a local spec file (its contents are "
        "dispatched) or inline YAML/JSON",
    )
    parser.add_argument(
        "--ref",
        default=DEFAULT_REF,
        help=f"Git ref to dispatch on (default: {DEFAULT_REF}); the "
        f"{WORKFLOW} workflow file must exist there",
    )
    parser.add_argument(
        "--repo",
        default="",
        help="GitHub repository (owner/name); default: the current checkout's",
    )
    parser.add_argument(
        "--out",
        type=Path,
        default=None,
        help="Local results directory (default: <DATA_DIR>/backtest_jobs/"
        "<spec-name>); receives the same layout run_job writes",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    try:
        spec, spec_path = _inputs.resolve_spec_input(args.spec)
    except JobSpecError as exc:
        print(f"error: invalid job spec: {exc}", file=sys.stderr)
        return 1
    jobs = len(expand_jobs(spec))
    print(
        f"spec ok: strategy={spec.strategy} engine={spec.engine} "
        f"source={spec.data.source} jobs={jobs}"
    )
    # spec_path is confined to the working directory by
    # backtest_job_inputs.resolve_spec_input before it is returned.
    dispatch_input = (
        spec_path.read_text(encoding="utf-8")  # NOSONAR
        if spec_path is not None
        else args.spec
    )

    out_dir = args.out if args.out is not None else _default_out(args.spec)
    try:
        before = _run_ids(args.ref, args.repo)
        _dispatch(dispatch_input, args.ref, args.repo)
        print(f"dispatched {WORKFLOW} on {args.ref}")
        run_id = _wait_for_run(before, args.ref, args.repo)
        print(f"run {run_id} started; watching")
        _watch(run_id, args.repo)
    except (subprocess.CalledProcessError, OSError) as exc:
        print(f"error: dispatch/watch failed: {exc}", file=sys.stderr)
        return 1

    try:
        _download(run_id, out_dir, args.repo)
    except (subprocess.CalledProcessError, JobSpecError, OSError) as exc:
        print(f"error: result download failed: {exc}", file=sys.stderr)
        return 1
    print(f"results downloaded to {out_dir}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
