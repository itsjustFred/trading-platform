#!/usr/bin/env python3
"""Assert that an MT5 Strategy Tester HTML report is the run we asked for.

Every silent failure in the CI flow still produces a normal-looking report:
a missing ``/portable``, a BOM in ``tester.ini``, forward slashes in
``Expert=`` (the tester falls back to the stock Moving Average sample) or a
zero-trade run. This script turns those into a loud, non-zero exit.

It reads the report without third-party dependencies (the CI job does not
install the project's Python deps) and understands both the German and the
English report labels, because the report language follows the terminal UI
language.

Usage::

    python tools/mt5_ci/inspect_report.py --report report.html \\
        --expect-expert IntradayVolatilityBreakout --min-trades 1 --json-out summary.json
"""

from __future__ import annotations

import argparse
import json
import math
import re
import sys
from collections.abc import Sequence
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

try:  # imported as a module (tests): the repo root is on sys.path
    from tools.mt5_ci import path_guard
except ImportError:  # executed as a script: its own directory is sys.path[0]
    import path_guard

LABELS: dict[str, tuple[str, ...]] = {
    "expert": ("Expert", "Expertenprogramm"),
    "symbol": ("Symbol",),
    "period": ("Period", "Periode"),
    "initial_deposit": ("Initial Deposit", "Ersteinlage"),
    "leverage": ("Leverage", "Hebel"),
    "total_trades": ("Total Trades", "Gesamtanzahl Trades"),
    "total_deals": ("Total Deals", "Anzahl Deals"),
    "total_net_profit": ("Total Net Profit", "Nettogewinn gesamt"),
    "gross_profit": ("Gross Profit", "Bruttogewinn"),
    "gross_loss": ("Gross Loss", "Bruttoverlust"),
    "profit_factor": ("Profit Factor", "Profitfaktor"),
    "bars": ("Bars", "Balken"),
    "ticks": ("Ticks",),
    "model": ("Model", "Modell"),
}

# Column labels of the deals table, German and English.
DEAL_COLUMNS: dict[str, tuple[str, ...]] = {
    "time": ("Time", "Zeit"),
    "deal": ("Deal",),
    "symbol": ("Symbol",),
    "type": ("Type", "Typ"),
    "direction": ("Direction", "Richtung"),
    "volume": ("Volume", "Volumen"),
    "price": ("Price", "Preis"),
    "order": ("Order", "Auftrag"),
    "commission": ("Commission", "Kommission"),
    "swap": ("Swap",),
    "profit": ("Profit", "Gewinn"),
    "balance": ("Balance", "Kontostand"),
    "comment": ("Comment", "Kommentar"),
}

# The stock EA the tester falls back to when Expert= cannot be resolved.
FALLBACK_EXPERT_MARKER = "moving average"

# An "Inputs:" row of the report renders each ExpertParameters line as one cell.
INPUT_LINE = re.compile(r"^([A-Za-z_]\w*)=(.*)$")


class _TableParser(HTMLParser):
    """Collect every table as a list of rows, each row a list of cell texts."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.tables: list[list[list[str]]] = []
        self._stack: list[list[list[str]]] = []
        self._cell: list[str] | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "table":
            self._stack.append([])
        elif tag == "tr" and self._stack:
            self._stack[-1].append([])
        elif tag in ("td", "th") and self._stack and self._stack[-1]:
            self._cell = []

    def handle_data(self, data: str) -> None:
        if self._cell is not None:
            self._cell.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag in ("td", "th") and self._cell is not None:
            if self._stack and self._stack[-1]:
                self._stack[-1][-1].append(" ".join("".join(self._cell).split()))
            self._cell = None
        elif tag == "table" and self._stack:
            self.tables.append(self._stack.pop())

    def take_unclosed_tables(self) -> int:
        """Move tables without an end tag to ``tables``; return their number."""
        unclosed = len(self._stack)
        self.tables.extend(self._stack)
        self._stack = []
        return unclosed


def decode_report(raw: bytes) -> str:
    """MT5 writes the report as UTF-16LE with a BOM; accept UTF-8 too."""
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        return raw.decode("utf-16")
    return raw.decode("utf-8", errors="replace")


def _normalise(label: str) -> str:
    return " ".join(label.replace(":", " ").split()).strip().lower()


def _label_set(names: tuple[str, ...]) -> set[str]:
    return {_normalise(name) for name in names}


def _cell_pairs(tables: list[list[list[str]]]) -> list[tuple[str, str]]:
    """Return (label, value) pairs from adjacent cells, in document order."""
    pairs: list[tuple[str, str]] = []
    for table in tables:
        for row in table:
            for index in range(len(row) - 1):
                label = row[index]
                value = row[index + 1]
                if label and value:
                    pairs.append((label, value))
    return pairs


def _lookup(pairs: list[tuple[str, str]], key: str) -> str | None:
    wanted = _label_set(LABELS[key])
    for label, value in pairs:
        if _normalise(label) in wanted:
            return value
    return None


def parse_number(text: str | None) -> float | None:
    """Parse a report number, tolerating thousands separators and locale.

    MT5 formats numbers in the terminal UI language: ``1 173.41`` in English,
    ``1.173,41`` in German. When both separators appear, the right-most one is
    the decimal separator; a repeated single separator is grouping. Stripping
    only the grouping separator keeps ``1.234,56`` from collapsing to
    ``123456``, which a blanket comma-to-dot replacement would do.
    """
    if not text:
        return None
    cleaned = (
        text.replace("\u00a0", "")
        .replace("\u202f", "")
        .replace(" ", "")
        .replace("%", "")
    )
    sign = ""
    if cleaned[:1] in ("+", "-"):
        sign, cleaned = cleaned[0], cleaned[1:]
    if not cleaned or not all(char.isdigit() or char in ".," for char in cleaned):
        return None
    return _parse_signed_number(sign, _collapse_separators(cleaned))


def _collapse_separators(cleaned: str) -> str:
    """Reduce a locale-formatted number to plain ``digits[.digits]`` text."""
    dot = cleaned.rfind(".")
    comma = cleaned.rfind(",")
    if dot != -1 and comma != -1:
        decimal, grouping = (".", ",") if dot > comma else (",", ".")
        return cleaned.replace(grouping, "").replace(decimal, ".")
    if dot == -1 and comma == -1:
        return cleaned
    separator = "." if dot != -1 else ","
    # "1.234.567" / "1,234,567" are grouped thousands, not decimals.
    return cleaned.replace(separator, "" if cleaned.count(separator) > 1 else ".")


def _parse_signed_number(sign: str, cleaned: str) -> float | None:
    try:
        return float(sign + cleaned)
    except ValueError:
        return None


def _find_deals_table(tables: list[list[list[str]]]) -> tuple[list[str], list[list[str]]] | None:
    """Locate the deals header row and return it with the rows that follow.

    MT5 writes the whole report into one table, so the header is a row in the
    middle rather than the first row of a table. The header is identified by
    its column labels (Time + Direction + Price + Profit). Only deals have a
    profit: the Orders table above it lacks that column, while a German Orders
    header does carry `Zeit`, `Richtung` and `Preis`.
    """
    for table in tables:
        for index, row in enumerate(table):
            normalised = [_normalise(cell) for cell in row]
            has_time = any(n in _label_set(DEAL_COLUMNS["time"]) for n in normalised)
            has_direction = any(n in _label_set(DEAL_COLUMNS["direction"]) for n in normalised)
            has_price = any(n in _label_set(DEAL_COLUMNS["price"]) for n in normalised)
            has_profit = any(n in _label_set(DEAL_COLUMNS["profit"]) for n in normalised)
            if has_time and has_direction and has_price and has_profit:
                return row, table[index + 1 :]
    return None


def _column_index(header: list[str], key: str) -> int | None:
    wanted = _label_set(DEAL_COLUMNS[key])
    for index, cell in enumerate(header):
        if _normalise(cell) in wanted:
            return index
    return None


def extract_deals(tables: list[list[list[str]]]) -> list[dict[str, Any]]:
    found = _find_deals_table(tables)
    if found is None:
        return []
    header, rows = found
    columns = {key: _column_index(header, key) for key in DEAL_COLUMNS}
    deals: list[dict[str, Any]] = []
    for row in rows:
        cells = {
            key: (row[index] if index is not None and index < len(row) else "")
            for key, index in columns.items()
        }
        if not cells["time"]:
            continue
        if cells["type"].strip().lower() == "balance":
            continue
        deals.append(
            {
                "time": cells["time"],
                "symbol": cells["symbol"],
                "type": cells["type"],
                "direction": cells["direction"],
                "volume": parse_number(cells["volume"]),
                "price": parse_number(cells["price"]),
                "order": cells["order"],
                "profit": parse_number(cells["profit"]),
                "comment": cells["comment"],
            }
        )
    return deals


def extract_inputs(tables: list[list[list[str]]]) -> dict[str, str]:
    """Return the EA inputs the tester reported, as ``{name: value}``.

    The report lists the *effective* ExpertParameters under "Inputs:". A run
    that ignored ``ExpertParameters`` still shows the EA's defaults, so
    comparing one value is the only way to tell the two apart.
    """
    inputs: dict[str, str] = {}
    for table in tables:
        for row in table:
            for cell in row:
                match = INPUT_LINE.match(cell.strip())
                if match and match.group(2).strip():
                    inputs[match.group(1)] = match.group(2).strip()
    return inputs


def summarise(report: Path) -> dict[str, Any]:
    text = decode_report(report.read_bytes())
    parser = _TableParser()
    parser.feed(text)
    parser.close()
    unclosed_tables = parser.take_unclosed_tables()
    pairs = _cell_pairs(parser.tables)

    summary: dict[str, Any] = {"report": str(report), "unclosed_tables": unclosed_tables}
    for key in LABELS:
        summary[key] = _lookup(pairs, key)
    summary["total_trades_value"] = parse_number(summary["total_trades"])
    summary["total_net_profit_value"] = parse_number(summary["total_net_profit"])
    deals = extract_deals(parser.tables)
    summary["deal_rows"] = len(deals)
    summary["deals"] = deals
    summary["inputs"] = extract_inputs(parser.tables)
    return summary


_BOOL_WORDS = {"true": True, "1": True, "false": False, "0": False}


def _values_match(expected: str, actual: str) -> bool:
    """Compare an input value, tolerating bool spellings and numeric format.

    A .set file may store a bool input as ``1``/``0`` while the report
    renders ``true``/``false`` (or vice versa); both spellings mean the
    same applied value.
    """
    if expected.strip() == actual.strip():
        return True
    expected_bool = _BOOL_WORDS.get(expected.strip().lower())
    actual_bool = _BOOL_WORDS.get(actual.strip().lower())
    if (
        expected_bool is not None
        and actual_bool is not None
        and ("true" in expected.lower() or "false" in expected.lower()
             or "true" in actual.lower() or "false" in actual.lower())
    ):
        return expected_bool == actual_bool
    expected_number = parse_number(expected)
    actual_number = parse_number(actual)
    return (
        expected_number is not None
        and actual_number is not None
        and math.isclose(expected_number, actual_number, rel_tol=0.0, abs_tol=1e-9)
    )


def _check_expert(summary: dict[str, Any], expect_expert: str | None) -> list[str]:
    failures: list[str] = []
    expert = (summary.get("expert") or "").strip()
    if not expert:
        failures.append("report has no Expert/Expertenprogramm field")
    elif expect_expert and expect_expert.lower() not in expert.lower():
        failures.append(f"report expert {expert!r} does not contain {expect_expert!r}")
    if expert and FALLBACK_EXPERT_MARKER in expert.lower() and (
        expect_expert is None or FALLBACK_EXPERT_MARKER not in expect_expert.lower()
    ):
        failures.append(
            f"report expert {expert!r} is the stock sample: Expert= in tester.ini "
            "was not resolved (backslashes? wrong MQL5\\Experts path?)"
        )
    return failures


def _check_symbol_and_trades(
    summary: dict[str, Any],
    expect_symbol: str | None,
    min_trades: int,
) -> list[str]:
    failures: list[str] = []
    if expect_symbol:
        symbol = (summary.get("symbol") or "").strip()
        if symbol.lower() != expect_symbol.lower():
            failures.append(f"report symbol {symbol!r} != expected {expect_symbol!r}")

    trades = summary.get("total_trades_value")
    if trades is None:
        failures.append("report has no Total Trades/Gesamtanzahl Trades field")
    elif trades < min_trades:
        failures.append(f"report has {int(trades)} trades, expected at least {min_trades}")

    # Independent of the floor: a report that states trades has deals, so
    # finding none means the deals table was not recognised.
    if trades and not summary.get("deals"):
        failures.append(f"report totals {int(trades)} trades but no deals were found in it")
    elif min_trades > 0 and not summary.get("deals"):
        failures.append("report has no deals table rows")
    return failures


def _check_structure(summary: dict[str, Any]) -> list[str]:
    unclosed = summary.get("unclosed_tables") or 0
    if not unclosed:
        return []
    return [
        f"report has {unclosed} table(s) that are never closed: "
        "the file is cut off or malformed"
    ]


def _check_inputs(
    summary: dict[str, Any], expect_inputs: Sequence[str]
) -> list[str]:
    failures: list[str] = []
    inputs = summary.get("inputs") or {}
    for item in expect_inputs:
        key, separator, expected = item.partition("=")
        key = key.strip()
        if not separator or not key:
            failures.append(f"--expect-input {item!r} is not KEY=VALUE")
            continue
        actual = inputs.get(key)
        if actual is None:
            failures.append(
                f"report has no input {key!r}: ExpertParameters was not loaded "
                "(check MQL5\\Profiles\\Tester and the .set file name)"
            )
        elif not _values_match(expected, actual):
            failures.append(f"report input {key}={actual!r}, expected {expected.strip()!r}")
    return failures


def _export_row_count(path: Path) -> int | None:
    """Data rows in a TradeExport CSV (header + one row per closed position).

    Returns None when the file is empty — a zero-byte export is breakage,
    not "zero trades".
    """
    try:
        text = path.read_bytes().decode("utf-8", errors="replace")
    except OSError:
        return None
    lines = [line for line in text.splitlines() if line.strip()]
    if not lines:
        return None
    return max(len(lines) - 1, 0)


def _check_export(
    summary: dict[str, Any], trades_csv: Path | None
) -> list[str]:
    """Assert the exported deal rows match the report's trade count.

    A broken TradeExport injection still yields a normal-looking report;
    the only tell is ``te_trades.csv`` holding fewer rows than the report
    claims (or being empty/absent).
    """
    if trades_csv is None:
        return []
    reported = summary.get("total_trades_value")
    rows = _export_row_count(trades_csv)
    if rows is None:
        return [f"trades export {trades_csv} is empty or unreadable"]
    if reported is None:
        return ["report has no Total Trades field to compare the export against"]
    if int(reported) != rows:
        return [
            f"trades export has {rows} rows but the report totals "
            f"{int(reported)} trades — TradeExport likely broke mid-run"
        ]
    return []


def check(
    summary: dict[str, Any],
    expect_expert: str | None,
    expect_symbol: str | None,
    min_trades: int,
    expect_inputs: Sequence[str] = (),
    trades_csv: Path | None = None,
) -> list[str]:
    """Return a list of human-readable failures (empty means the run is valid)."""
    failures = _check_expert(summary, expect_expert)
    failures += _check_structure(summary)
    failures += _check_symbol_and_trades(summary, expect_symbol, min_trades)
    failures += _check_inputs(summary, expect_inputs)
    failures += _check_export(summary, trades_csv)
    return failures


def allowed_roots(raw_roots: Sequence[str]) -> tuple[Path, ...]:
    """Resolve the ``--root`` arguments, defaulting to the current directory."""
    return path_guard.allowed_roots(raw_roots)


def resolve_cli_path(raw: Path, roots: Sequence[Path], what: str) -> Path:
    """Resolve a CLI path, refusing one outside the allowed roots.

    A crafted ``--report``/``--json-out`` (``..``, absolute path, symlink
    escape) must not read or write outside the roots the caller allows, so the
    value used at the file sink is this resolved path, never the raw argument.
    """
    return path_guard.resolve_cli_path(raw, roots, what)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--report", required=True, type=Path)
    parser.add_argument("--expect-expert", default=None)
    parser.add_argument("--expect-symbol", default=None)
    # Zero trades is a valid outcome for the parity check — a divergence to
    # report, not a broken run — so 0 is the default; pass --min-trades to
    # enforce a floor in other contexts.
    parser.add_argument("--min-trades", type=int, default=0)
    parser.add_argument("--json-out", type=Path, default=None)
    parser.add_argument("--no-deals", action="store_true", help="omit deal rows from JSON")
    parser.add_argument(
        "--expect-input",
        action="append",
        default=[],
        metavar="KEY=VALUE",
        help="assert the tester loaded this ExpertParameters input (repeatable)",
    )
    parser.add_argument(
        "--trades-csv",
        type=Path,
        default=None,
        help="TradeExport te_trades.csv; its row count must equal the "
        "report's Total Trades (catches a broken export injection)",
    )
    parser.add_argument(
        "--root",
        action="append",
        default=[],
        metavar="DIR",
        help="allowed root for --report/--json-out (repeatable, default: current directory)",
    )
    args = parser.parse_args(argv)

    try:
        roots = allowed_roots(args.root)
        report_path = resolve_cli_path(args.report, roots, "--report")
        json_out = (
            resolve_cli_path(args.json_out, roots, "--json-out") if args.json_out else None
        )
        trades_csv = (
            resolve_cli_path(args.trades_csv, roots, "--trades-csv")
            if args.trades_csv
            else None
        )
    except ValueError as exc:
        print(f"inspect_report: {exc}", file=sys.stderr)
        return 2

    if not report_path.is_file():
        print(f"inspect_report: report not found: {report_path}", file=sys.stderr)
        return 1

    summary = summarise(report_path)
    failures = check(
        summary,
        args.expect_expert,
        args.expect_symbol,
        args.min_trades,
        args.expect_input,
        trades_csv,
    )

    printable = dict(summary)
    if args.no_deals:
        printable.pop("deals", None)
    print(json.dumps(printable, indent=2, ensure_ascii=False))

    if json_out is not None:
        json_out.parent.mkdir(parents=True, exist_ok=True)
        json_out.write_text(json.dumps(printable, indent=2, ensure_ascii=False), encoding="utf-8")

    if failures:
        for failure in failures:
            print(f"inspect_report: FAIL {failure}", file=sys.stderr)
        return 1
    print(
        "inspect_report: OK "
        f"expert={summary.get('expert')!r} symbol={summary.get('symbol')!r} "
        f"trades={int(summary.get('total_trades_value') or 0)} "
        f"deals={summary.get('deal_rows')}",
        file=sys.stderr,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
