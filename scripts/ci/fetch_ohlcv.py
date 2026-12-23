#!/usr/bin/env python3
"""Sync requested OHLCV files from the R2 mirror into a local data root (#474).

The ``tp-ohlcv`` bucket mirrors ``<data_root>/ohlcv/``, so the dataset lives
below ``dukascopy/`` (``shared/ohlcv_store.py::mirror_prefix``): one
``manifest.json`` plus ``<SYMBOL>/<SYMBOL>_<TF>.parquet`` per dataset (and
``<SYMBOL>_<TF>_YYYY_MM.parquet`` monthly segments for TICK/S1). This script
downloads *only* the requested ``(symbol, timeframe)`` files — never the
whole bucket — into ``<dest>/ohlcv/<source>/`` so ``TP_TEST_OHLCV_DIR`` (or an
engine ``data_dir``) can point at ``<dest>``. Files and manifest come from one
upload, or the sync fails (see :func:`fetch`).

It shells out to the AWS CLI (preinstalled on GitHub runners) with the
R2 credentials in the environment: ``R2_ACCESS_KEY_ID``,
``R2_SECRET_ACCESS_KEY``, ``R2_ENDPOINT``. ``R2_BUCKET`` defaults to
``tp-ohlcv``. The checksum relaxations R2 needs are set here, not left to
each caller.

Run from the repository root as a module::

    python -m scripts.ci.fetch_ohlcv --dest .cache/ohlcv --symbols XAUUSD --timeframes 1h
    python -m scripts.ci.fetch_ohlcv --dest .cache/ohlcv --pairs "XAUUSD:1h EURUSD:1d"

``--dry-run`` prints the sync plan as JSON without touching the network or
the filesystem, which is what the unit tests exercise.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys

# --- import-origin guard ---
# `shared` must resolve to this checkout, not the installed package. The mechanism lives in
# scripts/import_origin.py; only the invocation is per script. scripts/ goes on sys.path - never
# the repo root, which would repair `import shared` and defeat the guard - so a direct run is
# refused (exit 2) instead of mutating another tree's schema. See
# tests/test_script_import_origin.py; run as:
#     python -m scripts.ci.fetch_ohlcv
import sys as _sys
import tempfile
from dataclasses import dataclass
from pathlib import Path
from pathlib import Path as _path

_scripts_dir = str(_path(__file__).resolve().parents[1])
if _scripts_dir not in _sys.path:
    _sys.path.insert(0, _scripts_dir)
import import_origin as _guard

_guard.ensure_own_checkout("ci.fetch_ohlcv")
# --- end import-origin guard ---
import shared  # noqa: F401
from shared import ohlcv_store

MANIFEST_NAME = "manifest.json"
DEFAULT_BUCKET = "tp-ohlcv"
DEFAULT_SOURCE = "dukascopy"

#: Syncs before giving up on a manifest that changes every time.
MAX_ATTEMPTS = 3
#: How much later than the manifest a file may have been uploaded. The upload
#: sends the manifest last, so 0 would do for it; the slack is for a copy that
#: was seeded by a bulk upload without that order. Uploads run weekly, so
#: files of the next one are far beyond it.
MAX_FILE_LEAD_SECONDS = 6 * 3600

_SYMBOL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")


@dataclass(frozen=True)
class SymbolSync:
    """One ``aws s3 sync`` unit: a symbol directory filtered to one timeframe."""

    symbol: str
    token: str
    includes: tuple[str, ...]

    @property
    def local_dir_name(self) -> str:
        return self.symbol


@dataclass(frozen=True)
class FetchPlan:
    """Resolved sync plan: normalized source, manifest key and sync units."""

    source: str
    manifest_key: str
    syncs: tuple[SymbolSync, ...]


def _check_symbol(symbol: str) -> str:
    text = str(symbol or "").strip().upper()
    if not text or not _SYMBOL_RE.fullmatch(text) or ".." in text:
        raise ValueError(f"Invalid OHLCV symbol: {symbol!r}")
    return text


def _split_csv(value: str, *, what: str) -> list[str]:
    items = [
        part.strip()
        for chunk in str(value or "").replace("\n", ",").split(",")
        for part in chunk.split()
        if part.strip()
    ]
    if not items:
        raise ValueError(f"fetch_ohlcv requires at least one {what}")
    return items


def fetch_plan(
    source: str,
    symbols: list[str],
    timeframes: list[str],
) -> FetchPlan:
    """The exact remote layout this fetch needs, as data — no I/O.

    Returns a :class:`FetchPlan` whose ``source`` is the normalized source
    name, ``manifest_key`` is that source's ``manifest.json`` key relative to
    the bucket, and ``syncs`` is one :class:`SymbolSync` per requested
    ``(symbol, timeframe)`` pair. The include patterns name the dataset file
    exactly (``<SYM>_<TF>.parquet``) plus its monthly segments
    (``<SYM>_<TF>_YYYY_MM.parquet``) — a sibling timeframe can never match,
    e.g. ``M1`` cannot pull ``M15``.
    """
    src = ohlcv_store.source_name(source)
    wanted_symbols = sorted({_check_symbol(s) for s in symbols})
    syncs: list[SymbolSync] = []
    for symbol in wanted_symbols:
        for timeframe in timeframes:
            token = ohlcv_store.tf_token(timeframe)
            syncs.append(
                SymbolSync(
                    symbol=symbol,
                    token=token,
                    includes=(
                        f"{symbol}_{token}.parquet",
                        f"{symbol}_{token}_*.parquet",
                    ),
                )
            )
    return FetchPlan(
        source=src,
        manifest_key=f"{ohlcv_store.mirror_prefix(src)}{MANIFEST_NAME}",
        syncs=tuple(syncs),
    )


def fetch_plan_pairs(source: str, pairs: list[tuple[str, str]]) -> FetchPlan:
    """The sync plan for explicit ``(symbol, timeframe)`` pairs.

    Unlike :func:`fetch_plan` this never takes the symbols x timeframes
    cross product: callers that know the exact slices they need (the
    native goldens, the dataset-gated strategy tests) pass pairs so a
    golden spanning two timeframes cannot demand combinations that do
    not exist on the mirror (#563). Duplicate pairs collapse to one sync.
    """
    src = ohlcv_store.source_name(source)
    syncs: list[SymbolSync] = []
    seen: set[tuple[str, str]] = set()
    for symbol, timeframe in pairs:
        sym = _check_symbol(symbol)
        token = ohlcv_store.tf_token(timeframe)
        if (sym, token) in seen:
            continue
        seen.add((sym, token))
        syncs.append(
            SymbolSync(
                symbol=sym,
                token=token,
                includes=(
                    f"{sym}_{token}.parquet",
                    f"{sym}_{token}_*.parquet",
                ),
            )
        )
    if not syncs:
        raise ValueError("fetch_ohlcv requires at least one pair")
    return FetchPlan(
        source=src,
        manifest_key=f"{ohlcv_store.mirror_prefix(src)}{MANIFEST_NAME}",
        syncs=tuple(syncs),
    )


def _parse_pairs(value: str) -> list[tuple[str, str]]:
    """``SYM:TF`` tokens (comma/space separated) → ``(symbol, timeframe)``."""
    pairs: list[tuple[str, str]] = []
    for item in _split_csv(value, what="pairs"):
        parts = item.split(":")
        if len(parts) != 2 or not parts[0].strip() or not parts[1].strip():
            raise ValueError(
                f"Invalid OHLCV pair: {item!r} (expected SYMBOL:TIMEFRAME)"
            )
        pairs.append((parts[0].strip(), parts[1].strip()))
    return pairs


def _aws_env() -> dict[str, str]:
    env = dict(os.environ)
    missing = [
        name
        for name in ("R2_ACCESS_KEY_ID", "R2_SECRET_ACCESS_KEY", "R2_ENDPOINT")
        if not str(env.get(name) or "").strip()
    ]
    if missing:
        raise RuntimeError(
            "Missing R2 configuration: " + ", ".join(missing)
        )
    env["AWS_ACCESS_KEY_ID"] = env["R2_ACCESS_KEY_ID"].strip()
    env["AWS_SECRET_ACCESS_KEY"] = env["R2_SECRET_ACCESS_KEY"].strip()
    env["AWS_DEFAULT_REGION"] = env.get("R2_REGION", "").strip() or "auto"
    # R2 rejects the newer default request checksums; both relaxations are
    # required for aws-cli v2 against Cloudflare R2.
    env["AWS_REQUEST_CHECKSUM_CALCULATION"] = "when_required"
    env["AWS_RESPONSE_CHECKSUM_VALIDATION"] = "when_required"
    return env


def _run_aws(args: list[str], *, env: dict[str, str], endpoint: str) -> None:
    # Argv-list subprocess (no shell). Request-derived values are validated:
    # symbols by _SYMBOL_RE (no leading '-', no '..'), timeframes by tf_token's
    # whitelist, source by _safe_component; bucket/dest/endpoint are
    # operator-supplied CI inputs, not request data. Sonar's taint model
    # cannot see the validators, so the sink is accepted.
    completed = subprocess.run(  # NOSONAR
        ["aws", *args, "--endpoint-url", endpoint, "--only-show-errors"],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    if completed.returncode != 0:
        raise RuntimeError(
            f"aws {' '.join(args)} failed ({completed.returncode}): "
            f"{completed.stderr.strip()}"
        )


def _selects(sync: SymbolSync, filename: str) -> bool:
    """Whether the sync's include patterns select ``filename``."""
    token_prefix = f"{sync.symbol}_{sync.token}"
    return filename == f"{token_prefix}.parquet" or (
        filename.startswith(f"{token_prefix}_") and filename.endswith(".parquet")
    )


def _expected_files(sync: SymbolSync, local_dir: Path) -> list[Path]:
    """Files in ``local_dir`` the sync's include patterns select."""
    return sorted(
        path for path in local_dir.glob("*.parquet") if _selects(sync, path.name)
    )


@dataclass(frozen=True)
class _Manifest:
    """One download of the mirror's manifest.

    ``modified`` is the object's ``LastModified``: the AWS CLI sets it as the
    local mtime. It belongs to the identity because an upload that only
    corrects prices sends the same manifest bytes again.
    """

    path: Path
    payload: bytes
    modified: int


def _download_manifest(
    plan: FetchPlan, target: Path, *, bucket: str, endpoint: str, env: dict[str, str]
) -> _Manifest:
    _run_aws(
        ["s3", "cp", f"s3://{bucket}/{plan.manifest_key}", str(target)],
        env=env,
        endpoint=endpoint,
    )
    if not target.is_file():
        raise RuntimeError(f"manifest download missing: {plan.manifest_key}")
    return _Manifest(target, target.read_bytes(), int(target.stat().st_mtime))


def _sync_files(
    plan: FetchPlan, src_dir: Path, *, bucket: str, endpoint: str, env: dict[str, str]
) -> None:
    prefix = ohlcv_store.mirror_prefix(plan.source)
    for sync in plan.syncs:
        local_dir = src_dir / sync.local_dir_name
        # Same accepted sink as ``src_dir`` in ``fetch``: ``local_dir`` adds
        # only a _SYMBOL_RE-validated segment under the operator-chosen ``dest``.
        local_dir.mkdir(parents=True, exist_ok=True)  # NOSONAR
        args = ["s3", "sync", f"s3://{bucket}/{prefix}{sync.symbol}/", str(local_dir)]
        # Without it a sync keeps an older local file of the same size, so a
        # retry would not replace it.
        args.append("--exact-timestamps")
        args.append("--exclude")
        args.append("*")
        for pattern in sync.includes:
            args.append("--include")
            args.append(pattern)
        _run_aws(args, env=env, endpoint=endpoint)
        if not _expected_files(sync, local_dir):
            raise RuntimeError(
                f"aws s3 sync produced no files for {sync.symbol}/"
                f"{sync.token} under {local_dir} — check the bucket layout"
            )


def _file_problems(path: Path, file_meta: object, manifest: _Manifest) -> list[str]:
    if not path.is_file():
        return ["listed in the manifest but missing from the mirror"]
    problems = ohlcv_store.declared_stat_problems(path, file_meta)
    lead = int(path.stat().st_mtime) - manifest.modified
    if lead > MAX_FILE_LEAD_SECONDS:
        problems.append(f"uploaded {lead} s after the manifest (newer than its upload)")
    return problems


def _mixed_upload_problems(
    plan: FetchPlan, src_dir: Path, manifest: _Manifest
) -> list[str]:
    """Requested files that are not from the upload ``manifest`` belongs to.

    A file without a manifest entry is only reported on stderr: no reader
    uses it and no upload sends it.
    """
    try:
        payload = json.loads(manifest.payload)
    except ValueError as exc:
        raise RuntimeError(f"manifest {plan.manifest_key} is not valid JSON: {exc}") from exc
    if not isinstance(payload, dict):
        raise RuntimeError(f"manifest {plan.manifest_key} is not a JSON object")
    problems: list[str] = []
    for sync in plan.syncs:
        entry = payload.get(sync.symbol)
        files = entry.get("files") if isinstance(entry, dict) else None
        listed = {
            name: meta
            for name, meta in (files if isinstance(files, dict) else {}).items()
            if _selects(sync, name)
        }
        local_dir = src_dir / sync.local_dir_name
        for name, meta in sorted(listed.items()):
            problems.extend(
                f"{sync.symbol}/{name}: {problem}"
                for problem in _file_problems(local_dir / name, meta, manifest)
            )
        for path in _expected_files(sync, local_dir):
            if path.name not in listed:
                print(
                    f"note: {sync.symbol}/{path.name} has no manifest entry; "
                    "not checked, and readers ignore it",
                    file=sys.stderr,
                )
    return problems


def fetch(
    *,
    dest: Path,
    plan: FetchPlan,
    bucket: str,
    endpoint: str,
    env: dict[str, str],
) -> Path:
    """Download ``plan`` into ``<dest>/ohlcv/<source>/``; return ``dest``.

    The result is files and manifest of one upload, or a ``RuntimeError``
    (#864). An upload replaces objects in place and sends ``manifest.json``
    last, always. So the manifest is read before and after the files: if it
    changed, an upload finished in between and the sync starts over, at most
    :data:`MAX_ATTEMPTS` times. If it did not change, a file that differs
    from its entry or was uploaded after the manifest belongs to an upload
    that is still running or failed partway; retrying does not help there.

    ``manifest.json`` is put in place only after the check, so a failed sync
    leaves a store without a manifest, which reads as empty.
    """
    src_dir = ohlcv_store.source_dir(dest, plan.source)
    # `dest` is the caller's own output directory and `plan.source` passed
    # _safe_component inside fetch_plan; symbol segments are _SYMBOL_RE
    # validated. The operator already controls where files land.
    src_dir.mkdir(parents=True, exist_ok=True)  # NOSONAR
    manifest_local = src_dir / MANIFEST_NAME

    with tempfile.TemporaryDirectory(prefix=".fetch-", dir=src_dir) as scratch:

        def download_manifest(name: str) -> _Manifest:
            return _download_manifest(
                plan, Path(scratch) / name, bucket=bucket, endpoint=endpoint, env=env
            )

        before = download_manifest("before.json")
        manifest_local.unlink(missing_ok=True)
        for attempt in range(1, MAX_ATTEMPTS + 1):
            _sync_files(plan, src_dir, bucket=bucket, endpoint=endpoint, env=env)
            after = download_manifest(f"after_{attempt}.json")
            if (after.payload, after.modified) == (before.payload, before.modified):
                break
            print(
                f"{plan.manifest_key} changed during the sync "
                f"(attempt {attempt} of {MAX_ATTEMPTS})",
                file=sys.stderr,
            )
            before = after
        else:
            raise RuntimeError(
                f"{plan.manifest_key} changed during each of {MAX_ATTEMPTS} "
                "attempts; run the sync again when the upload is done"
            )
        problems = _mixed_upload_problems(plan, src_dir, after)
        if problems:
            raise RuntimeError(
                "the mirror mixes two uploads: files do not match "
                f"{plan.manifest_key}. An upload is running or failed partway; "
                "wait for it or run it again, then repeat the sync.\n  "
                + "\n  ".join(problems)
            )
        os.replace(after.path, manifest_local)
    return Path(dest).resolve()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--dest",
        required=True,
        help="Data root to populate; files land under <dest>/ohlcv/<source>/.",
    )
    parser.add_argument("--source", default=DEFAULT_SOURCE)
    parser.add_argument(
        "--symbols",
        default="",
        help="Comma/space separated symbols (required unless --pairs).",
    )
    parser.add_argument(
        "--timeframes",
        default="",
        help=(
            "Comma/space separated platform timeframes (1h, 1d, tick, ...); "
            "required unless --pairs."
        ),
    )
    parser.add_argument(
        "--pairs",
        default="",
        help=(
            "Comma/space separated SYMBOL:TIMEFRAME pairs (e.g. "
            "'XAUUSD:1h EURUSD:1d'); mutually exclusive with "
            "--symbols/--timeframes."
        ),
    )
    parser.add_argument("--bucket", default=DEFAULT_BUCKET)
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print the fetch plan as JSON; no network or filesystem writes.",
    )
    args = parser.parse_args(argv)

    if args.pairs:
        if args.symbols or args.timeframes:
            print(
                "error: --pairs cannot be combined with "
                "--symbols/--timeframes",
                file=sys.stderr,
            )
            return 2
        plan = fetch_plan_pairs(args.source, _parse_pairs(args.pairs))
    else:
        if not args.symbols or not args.timeframes:
            print(
                "error: pass --pairs or both --symbols and --timeframes",
                file=sys.stderr,
            )
            return 2
        plan = fetch_plan(
            args.source,
            _split_csv(args.symbols, what="symbols"),
            _split_csv(args.timeframes, what="timeframes"),
        )

    if args.dry_run:
        print(
            json.dumps(
                {
                    "bucket_prefix": ohlcv_store.mirror_prefix(plan.source),
                    "manifest_key": plan.manifest_key,
                    "syncs": [
                        {
                            "symbol": s.symbol,
                            "token": s.token,
                            "includes": list(s.includes),
                        }
                        for s in plan.syncs
                    ],
                },
                indent=2,
            )
        )
        return 0

    if shutil.which("aws") is None:
        print("error: aws CLI not found on PATH", file=sys.stderr)
        return 2

    endpoint = str(os.environ.get("R2_ENDPOINT") or "").strip().rstrip("/")
    env = _aws_env()
    data_root = fetch(
        dest=Path(args.dest),
        plan=plan,
        bucket=args.bucket,
        endpoint=endpoint,
        env=env,
    )
    # The composite action captures this as its `data-root` output.
    print(data_root)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
