#!/usr/bin/env python3
"""Regenerate or verify the native strategy goldens under ``strategies/`` (#479).

Each ``strategies/<name>/reference/native_golden.json`` pins one integrated
strategy to an exact OHLCV window: the ``runner.job`` spec that produces the
run (minus the environment-specific ``data.manifest_sha``, which is injected
from the data root at run time), the ``shared/ohlcv_slice.py`` hash of the
consumed window, and the ``trades``/``stats`` outputs of ``run_job``.

The stored ``job.data`` deliberately carries only ``source``: the manifest pin
inside ``run_job`` covers the *whole* source manifest, which the weekly
pipeline rewrites on every append. The slice hash is the durable pin — rows
appended outside the window cannot move it, while any in-window change fails
the dataset test with the pinned vs actual hash.

Run from the repository root::

    python -m scripts.generate_native_goldens --data-dir /mnt/block-volume-data \
        --reason "why the trades moved"
    python -m scripts.generate_native_goldens --data-dir /mnt/block-volume-data --check
    python -m scripts.generate_native_goldens --data-dir /mnt/block-volume-data \
        --strategy gold_momentum --reason "why the trades moved"

Writing a golden is a deliberate re-baseline: ``--reason`` is required (it is
recorded under ``regenerated`` in the golden so the reason shows up in the
diff, together with ``trades_before``/``trades_after`` so the diff shows how
far the pin moved), while ``--check`` verifies without writing and needs no
reason.
"""

from __future__ import annotations

import argparse
import copy
import difflib
import json
import math
import sys

# --- import-origin guard ---
# `shared` must resolve to this checkout, not the installed package. The mechanism lives in
# scripts/import_origin.py; only the invocation is per script. scripts/ goes on sys.path - never
# the repo root, which would repair `import shared` and defeat the guard - so a direct run is
# refused (exit 2) instead of reading another tree's code. See
# tests/test_script_import_origin.py; run as:
#     python -m scripts.generate_native_goldens
import sys as _sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from pathlib import Path as _path
from typing import Any, NoReturn

_scripts_dir = str(_path(__file__).resolve().parent)
if _scripts_dir not in _sys.path:
    _sys.path.insert(0, _scripts_dir)
import import_origin as _guard

_guard.ensure_own_checkout("generate_native_goldens")
# --- end import-origin guard ---
import shared  # noqa: F401,E402
from runner.job import JobSpec, manifest_sha256, run_job  # noqa: E402
from shared import ohlcv_slice  # noqa: E402
from shared.atomic_io import write_text_atomically  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
STRATEGIES_DIR = ROOT / "strategies"
GOLDEN_GLOB = "strategies/*/reference/native_golden.json"
_SHA256_LEN = 64
_GOLDEN_TOP_LEVEL_KEYS = frozenset(
    {"version", "strategy", "job", "slice", "expected", "regenerated"}
)


def discover_goldens(root: Path = ROOT) -> list[Path]:
    """All committed native golden files, in stable path order."""
    return sorted(root.glob(GOLDEN_GLOB))


def _fail(path: Path, message: str) -> NoReturn:
    raise ValueError(f"{path}: {message}")


def _require_mapping(value: Any, *, path: Path, what: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        _fail(path, f"{what} must be a mapping")
    return value


def validate_golden(payload: Any, path: Path) -> dict[str, Any]:
    """Validate the on-disk golden schema and its internal consistency."""
    golden = _require_mapping(payload, path=path, what="golden")
    for key in ("version", "strategy", "job", "slice", "expected"):
        if key not in golden:
            _fail(path, f"missing top-level key {key!r}")
    unknown = sorted(set(golden) - _GOLDEN_TOP_LEVEL_KEYS)
    if unknown:
        _fail(path, f"unknown top-level key(s): {', '.join(unknown)}")
    if golden["version"] != 1:
        _fail(path, "version must be 1")
    strategy = golden["strategy"]
    if not isinstance(strategy, str) or not strategy.strip():
        _fail(path, "strategy must be a non-empty string")

    job = _require_mapping(golden["job"], path=path, what="job")
    if job.get("version") != 1:
        _fail(path, "job.version must be 1")
    if job.get("engine") != "platform":
        _fail(path, "job.engine must be 'platform'")
    if job.get("strategy") != strategy:
        _fail(path, "job.strategy must equal top-level strategy")
    params = job.get("params", {})
    if not isinstance(params, dict):
        _fail(path, "job.params must be a mapping for a single-job golden")
    symbols = job.get("symbols")
    timeframes = job.get("timeframes")
    if not isinstance(symbols, list) or len(symbols) != 1:
        _fail(path, "job.symbols must contain exactly one symbol")
    if not isinstance(timeframes, list) or len(timeframes) != 1:
        _fail(path, "job.timeframes must contain exactly one timeframe")
    date_range = _require_mapping(job.get("range"), path=path, what="job.range")
    if not date_range.get("from") or not date_range.get("to"):
        _fail(path, "job.range needs 'from' and 'to'")
    data = _require_mapping(job.get("data"), path=path, what="job.data")
    if not isinstance(data.get("source"), str) or not data["source"].strip():
        _fail(path, "job.data.source must be a non-empty string")
    if "manifest_sha" in data:
        _fail(
            path,
            "job.data.manifest_sha must stay unpinned in the golden: the "
            "slice hash is the durable window pin and the manifest is "
            "injected from the data root at run time",
        )

    slc = _require_mapping(golden["slice"], path=path, what="slice")
    for key in ("source", "symbol", "timeframe", "start", "end", "sha256"):
        if not slc.get(key):
            _fail(path, f"slice.{key} must be non-empty")
    sha = str(slc["sha256"])
    if len(sha) != _SHA256_LEN or any(c not in "0123456789abcdef" for c in sha):
        _fail(path, "slice.sha256 must be a lowercase sha256 hex digest")
    if slc["source"] != data["source"]:
        _fail(path, "slice.source must equal job.data.source")
    if slc["symbol"] != symbols[0]:
        _fail(path, "slice.symbol must equal job.symbols[0]")
    if slc["timeframe"] != timeframes[0]:
        _fail(path, "slice.timeframe must equal job.timeframes[0]")
    if slc["start"] != date_range["from"] or slc["end"] != date_range["to"]:
        _fail(path, "slice start/end must equal job.range from/to")

    expected = _require_mapping(golden["expected"], path=path, what="expected")
    if not isinstance(expected.get("trades"), list):
        _fail(path, "expected.trades must be a list")
    if not isinstance(expected.get("stats"), dict):
        _fail(path, "expected.stats must be a mapping")
    trades = expected["trades"]
    stats = expected["stats"]
    _require_finite(expected, path, "expected")
    if stats.get("total_trades") != len(trades):
        _fail(
            path,
            "expected.stats.total_trades must equal len(expected.trades)",
        )
    if slc["sha256"] != "0" * 64 and not trades:
        _fail(
            path,
            "expected.trades must be non-empty: only an ungenerated seed "
            "(all-zero slice.sha256) may pin zero trades",
        )

    _validate_regenerated_block(golden, path)
    return golden


def _require_finite(value: Any, path: Path, what: str) -> None:
    """Reject NaN/Infinity anywhere in ``value``, naming the key path.

    ``canonical_golden_text`` serializes with ``allow_nan=False``: a
    non-finite number would otherwise only surface at write time as an
    ``Out of range float`` error that names nothing. Recurses so nested
    blocks (``daily_returns`` entries, ``price_basis`` maps, trade rows)
    are covered.
    """

    def _walk(node: Any, key: str) -> None:
        if isinstance(node, dict):
            for sub_key, sub_value in node.items():
                _walk(sub_value, f"{key}.{sub_key}")
        elif isinstance(node, list):
            for index, sub_value in enumerate(node):
                _walk(sub_value, f"{key}[{index}]")
        elif isinstance(node, float) and not math.isfinite(node):
            _fail(path, f"{what}{key} must be finite, got {node!r}")

    _walk(value, "")


def _validate_regenerated_block(golden: dict[str, Any], path: Path) -> None:
    if "regenerated" not in golden:
        return
    regen = _require_mapping(
        golden["regenerated"], path=path, what="regenerated"
    )
    if not isinstance(regen.get("reason"), str) or not regen["reason"].strip():
        _fail(path, "regenerated.reason must be a non-empty string")
    if not isinstance(regen.get("date"), str) or not regen["date"].strip():
        _fail(path, "regenerated.date must be a non-empty string")
    for key in ("trades_before", "trades_after"):
        if key not in regen:
            continue
        value = regen[key]
        if not isinstance(value, int) or isinstance(value, bool) or value < 0:
            _fail(path, f"regenerated.{key} must be a non-negative integer")
    trades_after = regen.get("trades_after")
    expected = golden.get("expected")
    trades = expected.get("trades") if isinstance(expected, dict) else None
    if (
        isinstance(trades_after, int)
        and not isinstance(trades_after, bool)
        and isinstance(trades, list)
        and trades_after != len(trades)
    ):
        _fail(
            path,
            "regenerated.trades_after must equal len(expected.trades): the "
            "recorded re-baseline count must match the pinned baseline",
        )


def load_golden(path: str | Path) -> dict[str, Any]:
    golden_path = Path(path)
    try:
        payload = json.loads(golden_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"cannot read golden {golden_path}: {exc}") from exc
    return validate_golden(payload, golden_path)


def job_payload_for_golden(golden: dict[str, Any], manifest_sha: str) -> dict[str, Any]:
    """The stored job spec plus the data-root manifest pin ``run_job`` needs."""
    payload = copy.deepcopy(golden["job"])
    data = payload.setdefault("data", {})
    if not isinstance(data, dict):
        raise ValueError("golden job.data must be a mapping")
    data["manifest_sha"] = manifest_sha
    return payload


def job_spec_for_golden(
    golden: dict[str, Any], data_root: str | Path
) -> JobSpec:
    """Build the validated single-job :class:`JobSpec` for ``golden``."""
    source = str(golden["job"]["data"]["source"])
    spec = JobSpec.model_validate(
        job_payload_for_golden(golden, manifest_sha256(data_root, source))
    )
    if not spec.is_single_job:
        raise ValueError("native goldens must expand to exactly one job")
    return spec


def run_golden(
    golden: dict[str, Any],
    data_root: str | Path,
    *,
    out_dir: str | Path | None = None,
    strategies_dir: str | Path = STRATEGIES_DIR,
) -> dict[str, Any]:
    """Run the golden's job and return the ``trades``/``stats`` it produced."""
    spec = job_spec_for_golden(golden, data_root)
    if out_dir is None:
        with tempfile.TemporaryDirectory(prefix="native-golden-") as tmp:
            result = run_job(
                spec,
                tmp,
                data_dir=data_root,
                strategies_dir=strategies_dir,
            )
            return _outputs_from_result(result)
    result = run_job(
        spec,
        out_dir,
        data_dir=data_root,
        strategies_dir=strategies_dir,
    )
    return _outputs_from_result(result)


def _outputs_from_result(result: Any) -> dict[str, Any]:
    result_payload = json.loads(Path(result.result_path).read_text(encoding="utf-8"))
    stats = json.loads(Path(result.stats_path).read_text(encoding="utf-8"))
    return {"trades": result_payload["trades"], "stats": stats}


def slice_sha256_for_golden(golden: dict[str, Any], data_root: str | Path) -> str:
    """Recompute the golden window's ``shared.ohlcv_slice`` hash."""
    slc = golden["slice"]
    return ohlcv_slice.window_slice_hash(
        data_root,
        source=str(slc["source"]),
        symbol=str(slc["symbol"]),
        timeframe=str(slc["timeframe"]),
        start=str(slc["start"]),
        end=str(slc["end"]),
    )


def build_golden_payload(
    path: str | Path,
    data_root: str | Path,
    *,
    strategies_dir: str | Path = STRATEGIES_DIR,
) -> dict[str, Any]:
    """The golden file content regenerated against ``data_root``."""
    golden_path = Path(path)
    golden = load_golden(golden_path)
    payload = copy.deepcopy(golden)
    payload["slice"]["sha256"] = slice_sha256_for_golden(golden, data_root)
    payload["expected"] = run_golden(
        golden, data_root, strategies_dir=strategies_dir
    )
    return payload


def canonical_golden_text(payload: dict[str, Any]) -> str:
    # allow_nan=False: a NaN/Infinity pinned in a golden would compare equal
    # to itself forever and silently stop detecting drift in that field.
    return (
        json.dumps(
            payload, indent=2, sort_keys=True, ensure_ascii=False, allow_nan=False
        )
        + "\n"
    )


def _require_reason(reason: str | None) -> str | None:
    """The stripped ``--reason`` for a write run; ``None`` after reporting."""
    text = (reason or "").strip()
    if not text:
        print(
            "error: --reason \"<why the golden is being regenerated>\" is "
            "required when writing goldens (not needed with --check)",
            file=sys.stderr,
        )
        return None
    return text


def _trade_count(payload: dict[str, Any]) -> int:
    expected = payload.get("expected")
    if not isinstance(expected, dict):
        return 0
    trades = expected.get("trades")
    return len(trades) if isinstance(trades, list) else 0


def regenerate(
    *,
    data_root: str | Path,
    strategies_dir: str | Path = STRATEGIES_DIR,
    check: bool = False,
    only: str | None = None,
    reason: str | None = None,
) -> int:
    """Rewrite (or diff, with ``check``) every discovered golden.

    Writing is a deliberate re-baseline, so ``reason`` is required unless
    ``check`` is set; it is stamped into each rewritten golden under
    ``regenerated`` so the justification shows up in the diff.
    """
    # Explicit check/write branches: --check never needs a reason, a write
    # run refuses to start without one.
    write_reason: str
    if check:
        write_reason = ""
    else:
        required_reason = _require_reason(reason)
        if required_reason is None:
            return 2
        write_reason = required_reason
    paths = discover_goldens(ROOT)
    if only:
        wanted = {only.strip()}
        paths = [p for p in paths if p.parent.parent.name in wanted]
        if not paths:
            print(f"error: no native golden found for strategy {only!r}", file=sys.stderr)
            return 2
    diffs: list[str] = []
    for path in paths:
        new_payload = build_golden_payload(
            path, data_root, strategies_dir=strategies_dir
        )
        old_text = path.read_text(encoding="utf-8")
        if not check:
            old_payload = json.loads(old_text)
            previous = old_payload.get("regenerated")
            previous = previous if isinstance(previous, dict) else {}
            content_unchanged = {
                k: v for k, v in new_payload.items() if k != "regenerated"
            } == {
                k: v for k, v in old_payload.items() if k != "regenerated"
            }
            keep_date = (
                content_unchanged
                and previous.get("reason") == write_reason
                and isinstance(previous.get("date"), str)
            )
            # A same-reason rerun on unchanged content is the same re-baseline:
            # keep its recorded counts. Recounting would compare the file
            # against its own already re-baselined self and erase how far the
            # pin moved (e.g. 1 -> 3 would become 3 -> 3). `trades_before` is
            # therefore the count before the *first* re-baseline in a
            # same-reason chain — after several re-baselines it can read
            # "1 -> 3" while 3 is already the committed baseline.
            keep_counts = keep_date and all(
                isinstance(previous.get(key), int)
                and not isinstance(previous.get(key), bool)
                for key in ("trades_before", "trades_after")
            )
            new_payload["regenerated"] = {
                "reason": write_reason,
                "date": (
                    str(previous["date"])
                    if keep_date
                    else datetime.now(timezone.utc).date().isoformat()
                ),
                "trades_before": (
                    previous["trades_before"]
                    if keep_counts
                    else _trade_count(old_payload)
                ),
                "trades_after": (
                    previous["trades_after"]
                    if keep_counts
                    else _trade_count(new_payload)
                ),
            }
        # Validate the exact payload before it is serialized or diffed: a
        # non-finite number must fail here with the key named, not inside
        # json.dumps.
        # In --check mode the fresh payload still carries the committed
        # ``regenerated`` stamp, whose ``trades_after`` is the OLD count; a
        # moved trade count would fail that invariant before the drift diff
        # is printed. The stamp is only rewritten on a write, so --check
        # validates the fresh content without it.
        validate_golden(
            {k: v for k, v in new_payload.items() if k != "regenerated"}
            if check
            else new_payload,
            path,
        )
        new_text = canonical_golden_text(new_payload)
        if old_text == new_text:
            continue
        if not check and not new_payload["expected"]["trades"]:
            # Only a payload that would actually be written is refused: an
            # ungenerated seed golden pins zero trades by design and a
            # byte-identical no-op must not abort the run.
            _fail(
                path,
                "refusing to write a golden whose regenerated "
                "expected.trades is empty: an empty baseline pins nothing; "
                "check the window and strategy produced trades before "
                "re-baselining",
            )
        if check:
            diffs.append(
                "".join(
                    difflib.unified_diff(
                        old_text.splitlines(keepends=True),
                        new_text.splitlines(keepends=True),
                        fromfile=str(path),
                        tofile=str(path),
                    )
                )
            )
            continue
        write_text_atomically(path, new_text)
        print(f"updated {path}")
    if check and diffs:
        print("".join(diffs), end="")
        print(
            "\nnative golden(s) differ from a fresh run_job/slice-hash "
            "regeneration; rerun without --check and with --reason "
            "\"<why>\" to rewrite them, and state the reason in the PR",
            file=sys.stderr,
        )
        return 1
    if check:
        print("native goldens match a fresh regeneration")
    return 0


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--data-dir",
        required=True,
        help="OHLCV data root containing ohlcv/ (e.g. /mnt/block-volume-data)",
    )
    parser.add_argument(
        "--strategies-dir",
        default=str(STRATEGIES_DIR),
        help="Strategies root for run_job resolution (default: ./strategies)",
    )
    parser.add_argument(
        "--strategy",
        default="",
        help="Regenerate only this strategy slug",
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="Verify goldens against a fresh run instead of rewriting them",
    )
    parser.add_argument(
        "--reason",
        default="",
        help=(
            "Why the goldens are being regenerated; required when writing "
            "(recorded under 'regenerated' in each rewritten golden)"
        ),
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    try:
        return regenerate(
            data_root=args.data_dir,
            strategies_dir=args.strategies_dir,
            check=bool(args.check),
            only=args.strategy or None,
            reason=args.reason,
        )
    except (ValueError, NotImplementedError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
