#!/usr/bin/env python3
"""Run a backtest grid or the strategy matrix on GitHub Actions (#651).

The cells become job specs for the ``backtest-job`` workflow, several cells per
run. Every downloaded job is verified like a single dispatch
(``scripts/dispatch_backtest_job.py::_verify_downloaded_jobs``). Then the normal
grid or matrix runner writes its usual files, taking each cell's result from the
verified jobs instead of the engine. A cell without a verified job becomes a
``failed`` row and the exit code is 1; ``--resume`` runs only those cells again.

Takes the flags of ``runner.backtest_grid`` / ``runner.backtest_matrix``. Run
from the repository root::

    python -m scripts.dispatch_backtest_grid grid --strategy strategies/a/a.py \\
        --symbols XAUUSD,EURUSD --timeframes 1h,4h --start 2020-01-01 --end 2024-12-31
    python -m scripts.dispatch_backtest_grid matrix --strategy a --strategy b \\
        --end 2024-12-31 --batch-size 5 --runner self-hosted-linux
"""

from __future__ import annotations

import argparse
import json
import secrets
import shutil
import subprocess
import sys

# --- import-origin guard ---
# `shared` must resolve to this checkout, not the installed package. The mechanism lives in
# scripts/import_origin.py; only the invocation is per script. scripts/ goes on sys.path - never
# the repo root, which would repair `import shared` and defeat the guard - so a direct run is
# refused (exit 2) instead of reading another tree's code. See
# tests/test_script_import_origin.py; run as:
#     python -m scripts.dispatch_backtest_grid
import sys as _sys
import tempfile
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from pathlib import Path as _path
from typing import Any

_scripts_dir = str(_path(__file__).resolve().parent)
if _scripts_dir not in _sys.path:
    _sys.path.insert(0, _scripts_dir)
import import_origin as _guard

_guard.ensure_own_checkout("dispatch_backtest_grid")
# --- end import-origin guard ---
import yaml  # noqa: E402

import shared  # noqa: F401,E402
from runner import backtest_grid, backtest_matrix  # noqa: E402
from runner.job import (  # noqa: E402
    JobSpec,
    JobSpecError,
    expand_jobs,
    resolve_strategy_path,
)
from runner.job_grid import load_collected_result  # noqa: E402
from scripts import dispatch_backtest_job as dispatch  # noqa: E402
from shared.atomic_io import write_text_atomically  # noqa: E402
from shared.logging import ensure_log_dir  # noqa: E402
from shared.models import BacktestResult  # noqa: E402

#: One run works through its cells one after another within the workflow's
#: 120-minute limit, so 10 leaves 12 minutes per cell.
DEFAULT_BATCH_SIZE = 10
#: Below ``--output-dir``: ``state.json`` plus one verified job tree per run.
STATE_DIR = "actions_dispatch"

_REPO_ROOT = Path(__file__).resolve().parents[1]
#: What decides a result besides the strategy's own folder: the engine, and
#: the workflow code that picks the data and rewrites the artifact.
_CODE_PATHS = (
    "runner",
    "shared",
    "risk",
    "data_tools",
    "uv.lock",
    ".github/workflows/backtest-job.yml",
    ".github/actions/fetch-ohlcv",
    "scripts/ci/backtest_job_inputs.py",
    "scripts/ci/fetch_ohlcv.py",
    "scripts/ci/sanitize_backtest_results.py",
)
_PLANNED = "planned for GitHub Actions"

_RUNNERS: dict[str, tuple[Any, Callable[..., dict[str, Any]]]] = {
    "grid": (backtest_grid, backtest_grid.run_backtest_grid),
    "matrix": (backtest_matrix, backtest_matrix.run_backtest_matrix),
}


# ─── Cells and batches ───────────────────────────────────────────────────────


def _without_root(spec: JobSpec) -> JobSpec:
    """The pin root is this machine's path; the runner has its own."""
    return spec.model_copy(update={"data": spec.data.model_copy(update={"root": ""})})


def _job_key(job: JobSpec) -> str:
    """The form ``_verify_downloaded_jobs`` compares jobs in."""
    return _without_root(job).model_dump_json(by_alias=True)


def plan_cells(run: Callable[..., dict[str, Any]], options: dict[str, Any]) -> list[JobSpec]:
    """The job spec of every cell, as the grid or matrix runner itself builds it.

    Runs the runner with a loader that only notes each spec. Nothing is
    computed, and the summary goes to a temp dir. So the dispatched cells and
    the collected cells cannot differ.
    """
    cells: list[JobSpec] = []

    def note(spec: JobSpec) -> BacktestResult:
        cells.append(_without_root(spec))
        raise JobSpecError(_PLANNED)

    with tempfile.TemporaryDirectory(prefix="tp_grid_plan_") as tmp:
        summary = run(**{**options, "output_dir": Path(tmp)}, load_result=note)
    problems = [
        f"{row.get('strategy', '')} {row.get('symbol')} {row.get('timeframe')}: "
        f"{str(row.get('error')).splitlines()[0]}".strip()
        for row in summary["runs"]
        if not str(row.get("error")).startswith(_PLANNED)
    ]
    if problems:
        raise JobSpecError(
            "these cells cannot run on Actions, nothing was dispatched:\n  "
            + "\n  ".join(problems)
        )
    return cells


def _chunks(items: list[str], size: int) -> Iterator[list[str]]:
    for start in range(0, len(items), size):
        yield items[start : start + size]


def _rectangles(
    by_symbol: dict[str, list[str]], batch_size: int, *, single_symbol: bool
) -> Iterator[tuple[list[str], list[str]]]:
    """Full symbols x timeframes products of at most ``batch_size`` cells."""
    symbols_of: dict[tuple[str, ...], list[str]] = {}
    for symbol, timeframes in by_symbol.items():
        symbols_of.setdefault(tuple(dict.fromkeys(timeframes)), []).append(symbol)
    for all_timeframes, symbols in symbols_of.items():
        for timeframes in _chunks(list(all_timeframes), batch_size):
            width = 1 if single_symbol else max(1, batch_size // len(timeframes))
            for group in _chunks(symbols, width):
                yield group, timeframes


def plan_batches(cells: list[JobSpec], batch_size: int) -> list[JobSpec]:
    """Join cells into specs of at most ``batch_size`` jobs.

    A spec is a full symbols x timeframes product with everything else shared,
    so only symbols that need the same timeframes are joined.
    """
    timeframes_of: dict[str, dict[str, list[str]]] = {}
    template: dict[str, JobSpec] = {}
    for cell in cells:
        shared_part = cell.model_dump_json(by_alias=True, exclude={"symbols", "timeframes"})
        template[shared_part] = cell
        by_symbol = timeframes_of.setdefault(shared_part, {})
        by_symbol.setdefault(cell.symbols[0], []).extend(cell.timeframes)

    batches: list[JobSpec] = []
    for shared_part, by_symbol in timeframes_of.items():
        rules = template[shared_part].rules
        # A spec refuses loss_breaker over several expanded symbols.
        single_symbol = rules is not None and rules.loss_breaker is not None
        for symbols, timeframes in _rectangles(
            by_symbol, batch_size, single_symbol=single_symbol
        ):
            update = {"symbols": symbols, "timeframes": timeframes}
            batches.append(template[shared_part].model_copy(update=update))
    return batches


# ─── Dispatched runs ─────────────────────────────────────────────────────────


class RetryLater(JobSpecError):
    """The run may still deliver: keep it and do not dispatch its cells again."""


class OtherCode(JobSpecError):
    """The run's code is not this checkout's: its jobs answer nothing here."""


@dataclass
class Batch:
    """One dispatched workflow run."""

    correlation_id: str
    spec: JobSpec
    ref: str
    repo: str
    run_id: int | None = None
    #: The commit the run checked out. Its jobs count only while the code in
    #: this checkout equals that commit's.
    commit: str | None = None
    other_code: bool = False
    #: Its tree is verified and indexed; cells it lacks need another run.
    collected: bool = False

    @property
    def payloads(self) -> set[str]:
        return {_job_key(job) for job in expand_jobs(self.spec)}


#: ``gh api`` fills these placeholders in from the checkout.
_THIS_REPO = "{owner}/{repo}"


def _run_info(run_id: int, repo: str) -> dict[str, str]:
    args = ["run", "view", str(run_id), "--json", "status,conclusion,headSha"]
    return json.loads(dispatch._gh([*args, *dispatch._repo_args(repo)]))


def _artifact_expired(run_id: int, repo: str) -> bool:
    path = f"repos/{repo or _THIS_REPO}/actions/runs/{run_id}/artifacts"
    return any(
        artifact["name"] == dispatch.ARTIFACT_NAME and artifact["expired"]
        for artifact in json.loads(dispatch._gh(["api", path]))["artifacts"]
    )


@dataclass
class Dispatch:
    """The dispatched runs of one output directory and their verified jobs."""

    directory: Path
    ref: str
    repo: str
    runner: str | None
    batches: list[Batch] = field(default_factory=list)
    #: ``_job_key`` -> verified job directory and the run it came from.
    jobs: dict[str, tuple[Path, Batch]] = field(default_factory=dict)
    #: (strategy, symbol, timeframe) -> error the run reported.
    errors: dict[tuple[str, str, str], str] = field(default_factory=dict)

    @property
    def state_path(self) -> Path:
        return self.directory / "state.json"

    def load(self) -> None:
        payload = json.loads(self.state_path.read_text(encoding="utf-8"))
        self.batches = [
            Batch(**{**item, "spec": JobSpec.model_validate(item["spec"])})
            for item in payload["runs"]
        ]

    def save(self) -> None:
        runs = [
            {
                "correlation_id": batch.correlation_id,
                "ref": batch.ref,
                "repo": batch.repo,
                "run_id": batch.run_id,
                "commit": batch.commit,
                "spec": batch.spec.model_dump(mode="json", by_alias=True),
            }
            for batch in self.batches
        ]
        self.directory.mkdir(parents=True, exist_ok=True)
        write_text_atomically(self.state_path, json.dumps({"runs": runs}, indent=2) + "\n")

    def missing(self, cells: list[JobSpec]) -> list[JobSpec]:
        return [cell for cell in cells if _job_key(cell) not in self.jobs]

    def undispatched(self, cells: list[JobSpec]) -> list[JobSpec]:
        """The missing cells that no pending run will deliver."""
        pending: set[str] = set()
        for batch in self.batches:
            if not batch.collected and not batch.other_code:
                pending |= batch.payloads
        return [c for c in self.missing(cells) if _job_key(c) not in pending]

    def _drop(self, batch: Batch) -> None:
        """Forget a run that can never deliver, so its cells run again."""
        self.batches.remove(batch)
        self.save()

    def start(self, spec: JobSpec) -> None:
        batch = Batch(secrets.token_hex(8), spec, self.ref, self.repo)
        # Saved first: a kill between dispatch and lookup must not lose the run.
        self.batches.append(batch)
        self.save()
        try:
            dispatch._dispatch(
                # YAML, not JSON: the workflow parses YAML, which reads the
                # JSON number 1e-05 as text.
                yaml.safe_dump(spec.model_dump(mode="json", by_alias=True), sort_keys=False),
                ref=self.ref,
                repo=self.repo,
                correlation_id=batch.correlation_id,
                runner=self.runner,
            )
        except (subprocess.CalledProcessError, OSError):
            self._drop(batch)
            raise
        batch.run_id = dispatch._wait_for_run(batch.correlation_id, self.ref, self.repo)
        self.save()
        print(f"run {batch.run_id}: {len(expand_jobs(spec))} cells")

    def collect(self, cells: list[JobSpec]) -> None:
        """Wait for, download and verify every run that still owes a cell."""
        for batch in tuple(self.batches):  # a copy: _drop removes entries
            missing = {_job_key(cell) for cell in self.missing(cells)}
            if batch.collected or not missing & batch.payloads:
                continue
            try:
                self._index(self._verified_tree(batch), batch)
                batch.collected = True
            except OtherCode as exc:
                # Kept in the state: its jobs count again on that code.
                batch.other_code = True
                print(f"run {batch.run_id} is not reused: {exc}", file=sys.stderr)
            except (subprocess.CalledProcessError, OSError, JobSpecError) as exc:
                print(f"error: run {batch.run_id}: {exc}", file=sys.stderr)

    def _verified_tree(self, batch: Batch) -> Path:
        tree = self.directory / batch.correlation_id
        if tree.is_dir() and batch.commit is not None:
            _require_same_code(batch.commit, [batch.spec])
            try:
                dispatch._verify_downloaded_jobs(tree, batch.spec)
                return tree
            except JobSpecError:
                shutil.rmtree(tree)  # a copy cut short; download it again
        if batch.run_id is None:
            try:
                batch.run_id = dispatch._wait_for_run(
                    batch.correlation_id, batch.ref, batch.repo, polls=1
                )
            except TimeoutError:
                self._drop(batch)
                raise
            self.save()
        try:
            dispatch._watch(batch.run_id, batch.repo)
        except subprocess.CalledProcessError:
            pass  # a failed run or a gh error; the run's own state decides
        info = _run_info(batch.run_id, batch.repo)
        if info["status"] != "completed":
            raise RetryLater("still running; use --resume later")
        batch.commit = info["headSha"]
        self.save()
        _require_same_code(info["headSha"], [batch.spec])
        try:
            dispatch._download(batch.run_id, tree, batch.repo, batch.spec)
        except JobSpecError:
            self._drop(batch)
            raise
        except subprocess.CalledProcessError as exc:
            if info["conclusion"] != "success":
                self._drop(batch)
            elif _artifact_expired(batch.run_id, batch.repo):
                self._drop(batch)
                raise JobSpecError("the artifact has expired, its cells must run again") from exc
            raise  # a successful run has an artifact, so the download can be retried
        return tree

    def _index(self, tree: Path, batch: Batch) -> None:
        for job_json in tree.glob("*/job.json"):
            job = JobSpec.model_validate_json(job_json.read_text(encoding="utf-8"))
            self.jobs[_job_key(job)] = (job_json.parent, batch)
        summary = json.loads((tree / dispatch.SUMMARY_JSON).read_text(encoding="utf-8"))
        for entry in summary.get("failed_jobs") or []:
            key = (entry["strategy"], entry["symbol"], entry["timeframe"])
            self.errors[key] = str(entry["error"])

    def load_result(self, data_dir: str, spec: JobSpec) -> BacktestResult:
        found = self.jobs.get(_job_key(spec))
        if found is None:
            key = (spec.strategy, spec.symbols[0], spec.timeframes[0])
            raise JobSpecError(
                "no verified Actions job for this cell: "
                + self.errors.get(key, "its run did not finish it")
            )
        job_dir, batch = found
        # Again, because the runs can take hours and the files may have changed.
        _require_same_code(str(batch.commit), [spec])
        return load_collected_result(
            job_dir,
            data_root=data_dir,
            origin={"run_id": batch.run_id, "commit": batch.commit},
        )


# ─── Same code on the ref ────────────────────────────────────────────────────


def _code_diff_status(sha: str, paths: list[str]) -> int:
    """0 when ``paths`` equal ``sha`` in the working tree, 1 if not, else unknown."""

    def git(*args: str) -> subprocess.CompletedProcess[bytes]:
        return subprocess.run(  # NOSONAR - argv list, no shell
            ["git", *args, "--", *paths], cwd=_REPO_ROOT, check=False, capture_output=True
        )

    status = git("diff", "--quiet", sha).returncode
    if status != 0:
        return status
    # git diff does not see untracked files.
    untracked = git("ls-files", "--others", "--exclude-standard")
    return untracked.returncode or int(bool(untracked.stdout))


def _require_same_code(sha: str, specs: list[JobSpec]) -> None:
    """Refuse a commit whose engine or strategy code is not this checkout's.

    The collected cells carry this checkout's strategy hash and accounting
    version, so they must come from the same code.
    """
    folders = {
        str(resolve_strategy_path(spec.strategy).resolve().parent.relative_to(_REPO_ROOT))
        for spec in specs
    }
    status = _code_diff_status(sha, [*_CODE_PATHS, *sorted(folders)])
    if status == 1:
        raise OtherCode(
            f"engine, strategy or workflow code at {sha[:9]} differs from this checkout; "
            "push your branch and pass it as --ref, or check out that commit with git"
        )
    if status != 0:
        raise RetryLater(f"commit {sha[:9]} is not known locally; run git fetch first")


def _ref_sha(ref: str, repo: str) -> str:
    return dispatch._gh(["api", f"repos/{repo or _THIS_REPO}/commits/{ref}", "--jq", ".sha"]).strip()


# ─── CLI ─────────────────────────────────────────────────────────────────────


def _parse_args(argv: list[str]) -> tuple[argparse.Namespace, dict[str, Any]]:
    parser = argparse.ArgumentParser(
        prog="python -m scripts.dispatch_backtest_grid",
        description="Run a backtest grid or matrix on GitHub Actions (#651). "
        "All flags of the local runner apply too; --resume runs only the "
        "cells that have no verified job yet.",
    )
    parser.add_argument("kind", choices=sorted(_RUNNERS))
    parser.add_argument("--batch-size", type=int, default=DEFAULT_BATCH_SIZE,
                        help="Most cells per workflow run (default: %(default)s)")
    parser.add_argument("--ref", default=dispatch.DEFAULT_REF, help="Git ref to run on")
    parser.add_argument("--repo", default="", help="owner/name; default: this checkout's")
    parser.add_argument("--runner", default=None, help="Runner label for these runs")
    parser.add_argument("--dry-run", action="store_true", help="Only print the batches")
    own, rest = parser.parse_known_args(argv)
    module, _run = _RUNNERS[own.kind]
    options = module.run_options(module.build_parser().parse_args(rest))
    own.resume = options.pop("skip_existing")
    return own, options


def _run_dispatch(args: argparse.Namespace, options: dict[str, Any]) -> int:
    if args.batch_size < 1:
        raise JobSpecError("--batch-size must be at least 1")
    if args.runner is not None:
        dispatch._check_runner_label(args.runner)
    if options["use_subprocess"]:
        raise JobSpecError("--subprocess is a local mode")
    _module, run = _RUNNERS[args.kind]
    state = Dispatch(options["output_dir"] / STATE_DIR, args.ref, args.repo, args.runner)
    if state.state_path.exists() and not args.resume and not args.dry_run:
        raise JobSpecError(
            f"{state.directory} holds an earlier dispatch; continue it with --resume "
            "or choose another --output-dir"
        )

    cells = plan_cells(run, options)
    if args.dry_run:
        batches = plan_batches(cells, args.batch_size)
        print(f"{len(cells)} cells in {len(batches)} runs")
        for spec in batches:
            print(f"  {spec.strategy}: {','.join(spec.symbols)} x {','.join(spec.timeframes)}")
        return 0

    if state.state_path.exists():
        state.load()
        state.collect(cells)
    todo = state.undispatched(cells)
    batches = plan_batches(todo, args.batch_size)
    if batches:
        _require_same_code(_ref_sha(args.ref, args.repo), batches)
        print(f"dispatching {len(todo)} of {len(cells)} cells in {len(batches)} runs")
        for spec in batches:
            try:
                state.start(spec)
            except (subprocess.CalledProcessError, OSError) as exc:
                # The runs already started are still collected below.
                print(f"error: dispatch failed: {exc}", file=sys.stderr)
                break
        state.collect(cells)

    summary = run(
        **options, load_result=lambda spec: state.load_result(options["data_dir"], spec)
    )
    return _report(summary["runs"], options["output_dir"])


def _report(rows: list[dict[str, Any]], output_dir: Path) -> int:
    def names(selected: list[dict[str, Any]]) -> str:
        return ", ".join(f"{row.get('symbol')}/{row.get('timeframe')}" for row in selected)

    withheld = [row for row in rows if row.get("daily_returns_withheld")]
    if withheld:
        print(
            "warning: the public artifact has no daily series for 1d/1w cells, so "
            f"daily outputs leave them out: {names(withheld)}",
            file=sys.stderr,
        )
    failed = [row for row in rows if row.get("status") != "ok"]
    for row in failed:
        print(f"failed: {names([row])}: {str(row.get('error')).splitlines()[0]}",
              file=sys.stderr)
    print(f"{len(rows) - len(failed)} of {len(rows)} cells collected in {output_dir}")
    if failed:
        print(
            "error: incomplete. Run the same command with --resume; a job that "
            "fails stops the rest of its run, so --batch-size 1 isolates it",
            file=sys.stderr,
        )
        return 1
    return 0


def main(argv: list[str] | None = None) -> int:
    args, options = _parse_args(sys.argv[1:] if argv is None else argv)
    ensure_log_dir()
    try:
        return _run_dispatch(args, options)
    except (ValueError, OSError, subprocess.CalledProcessError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
