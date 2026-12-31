"""MT5 Strategy Tester HTML importer (German and English UI)."""

from __future__ import annotations

import logging
import math
import re
from datetime import datetime, timezone, tzinfo
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import pandas as pd
from bs4 import BeautifulSoup

from shared.broker_clock import BrokerClock, resolve_broker_clock
from shared.models import Trade, TradeExit
from validation.importers._numbers import (
    detect_decimal_comma_evidence,
    is_ambiguous_dot_grouped,
    parse_locale_number,
)
from validation.importers._pairing import (
    closed_positions,
    entry_side_scope,
    group_position_fills,
    position_fill_summary,
)
from validation.importers.base import BaseImporter
from validation.reference import ValidationReference

logger = logging.getLogger(__name__)


def decode_report_html(raw_bytes: bytes) -> str:
    """Decode an MT5 HTML report: UTF-16 by BOM, else UTF-8 (BOM stripped).

    utf-8-sig also accepts plain UTF-8 and strips a UTF-8 BOM, which would
    otherwise stick to the first cell's label. Decoding is strict: a
    truncated or corrupt report must fail loudly rather than import
    replacement characters as labels or numbers. A UTF-16 export missing
    its BOM still interleaves NUL bytes through ASCII-range text, which is
    detected structurally before UTF-8 is attempted.
    """
    if raw_bytes.startswith((b"\xff\xfe", b"\xfe\xff")):
        return raw_bytes.decode("utf-16")
    head = raw_bytes[:512]
    half = len(head[1::2])
    if half:
        if head[1::2].count(0) > half * 0.8:
            return raw_bytes.decode("utf-16-le")
        if head[0::2].count(0) > half * 0.8:
            return raw_bytes.decode("utf-16-be")
    return raw_bytes.decode("utf-8-sig")


def detect_report_locale_cells(cells: list[str]) -> bool:
    """Return True only when cells prove German decimal-comma formatting.

    Grouped numeric cells are the sole evidence: ``"1.234,56"`` selects
    German, ``"12,345.67"`` selects ASCII. Conflicting evidence raises
    ``ValueError`` (fail closed); no evidence defaults to ASCII — UI
    labels are never number-locale evidence, because a German report can
    still contain dot-decimal prices like ``"151.085"``.
    """
    evidence = detect_decimal_comma_evidence(cells)
    if evidence is None:
        # ASCII is the designed default, but a German report whose cells
        # carry no grouped numbers would parse dot decimals wrong — make
        # the assumption observable rather than silent.
        logger.warning(
            "No grouped numeric evidence for number-locale detection; "
            "assuming ASCII convention"
        )
    return evidence is True


# Known stat labels (German and English) → canonical keys
_STAT_LABELS = [
    ("Gesamtanzahl Trades", "total_trades"),
    ("Gewonnene Trades (in % von Gesamt)", "winners_with_pct"),
    ("Verlorene Trades (in % von Gesamt)", "losers_with_pct"),
    ("Profitfaktor", "profit_factor"),
    ("Sharpe-Ratio", "sharpe_ratio"),
    ("Nettogewinn gesamt", "total_pnl"),
    ("Rückgang Kontostand relativ", "max_drawdown_pct"),
    ("Rückgang Kontostand absolut", "max_drawdown_abs"),
    ("Rückgang Kontostand maximal", "max_drawdown_max"),
    ("Rückgang Equity relativ", "max_drawdown_equity_pct"),
    ("Rückgang Equity absolut", "max_drawdown_equity_abs"),
    ("Rückgang Equity maximal", "max_drawdown_equity_max"),
    ("Durchschnitt Gewinntrade", "avg_winner"),
    ("Durchschnitt Verlusttrade", "avg_loser"),
    ("Maximum Gewinntrades in Folge", "max_consecutive_wins"),
    ("Maximum Gewinntrades in Folge (Gewinn in", "max_consecutive_wins"),
    ("Maximum Verlusttrades in Folge", "max_consecutive_losses"),
    ("Maximum Verlusttrades in Folge (Verlust ", "max_consecutive_losses"),
    ("Bruttogewinn", "gross_profit"),
    ("Bruttoverlust", "gross_loss"),
    ("Erholungsfaktor", "recovery_factor"),
    ("Erwartetes Ergebnis", "expected_payoff"),
    ("AHPR", "ahpr"),
    ("GHPR", "ghpr"),
    ("Korrelation (Profit,MFE)", "corr_profit_mfe"),
    ("Korrelation (Profit,MAE)", "corr_profit_mae"),
    ("LR Korrelation", "lr_correlation"),
    ("LR Standardfehler", "lr_std_error"),
    ("Minimale Positionshaltedauer", "min_holding_time"),
    ("Maximale Positionshaltedauer", "max_holding_time"),
    ("Sell-Positionen (davon gewonnen %)", "sell_positions"),
    ("Buy-Positionen (davon gewonnen %)", "buy_positions"),
    ("Anzahl Deals", "total_deals"),
    ("Größter Gewinntrade", "max_winner"),
    ("Größter Verlusttrade", "max_loser"),
    ("Durchschnitt Gewinntrades in Folge", "avg_consecutive_wins"),
    ("Durchschnitt Verlusttrades in Folge", "avg_consecutive_losses"),
    # English UI (report language follows the terminal UI language; CI runs an
    # English windows-latest runner).
    ("Total Trades", "total_trades"),
    ("Profit Trades (% of total)", "winners_with_pct"),
    ("Loss Trades (% of total)", "losers_with_pct"),
    ("Total Net Profit", "total_pnl"),
    ("Profit Factor", "profit_factor"),
    ("Sharpe Ratio", "sharpe_ratio"),
    ("Balance Drawdown Relative", "max_drawdown_pct"),
    ("Balance Drawdown Absolute", "max_drawdown_abs"),
    ("Balance Drawdown Maximal", "max_drawdown_max"),
    ("Equity Drawdown Relative", "max_drawdown_equity_pct"),
    ("Equity Drawdown Absolute", "max_drawdown_equity_abs"),
    ("Equity Drawdown Maximal", "max_drawdown_equity_max"),
    ("Average profit trade", "avg_winner"),
    ("Average loss trade", "avg_loser"),
    ("Maximum consecutive wins ($)", "max_consecutive_wins"),
    ("Maximum consecutive wins (count)", "max_consecutive_wins"),
    ("Maximum consecutive losses ($)", "max_consecutive_losses"),
    ("Maximum consecutive losses (count)", "max_consecutive_losses"),
    ("Average consecutive wins", "avg_consecutive_wins"),
    ("Average consecutive losses", "avg_consecutive_losses"),
    ("Gross Profit", "gross_profit"),
    ("Gross Loss", "gross_loss"),
    ("Recovery Factor", "recovery_factor"),
    ("Expected Payoff", "expected_payoff"),
    ("LR Correlation", "lr_correlation"),
    ("LR Standard Error", "lr_std_error"),
    ("Minimal position holding time", "min_holding_time"),
    ("Maximal position holding time", "max_holding_time"),
    ("Short Trades (won %)", "sell_positions"),
    ("Long Trades (won %)", "buy_positions"),
    ("Total Deals", "total_deals"),
    ("Largest profit trade", "max_winner"),
    ("Largest loss trade", "max_loser"),
    ("Correlation (Profits,MFE)", "corr_profit_mfe"),
    ("Correlation (Profits,MAE)", "corr_profit_mae"),
]

# "Label:" cells in the report header that carry metadata, not statistics.
# ``_parse_stats`` scans the same header rows as ``_parse_meta``, so these
# must not warn as unrecognised stats. Includes the fields
# ``_apply_meta_label`` consumes plus informational header fields MT5
# writes (inputs/company/currency) that are intentionally ignored.
_META_HEADER_LABELS = frozenset(
    {
        "Expertenprogramm:",
        "Expert:",
        "Symbol:",
        "Periode:",
        "Period:",
        "Ersteinlage:",
        "Initial Deposit:",
        "Hebel:",
        "Leverage:",
        "Eingaben:",
        "Inputs:",
        "Firma:",
        "Company:",
        "Währung:",
        "Currency:",
        # Strategy Tester environment rows (English UI exports): run quality
        # and tester-result metadata, not strategy statistics.
        "History Quality:",
        "Bars:",
        "Ticks:",
        "Symbols:",
        "Margin Level:",
        "Z-Score:",
        "OnTester result:",
    }
)

_STAT_LABEL_MAP: dict[str, str] = {}
for label, key in _STAT_LABELS:
    _STAT_LABEL_MAP[label.rstrip(":")] = key
    _STAT_LABEL_MAP[label] = key
    _STAT_LABEL_MAP[label.rstrip(" :")] = key

# Drawdown stats carry "pct% (absolute)" or "absolute (pct%)"; map the label
# key to (percentage key, absolute key). In each compound cell the number
# carrying '%' is the percent and the other number is the money, whichever
# order MT5 writes them (maximal rows are money-first "6 617.58 (5.52%)",
# relative rows percent-first "5.52% (6 617.58)"). The "maximal" row's money
# lands in *_max_abs; the "relativ" row's money gets its own *_rel_abs keys —
# writing either into max_drawdown_abs would clobber the separate "absolut"
# row's value.
_DRAWDOWN_KEYS: dict[str, tuple[str, str]] = {
    "max_drawdown_pct": ("max_drawdown_pct", "max_drawdown_rel_abs"),
    "max_drawdown_max": ("max_drawdown_max_pct", "max_drawdown_max_abs"),
    "max_drawdown_equity_pct": (
        "max_drawdown_equity_pct",
        "max_drawdown_equity_rel_abs",
    ),
    "max_drawdown_equity_max": (
        "max_drawdown_equity_max_pct",
        "max_drawdown_equity_max_abs",
    ),
}


def _resolve_source_timezone(source_tz: str | tzinfo | None) -> tzinfo | None:
    if source_tz is None:
        return None
    if isinstance(source_tz, tzinfo):
        return source_tz
    try:
        return ZoneInfo(str(source_tz))
    except ZoneInfoNotFoundError as exc:
        raise ValueError(f"Unknown source timezone: {source_tz}") from exc


def _resolve_report_clock(
    broker_clock: str | BrokerClock | None,
) -> BrokerClock | None:
    if broker_clock is None:
        return None
    if isinstance(broker_clock, BrokerClock):
        return broker_clock
    if not str(broker_clock).strip():
        # An empty name must not silently read server wall time as UTC.
        raise ValueError("broker_clock must name a broker clock, got an empty string")
    return resolve_broker_clock(broker_clock)


class _DealsView:
    """Resolved column layout and locale-aware cell access for a deals table."""

    def __init__(self, header: list[str], decimal_comma: bool) -> None:
        find = MT5HTMLImporter._find_col_index
        self.header = header
        self.decimal_comma = decimal_comma
        self.col_time = find(header, ["Zeit", "Time"])
        self.col_typ = find(header, ["Typ", "Type"])
        self.col_direction = find(header, ["Richtung", "Direction"])
        self.col_symbol = find(header, ["Symbol"])
        self.col_volume = find(header, ["Volumen", "Volume"])
        self.col_price = find(header, ["Preis", "Price"])
        self.col_order_id = find(header, ["Auftrag", "Order"])
        self.col_commission = find(header, ["Kommission", "Commission"])
        self.col_swap = find(header, ["Swap"])
        self.col_profit = find(header, ["Gewinn", "Profit"])
        self.col_comment = find(header, ["Kommentar", "Comment"])
        self.col_position_id = find(header, ["Trade", "Deal"])
        self._validate_columns()

    def _validate_columns(self) -> None:
        # DV-B42: direction is derived from the Typ column, so it must be
        # present.  Without this check a missing or locale-variant Typ column
        # silently relabels every trade as SHORT.
        required_columns = {
            "Zeit": self.col_time,
            "Typ": self.col_typ,
            "Richtung": self.col_direction,
            "Symbol": self.col_symbol,
            "Volumen": self.col_volume,
            "Preis": self.col_price,
            "Gewinn": self.col_profit,
        }
        missing_columns = [
            name for name, index in required_columns.items() if index is None
        ]
        if missing_columns:
            raise ValueError(
                "Trades table is missing required columns "
                "(Zeit|Time / Typ|Type / Richtung|Direction / Symbol / "
                "Volumen|Volume / Preis|Price / Gewinn|Profit): "
                + ", ".join(missing_columns)
            )

        # Optional columns degrade silently (fees -> 0, no order ticket, no
        # exit reason) when absent; make the loss observable.
        for label, index in (
            ("Kommission|Commission", self.col_commission),
            ("Swap", self.col_swap),
            ("Auftrag|Order", self.col_order_id),
            ("Kommentar|Comment", self.col_comment),
        ):
            if index is None:
                logger.warning(
                    "Trades table has no %s column; related fields default",
                    label,
                )

        # DV-B43: only a real deal/trade id may drive position
        # reconstruction: "Auftrag"/"Order" is the order ticket, which is
        # per-fill and would misgroup partial fills, so a report without
        # Trade/Deal is refused outright. The header match is deliberately
        # exact (case-insensitive): variants like "Trade #" are not
        # position ids and must not be accepted.
        if self.col_position_id is None:
            raise ValueError(
                "Trades table is missing required column (Trade|Deal): "
                "position reconstruction would collapse every trade into "
                "one position."
            )

    def _text(self, row: list[str], col: int | None, default: str = "") -> str:
        return MT5HTMLImporter._get_str(row, col, default)

    def num(
        self, row: list[str], col: int | None, default: float | None = None
    ) -> float | None:
        column_name = (
            self.header[col] if col is not None and col < len(self.header) else None
        )
        return MT5HTMLImporter._to_float(
            row,
            col,
            default,
            decimal_comma=self.decimal_comma,
            column_name=column_name,
        )

    def req_num(
        self,
        row: list[str],
        col: int | None,
        label: str,
        *,
        positive: bool = False,
    ) -> float:
        """Required numeric cell: refuse the import rather than emit a
        trade with a fabricated 0.0 price/volume/PnL. ``positive`` guards
        prices and volumes that must be finite and > 0."""
        value = self.num(row, col)
        if value is None:
            raw = row[col].strip() if col is not None and col < len(row) else ""
            if raw and self.decimal_comma and is_ambiguous_dot_grouped(raw):
                # The cell was refused as ambiguous, not absent — say so.
                raise ValueError(
                    f"MT5 report {label} cell is ambiguous under the "
                    f"German number locale: {raw!r}"
                )
            raise ValueError(
                f"MT5 report row is missing {label}: {row[0] if row else '?'}"
            )
        if positive and (not math.isfinite(value) or value <= 0.0):
            raise ValueError(
                f"MT5 report {label} must be positive and finite, "
                f"got {value!r}"
            )
        return value

    def fee_num(self, row: list[str], col: int | None, label: str) -> float:
        """Fee cell: blank means no fee, but a non-empty unparseable cell
        must not silently become 0.0."""
        if col is None or col >= len(row):
            return 0.0
        raw = row[col].strip()
        if not raw:
            return 0.0
        value = self.num(row, col)
        if value is None:
            raise ValueError(f"Unparseable {label} cell {raw!r} in MT5 report row")
        return value

    def direction_of(self, row: list[str]) -> str:
        return self._text(row, self.col_direction, "").lower()

    def position_id_of(self, row: list[str]) -> str:
        return (
            self._text(row, self.col_position_id, "")
            if self.col_position_id is not None
            else ""
        )

    def quantity_of(self, row: list[str]) -> float:
        value = self.num(row, self.col_volume)
        if value is None or not math.isfinite(value) or value <= 0.0:
            raise ValueError(
                "Trade fill quantity must be a positive finite number"
            )
        return value

    def typ_of(self, row: list[str]) -> str:
        return self._text(row, self.col_typ, "").lower()

    def symbol_of(self, row: list[str]) -> str:
        return self._text(row, self.col_symbol, "")


class MT5HTMLImporter(BaseImporter):
    """Import MT5 Strategy Tester HTML reports (German and English UI)."""

    def load(
        self,
        source: str | Path,
        source_timezone: str | tzinfo | None = None,
        *,
        broker_clock: str | BrokerClock | None = None,
        **kwargs: Any,
    ) -> ValidationReference:
        """Read an MT5 HTML report and return a ``ValidationReference``.

        Parameters
        ----------
        source:
            Path to the ``.html``/``.htm`` file.
        source_timezone:
            Optional IANA timezone name (e.g. "Europe/Athens") or ``tzinfo`` of
            the report's timestamps.
            If provided, naive timestamps will be interpreted in this timezone and
            converted to UTC. Defaults to UTC if not provided.
        broker_clock:
            Optional name of a broker server clock (``shared.broker_clock``) or
            the clock itself. A report prints ``TimeCurrent()``, i.e. the
            broker's server wall clock, which is not a civil time zone and has
            changed offsets over the years; the clock resolves every timestamp
            against its historical segments. Mutually exclusive with
            ``source_timezone``.
        **kwargs:
            Forwarded to ``BeautifulSoup`` parser selection.
        """
        path = Path(source).resolve()
        if not path.exists():
            raise FileNotFoundError(f"MT5 HTML report not found: {path}")
        if not path.is_file():
            raise ValueError(f"MT5 HTML report is not a file: {path}")

        resolved_timezone = _resolve_source_timezone(source_timezone)
        resolved_clock = _resolve_report_clock(broker_clock)
        if resolved_timezone is None and resolved_clock is None:
            logger.warning(
                "No source_timezone or broker_clock given; MT5 report "
                "timestamps are server wall time and will be read as UTC, "
                "which is almost certainly wrong for a broker report."
            )
        if resolved_timezone is not None and resolved_clock is not None:
            raise ValueError(
                "source_timezone and broker_clock are mutually exclusive: a report's "
                "timestamps are either a civil zone's wall time or a broker server clock"
            )

        # The tester writes the report as UTF-16LE with a BOM; older
        # exports and fixtures are UTF-8. Decode by BOM so neither is
        # mangled into unreadable labels.
        html_text = decode_report_html(path.read_bytes())
        soup = BeautifulSoup(html_text, kwargs.pop("features", "lxml"))

        decimal_comma = self._detect_report_locale(soup)

        meta, settings, stats = self._report_header(soup, decimal_comma)
        raw_metadata = {
            "parsed_meta": meta,
            "parsed_stats": stats,
            "source_timezone": (
                str(resolved_timezone or timezone.utc) if resolved_clock is None else None
            ),
            "broker_clock": resolved_clock.name if resolved_clock is not None else None,
        }

        # Locate the Orders and Deals sections. The tester writes one
        # table for the whole report, so a section starts at its header
        # row (identified by its columns) and ends at the next row that is
        # not a data row.
        orders_rows = self._find_section_with_header(soup, "orders")
        deals_rows = self._find_section_with_header(soup, "deals")

        if orders_rows is None:
            raise ValueError("Could not locate 'Orders' table in the HTML report.")
        if deals_rows is None:
            raise ValueError("Could not locate 'Trades' table in the HTML report.")

        sltp_map = self._build_sltp_map(orders_rows, decimal_comma=decimal_comma)
        trades, fill_summary = self._build_trades(
            deals_rows,
            sltp_map,
            resolved_timezone,
            resolved_clock,
            decimal_comma=decimal_comma,
        )
        raw_metadata["position_fills"] = fill_summary
        # ``open_positions`` is a backward-compatible alias for the same
        # summary dict (the retired XLSX importer exposed that key name).
        raw_metadata["open_positions"] = fill_summary
        if fill_summary.get("open_position_count_including_partial"):
            logger.warning(
                "MT5 HTML report ends with %d open or partial position(s): %s",
                fill_summary["open_position_count_including_partial"],
                fill_summary["open_position_ids"],
            )
        if fill_summary.get("orphan_exit_count"):
            logger.warning(
                "MT5 HTML report contains %d orphan exit position(s)",
                fill_summary["orphan_exit_count"],
            )

        return ValidationReference(
            strategy_name=meta.get("strategy_name", "unknown"),
            source_framework="mt5_html",
            symbol=meta.get("symbol", ""),
            timeframe=meta.get("timeframe", ""),
            settings=settings,
            trades=trades,
            stats=stats,
            raw_metadata=raw_metadata,
            source_path=str(path.resolve()),
        )

    def _report_header(
        self, soup: BeautifulSoup, decimal_comma: bool
    ) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
        """Parse meta, settings and stats from the rows before the first
        Orders/Deals section header.

        Meta, settings and stats live in the report header, before the
        Orders/Deals sections. Bound those scans to the rows preceding the
        first section header so a deal comment cannot impersonate a label
        (single-table reports share one <table> for everything).
        """
        all_rows = list(soup.find_all("tr"))
        section_start = len(all_rows)
        for index, tr in enumerate(all_rows):
            header_cells = [
                cell.get_text(strip=True) for cell in tr.find_all(("td", "th"))
            ]
            if MT5HTMLImporter._section_header_kind(header_cells) is not None:
                section_start = index
                break
        header_rows = all_rows[:section_start]

        meta = self._parse_meta(header_rows, decimal_comma=decimal_comma)
        settings = meta.pop("settings", {})
        stats = self._parse_stats(
            header_rows,
            initial_capital=meta.get("initial_capital"),
            decimal_comma=decimal_comma,
        )
        return meta, settings, stats

    # ── helpers ───────────────────────────────────────────────────────────

    @staticmethod
    def _locale_evidence_cells(soup: BeautifulSoup) -> list[str]:
        """Collect number-locale evidence cells from every report table.

        Free-text comment columns are not number evidence: a grouped figure
        inside a comment must not outvote the real cells (mirrors
        ``_resolve_table_locale``'s ``exclude_col``).
        """
        cells: list[str] = []
        header_done = False
        for table in soup.find_all("table"):
            table_cells, header_done = MT5HTMLImporter._table_locale_evidence(
                table, header_done
            )
            cells.extend(table_cells)
        return cells

    @staticmethod
    def _table_locale_evidence(
        table: Any, header_done: bool
    ) -> tuple[list[str], bool]:
        """Collect evidence cells from one table; ``header_done`` carries
        the section-header state across tables."""
        cells: list[str] = []
        section_comment_col: int | None = None
        for row in MT5HTMLImporter._table_to_rows(table):
            if MT5HTMLImporter._section_header_kind(row) is not None:
                header_done = True
                section_comment_col = MT5HTMLImporter._find_col_index(
                    row, ["Kommentar", "Comment"]
                )
            for col, cell in enumerate(row):
                text = cell.strip()
                if not text:
                    continue
                if (
                    header_done
                    and section_comment_col is not None
                    and col == section_comment_col
                ):
                    continue
                cells.append(text)
        return cells, header_done

    @staticmethod
    def _detect_report_locale(soup: BeautifulSoup) -> bool:
        """Return True when the report uses German decimal-comma formatting."""
        return detect_report_locale_cells(
            MT5HTMLImporter._locale_evidence_cells(soup)
        )

    @staticmethod
    def _locale_float(text: str, decimal_comma: bool) -> float | None:
        """Parse *text" under the detected locale, then the other convention."""
        if decimal_comma and is_ambiguous_dot_grouped(text):
            # "2.500" under a German-detected report is ambiguous: German
            # thousands (2500) or ASCII decimal (2.5). Neither convention
            # resolves it — fail closed rather than guess via fallback.
            logger.warning(
                "Ambiguous dot-grouped value %r under German number "
                "locale; refusing to guess",
                text,
            )
            return None
        parsed = parse_locale_number(text, decimal_comma=decimal_comma)
        if parsed is not None:
            return parsed
        fallback = parse_locale_number(text, decimal_comma=not decimal_comma)
        if fallback is not None:
            logger.warning(
                "Value %r did not parse under the detected number locale "
                "(decimal_comma=%s); fell back to the opposite convention "
                "and got %r",
                text,
                decimal_comma,
                fallback,
            )
        return fallback

    @staticmethod
    def _section_header_kind(header: list[str]) -> str | None:
        """Classify a row as an Orders or Deals section header, else None."""
        cells = {cell.strip().lower() for cell in header}
        has_time = bool(cells & {"zeit", "time", "open time"})
        has_direction = bool(cells & {"richtung", "direction"})
        has_order = bool(cells & {"auftrag", "order"})
        has_price = bool(cells & {"preis", "price"})
        has_sltp = bool(cells & {"s / l", "s/l"})
        if has_order and has_sltp:
            return "orders"
        if has_time and has_direction and has_price and not has_sltp:
            return "deals"
        return None

    @staticmethod
    def _find_section_with_header(
        soup: BeautifulSoup,
        kind: str,
    ) -> list[list[str]] | None:
        """Return ``[header, *data_rows]`` for the Orders or Deals section.

        A report is either split into one table per section or written as a
        single table (current builds). Both are handled by scanning every row
        for a header row with the section's columns: Orders carry Auftrag/Order plus
        S / L, Deals carry Richtung/Direction (and no S / L).
        """
        for table in soup.find_all("table"):
            rows = MT5HTMLImporter._table_to_rows(table)
            for index, header in enumerate(rows):
                if MT5HTMLImporter._section_header_kind(header) == kind:
                    # In a single-table report the next section's header row
                    # ends this section; without the stop, its rows would be
                    # scanned (and warned about) as malformed data here.
                    data: list[list[str]] = []
                    for row in rows[index + 1 :]:
                        if MT5HTMLImporter._section_header_kind(row) is not None:
                            break
                        data.append(row)
                    return [header, *MT5HTMLImporter._data_rows(data, len(header))]
        return None

    @staticmethod
    def _data_rows(rows: list[list[str]], width: int) -> list[list[str]]:
        """Keep the rows that belong to the section: same width, not empty."""
        kept: list[list[str]] = []
        dropped: list[list[str]] = []
        skipped: list[list[str]] = []
        for row in rows:
            if len(row) == width and any(cell.strip() for cell in row):
                kept.append(row)
            elif not any(cell.strip() for cell in row):
                continue
            elif (
                0 < len(row) < width
                and row[0].strip()
                and re.match(r"\d{4}[.-]\d{2}[.-]\d{2}", row[0].strip())
            ):
                # A date-leading row narrower than the header is a malformed
                # deal/order row (e.g. a missing trailing cell), not section
                # furniture.  MT5 omits trailing empty <td> cells, so pad it
                # back to the header width — dropping it would lose the trade
                # — and still surface the repair in the log.
                kept.append(row + [""] * (width - len(row)))
                dropped.append(row)
            else:
                # Any other non-empty row that does not span the header is
                # not a usable deal/order row — real MT5 reports carry
                # footer/balance rows of this shape — but it may be real
                # data, so make the skip observable instead of silent.
                skipped.append(row)
        if dropped:
            logger.warning(
                "MT5 HTML section: padded %d row(s) narrower than the "
                "header (first: %r)",
                len(dropped),
                dropped[0],
            )
        if skipped:
            logger.warning(
                "MT5 HTML section: skipped %d non-empty row(s) that do not "
                "match the header width (first: %r)",
                len(skipped),
                skipped[0],
            )
        return kept

    @staticmethod
    def _table_to_rows(table: BeautifulSoup | list[list[str]]) -> list[list[str]]:
        """Convert a <table> (or an already tokenised row list) to rows."""
        if isinstance(table, list):
            return [list(row) for row in table]
        rows: list[list[str]] = []
        for tr in table.find_all("tr"):
            cells = tr.find_all(("td", "th"))
            row = [cell.get_text(separator=" ", strip=True) for cell in cells]
            if any(row):
                rows.append(row)
        return rows

    # ── meta parsing ──────────────────────────────────────────────────────

    @staticmethod
    def _parse_meta(trs: list[Any], *, decimal_comma: bool) -> dict[str, Any]:
        meta: dict[str, Any] = {
            "strategy_name": "unknown",
            "symbol": "",
            "timeframe": "",
            "initial_capital": None,
            "leverage": None,
            "report_period": None,
            "settings": {},
        }

        # Scan the report-header rows for key/value pairs like
        # "Expertenprogramm: value".
        for tr in trs:
            cells = tr.find_all(("td", "th"))
            if len(cells) >= 2:
                label = cells[0].get_text(strip=True)
                val = cells[1].get_text(strip=True) if len(cells) > 1 else ""
                MT5HTMLImporter._apply_meta_label(
                    label, val, meta, decimal_comma=decimal_comma
                )

        # Scan for settings sections (key=value patterns in header rows)
        for tr in trs:
            for cell in tr.find_all(("td", "th")):
                MT5HTMLImporter._apply_setting_cell(
                    cell, meta, decimal_comma=decimal_comma
                )

        return meta

    @staticmethod
    def _apply_meta_label(
        label: str, val: str, meta: dict[str, Any], *, decimal_comma: bool
    ) -> None:
        """Apply one 'label: value' meta row to the meta dict."""
        if label in ("Expertenprogramm:", "Expert:"):
            meta["strategy_name"] = val if val else "unknown"
        elif label == "Symbol:":
            meta["symbol"] = val
        elif label in ("Periode:", "Period:"):
            tf_match = re.search(r"^(\w+)\s*\(", val)
            meta["timeframe"] = tf_match.group(1).lower() if tf_match else val.lower()
            period_match = re.search(
                r"\((\d{4}\.\d{2}\.\d{2})\s*-\s*(\d{4}\.\d{2}\.\d{2})\)", val
            )
            if period_match:
                meta["report_period"] = {
                    "start": period_match.group(1).replace(".", "-"),
                    "end": period_match.group(2).replace(".", "-"),
                }
            else:
                logger.warning(
                    "MT5 report period label %r carried no date range: %r",
                    label,
                    val,
                )
        elif label in ("Ersteinlage:", "Initial Deposit:"):
            parsed_capital = MT5HTMLImporter._locale_float(val, decimal_comma)
            if val.strip() and parsed_capital is None:
                # A present-but-unparseable capital cell must not silently
                # become the 100000.0 fallback in resolve_initial_capital.
                raise ValueError(
                    f"Unparseable initial capital cell {val!r} "
                    f"for label {label!r}"
                )
            meta["initial_capital"] = parsed_capital
        elif label in ("Hebel:", "Leverage:"):
            meta["leverage"] = val

    @staticmethod
    def _apply_setting_cell(
        cell: Any, meta: dict[str, Any], *, decimal_comma: bool
    ) -> None:
        """Add a 'key=value' settings cell to the meta settings, if applicable."""
        text = cell.get_text(strip=True)
        if "=" not in text or text.startswith("http"):
            return
        key, _, v = text.partition("=")
        key = key.strip()
        v = v.strip()
        if key and v:
            meta["settings"][key] = MT5HTMLImporter._coerce_setting(
                v, decimal_comma=decimal_comma
            )

    @staticmethod
    def _coerce_setting(value: str, *, decimal_comma: bool = False) -> Any:
        v_lower = value.lower()
        if v_lower in ("true", "yes", "on"):
            return True
        if v_lower in ("false", "no", "off"):
            return False
        try:
            return int(value)
        except ValueError:
            pass
        parsed = MT5HTMLImporter._locale_float(value, decimal_comma)
        if parsed is not None:
            return parsed
        return value

    # ── stats parsing ─────────────────────────────────────────────────────

    @staticmethod
    def _parse_stats(
        trs: list[Any],
        initial_capital: Any | None = None,
        *,
        decimal_comma: bool = False,
    ) -> dict[str, Any]:
        stats: dict[str, Any] = {}

        for tr in trs:
            cells = [cell.get_text(strip=True) for cell in tr.find_all(("td", "th"))]
            # A row holds one or two label/value pairs, and some rows start
            # with an empty spacer cell (colspan) that shifts every pair,
            # so scan each adjacent pair instead of a fixed stride.
            for index in range(len(cells) - 1):
                MT5HTMLImporter._apply_stat(
                    cells[index],
                    cells[index + 1],
                    stats,
                    decimal_comma=decimal_comma,
                )

        if "total_pnl" in stats and initial_capital is not None:
            try:
                capital = float(initial_capital)
                total_pnl = float(stats["total_pnl"])
            except (TypeError, ValueError):
                capital = 0.0
                total_pnl = 0.0
            if capital > 0.0 and math.isfinite(capital) and math.isfinite(total_pnl):
                stats["total_return"] = total_pnl / capital

        return stats

    @staticmethod
    def _apply_stat(
        label: str,
        val: str,
        stats: dict[str, Any],
        *,
        decimal_comma: bool = False,
    ) -> None:
        if not label or not val:
            return
        key = _STAT_LABEL_MAP.get(label.rstrip(":"))
        if key is None:
            key = _STAT_LABEL_MAP.get(label.rstrip(" :"))
        if key is None:
            # Real stat cells end with ":"; warn on a colon-terminated label
            # that matches nothing so a renamed/new-UI stat is observable
            # instead of silently dropped. Non-stat cells (headers, values)
            # and known metadata labels do not warn.
            if label.endswith(":") and label not in _META_HEADER_LABELS:
                logger.warning(
                    "MT5 HTML stats: unrecognised stat label %r ignored",
                    label,
                )
            return

        if key in ("winners_with_pct", "losers_with_pct"):
            MT5HTMLImporter._apply_count_pct_stat(
                key, val, stats, decimal_comma=decimal_comma
            )
            return
        drawdown = _DRAWDOWN_KEYS.get(key)
        if drawdown is not None:
            MT5HTMLImporter._apply_drawdown_stat(
                drawdown, val, stats, decimal_comma=decimal_comma
            )
            return

        parsed = MT5HTMLImporter._coerce_stat(val, decimal_comma=decimal_comma)
        if parsed is not None:
            stats[key] = parsed

    @staticmethod
    def _apply_count_pct_stat(
        key: str,
        val: str,
        stats: dict[str, Any],
        *,
        decimal_comma: bool,
    ) -> None:
        count, pct = MT5HTMLImporter._parse_count_pct(
            val, decimal_comma=decimal_comma
        )
        if key == "winners_with_pct":
            if count is not None:
                stats["winners"] = count
            if pct is not None:
                stats["win_rate"] = pct
        elif count is not None:
            stats["losers"] = count

    @staticmethod
    def _apply_drawdown_stat(
        drawdown: tuple[str, str],
        val: str,
        stats: dict[str, Any],
        *,
        decimal_comma: bool,
    ) -> None:
        pct_key, abs_key = drawdown
        money, pct = MT5HTMLImporter._extract_drawdown_money_pct(
            val, decimal_comma=decimal_comma
        )
        if pct is not None:
            stats[pct_key] = pct
        if money is not None:
            stats[abs_key] = money

    @staticmethod
    def _parse_count_pct(
        val: str, *, decimal_comma: bool = False
    ) -> tuple[int | None, float | None]:
        if not val:
            return None, None
        m = re.match(r"(\d+)\s*\(([^)]+)\)", val)
        if m:
            count = int(m.group(1))
            pct_str = m.group(2).replace("%", "").strip()
            pct = MT5HTMLImporter._locale_float(pct_str, decimal_comma)
            return count, pct
        try:
            return int(val), None
        except ValueError:
            return None, None

    @staticmethod
    def _extract_drawdown_money_pct(
        val: str, *, decimal_comma: bool = False
    ) -> tuple[float | None, float | None]:
        """Split a compound drawdown cell into ``(money, percent)``.

        The '%' suffix — not the position inside the cell — decides which
        number is the percent: MT5 writes the maximal row money-first
        (``6 617.58 (5.52%)``) and the relative row percent-first
        (``5.52% (6 617.58)``), and neither order may be assumed.
        """
        if not val:
            return None, None
        money: float | None = None
        pct: float | None = None
        for match in re.finditer(r"[-+]?\d[\d.,\s]*%?", val):
            token = match.group(0).strip()
            if token.endswith("%"):
                if pct is None:
                    pct = MT5HTMLImporter._locale_float(
                        token[:-1].strip(), decimal_comma
                    )
            elif money is None:
                money = MT5HTMLImporter._locale_float(token, decimal_comma)
        return money, pct

    @staticmethod
    def _coerce_stat(val: str, *, decimal_comma: bool = False) -> Any:
        # May return the raw string for non-numeric stat text; downstream
        # consumers must coerce via ``_safe_float`` before numeric use.
        if not val:
            return None
        text = val.strip()
        m = re.match(r"(\d[\d.,]*)\s*\(([^)]+)\)", text)
        if m:
            parsed = MT5HTMLImporter._locale_float(m.group(1), decimal_comma)
            return parsed if parsed is not None else text
        parsed = MT5HTMLImporter._locale_float(text, decimal_comma)
        return parsed if parsed is not None else text

    # ── SL/TP from Orders ─────────────────────────────────────────────────

    @staticmethod
    def _resolve_table_locale(
        data_rows: list[list[str]],
        header: list[str],
        section: str,
        exclude_col: int | None = None,
    ) -> bool:
        """Detect a table's number locale when the caller did not pass one.

        Grouped-number evidence is the sole signal: ``"1.234,56"`` selects
        German, ``"12,345.67"`` selects ASCII, conflicting evidence raises,
        and no evidence defaults to ASCII — UI labels are never locale
        evidence (a German report can still hold dot-decimal prices).
        ``load()`` always passes the document-level detection; direct
        callers may omit it, in which case the table itself is scanned.
        ``exclude_col`` drops one column (e.g. free-text comments) from the
        evidence scan so prose cannot outvote the numeric cells.
        """
        evidence = detect_decimal_comma_evidence(
            [
                cell
                for row in data_rows
                for col, cell in enumerate(row)
                if col != exclude_col
            ]
        )
        if evidence is None:
            logger.warning(
                "No grouped numeric evidence in %s table; assuming ASCII "
                "number locale",
                section,
            )
        return evidence is True

    @staticmethod
    def _build_sltp_map(
        orders_table: BeautifulSoup | list[list[str]],
        *,
        decimal_comma: bool | None = None,
    ) -> dict[str, dict[str, float | None]]:
        mapping: dict[str, dict[str, float | None]] = {}
        rows = MT5HTMLImporter._table_to_rows(orders_table)
        if not rows:
            return mapping

        header = rows[0]
        data_rows = rows[1:]

        col_order_id = MT5HTMLImporter._find_col_index(header, ["Auftrag", "Order"])
        col_sl = MT5HTMLImporter._find_col_index(header, ["S / L", "S/L"])
        col_tp = MT5HTMLImporter._find_col_index(header, ["T / P", "T/P"])

        if col_order_id is None:
            # Without the order-id column no SL/TP pair can be keyed to a
            # deal; returning an empty map would silently drop every stop
            # and target, so fail closed like the other section guards.
            raise ValueError(
                "Orders table is missing the 'Auftrag'/'Order' id column."
            )

        # DV-B44/B43: SL/TP must use the same report locale as the deal rows.
        if decimal_comma is None:
            comment_col = MT5HTMLImporter._find_col_index(
                header, ["Kommentar", "Comment"]
            )
            decimal_comma = MT5HTMLImporter._resolve_table_locale(
                data_rows, header, "orders", exclude_col=comment_col
            )

        for row in data_rows:
            parsed = MT5HTMLImporter._sltp_row(
                row, col_order_id, col_sl, col_tp, decimal_comma
            )
            if parsed is not None:
                oid, sl, tp = parsed
                mapping[oid] = {"sl": sl, "tp": tp}
        return mapping

    @staticmethod
    def _sltp_row(
        row: list[str],
        col_order_id: int,
        col_sl: int | None,
        col_tp: int | None,
        decimal_comma: bool,
    ) -> tuple[str, float | None, float | None] | None:
        """Parse one orders row into ``(order_id, sl, tp)`` or ``None``."""
        if col_order_id >= len(row):
            return None
        # Strip like _get_str does on the deal side: a padded id would
        # otherwise key the SL/TP map differently from the lookup.
        oid = str(row[col_order_id]).strip()
        if not oid:
            return None
        sl = row[col_sl] if (col_sl is not None and col_sl < len(row)) else ""
        tp = row[col_tp] if (col_tp is not None and col_tp < len(row)) else ""
        # Unparseable values stay None instead of raising (aborting the
        # whole import) or being silently corrupted.  A non-empty cell
        # that yields None is logged so the skip stays observable.
        # Use the same detected-locale-then-fallback parse as deal prices,
        # including the fail-closed rule for ambiguous bare dot-grouped
        # values ("151.085") under German detection: ``_locale_float``
        # returns None rather than guess thousands vs decimal.
        parsed_sl = MT5HTMLImporter._locale_float(sl, decimal_comma)
        parsed_tp = MT5HTMLImporter._locale_float(tp, decimal_comma)
        if sl and parsed_sl is None:
            logger.warning("Order %s: unparseable S/L value %r", oid, sl)
        if tp and parsed_tp is None:
            logger.warning("Order %s: unparseable T/P value %r", oid, tp)
        return oid, parsed_sl, parsed_tp

    # ── trade reconstruction ──────────────────────────────────────────────

    @staticmethod
    def _build_trades(
        trades_table: BeautifulSoup | list[list[str]],
        sltp_map: dict[str, dict[str, float | None]],
        source_timezone: str | tzinfo | None = None,
        broker_clock: BrokerClock | None = None,
        *,
        decimal_comma: bool | None = None,
    ) -> tuple[list[Trade], dict[str, Any]]:
        rows = MT5HTMLImporter._table_to_rows(trades_table)
        if not rows:
            return [], position_fill_summary([])

        header = rows[0]
        data_rows = rows[1:]

        # DV-B44/B43: deal cells must use the same report locale as the
        # SL/TP map. ``load()`` always passes the document-level detection;
        # direct callers may omit it, in which case the deals table is
        # scanned as before (German column labels are the fallback evidence).
        if decimal_comma is None:
            # Free-text comments are not number evidence: an ASCII-formatted
            # figure inside a comment must not outvote the deal cells.
            comment_col = MT5HTMLImporter._find_col_index(
                header, ["Kommentar", "Comment"]
            )
            decimal_comma = MT5HTMLImporter._resolve_table_locale(
                data_rows,
                header,
                "deals",
                exclude_col=comment_col,
            )

        view = _DealsView(header, decimal_comma)

        # DV-B43: group all fills per position id, then reconstruct one
        # Trade per position with one TradeExit per out row.
        position_fills = group_position_fills(
            data_rows,
            position_id_of=view.position_id_of,
            direction_of=view.direction_of,
            is_trade_row=lambda row: view.typ_of(row) != "balance",
            quantity_of=view.quantity_of,
            scope_of=lambda row: entry_side_scope(
                row, view.symbol_of, view.typ_of, view.direction_of
            ),
        )

        positions = list(closed_positions(position_fills))
        # Every time cell the trades report is converted once, in one pass: a
        # report has thousands of fills and one broker-clock conversion per
        # cell costs a pandas round trip each (``_to_iso`` is that conversion
        # for a single value, and goes through the same map).
        iso_times = MT5HTMLImporter._iso_time_map(
            [
                view._text(row, view.col_time, "")
                for fills in positions
                # A trade reports only its first entry's time; the time of a
                # scale-in is not read and must not be able to fail the import.
                for row in (*fills.exits, fills.entries[0])
            ],
            source_timezone,
            broker_clock,
        )

        trades = [
            MT5HTMLImporter._trade_from_fills(
                fills, view, sltp_map, iso_times, trade_id
            )
            for trade_id, fills in enumerate(positions, start=1)
        ]
        return trades, position_fill_summary(position_fills)

    @staticmethod
    def _trade_from_fills(
        fills: Any,
        view: _DealsView,
        sltp_map: dict[str, dict[str, float | None]],
        iso_times: dict[str, str],
        trade_id: int,
    ) -> Trade:
        entry_row = fills.entries[0]
        exit_rows = fills.exits
        exits = MT5HTMLImporter._build_exits(exit_rows, view, iso_times)
        entry_price, entry_volume = MT5HTMLImporter._entry_price_volume(
            fills.entries, view
        )
        direction_str = MT5HTMLImporter._direction_from_typ(
            view.typ_of(entry_row), trade_id
        )
        fees_field, commission, swap, fees = MT5HTMLImporter._position_fees(
            fills.entries + exit_rows, view
        )

        last_exit_comment = view._text(exit_rows[-1], view.col_comment, "")
        exit_reason = MT5HTMLImporter._infer_exit_reason(last_exit_comment)
        pnl = sum((e.pnl or 0.0) for e in exits)

        entry_comment = view._text(entry_row, view.col_comment, "")
        tags = [entry_comment] if entry_comment else []
        order_ids = [
            view._text(row, view.col_order_id, "") for row in fills.entries
        ]
        order_id = next((oid for oid in order_ids if oid != ""), "")
        sl, tp = MT5HTMLImporter._lookup_sltp(sltp_map, order_ids)

        return Trade(
            id=trade_id,
            symbol=view.symbol_of(entry_row),
            direction=direction_str,
            entry_time=MT5HTMLImporter._converted_time(
                iso_times, entry_row, view, "entry"
            ),
            entry_price=entry_price,
            quantity=entry_volume,
            exits=exits,
            pnl=pnl,
            fees=fees_field,
            net_pnl=pnl - fees,
            stop_loss=sl,
            take_profit=tp,
            exit_reason=exit_reason,
            tags=tags,
            meta={
                "position_id": fills.position_id,
                "order_id": order_id if order_id != "" else None,
                "stop_loss": sl,
                "take_profit": tp,
                "swap": swap,
                "commission": commission,
            },
        )

    @staticmethod
    def _converted_time(
        iso_times: dict[str, str],
        row: Any,
        view: _DealsView,
        what: str,
    ) -> str:
        """``row``'s UTC time from ``iso_times``, refusing an absent cell.

        ``iso_times`` is built from every reported time cell by
        ``_iso_time_map``; a lookup that misses means the map and the rows
        diverged, so say which cell is missing instead of raising a bare
        ``KeyError``.
        """
        raw = view._text(row, view.col_time, "")
        converted = iso_times.get(raw)
        if converted is None:
            raise ValueError(
                f"MT5 report {what} time {raw!r} was not converted; the "
                "conversion map is incomplete."
            )
        return converted

    @staticmethod
    def _build_exits(
        exit_rows: list[Any],
        view: _DealsView,
        iso_times: dict[str, str],
    ) -> list[TradeExit]:
        exits: list[TradeExit] = []
        for exit_row in exit_rows:
            exit_comment = view._text(exit_row, view.col_comment, "")
            exits.append(
                TradeExit(
                    time=MT5HTMLImporter._converted_time(
                        iso_times, exit_row, view, "exit"
                    ),
                    price=view.req_num(
                        exit_row, view.col_price, "exit price", positive=True
                    ),
                    quantity=view.req_num(
                        exit_row,
                        view.col_volume,
                        "exit volume",
                        positive=True,
                    ),
                    pnl=view.req_num(exit_row, view.col_profit, "exit profit"),
                    reason=MT5HTMLImporter._infer_exit_reason(exit_comment),
                )
            )
        return exits

    @staticmethod
    def _entry_price_volume(
        entry_rows: list[Any], view: _DealsView
    ) -> tuple[float, float]:
        # A position opened by several fills has no single deal price:
        # the entry price is the volume-weighted average across all
        # entry fills, matching how the position's cost basis accrues.
        fill_pv = [
            (
                view.req_num(
                    row, view.col_price, "entry price", positive=True
                ),
                view.req_num(
                    row, view.col_volume, "entry volume", positive=True
                ),
            )
            for row in entry_rows
        ]
        total_volume = sum(volume for _, volume in fill_pv)
        if total_volume <= 0.0 or any(volume <= 0.0 for _, volume in fill_pv):
            # A non-positive fill volume would corrupt both the weight and
            # the position quantity; fail closed like the other guards.
            raise ValueError(
                "Position entry fills have non-positive total volume; "
                "cannot derive an entry price"
            )
        prices = {price for price, _ in fill_pv}
        if len(prices) == 1:
            entry_price = fill_pv[0][0]
        else:
            entry_price = (
                sum(price * volume for price, volume in fill_pv) / total_volume
            )
        return entry_price, total_volume

    @staticmethod
    def _direction_from_typ(typ_entry: str, trade_id: int) -> str:
        # DV-B42: only plain buy/sell entries carry a derivable direction.
        # Anything else (pending-order types, locale variants) must fail
        # the import instead of silently becoming SHORT.
        if typ_entry == "buy":
            return "LONG"
        if typ_entry == "sell":
            return "SHORT"
        raise ValueError(
            f"Unsupported entry Typ {typ_entry!r} for trade {trade_id} "
            "(expected 'buy' or 'sell'); cannot derive trade direction."
        )

    @staticmethod
    def _position_fees(
        rows: list[Any], view: _DealsView
    ) -> tuple[float | None, float | None, float | None, float]:
        # DV-B43: commission/swap accumulate over every fill of the
        # position (entry fills included), not just the last exit row.
        commission = sum(
            view.fee_num(row, view.col_commission, "commission") for row in rows
        )
        swap = sum(view.fee_num(row, view.col_swap, "swap") for row in rows)
        # MT5 reports commission and swap signed from the account's point
        # of view (a cost is negative). The Trade contract defines ``fees``
        # as a positive cost (net_pnl == pnl - fees), so negate at the
        # importer boundary. A net swap credit therefore yields a
        # negative fee. ``meta`` keeps the raw MT5-signed values.
        fees = -(commission + swap)
        has_fee_columns = (
            view.col_commission is not None or view.col_swap is not None
        )
        # A net-zero fee is stored as +0.0; None is reserved for reports
        # without fee columns at all, so "no fee data" is never
        # conflated with "fees cancelled out".
        fees_field = None
        if has_fee_columns:
            fees_field = fees if fees else 0.0
        # meta.commission/meta.swap mirror fees_field: real (possibly 0.0)
        # sums when the report has fee columns, None when it has none —
        # never a mix of fees=0.0 with meta values of None.
        commission_meta = commission if has_fee_columns else None
        swap_meta = swap if has_fee_columns else None
        return fees_field, commission_meta, swap_meta, fees

    @staticmethod
    def _lookup_sltp(
        sltp_map: dict[str, dict[str, float | None]], order_ids: list[str]
    ) -> tuple[float | None, float | None]:
        """Resolve stop-loss/take-profit across a position's entry fills.

        The SL/TP ticket may sit on any entry fill's order (multi-fill
        entries), so consult every order id and keep the first mapped
        value for each side. Warns when an orders section exists but none
        of the entry order ids appear in it, so unresolved stops stay
        observable; an order present with empty S/L or T/P cells is a
        genuine "no stop" and stays silent.
        """
        sl = tp = None
        matched = False
        for order_id in order_ids:
            if not order_id:
                continue
            mapped = sltp_map.get(order_id)
            if mapped is None:
                continue
            matched = True
            if sl is None:
                sl = mapped.get("sl")
            if tp is None:
                tp = mapped.get("tp")
        if sltp_map and any(order_ids) and not matched:
            logger.warning(
                "MT5 HTML: entry order id(s) %r matched no SL/TP order; "
                "stop_loss/take_profit unresolved",
                order_ids,
            )
        return sl, tp

    @staticmethod
    def _find_col_index(header: list[str], candidates: list[str]) -> int | None:
        for cand in candidates:
            target = cand.lower()
            for idx, h in enumerate(header):
                if str(h).strip().lower() == target:
                    return idx
        return None

    @staticmethod
    def _get_str(row: list[str], col: int | None, default: str) -> str:
        if col is None or col >= len(row):
            return default
        val = row[col]
        return str(val).strip() if val is not None else default

    @staticmethod
    def _to_float(
        row: list[str],
        col: int | None,
        default: float | None = None,
        *,
        decimal_comma: bool | None = None,
        column_name: str | None = None,
    ) -> float | None:
        if col is None or col >= len(row):
            return default
        val = row[col]
        if not val:
            if default is None:
                # Required numeric columns (price/volume/profit) pass no
                # default; an empty cell there would silently become 0.0
                # downstream, so make it observable like unparseable cells.
                logger.warning(
                    "Empty numeric cell in column %s of row starting %r",
                    column_name or col,
                    row[0] if row else "",
                )
            return default
        return MT5HTMLImporter._parse_cell_locale(
            val, col, default, decimal_comma=decimal_comma,
            column_name=column_name,
        )

    @staticmethod
    def _parse_cell_locale(
        val: str,
        col: int,
        default: float | None,
        *,
        decimal_comma: bool | None,
        column_name: str | None,
    ) -> float | None:
        # DV-B44: MT5 reports can be German-locale ("1.234,56").
        # With a detected locale that convention is tried first and the
        # other remains as fallback for mixed-format cells; with no
        # detection ASCII is tried first (the default convention).
        if decimal_comma is True and is_ambiguous_dot_grouped(val):
            # Same fail-closed rule as ``_locale_float``: a bare dot-grouped
            # cell in a German-detected report cannot be resolved safely.
            logger.warning(
                "Ambiguous dot-grouped cell %r in column %s under German "
                "number locale; refusing to guess",
                val,
                column_name or col,
            )
            return default
        order = (
            (decimal_comma, not decimal_comma)
            if decimal_comma is not None
            else (False, True)
        )
        for index, dc in enumerate(order):
            parsed = parse_locale_number(val, decimal_comma=dc)
            if parsed is not None:
                if index > 0:
                    # The primary convention rejected this cell but the
                    # other one accepted it: either a genuinely mixed
                    # cell or a wrong/absent document-level detection.
                    # Make the fallback observable rather than silent.
                    logger.warning(
                        "Cell %r in column %s parsed with the fallback "
                        "number locale (document decimal_comma=%s)",
                        val,
                        column_name or col,
                        decimal_comma,
                    )
                return parsed
        logger.warning(
            "Unparseable numeric cell value %r in column %s",
            val,
            column_name or col,
        )
        return default

    @staticmethod
    def _iso_time_map(
        raw_texts: list[str],
        source_tz: str | tzinfo | None = None,
        broker_clock: BrokerClock | None = None,
    ) -> dict[str, str]:
        """ISO-8601 UTC strings for the MT5 datetime strings in ``raw_texts``.

        The report prints server wall time with no zone. ``source_tz`` reads it
        as a civil zone's wall time; ``broker_clock`` reads it on the broker's
        server clock, which is the only correct reading for a report that spans
        the broker's offset changes.

        The conversion is made for the whole column at once: a broker-clock
        conversion is one vectorised ``BrokerClock.to_utc`` call for the table
        instead of one pandas round trip per fill (thousands per report), and
        identical cells collapse to one conversion. ``_to_iso`` is the same
        conversion for a single value.
        """
        tz = _resolve_source_timezone(source_tz)
        parsed: dict[str, datetime] = {}
        for raw in dict.fromkeys(raw_texts):
            text = raw.strip() if raw else ""
            for fmt in ("%Y.%m.%d %H:%M:%S", "%Y-%m-%d %H:%M:%S"):
                try:
                    # The report carries no zone in the string itself; `tz` is
                    # resolved explicitly above and the naive value is then
                    # converted, so a `%z` in the format would reject the
                    # input.
                    parsed[raw] = datetime.strptime(text, fmt)  # noqa: DTZ007
                except ValueError:
                    continue
                break
            else:
                raise ValueError(
                    f"Unrecognised MT5 report timestamp {raw!r}; expected "
                    "YYYY.MM.DD HH:MM:SS or YYYY-MM-DD HH:MM:SS."
                )
        if not parsed:
            return {}
        if broker_clock is not None:
            # Only the format probe is guarded above. A wall time the broker
            # clock refuses (ValueError: skipped hour) propagates from `to_utc`
            # here rather than falling through to a returned raw string.
            instants = broker_clock.to_utc(
                [pd.Timestamp(moment) for moment in parsed.values()]
            )
            return {
                raw: instant.isoformat().replace("+00:00", "Z")
                for raw, instant in zip(parsed, instants, strict=True)
            }
        iso: dict[str, str] = {}
        for raw, moment in parsed.items():
            if tz:
                moment = moment.replace(tzinfo=tz).astimezone(timezone.utc)
            else:
                moment = moment.replace(tzinfo=timezone.utc)
            iso[raw] = moment.isoformat().replace("+00:00", "Z")
        return iso

    @staticmethod
    def _to_iso(
        raw: str,
        source_tz: str | tzinfo | None = None,
        broker_clock: BrokerClock | None = None,
    ) -> str:
        """Convert one MT5 datetime string to an ISO-8601 UTC string.

        See ``_iso_time_map`` for the reading of the report's zone-free wall
        time; the parse, the conversion and the error text live there and this
        delegates to it.
        """
        return MT5HTMLImporter._iso_time_map([raw], source_tz, broker_clock)[raw]

    @staticmethod
    def _infer_exit_reason(comment: str) -> str | None:
        # Contract: MT5 writes broker-generated exit comments with these
        # exact prefixes (lowercased here): "sl <price>" → stop_loss,
        # "tp <price>" → take_profit, "trailing <…>" → trailing_stop.
        # Anything else (incl. "sl"/"tp" without a trailing space, "SL:",
        # localized comments) is not an exit marker and returns None.
        comment = " ".join(comment.lower().split())
        if comment.startswith("sl "):
            return "stop_loss"
        if comment.startswith("tp "):
            return "take_profit"
        if comment.startswith("trailing "):
            return "trailing_stop"
        return None

