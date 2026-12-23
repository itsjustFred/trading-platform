#!/usr/bin/env python3
"""Check that ``ImportCustomSymbol.mq5`` imported every custom symbol (#729).

One terminal launch imports all symbols and writes one status file per symbol,
named like its params file. A symbol passes only if its own file says
``OK <custom_symbol> ...`` with as many bars as were exported. Anything else
(no file, a ``FAIL`` line, another symbol's status) fails the check and names
the symbol.

Run from the repository root as a module, like ``export_mt5_bars.py``.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from tools.mt5_ci.path_guard import allowed_roots, resolve_cli_path


def import_failures(manifest: dict[str, Any], status_dir: Path) -> list[str]:
    """Return one message per symbol that was not imported (empty means all were)."""
    symbols = manifest.get("symbols") or []
    if not symbols:
        return ["the manifest lists no symbols"]
    failures: list[str] = []
    for item in symbols:
        custom = item["custom_symbol"]
        path = status_dir / item["params"]
        if not path.is_file():
            failures.append(f"{custom}: import script wrote no status")
            continue
        status = path.read_text(encoding="utf-8", errors="replace").strip()
        print(f"import status {custom}: {status}")
        if not status.startswith(f"OK {custom} "):
            failures.append(f"{custom}: {status or 'empty status'}")
        # "bars=" is capped by the terminal's chart limit, "replaced=" is not.
        elif not status.endswith(f" replaced={item['bars']}"):
            failures.append(f"{custom}: expected {item['bars']} bars, got: {status}")
    return failures


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--manifest", required=True, type=Path)
    parser.add_argument("--status-dir", required=True, type=Path)
    parser.add_argument("--root", action="append", default=[], metavar="DIR")
    args = parser.parse_args(argv)
    try:
        roots = allowed_roots(args.root)
        manifest_path = resolve_cli_path(args.manifest, roots, "--manifest")
        status_dir = resolve_cli_path(args.status_dir, roots, "--status-dir")
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        print(f"check_import_status: {exc}", file=sys.stderr)
        return 2
    failures = import_failures(manifest, status_dir)
    for failure in failures:
        print(f"check_import_status: FAIL {failure}", file=sys.stderr)
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
