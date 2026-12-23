#!/usr/bin/env python3
"""Dispatch a backtest job spec to the ``backtest-job`` GitHub Actions workflow
and download the results into the local results layout (#556).

The spec is validated locally through ``runner.job`` before anything is
dispatched — a spec that would fail on the runner fails here first, for free.
The workflow itself lives at ``.github/workflows/backtest-job.yml``; its
``spec`` input takes inline YAML/JSON or a committed path, and this script
always dispatches the spec *contents* (a ``--spec`` file is read and sent
inline), so the file does not need to be committed to the dispatched ``--ref``.

After ``gh workflow run`` the script waits for the run carrying its
correlation id (a random token passed as the ``correlation_id`` input and
stamped into the workflow's ``run-name``), watches it to completion and
downloads the ``backtest-job-results`` artifact into ``--out`` — the same
layout ``python -m runner.job run --spec ... --out DIR`` writes locally
(job directories plus ``summary.json``). Every downloaded result
directory must carry the full ``run_job`` output set — a directory a
killed run was still writing is refused, and then nothing is kept — and
every ``job.json`` is verified against the dispatched spec BEFORE
anything is copied into ``--out``; unless ``summary.json`` reports a
failed run, every job the spec expands to must be present. A non-empty
``--out`` is refused up front so stale job directories can never merge
with a fresh download. A failed run still uploads the jobs that finished
before the failure, so the script downloads them, prints the
``failed_jobs`` summary and exits non-zero. Each job directory is also
cross-checked against its ``summary.json`` entry (strategy/symbol/timeframe
vs ``job.json``, ``stats`` vs ``stats.json``, ``trade_count`` vs the
``trades.parquet`` row count) and a mismatch is refused (#671). The default ``--out`` is
``<DATA_DIR>/backtest_jobs/<spec-name>``.

Run from the repository root::

    python -m scripts.dispatch_backtest_job --spec specs/my_job.yaml
    python -m scripts.dispatch_backtest_job --spec specs/my_job.yaml --ref main
    python -m scripts.dispatch_backtest_job --spec '{"version": 1, ...}'
    python -m scripts.dispatch_backtest_job --spec specs/my_job.yaml \
        --runner self-hosted-linux
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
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
import pyarrow as pa  # noqa: E402
import pyarrow.parquet as pq  # noqa: E402

import shared  # noqa: F401,E402
from runner.job import (  # noqa: E402
    JobSpec,
    JobSpecError,
    expand_jobs,
    resolve_strategy_path,
)
from scripts.ci import backtest_job_inputs as _inputs  # noqa: E402

WORKFLOW = "backtest-job.yml"
ARTIFACT_NAME = "backtest-job-results"
SUMMARY_JSON = "summary.json"
DEFAULT_REF = "main"
#: The workflow's ``run-name`` starts with this; the dispatcher matches the
#: correlation id as the field right after it (``backtest-job [<id>] on ...``).
RUN_NAME_PREFIX = "backtest-job"

#: How long to wait for the dispatched run to appear in `gh run list`, and
#: how often to ask. GitHub registers a workflow_dispatch run within seconds;
#: the window only has to absorb API lag.
_RUN_APPEAR_POLLS = 60
_RUN_APPEAR_INTERVAL = 3.0

_SAFE_NAME_RE = re.compile(r"[^A-Za-z0-9_.-]+")

#: A GitHub runner label: non-empty, no whitespace, a sane charset.
#: Validated here because the value is forwarded verbatim as a workflow
#: input — anything else is a typo or an injection attempt.
_RUNNER_LABEL_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")

#: The four files ``run_job`` writes into each job directory. Verification
#: requires exactly this SET of names — the write order carries no weight
#: here. (Today ``run_job`` writes ``trades.parquet``/``stats.json`` first
#: and ``result.json`` before ``job.json``, so a run killed mid-write
#: leaves a partial directory — and a directory carrying only the two
#: markers but no data outputs is just as incomplete (#604). A later
#: change of that order invalidates only this rationale, not the check.)
_JOB_JSON_NAME = "job.json"
_RESULT_JSON_NAME = "result.json"
_JOB_OUTPUT_NAMES = (
    _JOB_JSON_NAME,
    _RESULT_JSON_NAME,
    "stats.json",
    "trades.parquet",
)
#: The ``run_status`` values ``runner.job::_summary_payload`` writes. Any
#: other spelling (or none) is refused rather than read as success.
_FAILED_RUN_STATUS = "failed"
_RUN_STATUSES = frozenset({"completed", _FAILED_RUN_STATUS})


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


def _check_runner_label(runner: str) -> None:
    """Refuse a value that is not a plain runner label.

    The rejected value is unvalidated operator input and the message can end
    up in CI logs and terminal scrollback, so it reports the shape, never the
    value (a pasted secret must not be echoed). The regex requires at least
    one character, so it also refuses the empty string.
    """
    if not _RUNNER_LABEL_RE.fullmatch(runner):
        # Never interpolate the value into this message, not even with !r:
        # it reaches stderr and archived CI logs verbatim.
        raise JobSpecError(
            f"invalid --runner value ({len(runner)} chars): expected a runner "
            "label (letters, digits, '.', '_' or '-', no whitespace)"
        )


def _dispatch(
    spec_input: str,
    *,
    ref: str,
    repo: str,
    correlation_id: str,
    runner: str | None,
) -> None:
    args = [
        "workflow",
        "run",
        WORKFLOW,
        "--ref",
        ref,
        "-f",
        f"spec={spec_input}",
        "-f",
        f"correlation_id={correlation_id}",
    ]
    # The runner input is only sent when the operator asked for an
    # override — an absent input lets the workflow fall back to
    # vars.BACKTEST_RUNNER || 'ubuntu-latest'. `None` is that "unset"
    # sentinel; "" is a (rejected) value, so argparse must keep
    # `default=None` and a wrapper must pass None, never "".
    if runner is not None:
        _check_runner_label(runner)
        args += ["-f", f"runner={runner}"]
    _gh([*args, *_repo_args(repo)])


def _run_titles(ref: str, repo: str) -> dict[int, str]:
    """``{run_id: displayTitle}`` for recent ``workflow_dispatch`` runs."""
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
            "databaseId,displayTitle",
            *_repo_args(repo),
        ]
    )
    return {
        int(item["databaseId"]): str(item.get("displayTitle") or "")
        for item in json.loads(out or "[]")
        if isinstance(item, dict) and item.get("databaseId") is not None
    }


def _sleep(seconds: float) -> None:
    time.sleep(seconds)


def _wait_for_run(
    correlation_id: str,
    ref: str,
    repo: str,
    *,
    polls: int = _RUN_APPEAR_POLLS,
    interval: float = _RUN_APPEAR_INTERVAL,
) -> int:
    """Poll ``gh run list`` until the run stamped with ``correlation_id`` appears.

    The workflow's ``run-name`` is ``backtest-job [<id>] on <label>``, so the
    match is on the id as the leading bracketed field — never "the newest run
    that was not there before", which a concurrent dispatch of the same
    workflow would win, and never a substring anywhere in the title: the
    label is operator input (a UI dispatch skips the label check) and could
    otherwise spell an id of its own.
    """
    marker = f"{RUN_NAME_PREFIX} [{correlation_id}]"
    for _ in range(polls):
        for run_id, title in _run_titles(ref, repo).items():
            if title.startswith(marker):
                return run_id
        _sleep(interval)
    raise TimeoutError(
        f"no {WORKFLOW} run carrying correlation id {correlation_id!r} "
        f"appeared on {ref} within {polls * interval:.0f}s of dispatch"
    )


def _watch(run_id: int, repo: str) -> None:
    """Block until the run finishes; raises when its conclusion is not success."""
    _gh(["run", "watch", str(run_id), "--exit-status", "--interval", "30", *_repo_args(repo)])


def _find_result_root(base: Path) -> Path | None:
    """The directory inside an extracted artifact that holds ``summary.json``.

    ``upload-artifact`` may or may not keep the ``backtest-results`` top-level
    directory depending on how the path was written, so both layouts resolve.
    """
    if (base / SUMMARY_JSON).is_file():
        return base
    for child in sorted(base.iterdir()):
        if child.is_dir() and (child / SUMMARY_JSON).is_file():
            return child
    return None


def _download(run_id: int, out_dir: Path, repo: str, spec: JobSpec) -> Path:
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
                f"{SUMMARY_JSON} — the job produced no result tree"
            )
        # Verify inside the temp dir BEFORE anything lands in --out: a
        # job.json that is not one of ours means the artifact may belong
        # to another run, and the operator's directory must stay untouched.
        _verify_downloaded_jobs(root, spec)
        # --out is guaranteed empty (or absent) by the check in main, and
        # artifact entry names come from iterdir() as single path
        # components, so nothing traverses.
        out_dir.mkdir(parents=True, exist_ok=True)  # NOSONAR
        for child in root.iterdir():
            target = out_dir / child.name
            if child.is_dir():
                shutil.copytree(child, target)
            else:
                shutil.copy2(child, target)
    return out_dir


def _result_dirs_in(root: Path) -> set[Path]:
    """Return the result directories of a downloaded artifact.

    The artifact is an allowlist, not a glob: ``summary.json`` at the root
    and the ``run_job`` output names one level down, nothing else. A temp
    file a killed write left behind, a nested or foreign file would
    otherwise be copied into ``--out`` unverified (#604). Every
    top-level directory is a result directory; anything deeper is refused.
    """
    result_dirs: set[Path] = set()
    for path in sorted(root.rglob("*")):
        relative = path.relative_to(root)
        if path.is_dir():
            if len(relative.parts) == 1:
                result_dirs.add(path)
                continue
        elif relative.parts == (SUMMARY_JSON,) or (
            len(relative.parts) == 2 and relative.name in _JOB_OUTPUT_NAMES
        ):
            continue
        raise JobSpecError(
            f"downloaded artifact holds an unexpected file {relative} — "
            "refusing to keep an unverified partial or foreign tree"
        )
    return result_dirs


def _verify_downloaded_jobs(root: Path, spec: JobSpec) -> None:
    """Fail loudly on a partial or foreign downloaded result tree.

    The correlation id already ties the artifact to this dispatch, but the
    check is cheap insurance against a mislabeled or hand-copied result
    tree: the artifact is an allowlist (``summary.json`` at the root and
    the ``run_job`` output names one level down — anything else is
    refused), every result directory must carry the full ``run_job``
    output set (a run killed mid-write leaves partial directories —
    #604), the set of result directories must match the ``summary.json``
    jobs index, and every ``job.json`` must re-validate to a job
    ``expand_jobs(spec)`` produces. Unless ``summary.json`` reports a
    failed run, the artifact must hold every job ``expand_jobs(spec)``
    produces, not just a self-consistent subset.
    Both sides are compared as canonical ``model_dump_json`` payloads, the
    same serialization ``run_job`` writes. Runs on the extracted artifact
    inside the temp dir, before anything is copied into ``--out``.
    """
    expected = {
        job.model_dump_json(by_alias=True) for job in expand_jobs(spec)
    }
    # Every result directory must carry the full run_job output set — a
    # partial tree killed before either marker was written is just as
    # unverified as one killed between them (#604).
    result_dirs = _result_dirs_in(root)
    found_jobs = {
        _verified_job_dir(root, directory, expected)
        for directory in sorted(result_dirs)
    }
    # Every directory the run reported in summary.json must have arrived,
    # and nothing else may be present: a truncated upload that dropped a
    # whole result directory would otherwise pass as a complete result
    # set. summary.json is written atomically by run_jobs, so its jobs
    # index is authoritative for both completed and failed runs.
    summary = _read_summary(root)
    summary_dirs = _summary_job_dirs(summary)
    found_dirs = {directory.name for directory in result_dirs}
    if found_dirs != summary_dirs:
        raise JobSpecError(
            f"downloaded result directories {sorted(found_dirs)} do not "
            f"match the {SUMMARY_JSON} jobs index {sorted(summary_dirs)} "
            "— refusing to keep an incomplete or foreign result tree"
        )
    # Names alone prove nothing about content: cross-check every directory
    # against its own summary entry (#671).
    entries = _summary_entries_by_directory(summary)
    for directory in sorted(result_dirs):
        _verify_job_contents(directory, entries[directory.name])
    # A self-consistent artifact can still be a subset of the dispatched
    # spec: the run at --ref may expand or deduplicate it differently.
    # run_jobs is fail-fast, so only a run that reports "failed" may hold
    # fewer jobs than expand_jobs(spec); any other run_status must hold
    # every one of them before the dispatch exits 0.
    run_status = (
        summary.get("run_status") if isinstance(summary, dict) else None
    )
    if run_status not in _RUN_STATUSES:
        raise JobSpecError(
            f"downloaded {SUMMARY_JSON} reports run_status {run_status!r}, "
            f"not one of {sorted(_RUN_STATUSES)} — refusing to read an "
            "unknown run outcome as success"
        )
    if run_status != _FAILED_RUN_STATUS and found_jobs != expected:
        raise JobSpecError(
            f"downloaded artifact holds {len(found_jobs)} of "
            f"{len(expected)} jobs the dispatched spec expands to, but "
            f"{SUMMARY_JSON} reports run_status {run_status!r} — refusing "
            "to keep a result set that does not cover the spec"
        )


def _verified_job_dir(
    root: Path, directory: Path, expected: set[str]
) -> str:
    """Validate one downloaded result directory; return its canonical job.

    The directory must carry the full ``run_job`` output set (a partial
    tree killed before either marker was written is just as unverified as
    one killed between them — #604), its ``job.json`` must re-validate to
    a job ``expand_jobs(spec)`` produces (compared as the canonical
    ``model_dump_json`` payload ``run_job`` writes), and its
    ``result.json`` must be a JSON object.
    """
    missing = [
        name for name in _JOB_OUTPUT_NAMES if not (directory / name).is_file()
    ]
    if missing:
        raise JobSpecError(
            f"downloaded result directory {directory.relative_to(root)} "
            f"has no {' or '.join(missing)} — refusing to keep "
            "an unverified partial tree"
        )
    job_json = directory / _JOB_JSON_NAME
    try:
        payload = json.loads(job_json.read_text(encoding="utf-8"))
        canonical = JobSpec.model_validate(payload).model_dump_json(
            by_alias=True
        )
    except (OSError, ValueError) as exc:
        raise JobSpecError(
            f"downloaded {job_json} is not a valid job spec: {exc}"
        ) from exc
    if canonical not in expected:
        raise JobSpecError(
            f"downloaded {job_json} does not match the dispatched spec "
            "(strategy/symbol/timeframe/params differ) — refusing to "
            "keep results that may belong to another run"
        )
    result_json = directory / _RESULT_JSON_NAME
    try:
        result_payload = json.loads(result_json.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise JobSpecError(
            f"downloaded {result_json.relative_to(root)} is not valid "
            f"JSON: {exc}"
        ) from exc
    if not isinstance(result_payload, dict):
        raise JobSpecError(
            f"downloaded {result_json.relative_to(root)} is not a JSON "
            "object — refusing to keep an unverified result"
        )
    return canonical


def _summary_entries_by_directory(payload: object) -> dict[str, dict]:
    """``summary.json`` ``jobs[]`` entries keyed by their ``directory``.

    ``_summary_job_dirs`` has already proven every entry is a dict with a
    directory name; a directory listed twice is refused here — one result
    directory cannot satisfy two entries.
    """
    jobs = payload.get("jobs") if isinstance(payload, dict) else None
    entries: dict[str, dict] = {}
    for entry in jobs or []:
        name = entry["directory"]
        if name in entries:
            raise JobSpecError(
                f"downloaded {SUMMARY_JSON} lists directory {name!r} more "
                "than once — refusing to keep an ambiguous result tree"
            )
        entries[name] = entry
    return entries


def _canonical_json(value: object) -> str:
    """Order-independent JSON text; compares NaN/inf by spelling, not ``==``."""
    return json.dumps(value, sort_keys=True)


def _verify_job_contents(directory: Path, entry: dict) -> None:
    """Cross-check one result directory against its ``summary.json`` entry.

    The directory's ``job.json`` must agree with the entry's
    ``strategy``/``symbol``/``timeframe``, its ``stats.json`` must equal the
    entry's ``stats`` and its ``trades.parquet`` must hold exactly
    ``trade_count`` rows (#671). Every failure names the directory and the
    field; a missing or mistyped field is a failure too, never a skip.

    Whole-dict equality on ``stats`` is sound because
    ``scripts/ci/sanitize_backtest_results.py`` filters BOTH copies through
    the same ``_sanitize_stats`` — ``stats.json`` with the timeframe from the
    sibling ``job.json``, the entry with its own ``timeframe`` — so they keep
    identical key sets exactly when the two timeframes agree, which the
    identity check above it has just proven.
    """
    name = directory.name
    job = JobSpec.model_validate_json(
        (directory / _JOB_JSON_NAME).read_text(encoding="utf-8")
    )
    expected_identity = {
        "strategy": job.strategy,
        "symbol": job.symbols[0],
        "timeframe": job.timeframes[0],
    }
    for field, expected in expected_identity.items():
        if entry.get(field) != expected:
            raise JobSpecError(
                f"downloaded {SUMMARY_JSON} entry for {name!r} has {field} "
                f"{entry.get(field)!r} but its {_JOB_JSON_NAME} says "
                f"{expected!r} — refusing to keep a tree that disagrees "
                "with its own index"
            )

    summary_stats = entry.get("stats")
    try:
        stats_json = json.loads(
            (directory / "stats.json").read_text(encoding="utf-8")
        )
    except (OSError, ValueError) as exc:
        raise JobSpecError(
            f"downloaded {name}/stats.json is not valid JSON: {exc}"
        ) from exc
    if not isinstance(summary_stats, dict) or not isinstance(stats_json, dict):
        raise JobSpecError(
            f"downloaded {SUMMARY_JSON} entry for {name!r} and "
            f"{name}/stats.json must both hold a stats object — refusing "
            "to keep stats that cannot be cross-checked"
        )
    if _canonical_json(summary_stats) != _canonical_json(stats_json):
        differing = sorted(
            key
            for key in summary_stats.keys() | stats_json.keys()
            if key not in summary_stats
            or key not in stats_json
            or _canonical_json(summary_stats[key])
            != _canonical_json(stats_json[key])
        )
        raise JobSpecError(
            f"downloaded {SUMMARY_JSON} entry for {name!r} has stats that "
            f"differ from {name}/stats.json (keys: {differing}) — refusing "
            "to keep results that contradict their own index"
        )

    trade_count = entry.get("trade_count")
    if (
        not isinstance(trade_count, int)
        or isinstance(trade_count, bool)
        or trade_count < 0
    ):
        raise JobSpecError(
            f"downloaded {SUMMARY_JSON} entry for {name!r} has trade_count "
            f"{trade_count!r}, not a non-negative integer"
        )
    try:
        # Read in full, not just the footer's row count: a damaged data page
        # under an intact footer must be refused too (#707 verify).
        rows = pq.read_table(directory / "trades.parquet").num_rows
    except (OSError, ValueError, pa.ArrowException) as exc:
        raise JobSpecError(
            f"downloaded {name}/trades.parquet is not a readable parquet "
            f"file: {exc}"
        ) from exc
    if rows != trade_count:
        raise JobSpecError(
            f"downloaded {SUMMARY_JSON} entry for {name!r} has trade_count "
            f"{trade_count} but {name}/trades.parquet holds {rows} rows — "
            "refusing to keep a truncated or mismatched trades file"
        )
    _verify_result_json(directory, stats_json, trade_count)


def _verify_result_json(directory: Path, stats: dict, trade_count: int) -> None:
    """``result.json`` must repeat the verified stats and number of trades.

    ``runner/job_grid.py::load_collected_result`` publishes a grid cell from it.
    """
    name = f"{directory.name}/{_RESULT_JSON_NAME}"
    payload = json.loads((directory / _RESULT_JSON_NAME).read_text(encoding="utf-8"))
    # BacktestResult.to_dict leaves empty stats out.
    if _canonical_json(payload.get("stats", {})) != _canonical_json(stats):
        raise JobSpecError(
            f"downloaded {name} has stats that differ from stats.json — "
            "refusing to keep results that contradict each other"
        )
    trades = payload.get("trades")
    if not isinstance(trades, list) or len(trades) != trade_count:
        raise JobSpecError(
            f"downloaded {name} does not hold the {trade_count} trades of "
            "trades.parquet — refusing to keep results that contradict each other"
        )


def _read_summary(root: Path) -> object:
    """The parsed ``summary.json`` of a downloaded artifact."""
    try:
        return json.loads((root / SUMMARY_JSON).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise JobSpecError(
            f"downloaded {SUMMARY_JSON} is not valid JSON: {exc}"
        ) from exc


def _summary_job_dirs(payload: object) -> set[str]:
    """The job directory names ``summary.json`` reports for this artifact."""
    jobs = payload.get("jobs") if isinstance(payload, dict) else None
    if not isinstance(jobs, list):
        raise JobSpecError(
            f"downloaded {SUMMARY_JSON} has no jobs list — refusing to "
            "keep a result tree whose completeness cannot be verified"
        )
    directories: set[str] = set()
    for entry in jobs:
        name = entry.get("directory") if isinstance(entry, dict) else None
        if not isinstance(name, str) or not name:
            raise JobSpecError(
                f"downloaded {SUMMARY_JSON} has a jobs entry without a "
                "directory name — refusing to keep an unverifiable result "
                "tree"
            )
        directories.add(name)
    return directories


def _report_failed_jobs(out_dir: Path) -> None:
    """Print the ``failed_jobs`` entries of a downloaded ``summary.json``."""
    try:
        payload = json.loads(
            (out_dir / SUMMARY_JSON).read_text(encoding="utf-8")
        )
    except (OSError, json.JSONDecodeError):
        return
    for entry in payload.get("failed_jobs") or []:
        print(
            f"failed job: {entry.get('strategy')} {entry.get('symbol')} "
            f"{entry.get('timeframe')}: {entry.get('error')}",
            file=sys.stderr,
        )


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
    else:
        # Inline specs have no filename to derive a directory from; hash the
        # content so two different inline dispatches never share --out.
        digest = hashlib.sha256(spec_input.strip().encode()).hexdigest()[:8]
        name = f"inline-spec-{digest}"
    return _constants.DATA_DIR / "backtest_jobs" / name


def _check_strategy(spec: JobSpec) -> None:
    """Refuse a strategy whose own data reads the runner cannot serve.

    A strategy this checkout does not know may exist on ``--ref``; the workflow
    makes the same check there.
    """
    try:
        strategy_path = resolve_strategy_path(spec.strategy)
    except JobSpecError as exc:
        print(f"warning: strategy not checked here, only on the runner: {exc}", file=sys.stderr)
        return
    _inputs.require_only_bars(strategy_path)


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
        "--runner",
        # None, not "": unset must omit the input entirely, while "" is a
        # value the label check rejects — keep this default when editing.
        default=None,
        help="Runner label override for this dispatch (e.g. a self-hosted "
        "runner); default: the workflow's vars.BACKTEST_RUNNER or "
        "ubuntu-latest. Unset means the input is not sent; an empty value "
        "is refused",
    )
    parser.add_argument(
        "--out",
        type=Path,
        default=None,
        help="Local results directory (default: <DATA_DIR>/backtest_jobs/"
        "<spec-name>); receives the same layout run_job writes. Must be "
        "empty or absent — a non-empty directory is refused so stale job "
        "dirs never merge with a fresh download",
    )
    return parser


def _run_outcome_exit(out_dir: Path, run_id: int, watch_failed: bool) -> int:
    """Report a finished run's outcome and give its exit code.

    A run the watch step saw fail, or whose ``summary.json`` reports a
    failed run, keeps its downloaded partial results in ``out_dir`` but
    must not exit 0 as if it were complete.
    """
    try:
        summary = _read_summary(out_dir)
    except JobSpecError as exc:
        print(f"error: result download failed: {exc}", file=sys.stderr)
        return 1
    summary_failed = (
        isinstance(summary, dict)
        and summary.get("run_status") == _FAILED_RUN_STATUS
    )
    if watch_failed or summary_failed:
        _report_failed_jobs(out_dir)
        reason = (
            "failed"
            if watch_failed
            else f"concluded success but its {SUMMARY_JSON} reports a failed run"
        )
        print(
            f"error: run {run_id} {reason}; partial results are in {out_dir}",
            file=sys.stderr,
        )
        return 1
    print(f"results downloaded to {out_dir}")
    return 0


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    runner = args.runner
    if runner is not None:
        # Checked again in _dispatch; failing here first means an invalid
        # label never costs a spec validation or a gh call.
        try:
            _check_runner_label(runner)
        except JobSpecError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 1
    try:
        spec, spec_path = _inputs.resolve_spec_input(args.spec)
        _check_strategy(spec)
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
    # Refuse a non-empty destination BEFORE dispatching: the download
    # merges into --out, so stale job directories from an earlier dispatch
    # would end up mixed with the new summary.json — and we would burn a
    # workflow run only to fail the copy.
    if out_dir.exists() and (not out_dir.is_dir() or any(out_dir.iterdir())):
        print(
            f"error: --out {out_dir} exists and is not empty; refusing to "
            "merge fresh results into it — pass a new --out or remove it "
            "first",
            file=sys.stderr,
        )
        return 1
    correlation_id = secrets.token_hex(8)
    try:
        _dispatch(
            dispatch_input,
            ref=args.ref,
            repo=args.repo,
            correlation_id=correlation_id,
            runner=runner,
        )
        print(f"dispatched {WORKFLOW} on {args.ref} (correlation {correlation_id})")
        run_id = _wait_for_run(correlation_id, args.ref, args.repo)
        print(f"run {run_id} started; watching")
    except (subprocess.CalledProcessError, OSError, JobSpecError) as exc:
        print(f"error: dispatch/run lookup failed: {exc}", file=sys.stderr)
        return 1

    watch_failed = False
    try:
        _watch(run_id, args.repo)
    except subprocess.CalledProcessError:
        # The workflow uploads its artifact with `if: always()`, so a failed
        # run still has a partial tree worth downloading before exiting 1.
        watch_failed = True
        print(
            f"run {run_id} did not succeed; downloading its partial results",
            file=sys.stderr,
        )
    except OSError as exc:
        print(f"error: dispatch/watch failed: {exc}", file=sys.stderr)
        return 1

    try:
        # Verification happens inside the temp dir before the copy, so a
        # job.json mismatch leaves --out untouched.
        _download(run_id, out_dir, args.repo, spec)
    except (subprocess.CalledProcessError, JobSpecError, OSError) as exc:
        print(f"error: result download failed: {exc}", file=sys.stderr)
        return 1

    # The subset exemption in _verify_downloaded_jobs trusts the artifact's
    # own run_status, so the exit code must honour it too: a workflow that
    # swallows the job step's failure concludes success, and a subset
    # result set must still never exit 0 as if it were complete.
    return _run_outcome_exit(out_dir, run_id, watch_failed)


if __name__ == "__main__":
    raise SystemExit(main())
