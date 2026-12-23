#!/usr/bin/env python3
"""Migration tool: MT5 Strategy Tester XLSX report -> HTML report.

Reads an MT5 ``.xlsx`` Strategy Tester report with pandas/openpyxl and emits
an MT5-style ``.htm`` report that ``validation.importers.mt5_html`` parses
to the same trades and stats.

Provenance: the three ``strategies/intraday_volatility_breakout/reference/*.htm``
files were produced by this script from the archived MT5 XLSX exports kept in
``reference/original_xlsx/``. They are DERIVED artifacts, not real MT5 HTML
exports — a maintainer may replace them with genuine GUI exports. The script
is kept for reproducibility and audit; it is not part of the validation
pipeline. It requires ``openpyxl``/``pandas``, which are not project
dependencies (the XLSX importer was removed); install them ad hoc to re-run.

Number format: cells are rendered the way MT5 writes them in its report text
cells — space thousands grouping and a dot decimal separator (see the
``7 284.04 (6.06%)`` strings inside the original XLSX files). Numeric cells
are formatted from their float value; string cells pass through verbatim.
"""

from __future__ import annotations

import argparse
import html
import sys
from pathlib import Path

# isort: split

# --- import-origin guard ---
# `validation` must resolve to this checkout, not an installed package. The mechanism lives in
# scripts/import_origin.py; only the invocation is per script. scripts/ goes on sys.path - never
# the repo root, which would repair `import shared` and defeat the guard - so a direct run is
# refused (exit 2) instead of reading another tree's code. See
# tests/test_script_import_origin.py; run as:
#     python -m scripts.mt5_xlsx_report_to_html
import sys as _sys
from pathlib import Path as _path

_scripts_dir = str(_path(__file__).resolve().parent)
if _scripts_dir not in _sys.path:
    _sys.path.insert(0, _scripts_dir)
import import_origin as _guard

_guard.ensure_own_checkout("mt5_xlsx_report_to_html")
# --- end import-origin guard ---

import pandas as pd  # noqa: E402

from validation.importers import mt5_html as _mt5_html  # noqa: E402

_STAT_LABEL_MAP = _mt5_html._STAT_LABEL_MAP


def _norm(label: str) -> str:
    return label.strip().rstrip(":").strip()


def _is_stat_label(text: str) -> bool:
    n = _norm(text)
    return n in _STAT_LABEL_MAP or n.rstrip(" :") in _STAT_LABEL_MAP


def _mt5_float(value: float) -> str:
    """Format like MT5 report text: space grouping, dot decimal."""
    if value != value or value in (float("inf"), float("-inf")):
        return ""
    if value == 0:
        return "0"
    s = repr(value)
    if "e" in s or "E" in s:
        s = f"{value:.10f}".rstrip("0")
    int_part, _, frac = s.partition(".")
    sign = ""
    if int_part.startswith("-"):
        sign, int_part = "-", int_part[1:]
    if len(int_part) > 3:
        groups = []
        while int_part:
            groups.append(int_part[-3:])
            int_part = int_part[:-3]
        int_part = " ".join(reversed(groups))
    return f"{sign}{int_part}.{frac}" if frac else f"{sign}{int_part}"


def _cell_text(value) -> str:
    if value is None or pd.isna(value):
        return ""
    if isinstance(value, str):
        return value.strip()
    if hasattr(value, "item"):
        value = value.item()
    if isinstance(value, float):
        return _mt5_float(value)
    return str(value)


def _row_cells(row) -> list[str]:
    return [_cell_text(v) for v in row.tolist()]


def _next_nonempty(cells: list[str], start: int) -> int | None:
    for i in range(start, len(cells)):
        if cells[i]:
            return i
    return None


def convert(src: Path, dst: Path) -> None:
    df = pd.read_excel(src, header=None, sheet_name=0, dtype=object)
    grid = [_row_cells(row) for _, row in df.iterrows()]

    # Locate section markers.
    orders_marker = trades_marker = ergebnisse = None
    for i, cells in enumerate(grid):
        flat = [c for c in cells if c]
        if flat == ["Orders"]:
            orders_marker = i
        elif flat == ["Trades"]:
            trades_marker = i
        elif flat == ["Ergebnisse"]:
            ergebnisse = i
    if orders_marker is None or trades_marker is None:
        raise ValueError(f"{src}: Orders/Trades markers not found")

    out: list[str] = []
    out.append("<!DOCTYPE html>")
    out.append('<html><head><meta charset="utf-8">')
    out.append("<title>Strategietesterbericht</title></head><body>")
    out.append("<table>")

    def emit_row(cells: list[str]) -> None:
        tds = "".join(f"<td>{html.escape(c)}</td>" for c in cells)
        out.append(f"<tr>{tds}</tr>")

    # --- header/meta region: rows before 'Ergebnisse' (or Orders) ---------
    meta_end = ergebnisse if ergebnisse is not None else orders_marker
    for cells in grid[:meta_end]:
        non_empty = [i for i, c in enumerate(cells) if c]
        if not non_empty:
            continue
        first = cells[non_empty[0]]
        nxt = _next_nonempty(cells, non_empty[0] + 1)
        if nxt is None:
            # Lone settings cells ("ATR_Period=5") still carry a setting;
            # lone banners ("Strategietesterbericht") carry nothing.
            if "=" in first:
                emit_row([first])
            continue
        second = cells[nxt]
        emit_row([first, second])

    # --- stats region: 'Ergebnisse' .. 'Orders' ----------------------------
    if ergebnisse is not None:
        for cells in grid[ergebnisse + 1 : orders_marker]:
            for i, c in enumerate(cells):
                if not c or not isinstance(c, str):
                    continue
                if not _is_stat_label(c):
                    continue
                nxt = _next_nonempty(cells, i + 1)
                if nxt is None:
                    continue
                emit_row([c, cells[nxt]])

    out.append("</table>")

    # --- Orders table ------------------------------------------------------
    orders_header = grid[orders_marker + 1]
    orders_end = trades_marker
    out.append("<table>")
    out.append("<tr>" + "".join(f"<th>{html.escape(c)}</th>" for c in orders_header) + "</tr>")
    for cells in grid[orders_marker + 2 : orders_end]:
        if not any(cells):
            continue
        emit_row(cells)

    out.append("</table>")

    # --- Trades/Deals table -------------------------------------------------
    deals_header = grid[trades_marker + 1]
    out.append("<table>")
    out.append("<tr>" + "".join(f"<th>{html.escape(c)}</th>" for c in deals_header) + "</tr>")
    for cells in grid[trades_marker + 2 :]:
        if not any(cells):
            continue
        emit_row(cells)

    out.append("</table>")
    out.append("</body></html>")
    dst.write_text("\n".join(out) + "\n", encoding="utf-8")
    print(f"wrote {dst}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("src", type=Path, help="MT5 .xlsx report to convert")
    parser.add_argument(
        "dst",
        type=Path,
        nargs="?",
        help="output .htm path (default: src with .htm suffix)",
    )
    args = parser.parse_args()
    dst = args.dst or args.src.with_suffix(".htm")
    convert(args.src, dst)


if __name__ == "__main__":
    sys.exit(main())
