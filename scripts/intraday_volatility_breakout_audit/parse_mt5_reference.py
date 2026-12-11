"""MT5 reference parser (audit): logs + HTML report -> per-trade CSVs + parity check.

Reproduces the reference side of the strategy-test-audit for
IntradayVolatilityBreakout without re-running MetaTrader:

  python parse_mt5_reference.py --reference-dir <dir>   (run from this audit/ directory)

The reference directory is taken from ``--reference-dir``, or from the
``TRADING_PLATFORM_REFERENCES`` environment variable when the flag is absent
(the flag wins if both are set). There is no built-in default: a missing or
non-existent directory is an error.

Inputs (read-only):
  <reference-dir>/{mt5-eurusd-h1,mt5-nas100-m15,mt5-sp500-m1}/*.log
  strategies/intraday_volatility_breakout/reference/{EURUSD_H1,NAS100_M15,SP500_M1}.htm

Outputs (beside this script, git-ignored via data/ — pass --out to override):
  mt5_trades_{eurusd,nas100,sp500}.csv   (deal-paired, USD-denominated PnL)
  html_trades_{eurusd,nas100,sp500}.csv  (in/out-paired, EUR-denominated net)

Checks performed (fail loudly on mismatch):
  - deal tickets strictly sequential, volumes pair up, opened-lines match deals
  - log totals equal final-balance deltas (contract 100000 / 1 / 1)
  - report per-trade (time/dir/prices) equals log deals; report net sums
    equal the official summary stats (PF/WR/gross) to the cent
"""

from __future__ import annotations

import argparse
import logging
import math
import os
import pathlib
import re
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2]))

from bs4 import BeautifulSoup  # noqa: E402

# The audit script shares the importer's locale-aware number parsing and
# locale detection; the helpers module is private to validation.importers
# by design.
from validation.importers._numbers import (  # noqa: E402, PLC2701
    is_ambiguous_dot_grouped,
    parse_locale_number,
)
from validation.importers.mt5_html import (  # noqa: E402
    decode_report_html,
    detect_report_locale_cells,
)

REFERENCE_ENV_VAR = "TRADING_PLATFORM_REFERENCES"

logger = logging.getLogger(__name__)
SCRIPT_DIR = pathlib.Path(__file__).resolve().parent
REFERENCE_DIR = (
    SCRIPT_DIR.parents[1] / "strategies" / "intraday_volatility_breakout" / "reference"
)

JOBS = {
    "eurusd": ("mt5-eurusd-h1/eurusd_h1.log", "EURUSD_H1.htm", 100000.0),
    "nas100": ("mt5-nas100-m15/nas100_m15.log", "NAS100_M15.htm", 1.0),
    "sp500": ("mt5-sp500-m1/sp500_m1.log", "SP500_M1.htm", 1.0),
}

DEAL_RE = re.compile(
    r"(\d{4}\.\d{2}\.\d{2} \d{2}:\d{2}:\d{2})\s+deal #(\d+) (buy|sell) ([\d.]+) \S+ at ([\d.]+)"
)
OPEN_RE = re.compile(
    r"(\d{4}\.\d{2}\.\d{2} \d{2}:\d{2}:\d{2})\s+(Long|Short) opened @ ([\d.]+) "
    r"\| Lots: ([\d.]+) \| SL: ([\d.]+)"
)


def _read_log(path: pathlib.Path) -> list[str]:
    return path.read_bytes().decode("utf-16", errors="replace").splitlines()


def _resolve_reference_dir(raw: str | None) -> pathlib.Path:
    """Return the MT5 reference directory from ``--reference-dir`` or the env var.

    The CLI value wins over ``TRADING_PLATFORM_REFERENCES``. Raises
    ``ValueError`` when neither is set, when either is blank (an empty value
    would resolve to the current working directory and silently audit the
    wrong logs), or when the directory does not exist, so the audit never
    reads a machine-specific default by accident.
    """
    # Not ``raw or os.environ.get(...)``: an explicitly passed empty flag must
    # not be read as "flag absent" and resurrect the env var.
    value = raw if raw is not None else os.environ.get(REFERENCE_ENV_VAR)
    if not value:
        raise ValueError(
            f"no MT5 reference directory: pass --reference-dir or set {REFERENCE_ENV_VAR}"
        )
    ref = pathlib.Path(value).expanduser().resolve()
    if not ref.exists():
        raise ValueError(f"MT5 reference directory does not exist: {ref}")
    if not ref.is_dir():
        raise ValueError(f"MT5 reference directory is not a directory: {ref}")
    return ref


def _resolve_output_dir(raw: str) -> pathlib.Path:
    """Resolve the ``--out`` CLI argument and confine it (S8707).

    The argument must resolve inside the current working directory or the
    audit directory next to this script; anything else raises ``ValueError``
    instead of letting a crafted ``--out`` (``..``, absolute path,
    symlink escape) redirect output writes elsewhere.
    """
    candidate = pathlib.Path(raw).expanduser().resolve()
    allowed = (pathlib.Path.cwd().resolve(), SCRIPT_DIR.resolve())
    if not any(candidate == base or base in candidate.parents for base in allowed):
        raise ValueError(f"--out {raw!r} escapes the allowed output bases")
    return candidate


def _output_csv_path(out_dir: pathlib.Path, filename: str) -> pathlib.Path:
    """Join a constant output filename onto a validated output dir (S8707).

    Re-checks containment of the final path so every file sink carries its
    own guard even if ``out_dir`` was built elsewhere.
    """
    base = out_dir.resolve()
    candidate = (base / filename).resolve()
    if candidate.parent != base:
        raise ValueError(f"refusing to write outside {base}: {filename!r}")
    return candidate


def parse_log_trades(log_path: pathlib.Path, contract: float) -> list[dict]:
    lines = _read_log(log_path)
    deals, opens = [], {}
    for line in lines:
        if "deal #" in line and "\tTrades\t" in line:
            m = DEAL_RE.search(line)
            if m:
                deals.append(
                    {
                        "time": m.group(1),
                        "deal": int(m.group(2)),
                        "side": m.group(3),
                        "vol": float(m.group(4)),
                        "price": float(m.group(5)),
                    }
                )
        if "opened @" in line:
            m = OPEN_RE.search(line)
            if m:
                opens[m.group(1)] = (
                    m.group(2),
                    float(m.group(3)),
                    float(m.group(4)),
                    float(m.group(5)),
                )
    if len(deals) % 2:
        raise ValueError(f"{log_path}: odd deal count {len(deals)}")
    tickets = [d["deal"] for d in deals]
    if tickets != list(range(tickets[0], tickets[0] + len(tickets))):
        raise ValueError(f"{log_path}: deal tickets not sequential")

    trades = []
    for i in range(0, len(deals), 2):
        d_in, d_out = deals[i], deals[i + 1]
        if d_in["vol"] != d_out["vol"]:
            raise ValueError(f"{log_path}: volume mismatch at deal {d_in['deal']}")
        if d_out["side"] == d_in["side"]:
            raise ValueError(
                f"{log_path}: same-side deal pair at {d_in['time']}: "
                f"deals {d_in['deal']}/{d_out['deal']} are both "
                f"{d_in['side']!r} (entry/exit must be opposite sides)"
            )
        direction = "LONG" if d_in["side"] == "buy" else "SHORT"
        sign = 1 if direction == "LONG" else -1
        pnl = sign * (d_out["price"] - d_in["price"]) * d_in["vol"] * contract
        metric = opens.get(d_in["time"], (None, None, None, None))
        side, open_price, lots, sl = metric[0], metric[1], metric[2], metric[3]
        if side is None or lots is None:
            raise ValueError(f"{log_path}: open line missing for {d_in['time']}")
        expected_side = "Long" if d_in["side"] == "buy" else "Short"
        if side != expected_side:
            raise ValueError(
                f"{log_path}: open side mismatch at {d_in['time']}: "
                f"{side!r} vs {expected_side!r}"
            )
        if open_price is None or not math.isclose(
            open_price, d_in["price"], rel_tol=1e-9, abs_tol=1e-9
        ):
            raise ValueError(
                f"{log_path}: open price mismatch at {d_in['time']}: "
                f"{open_price!r} vs {d_in['price']!r}"
            )
        # Tolerance (not ==): the EA logs Lots with a JS-float repr
        # (e.g. 1.6600000000000001) while deals log 1.66.
        if not math.isclose(lots, d_in["vol"], rel_tol=1e-9, abs_tol=1e-9):
            raise ValueError(
                f"{log_path}: open lots mismatch at {d_in['time']}: "
                f"{lots!r} vs {d_in['vol']!r}"
            )
        tol = abs(d_in["price"]) * 1e-5 + 1e-9
        reason = "sl" if abs(d_out["price"] - sl) <= tol else "time"
        trades.append(
            {
                "entry_time": d_in["time"],
                "exit_time": d_out["time"],
                "dir": direction,
                "vol": d_in["vol"],
                "entry": d_in["price"],
                "exit": d_out["price"],
                "sl": sl,
                "lots": lots,
                "pnl": pnl,  # full float precision (matches raw deal arithmetic)
                "reason": reason,
            }
        )
    # final balance cross-check
    finals = [line for line in lines if "final balance" in line]
    if finals:
        reported = float(finals[0].split("final balance")[1].split()[0])
        implied = 100000.0 + sum(t["pnl"] for t in trades)
        if abs(reported - implied) > 0.25:
            raise ValueError(
                f"{log_path}: balance mismatch reported={reported} implied={implied:.2f}"
            )
    return trades


def _report_tables(report_path: pathlib.Path) -> list[list[list[str]]]:
    """Read an MT5 HTML report into per-table row/cell text grids."""
    text = decode_report_html(report_path.read_bytes())
    soup = BeautifulSoup(text, "lxml")
    tables = []
    for table in soup.find_all("table"):
        rows = []
        for tr in table.find_all("tr"):
            cells = [
                c.get_text(" ", strip=True)
                for c in tr.find_all(["td", "th"])
            ]
            if cells:
                rows.append(cells)
        if rows:
            tables.append(rows)
    return tables


def _value_after_label(row: list[str], label_index: int) -> str | None:
    """First non-empty cell to the right of the label cell in ``row``."""
    for cell in row[label_index + 1 :]:
        if cell.strip():
            return cell.strip()
    return None


def _find_summary_value(tables: list[list[list[str]]], label: str) -> str | None:
    # Prefix matching is allowed ("Gewonnene Trades" heads the longer cell
    # "Gewonnene Trades (in % von Gesamt):"), but only at a word boundary so
    # a label cannot latch onto an unrelated longer label. Every match must
    # yield the same value, otherwise the report layout is ambiguous and the
    # cross-check must not silently pick one.
    matches: list[str | None] = []
    for table in tables:
        for row in table:
            for j, cell in enumerate(row):
                text = cell.strip()
                if text != label and not (
                    text.startswith(label)
                    and text[len(label) : len(label) + 1] in (" ", "(", ":")
                ):
                    continue
                matches.append(_value_after_label(row, j))
    distinct = set(matches)
    if len(distinct) > 1:
        raise ValueError(
            f"summary label {label!r} matched cells with different values: "
            f"{sorted(v for v in distinct if v is not None)!r}"
        )
    return matches[0] if matches else None


def parse_report_summary(report_path: pathlib.Path) -> dict:
    """Extract the official MT5 report summary block (label -> raw value).

    Labels sit in one cell, the value in the next non-empty cell of the same
    row (the MT5 report is a two-column label/value grid). Missing labels
    raise — an unexpected report layout must not silently skip the financial
    cross-check.
    """
    labels = {
        "net": "Nettogewinn gesamt:",
        "gross_profit": "Bruttogewinn:",
        "gross_loss": "Bruttoverlust:",
        "profit_factor": "Profitfaktor:",
        "trade_count": "Gesamtanzahl Trades:",
        "won": "Gewonnene Trades",
    }
    tables = _report_tables(report_path)
    summary: dict = {}
    for key, label in labels.items():
        found = _find_summary_value(tables, label)
        if found is None:
            raise ValueError(f"summary label not found: {label!r} in {report_path}")
        summary[key] = found
    return summary


def _tables_decimal_comma(tables: list[list[list[str]]]) -> bool:
    """Detect the decimal convention exactly as the importer does.

    Grouped numeric cells are the sole evidence; UI labels never select a
    convention (a German report can still hold dot-decimal prices), and
    free-text comment columns are excluded so a grouped figure inside a
    comment cannot outvote the real cells.
    """
    cells = []
    for table in tables:
        comment_col = _comment_column_index(table)
        for row in table:
            cells.extend(
                cell for col, cell in enumerate(row) if col != comment_col
            )
    return detect_report_locale_cells(cells)


def _comment_column_index(table: list[list[str]]) -> int | None:
    """Index of the free-text comment column in a table's header row."""
    if not table:
        return None
    header = table[0]
    for name in ("Kommentar", "Comment"):
        if name in header:
            return header.index(name)
    return None


def _report_decimal_comma(report_path: pathlib.Path) -> bool:
    return _tables_decimal_comma(_report_tables(report_path))


def _num(raw, decimal_comma: bool) -> float:
    """Parse a report number cell in the detected locale (fail loudly)."""
    text = str(raw).replace("\xa0", "").replace(" ", "").replace("%", "")
    if decimal_comma and is_ambiguous_dot_grouped(text):
        # Same fail-closed rule as the importer: a bare dot-grouped cell in
        # a German-detected report cannot be resolved safely.
        raise ValueError(f"ambiguous dot-grouped report number: {raw!r}")
    parsed = parse_locale_number(text, decimal_comma=decimal_comma)
    if parsed is not None:
        return parsed
    fallback = parse_locale_number(text, decimal_comma=not decimal_comma)
    if fallback is not None:
        # Same observability as the importer: the detected convention
        # rejected this cell but the opposite one accepted it — either a
        # genuinely mixed cell or a wrong document-level detection.
        logger.warning(
            "Report cell %r did not parse under the detected number locale "
            "(decimal_comma=%s); fell back to the opposite convention",
            raw,
            decimal_comma,
        )
        return fallback
    raise ValueError(f"unparseable report number: {raw!r}")


def _summary_number(raw, decimal_comma: bool) -> float:
    return _num(raw, decimal_comma)


def _summary_won_fraction(raw) -> float:
    """``"222 (45.12%)"`` (won count with percent share) -> 0.4512."""
    text = str(raw).replace("\xa0", "").replace(" ", "")
    match = re.search(r"\(([\d.,]+)%\)", text)
    if not match:
        raise ValueError(f"cannot parse won-percentage from {raw!r}")
    return float(match.group(1).replace(",", ".")) / 100.0


def _is_trades_table(table: list[list[str]]) -> bool:
    header = table[0] if table else []
    return "Zeit" in header and "Gewinn" in header and "Richtung" in header


def _find_trades_table(
    tables: list[list[list[str]]], report_path: pathlib.Path
) -> list[list[str]]:
    for table in tables:
        if _is_trades_table(table):
            return table
    raise ValueError(f"{report_path}: trades block not found")


def _deal_id_column(idx: dict[str, int]) -> str:
    # Mirror the importer: only Trade/Deal may key position rows —
    # "Auftrag" is the per-fill order ticket and would misgroup partials.
    for col in ("Trade", "Deal"):
        if col in idx:
            return col
    raise ValueError(
        "deals table has no Trade/Deal position-id column; refusing to "
        "pair fills by order ticket"
    )


def _deal_rows(trades_table: list[list[str]]) -> list[dict]:
    header = trades_table[0]
    idx = {name: header.index(name) for name in header}
    deal_col = _deal_id_column(idx)
    width = max(idx.values())
    body = []
    for row in trades_table[1:]:
        if len(row) <= width:
            # MT5 omits trailing empty cells; a date-leading row narrower
            # than the header is a deal row missing only trailing blanks,
            # so pad it back rather than dropping the trade. Anything else
            # short is section furniture and stays skipped.
            if not (
                row
                and re.match(r"\d{4}[.\-]\d{2}[.\-]\d{2}", row[0].strip())
            ):
                continue
            row = row + [""] * (width + 1 - len(row))
        record = {name: row[i].strip() for name, i in idx.items() if i < len(row)}
        if record.get("Zeit") and record.get(deal_col):
            body.append(record)
    return [r for r in body if r.get("Typ") != "balance"]


def _paired_trade(a: dict, b: dict, decimal_comma: bool) -> dict:
    net = (
        _num(b["Gewinn"], decimal_comma)
        + _num(b["Kommission"], decimal_comma)
        + _num(b["Swap"], decimal_comma)
    )
    return {
        "entry_time": a["Zeit"],
        "exit_time": b["Zeit"],
        "dir": "LONG" if a["Typ"] == "buy" else "SHORT",
        "vol": _num(a["Volumen"], decimal_comma),
        "entry": _num(a["Preis"], decimal_comma),
        "exit": _num(b["Preis"], decimal_comma),
        "swap": _num(b["Swap"], decimal_comma),
        "profit": _num(b["Gewinn"], decimal_comma),
        "net": round(net, 2),
    }


def parse_report_trades(
    report_path: pathlib.Path, decimal_comma: bool | None = None
) -> list[dict]:
    tables = _report_tables(report_path)
    if decimal_comma is None:
        decimal_comma = _tables_decimal_comma(tables)
    trades_table = _find_trades_table(tables, report_path)
    body = _deal_rows(trades_table)
    if not body:
        raise ValueError(f"{report_path}: no trades parsed")
    entries = [r["Richtung"] for r in body[0::2]]
    exits = [r["Richtung"] for r in body[1::2]]
    if entries != ["in"] * len(entries) or exits != ["out"] * len(exits):
        raise ValueError(f"{report_path}: in/out alternation broken")
    trades = []
    for i in range(0, len(body), 2):
        a, b = body[i], body[i + 1]
        # This export has no shared position-id column ("Trade" is the
        # per-deal ticket), so pairing rests on alternation + volume. A
        # closing deal must also oppose the entry side, which rules out
        # pairing an entry with an unrelated same-size exit.
        if {a["Typ"], b["Typ"]} != {"buy", "sell"}:
            raise ValueError(
                f"{report_path}: entry/exit sides do not oppose at row {i}"
            )
        if _num(a["Volumen"], decimal_comma) != _num(b["Volumen"], decimal_comma):
            raise ValueError(f"{report_path}: volume mismatch at row {i}")
        trades.append(_paired_trade(a, b, decimal_comma))
    return trades


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default=str(SCRIPT_DIR))
    ap.add_argument(
        "--reference-dir",
        default=None,
        help=f"directory holding the MT5 reference logs (default: ${REFERENCE_ENV_VAR})",
    )
    args = ap.parse_args()
    try:
        ref = _resolve_reference_dir(args.reference_dir)
    except ValueError as exc:
        ap.error(str(exc))
    out = _resolve_output_dir(args.out)
    out.mkdir(parents=True, exist_ok=True)

    ok = True
    for name, (log_rel, report_name, contract) in JOBS.items():
        log_trades = parse_log_trades(ref / log_rel, contract)
        report_path = REFERENCE_DIR / report_name
        decimal_comma = _report_decimal_comma(report_path)
        report_trades = parse_report_trades(report_path, decimal_comma)

        import csv as _csv

        with open(_output_csv_path(out, f"mt5_trades_{name}.csv"), "w", newline="") as f:
            w = _csv.DictWriter(f, fieldnames=list(log_trades[0].keys()), lineterminator="\n")
            w.writeheader()
            w.writerows(log_trades)
        with open(_output_csv_path(out, f"html_trades_{name}.csv"), "w", newline="") as f:
            w = _csv.DictWriter(f, fieldnames=list(report_trades[0].keys()), lineterminator="\n")
            w.writeheader()
            w.writerows(report_trades)

        # cross-check: same trade keys and prices (entry AND exit times,
        # direction, prices). Volume is deliberately NOT compared: the log
        # trades come from the USD runs and the report trades from the EUR
        # runs (separate backtests with independent sizing), so volumes
        # legitimately differ between the two sources.
        log_keys = [
            (t["entry_time"], t["exit_time"], t["dir"], t["entry"], t["exit"])
            for t in log_trades
        ]
        report_keys = [
            (t["entry_time"], t["exit_time"], t["dir"], t["entry"], t["exit"])
            for t in report_trades
        ]
        match = log_keys == report_keys
        log_total = sum(t["pnl"] for t in log_trades)
        report_net = sum(t["net"] for t in report_trades)
        wins = sum(1 for t in log_trades if t["pnl"] > 0)
        status = "OK" if match else "MISMATCH"
        if not match:
            ok = False

        # report financial data vs the report's own official summary block:
        # every computed aggregate must reproduce the printed stats to the
        # cent (net, gross profit/loss, PF, trade count, win rate).
        # MT5 computes the summary on the NET per-trade result (Gewinn +
        # Kommission + Swap), so the gross classification uses `net`, not
        # the raw `Gewinn` column.
        summary = parse_report_summary(report_path)
        gross_profit = sum(t["net"] for t in report_trades if t["net"] > 0)
        gross_loss = sum(t["net"] for t in report_trades if t["net"] < 0)
        report_wins = sum(1 for t in report_trades if t["net"] > 0)
        pf = abs(gross_profit / gross_loss) if gross_loss else float("inf")
        wr = report_wins / len(report_trades) if report_trades else 0.0
        summary_checks = {
            "net": (
                report_net,
                _summary_number(summary["net"], decimal_comma),
                0.01,
            ),
            "gross_profit": (
                gross_profit,
                _summary_number(summary["gross_profit"], decimal_comma),
                0.01,
            ),
            "gross_loss": (
                gross_loss,
                _summary_number(summary["gross_loss"], decimal_comma),
                0.01,
            ),
            "profit_factor": (
                pf,
                _summary_number(summary["profit_factor"], decimal_comma),
                1e-4,
            ),
            "trade_count": (
                float(len(report_trades)),
                _summary_number(summary["trade_count"], decimal_comma),
                0.0,
            ),
            "win_rate": (wr, _summary_won_fraction(summary["won"]), 1e-4),
        }
        summary_ok = True
        for check_name, (computed, reported, tol) in summary_checks.items():
            if abs(computed - reported) > tol:
                summary_ok = False
                ok = False
                print(
                    f"  {name} SUMMARY MISMATCH {check_name}: "
                    f"computed={computed:.6f} reported={reported:.6f}",
                    flush=True,
                )
        print(
            f"{name}: n={len(log_trades)} log_total={log_total:,.2f} "
            f"report_net={report_net:,.2f} wins={wins} report==log: {status} "
            f"summary: {'OK' if summary_ok else 'MISMATCH'}",
            flush=True,
        )
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
