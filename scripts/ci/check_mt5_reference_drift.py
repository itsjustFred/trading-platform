#!/usr/bin/env python3
"""Fail when an MT5 reference is older than the ``.mq5`` it was produced from.

Each ported strategy keeps MT5 reference reports under
``strategies/<slug>/reference/`` and its EA source under
``strategies/<slug>/mt5/``. The references are parity baselines generated from
a particular revision of that ``.mq5``. If the source changes (bug fix, exit
tweak, input default) without regenerating the references, nothing fails and
the parity comparison would later report a "strategy difference" that is
really a stale baseline.

The sha256 of each ``mt5/*.mq5`` (and ``mt5/*.mqh``) is recorded next to the
references in ``reference/source_hashes.json`` together with free-text notes
(date, commit, broker, MT5 build). This check walks every
strategy that has a ``reference/`` dir and either ``mt5/`` or a manifest, hashes the
tracked source files, and fails loudly when the current hash is not in the
manifest or a recorded source is gone:

    strategies/<slug>: mt5/<EA>.mq5 changed since its hash was recorded
       recorded: <hash>
       current:  <hash>

The fix is to regenerate the MT5 references and update the manifest. A port
without an MT5 report has nothing to regenerate: check its parity with the EA
again instead.

A bare hash bump without new reference files is visible in review by design.
Strategies without a ``reference/`` directory are skipped.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]

MANIFEST_NAME = "source_hashes.json"
SOURCE_GLOBS = ("*.mq5", "*.mqh")


def _sha256(path: Path) -> str:
    """The same hash for a checkout with Windows line endings and one without."""
    return hashlib.sha256(path.read_bytes().replace(b"\r\n", b"\n")).hexdigest()


def _source_files(mt5_dir: Path) -> list[Path]:
    files: list[Path] = []
    for pattern in SOURCE_GLOBS:
        files.extend(sorted(mt5_dir.glob(pattern)))
    return files


def _load_manifest(manifest_path: Path):
    try:
        return json.loads(manifest_path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except json.JSONDecodeError as exc:
        raise ValueError(f"corrupt manifest {manifest_path}: {exc}") from exc


def check_strategy(strategy_dir: Path) -> list[str]:
    """Return human-readable failure messages for one ``strategies/<slug>``."""
    slug = strategy_dir.name
    mt5_dir = strategy_dir / "mt5"
    reference_dir = strategy_dir / "reference"
    manifest_path = reference_dir / MANIFEST_NAME
    failures: list[str] = []

    sources = _source_files(mt5_dir)
    manifest = _load_manifest(manifest_path)
    entries = manifest.get("sources", {}) if isinstance(manifest, dict) else {}
    present = {source.relative_to(strategy_dir).as_posix() for source in sources}
    failures.extend(
        f"strategies/{slug}: {rel} is gone, but {manifest_path} still records it"
        for rel in sorted(set(entries) - present)
    )
    if not sources:
        return failures

    missing_entry: list[str] = []
    drift: list[tuple[str, str, str]] = []
    for source in sources:
        rel = source.relative_to(strategy_dir).as_posix()
        current = _sha256(source)
        entry = entries.get(rel)
        if entry is None:
            missing_entry.append(rel)
        elif entry.get("sha256") != current:
            recorded = entry.get("sha256", "<none>")
            drift.append((rel, recorded, current))

    if not manifest_path.is_file():
        failures.append(
            f"strategies/{slug}/reference/{MANIFEST_NAME} is missing but "
            f"mt5/ tracks source file(s): {', '.join(missing_entry)}. "
            "Generate the references and seed the manifest in the same commit."
        )
    else:
        failures.extend(
            f"strategies/{slug}/mt5/{Path(rel).name} is not referenced by "
            f"{manifest_path}: no entry for {rel}"
            for rel in missing_entry
        )

    for rel, recorded, current in drift:
        failures.append(
            f"strategies/{slug}: {rel} changed since its hash was recorded\n"
            f"   recorded: {recorded}\n"
            f"   current:  {current}"
        )
    return failures


def check_root(root: Path) -> list[str]:
    """Check every strategy with a ``reference/`` dir and an ``mt5/`` dir or manifest."""
    strategies = root / "strategies"
    if not strategies.is_dir():
        # A wrong root would otherwise check nothing and report "no drift".
        return [f"{strategies} is not a directory: nothing was checked"]
    failures: list[str] = []
    for strategy_dir in sorted(p for p in strategies.iterdir() if p.is_dir()):
        reference_dir = strategy_dir / "reference"
        if not reference_dir.is_dir():
            continue  # no references -> nothing to detect drift against
        # A manifest without ``mt5/`` means the folder was deleted or renamed.
        if not ((strategy_dir / "mt5").is_dir() or (reference_dir / MANIFEST_NAME).is_file()):
            continue
        failures.extend(check_strategy(strategy_dir))
    return failures


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--root",
        default=REPO_ROOT,
        type=Path,
        help="repository root (default: the location of this script's parents)",
    )
    args = parser.parse_args(argv)

    failures = check_root(args.root)
    if failures:
        print("MT5 reference source hash drift detected:", file=sys.stderr)
        for failure in failures:
            print(f"  - {failure}", file=sys.stderr)
        print(
            "Regenerate the MT5 references and update reference/source_hashes.json in "
            "the same commit. Without an MT5 report, check parity with the EA again "
            "and update the hash.",
            file=sys.stderr,
        )
        return 1
    print("MT5 reference source hashes: no drift")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
