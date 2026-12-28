"""Tests for validation.importers.mt5_html.MT5HTMLImporter."""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from bs4 import BeautifulSoup

from shared.models import VALID_DIRECTIONS
from validation.importers.mt5_html import MT5HTMLImporter
from validation.reference import ValidationReference


def _sample_path() -> Path:
    return Path("tests/fixtures/validation/mt5_html/sample_report.html")


@pytest.fixture
def importer() -> MT5HTMLImporter:
    return MT5HTMLImporter()


class TestImportFromHTML:
    def test_import_from_html(self, importer: MT5HTMLImporter):
        ref = importer.load(_sample_path())
        assert isinstance(ref, ValidationReference)

    def test_source_framework(self, importer: MT5HTMLImporter):
        ref = importer.load(_sample_path())
        assert ref.source_framework == "mt5_html"

    def test_strategy_name(self, importer: MT5HTMLImporter):
        ref = importer.load(_sample_path())
        assert "ZenomTrader" in ref.strategy_name
        assert "IntradayVolatilityBreakout" in ref.strategy_name

    def test_symbol(self, importer: MT5HTMLImporter):
        ref = importer.load(_sample_path())
        assert ref.symbol == "EURUSD"

    def test_timeframe(self, importer: MT5HTMLImporter):
        ref = importer.load(_sample_path())
        assert ref.timeframe.lower() == "h1"


class TestTradeCount:
    def test_trade_count(self, importer: MT5HTMLImporter):
        ref = importer.load(_sample_path())
        assert len(ref.trades) >= 5


class TestTradeFields:
    def test_trade_fields(self, importer: MT5HTMLImporter):
        ref = importer.load(_sample_path())
        first = ref.trades[0]
        assert first.entry_time
        assert first.entry_time.startswith("2")
        assert first.last_exit_time
        assert first.last_exit_time.startswith("2")
        assert first.direction in VALID_DIRECTIONS
        assert isinstance(first.entry_price, float)
        assert first.entry_price > 0
        assert isinstance(first.exits[0].price, float)
        assert first.exits[0].price > 0
        assert isinstance(first.quantity, float)
        assert first.quantity > 0

    def test_each_trade_has_required_fields(self, importer: MT5HTMLImporter):
        ref = importer.load(_sample_path())
        for trade in ref.trades:
            assert isinstance(trade.id, int)
            assert trade.id > 0
            assert trade.direction in VALID_DIRECTIONS
            assert trade.entry_time is not None
            assert len(trade.exits) >= 1
            exit_ = trade.exits[0]
            assert exit_.time is not None
            assert isinstance(trade.entry_price, float)
            assert isinstance(exit_.price, float)
            assert isinstance(trade.quantity, float)
            assert trade.quantity > 0
            assert isinstance(exit_.quantity, float)

    def test_entry_exit_direction_consistency(self, importer: MT5HTMLImporter):
        ref = importer.load(_sample_path())
        for trade in ref.trades:
            assert trade.quantity == trade.exits[0].quantity

    def test_long_and_short_present(self, importer: MT5HTMLImporter):
        ref = importer.load(_sample_path())
        longs = [t for t in ref.trades if t.direction == "LONG"]
        shorts = [t for t in ref.trades if t.direction == "SHORT"]
        assert len(longs) > 0
        assert len(shorts) > 0

    def test_win_and_loss_present(self, importer: MT5HTMLImporter):
        ref = importer.load(_sample_path())
        wins = [t for t in ref.trades if t.pnl > 0]
        losses = [t for t in ref.trades if t.pnl < 0]
        assert len(wins) > 0
        assert len(losses) > 0

    def test_trade_pnl_consistent(self, importer: MT5HTMLImporter):
        ref = importer.load(_sample_path())
        for trade in ref.trades:
            assert isinstance(trade.pnl, float)
            exit_pnl = trade.exits[0].pnl
            assert exit_pnl == trade.pnl

    def test_exit_reason_detected(self, importer: MT5HTMLImporter):
        ref = importer.load(_sample_path())
        sl_trades = [t for t in ref.trades if t.exit_reason == "stop_loss"]
        tp_trades = [t for t in ref.trades if t.exit_reason == "take_profit"]
        assert len(sl_trades) > 0
        assert len(tp_trades) > 0

    def test_no_empty_symbol_trades(self, importer: MT5HTMLImporter):
        ref = importer.load(_sample_path())
        for trade in ref.trades:
            assert trade.symbol != ""
            assert trade.symbol is not None

    def test_sl_tp_are_float_or_none(self, importer: MT5HTMLImporter):
        ref = importer.load(_sample_path())
        for trade in ref.trades:
            sl = trade.meta.get("stop_loss")
            tp = trade.meta.get("take_profit")
            assert sl is None or isinstance(sl, float)
            assert tp is None or isinstance(tp, float)
            assert trade.stop_loss == sl
            assert trade.take_profit == tp


class TestStatsPresent:
    def test_profit_factor(self, importer: MT5HTMLImporter):
        ref = importer.load(_sample_path())
        assert "profit_factor" in ref.stats
        assert isinstance(ref.stats["profit_factor"], float)

    def test_sharpe_ratio(self, importer: MT5HTMLImporter):
        ref = importer.load(_sample_path())
        assert "sharpe_ratio" in ref.stats
        assert isinstance(ref.stats["sharpe_ratio"], float)

    def test_win_rate(self, importer: MT5HTMLImporter):
        ref = importer.load(_sample_path())
        assert "win_rate" in ref.stats
        assert isinstance(ref.stats["win_rate"], float)

    def test_max_drawdown_pct(self, importer: MT5HTMLImporter):
        ref = importer.load(_sample_path())
        assert "max_drawdown_pct" in ref.stats
        assert isinstance(ref.stats["max_drawdown_pct"], float)

    def test_stats_contains_known_keys(self, importer: MT5HTMLImporter):
        ref = importer.load(_sample_path())
        assert len(ref.stats) > 0
        assert "total_trades" in ref.stats

    def test_total_trades_matches_trade_count(self, importer: MT5HTMLImporter):
        ref = importer.load(_sample_path())
        assert len(ref.trades) == ref.stats.get("total_trades", 0)


class TestNegativeCases:
    def test_invalid_path_raises(self, importer: MT5HTMLImporter):
        with pytest.raises(FileNotFoundError):
            importer.load("/nonexistent/path/report.html")

    def test_empty_html_file_raises(self, importer: MT5HTMLImporter, tmp_path: Path):
        empty_html = tmp_path / "empty.html"
        empty_html.write_text("", encoding="utf-8")
        with pytest.raises(ValueError):
            importer.load(empty_html)


class TestHelpers:
    def test_coerce_setting_bool(self):
        assert MT5HTMLImporter._coerce_setting("true") is True
        assert MT5HTMLImporter._coerce_setting("false") is False

    def test_coerce_setting_int(self):
        assert MT5HTMLImporter._coerce_setting("42") == 42

    def test_coerce_setting_float(self):
        assert MT5HTMLImporter._coerce_setting("3.14") == 3.14

    def test_extract_drawdown_money_pct(self):
        money, pct = MT5HTMLImporter._extract_drawdown_money_pct(
            "6 617.58 (5.52%)"
        )
        assert money == pytest.approx(6617.58)
        assert pct == pytest.approx(5.52)
        money, pct = MT5HTMLImporter._extract_drawdown_money_pct(
            "5.52% (6 617.58)"
        )
        assert money == pytest.approx(6617.58)
        assert pct == pytest.approx(5.52)
        assert MT5HTMLImporter._extract_drawdown_money_pct("") == (None, None)

    def test_parse_count_pct(self):
        count, pct = MT5HTMLImporter._parse_count_pct("3 (60.00%)")
        assert count == 3
        assert pct == 60.0

    def test_infer_exit_reason_sl(self):
        assert MT5HTMLImporter._infer_exit_reason("SL 1.20643") == "stop_loss"

    def test_infer_exit_reason_tp(self):
        assert MT5HTMLImporter._infer_exit_reason("TP 1.21000") == "take_profit"

    def test_infer_exit_reason_none(self):
        assert MT5HTMLImporter._infer_exit_reason("") is None
        assert MT5HTMLImporter._infer_exit_reason("some comment") is None

    def test_data_rows_pads_date_leading_narrow_rows(self, caplog):
        rows = [
            ["2024.01.02", "buy", "1.10000"],  # missing trailing cells
            ["", "", ""],
        ]
        with caplog.at_level("WARNING", logger="validation.importers.mt5_html"):
            kept = MT5HTMLImporter._data_rows(rows, width=6)
        assert kept == [["2024.01.02", "buy", "1.10000", "", "", ""]]
        assert "padded 1 row(s)" in caplog.text

    def test_data_rows_warns_on_unclassifiable_rows(self, caplog):
        rows = [
            ["2024.01.02", "buy", "1.10000"],
            ["footer", "not", "a", "deal", "row", "at", "all"],
        ]
        with caplog.at_level("WARNING", logger="validation.importers.mt5_html"):
            kept = MT5HTMLImporter._data_rows(rows, width=6)
        assert kept == [["2024.01.02", "buy", "1.10000", "", "", ""]]
        assert "skipped 1 non-empty row(s)" in caplog.text


class TestDirectionRequiresTypColumn:
    """DV-B42: direction must never be inferred from a missing Typ column."""

    def test_missing_typ_column_raises(self, tmp_path: Path):
        report = Path("tests/fixtures/validation/mt5_html/missing_typ.html")
        importer = MT5HTMLImporter()
        with pytest.raises(ValueError) as excinfo:
            importer.load(report)
        assert "Typ" in str(excinfo.value)

    def test_unsupported_entry_typ_raises(self):
        report = Path("tests/fixtures/validation/mt5_html/bad_typ.html")
        importer = MT5HTMLImporter()
        with pytest.raises(ValueError) as excinfo:
            importer.load(report)
        assert "buy limit" in str(excinfo.value)


class TestGermanNumberParsing:
    """DV-B44: German-formatted SL/TP values must parse exactly."""

    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("1.234,56", 1234.56),
            ("1.234.567,89", 1234567.89),
            ("2.5", 2.5),
            ("1,5", 1.5),
            ("1234", 1234.0),
            ("1 234,56", 1234.56),
            ("-1.234,56", -1234.56),
            ("1.23456", 1.23456),
            # 5-digit fraction (MT5 price cell "1,08500") must stay a price,
            # not be dropped as an unparseable grouping.
            ("1,08500", 1.085),
            ("-1,08500", -1.085),
        ],
    )
    def test_parse_german_number(self, raw: str, expected: float):
        from validation.importers._numbers import parse_german_number

        value = parse_german_number(raw)
        assert value == pytest.approx(expected)

    @pytest.mark.parametrize(
        "raw", ["", "n/a", "1.2.3", "abc", "2.500", "151.085", "1.234.567"]
    )
    def test_parse_german_number_rejects_garbage(self, raw: str):
        from validation.importers._numbers import parse_german_number

        # Bare dot-grouped values are ambiguous (German thousands vs ASCII
        # decimal price) and must not be guessed under decimal-comma.
        assert parse_german_number(raw) is None

    def test_to_float_parses_german_locale_fallback(self):
        """PnL/commission cells outside SL/TP also honour the German locale."""
        from validation.importers.mt5_html import MT5HTMLImporter as I

        assert I._to_float(["1.234,56"], 0) == pytest.approx(1234.56)
        assert I._to_float(["1.08500"], 0) == pytest.approx(1.085)
        assert I._to_float(["-499.60"], 0) == pytest.approx(-499.60)
        assert I._to_float(["n/a"], 0) is None

    def test_to_float_detected_locale_wins_over_ascii(self, caplog):
        """A table detected as German reads "1.234,56" as 1234.56, not 1.234."""
        from validation.importers.mt5_html import MT5HTMLImporter as I

        assert I._to_float(["1.234,56"], 0, decimal_comma=True) == pytest.approx(1234.56)
        assert I._to_float(["1.08500"], 0, decimal_comma=True) == pytest.approx(1.085)
        # The other convention remains as fallback for mixed-format cells.
        assert I._to_float(["1,234.56"], 0, decimal_comma=True) == pytest.approx(1234.56)

    def test_to_float_ambiguous_dot_group_fails_closed(self, caplog):
        """"151.085" under German detection is ambiguous (151085 vs 151.085):
        neither convention resolves it, so the cell is refused rather than
        guessed via the ASCII fallback."""
        from validation.importers.mt5_html import MT5HTMLImporter as I

        with caplog.at_level("WARNING", logger="validation.importers.mt5_html"):
            assert I._to_float(["151.085"], 0, decimal_comma=True) is None
        assert "Ambiguous dot-grouped" in caplog.text

    def test_sltp_map_parses_german_formats(self):
        ref = MT5HTMLImporter().load(
            Path("tests/fixtures/validation/mt5_html/german_sltp.html")
        )
        sl_values = [t.meta.get("stop_loss") for t in ref.trades]
        tp_values = [t.meta.get("take_profit") for t in ref.trades]
        assert 2500.0 in sl_values
        assert 1234.56 in sl_values
        assert 2.5 in tp_values
        assert 1.095 in tp_values

    def test_locale_float_detected_locale_first(self):
        """Meta/summary numbers honour the report locale, not ASCII-first."""
        from validation.importers.mt5_html import MT5HTMLImporter as I

        assert I._locale_float("100.000,00", True) == 100000.0
        assert I._locale_float("100.000", False) == 100.0
        assert I._locale_float("1.000,00", True) == 1000.0
        assert I._locale_float("1,000.00", False) == 1000.0
        assert I._locale_float("n/a", True) is None
        # Bare dot-grouped under German detection is ambiguous — refused,
        # never silently read as 151.085 or 151085 (mutation/pre-mortem pin).
        assert I._locale_float("151.085", True) is None
        assert I._locale_float("151.085", False) == pytest.approx(151.085)

    def test_resolve_table_locale_defaults_to_ascii_without_grouped_evidence(
        self, caplog
    ):
        """A table of plain ASCII numbers carries no grouped evidence and
        must resolve to ASCII — defaulting to German would read "1.08" as
        108 (mutation survivor)."""
        import logging

        from validation.importers.mt5_html import MT5HTMLImporter as I

        rows = [
            ["1.08000", "0.50", "10000.00"],
            ["1.09000", "0.50", "-250.25"],
        ]
        with caplog.at_level(logging.WARNING):
            assert I._resolve_table_locale(rows, [], "orders") is False
        assert "assuming ASCII" in caplog.text

    def test_coerce_stat_uses_report_locale(self):
        from validation.importers.mt5_html import MT5HTMLImporter as I

        assert I._coerce_stat("1.234,56", decimal_comma=True) == 1234.56
        assert I._coerce_stat("1,234.56", decimal_comma=False) == 1234.56
        assert I._coerce_stat("2.500,00", decimal_comma=True) == 2500.0
        assert I._coerce_stat("2.500", decimal_comma=False) == 2.5

    def test_initial_capital_german_grouping(self):
        """"Ersteinlage: 100.000,00" is 100000 under German grouping."""
        meta: dict = {"initial_capital": None}
        MT5HTMLImporter._apply_meta_label(
            "Ersteinlage:", "100.000,00", meta, decimal_comma=True
        )
        assert meta["initial_capital"] == 100000.0

    def test_initial_capital_unparseable_raises(self):
        """A present-but-unparseable capital cell must not silently become
        the 100000.0 fallback in ``resolve_initial_capital``."""
        meta: dict = {}
        with pytest.raises(ValueError, match="initial capital"):
            MT5HTMLImporter._apply_meta_label(
                "Ersteinlage:", "not-a-number", meta, decimal_comma=True
            )

    def test_detect_report_locale_needs_grouped_evidence(self):
        """UI labels alone never select decimal-comma; grouped cells do."""
        soup = BeautifulSoup(
            "<table><tr><td>Ersteinlage:</td><td>10000</td></tr></table>",
            "lxml",
        )
        assert MT5HTMLImporter._detect_report_locale(soup) is False
        soup_de = BeautifulSoup(
            "<table><tr><td>Ersteinlage:</td><td>10.000,00</td></tr></table>",
            "lxml",
        )
        assert MT5HTMLImporter._detect_report_locale(soup_de) is True
        soup_en = BeautifulSoup(
            "<table><tr><td>Initial Deposit:</td><td>10000</td></tr></table>",
            "lxml",
        )
        assert MT5HTMLImporter._detect_report_locale(soup_en) is False

    def test_detect_report_locale_ignores_grouped_numbers_in_comments(self):
        # A grouped figure inside a deal Comment cell is free text, not
        # locale evidence: excluding it must leave an ASCII report ASCII.
        soup = BeautifulSoup(
            """
            <table><tr>
              <th>Zeit</th><th>Trade</th><th>Symbol</th><th>Typ</th>
              <th>Richtung</th><th>Volumen</th><th>Preis</th><th>Auftrag</th>
              <th>Gewinn</th><th>Kommentar</th>
            </tr><tr>
              <td>2024.01.02 08:00:00</td><td>1</td><td>EURUSD</td>
              <td>buy</td><td>in</td><td>0.10</td><td>1.08</td>
              <td>1</td><td>0</td><td>1.234,56</td>
            </tr></table>
            """,
            "lxml",
        )
        assert MT5HTMLImporter._detect_report_locale(soup) is False


class TestFeeSign:
    """Rule 5 of docs/mt5_html_report.md: MT5 signs costs negative, ``fees`` is a positive cost."""

    @staticmethod
    def _table(commission: str, swap: str):
        return BeautifulSoup(
            f"""
            <table><thead><tr>
              <th>Zeit</th><th>Trade</th><th>Symbol</th><th>Typ</th><th>Richtung</th>
              <th>Volumen</th><th>Preis</th><th>Auftrag</th><th>Kommission</th><th>Swap</th>
              <th>Gewinn</th><th>Kommentar</th>
            </tr></thead><tbody>
              <tr>
                <td>2024.01.02 08:00:00</td><td>1</td><td>EURUSD</td>
                <td>buy</td><td>in</td><td>0.10</td><td>1.08</td>
                <td>902</td><td>{commission}</td><td>0</td><td>0</td><td>Entry</td>
              </tr>
              <tr>
                <td>2024.01.02 16:00:00</td><td>1</td><td>EURUSD</td>
                <td>sell</td><td>out</td><td>0.10</td><td>1.09</td>
                <td>903</td><td>0</td><td>{swap}</td><td>100</td><td>TP</td>
              </tr>
            </tbody></table>
            """,
            "lxml",
        ).find("table")

    def test_costs_become_positive_fee_and_reduce_net_pnl(self):
        trades, _ = MT5HTMLImporter._build_trades(self._table("-2.5", "-1.5"), {})
        assert trades[0].fees == pytest.approx(4.0)
        assert trades[0].net_pnl == pytest.approx(96.0)
        # meta keeps MT5's raw signed values.
        assert trades[0].meta["commission"] == pytest.approx(-2.5)
        assert trades[0].meta["swap"] == pytest.approx(-1.5)

    def test_net_swap_credit_yields_negative_fee(self):
        trades, _ = MT5HTMLImporter._build_trades(self._table("-0.5", "1.5"), {})
        assert trades[0].fees == pytest.approx(-1.0)
        assert trades[0].net_pnl == pytest.approx(101.0)

    def test_zero_commission_and_swap_read_as_zero_fees(self):
        # Fee columns are present but net to zero: fees is 0.0, not None
        # (None is reserved for reports without fee columns at all).
        trades, _ = MT5HTMLImporter._build_trades(self._table("0", "0"), {})
        assert trades[0].fees == pytest.approx(0.0)
        assert trades[0].net_pnl == pytest.approx(trades[0].pnl)
        # meta mirrors fees: real 0.0 sums, not None (None means the report
        # has no fee columns at all).
        assert trades[0].meta["commission"] == pytest.approx(0.0)
        assert trades[0].meta["swap"] == pytest.approx(0.0)

    def test_absent_fee_columns_read_as_none_fees(self):
        table = BeautifulSoup(
            """
            <table><thead><tr>
              <th>Zeit</th><th>Trade</th><th>Symbol</th><th>Typ</th><th>Richtung</th>
              <th>Volumen</th><th>Preis</th><th>Auftrag</th><th>Gewinn</th><th>Kommentar</th>
            </tr></thead><tbody>
              <tr>
                <td>2024.01.02 08:00:00</td><td>1</td><td>EURUSD</td>
                <td>buy</td><td>in</td><td>0.10</td><td>1.08</td>
                <td>902</td><td>0</td><td>Entry</td>
              </tr>
              <tr>
                <td>2024.01.02 16:00:00</td><td>1</td><td>EURUSD</td>
                <td>sell</td><td>out</td><td>0.10</td><td>1.09</td>
                <td>903</td><td>100</td><td>TP</td>
              </tr>
            </tbody></table>
            """,
            "lxml",
        ).find("table")
        trades, _ = MT5HTMLImporter._build_trades(table, {})
        assert trades[0].fees is None
        assert trades[0].net_pnl == pytest.approx(trades[0].pnl)


def test_build_trades_empty_table_returns_tuple_shape() -> None:
    """CodeRabbit round: the empty path must keep the declared tuple shape."""
    from bs4 import BeautifulSoup

    empty = BeautifulSoup("<table></table>", "html.parser").find("table")
    trades, summary = MT5HTMLImporter._build_trades(empty, {})
    assert trades == []
    assert summary["open_position_count"] == 0


class TestPositionFillClassification:
    def test_partial_open_and_orphan_fills_are_evidence_only(self):
        table = BeautifulSoup(
            """
            <table><thead><tr>
              <th>Zeit</th><th>Trade</th><th>Symbol</th><th>Typ</th><th>Richtung</th>
              <th>Volumen</th><th>Preis</th><th>Auftrag</th><th>Kommission</th><th>Swap</th>
              <th>Gewinn</th><th>Kommentar</th>
            </tr></thead><tbody>
              <tr>
                <td>2024.01.01 09:00:00</td><td></td><td>EURUSD</td>
                <td>sell</td><td>out</td><td>0.10</td><td>1.09</td>
                <td>901</td><td>0</td><td>0</td><td>50</td><td>TP</td>
              </tr>
              <tr>
                <td>2024.01.02 08:00:00</td><td>1</td><td>EURUSD</td>
                <td>buy</td><td>in</td><td>0.15</td><td>1.08</td>
                <td>902</td><td>0</td><td>0</td><td>0</td><td>Entry</td>
              </tr>
              <tr>
                <td>2024.01.02 16:00:00</td><td>1</td><td>EURUSD</td>
                <td>sell</td><td>out</td><td>0.05</td><td>1.09</td>
                <td>903</td><td>0</td><td>0</td><td>25</td><td>Partial</td>
              </tr>
              <tr>
                <td>2024.01.03 08:00:00</td><td>2</td><td>EURUSD</td>
                <td>buy</td><td>in</td><td>0.10</td><td>1.09</td>
                <td>904</td><td>0</td><td>0</td><td>0</td><td>Open</td>
              </tr>
            </tbody></table>
            """,
            "lxml",
        ).find("table")
        trades, evidence = MT5HTMLImporter._build_trades(table, {})
        assert trades == []
        assert evidence["partial_position_count"] == 1
        assert evidence["open_position_count"] == 2
        assert evidence["open_only_count"] == 1
        assert evidence["orphan_exit_count"] == 1
        assert evidence["residual_positions"][0]["residual_quantity"] == pytest.approx(0.10)
        assert evidence["orphan_exits"][0]["exit_quantity"] == pytest.approx(0.10)


class TestEnglishReport:
    """CI runs an English terminal, so the report is English.

    The fixture is a real Strategy Tester report (build 6327) from the
    mt5-backtest workflow: UTF-16LE, English labels, and the whole report in a
    single <table> with the Orders and Deals sections one after the other.
    """

    def _load(self) -> ValidationReference:
        return MT5HTMLImporter().load(
            Path("tests/fixtures/validation/mt5_html/sample_report_en_utf16.htm")
        )

    def test_meta_is_read_from_english_labels(self):
        ref = self._load()
        assert ref.strategy_name == "IntradayVolatilityBreakout"
        assert ref.symbol == "EURUSD_CI"
        assert ref.timeframe.lower() == "h1"

    def test_trades_are_reconstructed(self):
        ref = self._load()
        assert len(ref.trades) == 5
        assert [t.direction for t in ref.trades] == [
            "LONG",
            "SHORT",
            "LONG",
            "LONG",
            "SHORT",
        ]

    def test_trade_fields(self):
        ref = self._load()
        first = ref.trades[0]
        assert first.entry_time == "2026-03-02T16:45:00Z"
        assert first.entry_price == pytest.approx(1.17170)
        assert first.quantity == pytest.approx(4.4)
        assert first.stop_loss == pytest.approx(1.17057)
        assert first.pnl == pytest.approx(-497.20)
        assert first.exits[0].time == "2026-03-02T17:15:40Z"
        assert first.exits[0].reason == "stop_loss"

    def test_stats_are_read_from_english_labels(self):
        ref = self._load()
        assert ref.stats["total_trades"] == pytest.approx(5)
        assert ref.stats["total_pnl"] == pytest.approx(-1173.41)
        assert ref.stats["profit_factor"] == pytest.approx(0.25)
        assert ref.stats["win_rate"] == pytest.approx(20.0)

    def test_stats_after_a_spacer_cell_are_not_shifted(self):
        """Rows that start with an empty colspan cell still pair label with value."""
        ref = self._load()
        assert ref.stats["max_winner"] == pytest.approx(389.50)
        assert ref.stats["max_loser"] == pytest.approx(-498.64)
        assert ref.stats["avg_winner"] == pytest.approx(389.50)
        assert ref.stats["avg_loser"] == pytest.approx(-390.73)
        assert ref.stats["avg_consecutive_wins"] == pytest.approx(1)
        assert ref.stats["avg_consecutive_losses"] == pytest.approx(2)

    def test_equity_drawdowns_are_numbers(self):
        ref = self._load()
        assert ref.stats["max_drawdown_equity_pct"] == pytest.approx(1.73)
        assert ref.stats["max_drawdown_equity_max_pct"] == pytest.approx(1.73)
        # "Equity Drawdown Absolute" is its own row (1 437.35); the maximal
        # row's absolute part lands in max_drawdown_equity_max_abs.
        assert ref.stats["max_drawdown_equity_abs"] == pytest.approx(1437.35)
        assert ref.stats["max_drawdown_equity_max_abs"] == pytest.approx(1732.15)


class TestCiReportArtifact:
    """The real report artifact from the N06 headless run (build 6361).

    UTF-16LE English report on the custom EURUSD_CI symbol; carries no
    account data. Same shape as ``sample_report_en_utf16.htm`` (build 6327)
    but produced by ``terminal64.exe /config``, the only report path CI has.
    """

    def test_ci_artifact_parses_with_expected_counts(self):
        ref = MT5HTMLImporter().load(
            Path("tests/fixtures/validation/mt5_html/ci_report_build6361_utf16.htm")
        )
        assert ref.source_framework == "mt5_html"
        assert ref.symbol == "EURUSD_CI"
        assert len(ref.trades) == 5
        assert ref.stats["total_trades"] == pytest.approx(5)
        assert ref.stats["total_deals"] == pytest.approx(10)
        assert ref.stats["total_pnl"] == pytest.approx(-1173.41)


class TestGermanReportStats:
    """The German fixture lays stats out as label, value, label, value."""

    def test_two_pairs_per_row_are_parsed(self):
        ref = MT5HTMLImporter().load(_sample_path())
        assert ref.stats["total_trades"] == pytest.approx(5)
        assert ref.stats["profit_factor"] == pytest.approx(2.15)
        assert ref.stats["avg_winner"] == pytest.approx(700.00)
        assert ref.stats["max_drawdown_pct"] == pytest.approx(5.52)


_SP500_HTM = Path("strategies/intraday_volatility_breakout/reference/SP500_M1.htm")
_EURUSD_HTM = Path("strategies/intraday_volatility_breakout/reference/EURUSD_H1.htm")


class TestSourceTimezone:
    def test_to_iso_defaults_to_utc(self):
        assert (
            MT5HTMLImporter._to_iso("2024.01.01 10:00:00")
            == "2024-01-01T10:00:00Z"
        )

    def test_to_iso_converts_source_timezone_to_utc(self):
        from zoneinfo import ZoneInfo

        # 10:00 in Europe/Athens (UTC+2 in January) -> 08:00 UTC.
        assert (
            MT5HTMLImporter._to_iso("2024.01.01 10:00:00", ZoneInfo("Europe/Athens"))
            == "2024-01-01T08:00:00Z"
        )

    def test_resolve_source_timezone_rejects_unknown(self):
        from validation.importers.mt5_html import _resolve_source_timezone

        with pytest.raises(ValueError):
            _resolve_source_timezone("Not/AZone")

    def test_to_iso_rejects_unknown_source_timezone(self):
        with pytest.raises(ValueError):
            MT5HTMLImporter._to_iso("2024.01.01 10:00:00", "Not/AZone")


@pytest.fixture(scope="module")
def sp500_on_broker_clock() -> ValidationReference:
    return MT5HTMLImporter().load(_SP500_HTM, broker_clock="dukascopy_mt5_index")


@pytest.fixture(scope="module")
def eurusd_on_broker_clock() -> ValidationReference:
    return MT5HTMLImporter().load(_EURUSD_HTM, broker_clock="dukascopy_mt5_forex")


class TestBrokerClock:
    """A report prints server wall time; the broker clock says which UTC that is."""

    def test_legacy_index_history_is_fixed_utc_plus_2(self, sp500_on_broker_clock):
        sp500 = sp500_on_broker_clock
        # Athens is on EEST (UTC+3) on 2018-03-29 and would read 14:15Z.
        assert "2018-03-29T15:15:00Z" in {trade.entry_time for trade in sp500.trades}
        # Athens is on EEST (UTC+3) on 2019-07-16 and would read 15:00Z.
        assert "2019-07-16T16:00:00Z" in {trade.entry_time for trade in sp500.trades}

    def test_transition_epoch_is_fixed_utc_plus_2_for_both_symbols(
        self, sp500_on_broker_clock, eurusd_on_broker_clock
    ):
        # Athens is on EEST (UTC+3) on 2024-04-01 and would read 14:15Z / 14:45Z.
        assert "2024-04-01T15:15:00Z" in {
            trade.entry_time for trade in sp500_on_broker_clock.trades
        }
        assert "2024-04-01T15:45:00Z" in {
            trade.entry_time for trade in eurusd_on_broker_clock.trades
        }

    def test_current_epoch_follows_the_us_switch_dates(
        self, sp500_on_broker_clock, eurusd_on_broker_clock
    ):
        sp500 = {trade.entry_time for trade in sp500_on_broker_clock.trades}
        # US-only DST weeks: the broker is already UTC+3, Athens still UTC+2.
        assert "2025-03-12T14:45:00Z" in sp500
        assert "2026-03-20T14:00:00Z" in sp500
        assert "2025-03-13T14:15:00Z" in {
            trade.entry_time for trade in eurusd_on_broker_clock.trades
        }

    def test_autumn_2024_late_switch_is_still_utc_plus_3(self, sp500_on_broker_clock):
        # The US fell back on 2024-11-03; this broker followed a week later.
        assert "2024-11-05T15:00:00Z" in {
            trade.entry_time for trade in sp500_on_broker_clock.trades
        }

    @pytest.mark.parametrize("name", ["", "   "])
    def test_an_empty_broker_clock_name_is_refused(self, name):
        from validation.importers.mt5_html import _resolve_report_clock

        with pytest.raises(ValueError, match="empty string"):
            _resolve_report_clock(name)

    def test_exits_use_the_same_clock(self, sp500_on_broker_clock):
        # Athens (UTC+3 then) would put this stop at 18:55:40Z; the platform artifact stops
        # the same trade at 19:55:00Z (MT5 tick fill vs. M1 bar open).
        trade = next(
            t for t in sp500_on_broker_clock.trades if t.entry_time == "2024-04-01T15:15:00Z"
        )
        assert trade.exits[0].time == "2024-04-01T19:55:40Z"

    def test_raw_metadata_records_the_clock(self, sp500_on_broker_clock):
        assert sp500_on_broker_clock.raw_metadata["broker_clock"] == "dukascopy_mt5_index"
        assert sp500_on_broker_clock.raw_metadata["source_timezone"] is None

    def test_source_timezone_and_broker_clock_are_mutually_exclusive(self, importer):
        with pytest.raises(ValueError, match="mutually exclusive"):
            importer.load(
                _SP500_HTM,
                source_timezone="Europe/Athens",
                broker_clock="dukascopy_mt5_index",
            )

    def test_unknown_broker_clock_is_rejected(self, importer):
        with pytest.raises(ValueError, match="Unknown broker_clock"):
            importer.load(_SP500_HTM, broker_clock="europe_athens")

    def test_to_iso_refuses_a_server_time_the_clock_skipped(self):
        # 2024-04-06 02:30 server time never happened on this broker. The clock
        # refuses it; the loader must not fall back to returning the raw string
        # as if it were an ISO UTC instant.
        from shared.broker_clock import DUKASCOPY_MT5_INDEX

        with pytest.raises(ValueError, match="never shows the server wall time"):
            MT5HTMLImporter._to_iso("2024.04.06 02:30:00", None, DUKASCOPY_MT5_INDEX)


class TestTotalReturnFraction:
    """total_return is a fraction (parity with runner stats), not a percent."""

    def test_total_return_is_fraction_not_percent(self, importer: MT5HTMLImporter):
        ref = importer.load(_sample_path())
        total_return = ref.stats["total_return"]
        initial_capital = ref.raw_metadata["parsed_meta"]["initial_capital"]
        assert total_return == pytest.approx(ref.stats["total_pnl"] / initial_capital)


class TestTradeDealColumnRequired:
    def test_missing_trade_deal_column_raises(self):
        table = BeautifulSoup(
            """
            <table><thead><tr>
              <th>Zeit</th><th>Symbol</th><th>Typ</th><th>Richtung</th>
              <th>Volumen</th><th>Preis</th><th>Auftrag</th><th>Kommission</th>
              <th>Swap</th><th>Gewinn</th><th>Kommentar</th>
            </tr></thead><tbody>
              <tr>
                <td>2024.01.02 08:00:00</td><td>EURUSD</td><td>buy</td><td>in</td>
                <td>0.10</td><td>1.08</td><td>902</td><td>0</td><td>0</td><td>0</td><td>Entry</td>
              </tr>
              <tr>
                <td>2024.01.02 09:00:00</td><td>EURUSD</td><td>sell</td><td>out</td>
                <td>0.10</td><td>1.09</td><td>902</td><td>0</td><td>0</td><td>10</td>
                <td>SL 1.08</td>
              </tr>
            </tbody></table>
            """,
            "lxml",
        )
        with pytest.raises(ValueError, match="Trade\\|Deal"):
            MT5HTMLImporter._build_trades(table, {})


class TestUtf8Bom:
    def test_utf8_bom_report_is_decoded(self, tmp_path):
        src = _sample_path().read_text(encoding="utf-8")
        bom_path = tmp_path / "bom.htm"
        bom_path.write_bytes(b"\xef\xbb\xbf" + src.encode("utf-8"))
        ref = MT5HTMLImporter().load(bom_path)
        assert ref.source_framework == "mt5_html"
        assert ref.trades

    def test_utf16_without_bom_is_decoded(self, tmp_path):
        from validation.importers.mt5_html import decode_report_html

        src = _sample_path().read_text(encoding="utf-8")
        assert decode_report_html(src.encode("utf-16-le")) == src

    def test_corrupt_bytes_raise_instead_of_mojibake(self):
        from validation.importers.mt5_html import decode_report_html

        with pytest.raises(UnicodeDecodeError):
            decode_report_html(b"<html>\xc3\x28invalid utf-8</html>")


class TestInitialCapitalFallback:
    def test_missing_capital_warns_and_uses_default(self, caplog):
        from tests.validation.data_factory import make_reference
        from validation.reference import resolve_initial_capital

        ref = make_reference([])
        with caplog.at_level("WARNING", logger="validation.reference"):
            assert resolve_initial_capital(ref) == pytest.approx(100_000.0)
        # Pin the fallback warning itself: a silent 100k default would let
        # CAGR run on an invented capital base (mutation survivor).
        assert "falling back to the 100000.0 default" in caplog.text


class TestConflictingLocaleEvidence:
    def test_conflict_raises_fail_closed(self):
        from validation.importers.mt5_html import detect_report_locale_cells

        cells = ["1.234,56", "12,345.67", "Richtung"]
        with pytest.raises(ValueError, match="conflicting"):
            detect_report_locale_cells(cells)

    def test_ascii_grouped_evidence_selects_ascii(self):
        from validation.importers.mt5_html import detect_report_locale_cells

        # "12,345.67" is unambiguous ASCII grouping; German labels elsewhere
        # must not flip the decision.
        assert detect_report_locale_cells(["12,345.67", "Richtung"]) is False
        assert detect_report_locale_cells(["1.234,56", "Richtung"]) is True

    def test_no_grouped_evidence_defaults_to_ascii(self):
        """``evidence is True`` contract: absent evidence (None) must resolve
        to ASCII, never German — a truthy-collapse refactor would misparse
        every ungrouped dot-decimal price."""
        from validation.importers.mt5_html import detect_report_locale_cells

        assert detect_report_locale_cells(["151.085", "Richtung", ""]) is False
        assert detect_report_locale_cells([]) is False

    def test_no_grouped_evidence_warns_ascii_assumption(self, caplog):
        """Absent evidence must be observable: the ASCII default is logged,
        not silent (mutation survivor on the None-vs-False distinction)."""
        import logging

        from validation.importers.mt5_html import detect_report_locale_cells

        with caplog.at_level(
            logging.WARNING, logger="validation.importers.mt5_html"
        ):
            assert detect_report_locale_cells(["1.5", "plain text"]) is False
        assert "assuming ASCII" in caplog.text


class TestFailClosedGuards:
    """Mutation-testing survivors: each guard that aborts a bad import must
    have a test proving the raise actually fires."""

    _HEADER = (
        "<th>Zeit</th><th>Trade</th><th>Symbol</th><th>Typ</th>"
        "<th>Richtung</th><th>Volumen</th><th>Preis</th><th>Auftrag</th>"
        "<th>Kommission</th><th>Swap</th><th>Gewinn</th><th>Kommentar</th>"
    )

    @staticmethod
    def _entry(**over: str) -> str:
        cells = {
            "zeit": "2024.01.02 08:00:00",
            "trade": "1",
            "symbol": "EURUSD",
            "typ": "buy",
            "richtung": "in",
            "volumen": "0.10",
            "preis": "1.08",
            "auftrag": "902",
            "kommission": "0",
            "swap": "0",
            "gewinn": "0",
            "kommentar": "Entry",
        }
        cells.update(over)
        order = [
            "zeit", "trade", "symbol", "typ", "richtung", "volumen",
            "preis", "auftrag", "kommission", "swap", "gewinn", "kommentar",
        ]
        return "".join(f"<td>{cells[k]}</td>" for k in order)

    @staticmethod
    def _exit(**over: str) -> str:
        cells_over = {
            "zeit": "2024.01.02 16:00:00",
            "typ": "sell",
            "richtung": "out",
            "preis": "1.09",
            "auftrag": "903",
            "gewinn": "100",
            "kommentar": "TP",
        }
        cells_over.update(over)
        return TestFailClosedGuards._entry(**cells_over)

    @classmethod
    def _table(cls, *rows: str, header: str | None = None):
        return BeautifulSoup(
            "<table><thead><tr>"
            + (header if header is not None else cls._HEADER)
            + "</tr></thead><tbody>"
            + "".join(f"<tr>{row}</tr>" for row in rows)
            + "</tbody></table>",
            "lxml",
        ).find("table")

    def test_zero_volume_fill_raises(self):
        table = self._table(self._entry(volumen="0"))
        with pytest.raises(ValueError, match="quantity"):
            MT5HTMLImporter._build_trades(table, {})

    def test_missing_exit_price_raises(self):
        table = self._table(self._entry(), self._exit(preis=""))
        with pytest.raises(ValueError, match="exit price"):
            MT5HTMLImporter._build_trades(table, {})

    def test_unparseable_commission_raises(self):
        table = self._table(self._entry(kommission="N/A"), self._exit())
        with pytest.raises(ValueError, match="ommission"):
            MT5HTMLImporter._build_trades(table, {})

    def test_missing_required_column_raises(self):
        # Drop the Gewinn column (header cell and every row cell).
        header = self._HEADER.replace("<th>Gewinn</th>", "")
        table = BeautifulSoup(
            "<table><tr>" + header + "</tr><tr>"
            + self._entry().replace("<td>0</td><td>Entry</td>", "<td>Entry</td>")
            + "</tr></table>",
            "lxml",
        ).find("table")
        with pytest.raises(ValueError, match="required columns"):
            MT5HTMLImporter._build_trades(table, {})

    def test_sltp_map_without_order_id_column_raises(self):
        orders = BeautifulSoup(
            "<table><tr><th>Zeit</th><th>Symbol</th><th>Volumen</th>"
            "<th>Preis</th><th>S / L</th><th>T / P</th></tr>"
            "<tr><td>2024.01.02 08:00:00</td><td>EURUSD</td><td>0.10</td>"
            "<td>1.08</td><td>1.05</td><td>1.12</td></tr></table>",
            "lxml",
        ).find("table")
        with pytest.raises(ValueError, match="Auftrag"):
            MT5HTMLImporter._build_sltp_map(orders)

    def test_unparseable_sltp_stays_none_not_zero(self):
        orders = BeautifulSoup(
            "<table><tr><th>Zeit</th><th>Auftrag</th><th>Symbol</th>"
            "<th>Volumen</th><th>Preis</th><th>S / L</th><th>T / P</th></tr>"
            "<tr><td>2024.01.02 08:00:00</td><td>902</td><td>EURUSD</td>"
            "<td>0.10</td><td>1.08</td><td>N/A</td><td></td></tr></table>",
            "lxml",
        ).find("table")
        mapping = MT5HTMLImporter._build_sltp_map(orders)
        assert mapping["902"] == {"sl": None, "tp": None}

    def test_load_without_orders_section_raises(self, tmp_path: Path):
        report = tmp_path / "no_orders.htm"
        report.write_text(
            "<html><body><table><tr><td>Expertenprogramm:</td>"
            "<td>Test</td></tr></table>"
            "<table><tr><th>Zeit</th><th>Trade</th><th>Symbol</th>"
            "<th>Typ</th><th>Richtung</th><th>Volumen</th><th>Preis</th>"
            "<th>Gewinn</th></tr>"
            "<tr><td>2024.01.02 08:00:00</td><td>1</td><td>EURUSD</td>"
            "<td>buy</td><td>in</td><td>0.10</td><td>1.08</td><td>0</td></tr>"
            "</table></body></html>",
            encoding="utf-8",
        )
        with pytest.raises(ValueError, match="Orders"):
            MT5HTMLImporter().load(report)

    def test_load_without_trades_section_raises(self, tmp_path: Path):
        report = tmp_path / "no_trades.htm"
        report.write_text(
            "<html><body><table><tr><td>Expertenprogramm:</td>"
            "<td>Test</td></tr></table>"
            "<table><tr><th>Zeit</th><th>Auftrag</th><th>Symbol</th>"
            "<th>Volumen</th><th>Preis</th><th>S / L</th><th>T / P</th></tr>"
            "<tr><td>2024.01.02 08:00:00</td><td>902</td><td>EURUSD</td>"
            "<td>0.10</td><td>1.08</td><td></td><td></td></tr>"
            "</table></body></html>",
            encoding="utf-8",
        )
        with pytest.raises(ValueError, match="Trades"):
            MT5HTMLImporter().load(report)

    def test_unrecognised_timestamp_raises(self):
        with pytest.raises(ValueError, match="timestamp"):
            MT5HTMLImporter._to_iso("02.01.2024 09:00", None, None)

    def test_entry_price_volume_zero_total_raises(self):
        from validation.importers.mt5_html import _DealsView

        header = [
            "Zeit", "Trade", "Symbol", "Typ", "Richtung", "Volumen",
            "Preis", "Auftrag", "Kommission", "Swap", "Gewinn", "Kommentar",
        ]
        view = _DealsView(header, False)
        rows = [["2024.01.02 08:00:00", "1", "EURUSD", "buy", "in",
                 "0", "1.08", "902", "0", "0", "0", "Entry"]]
        with pytest.raises(ValueError, match="positive and finite"):
            MT5HTMLImporter._entry_price_volume(rows, view)

    def test_entry_price_volume_negative_fill_raises(self):
        from validation.importers.mt5_html import _DealsView

        header = [
            "Zeit", "Trade", "Symbol", "Typ", "Richtung", "Volumen",
            "Preis", "Auftrag", "Kommission", "Swap", "Gewinn", "Kommentar",
        ]
        view = _DealsView(header, False)
        # A negative fill among positive ones must not slip into the
        # volume-weighted average.
        rows = [
            ["2024.01.02 08:00:00", "1", "EURUSD", "buy", "in",
             "0.10", "1.08", "902", "0", "0", "0", "Entry"],
            ["2024.01.02 09:00:00", "1", "EURUSD", "buy", "in",
             "-0.05", "1.09", "902", "0", "0", "0", "Entry"],
        ]
        with pytest.raises(ValueError, match="positive and finite"):
            MT5HTMLImporter._entry_price_volume(rows, view)

    def test_entry_price_volume_non_positive_price_raises(self):
        from validation.importers.mt5_html import _DealsView

        header = [
            "Zeit", "Trade", "Symbol", "Typ", "Richtung", "Volumen",
            "Preis", "Auftrag", "Kommission", "Swap", "Gewinn", "Kommentar",
        ]
        view = _DealsView(header, False)
        for bad_price in ("0", "-1.08"):
            rows = [["2024.01.02 08:00:00", "1", "EURUSD", "buy", "in",
                     "0.10", bad_price, "902", "0", "0", "0", "Entry"]]
            with pytest.raises(ValueError, match="positive and finite"):
                MT5HTMLImporter._entry_price_volume(rows, view)


class TestSyntheticFixtureImports:
    """Edge-case fixtures: hedged/partial positions and shared position ids.

    Pins the reconstructed trades and the open/partial/orphan evidence so a
    regression in position reconstruction cannot pass silently (the removed
    XLSX fixture-shape tests covered the same scenarios)."""

    def test_hedged_partial_open_fixture(self):
        ref = MT5HTMLImporter().load(
            Path("tests/fixtures/validation/mt5_html/hedged_partial_open.htm")
        )
        assert ref.stats["total_trades"] == 3
        assert len(ref.trades) == 3
        assert [t.direction for t in ref.trades] == ["LONG", "LONG", "SHORT"]
        assert [t.quantity for t in ref.trades] == pytest.approx([0.1, 0.2, 0.1])
        assert [t.pnl for t in ref.trades] == pytest.approx([50.0, 52.0, -15.0])
        assert [t.net_pnl for t in ref.trades] == pytest.approx(
            [48.6, 49.2, -16.7]
        )
        assert [t.fees for t in ref.trades] == pytest.approx([1.4, 2.8, 1.7])
        assert [len(t.exits) for t in ref.trades] == [1, 2, 1]
        summary = ref.raw_metadata["position_fills"]
        assert summary["open_position_count_including_partial"] == 2
        assert summary["partial_position_count"] == 1
        assert summary["orphan_exit_count"] == 0

    def test_position_id_shared_fixture(self):
        ref = MT5HTMLImporter().load(
            Path("tests/fixtures/validation/mt5_html/position_id_shared.htm")
        )
        assert ref.stats["total_trades"] == 3
        assert len(ref.trades) == 3
        assert [t.direction for t in ref.trades] == ["LONG", "SHORT", "LONG"]
        assert [t.quantity for t in ref.trades] == pytest.approx(
            [0.15, 0.2, 0.05]
        )
        assert [t.pnl for t in ref.trades] == pytest.approx([50.0, 40.0, 5.0])
        assert [t.net_pnl for t in ref.trades] == pytest.approx(
            [48.5, 38.0, 4.5]
        )
        assert [len(t.exits) for t in ref.trades] == [2, 1, 1]
        summary = ref.raw_metadata["position_fills"]
        assert summary["open_position_count_including_partial"] == 1
        assert summary["partial_position_count"] == 1
        assert summary["orphan_exit_count"] == 0

    def test_open_positions_emit_warning(self, caplog):
        import logging

        with caplog.at_level(
            logging.WARNING, logger="validation.importers.mt5_html"
        ):
            MT5HTMLImporter().load(
                Path("tests/fixtures/validation/mt5_html/hedged_partial_open.htm")
            )
        assert "open or partial position" in caplog.text


class TestGermanLabelsDotDecimalPrices:
    """Regression: German UI labels must not select decimal-comma. A German
    report with dot-decimal 3-decimal prices ("151.085") parses as 151.085,
    never as 151085 (thousands misread)."""

    def test_german_labels_dot_decimal_prices_parse_as_ascii(self):
        ref = MT5HTMLImporter().load(
            Path("tests/fixtures/validation/mt5_html/german_dot_prices.html")
        )
        trade = ref.trades[0]
        assert trade.entry_price == pytest.approx(151.085)
        assert trade.exits[0].price == pytest.approx(151.090)
        assert trade.meta["stop_loss"] == pytest.approx(151.080)
        assert trade.meta["take_profit"] == pytest.approx(151.095)


class TestDrawdownStatKeys:
    """The "maximal"/"relativ" drawdown rows share one peak-to-trough
    event; their absolute part must not clobber the separate "absolut" row."""

    def test_max_drawdown_abs_is_the_absolut_row(self):
        from validation.importers.mt5_html import MT5HTMLImporter as I

        stats: dict = {}
        # Row order as in a real MT5 report: absolut, then maximal, relativ.
        I._apply_stat("Rückgang Kontostand absolut:", "499.6", stats)
        I._apply_stat("Rückgang Kontostand maximal:", "6 617.58 (5.52%)", stats)
        I._apply_stat("Rückgang Kontostand relativ:", "5.52% (6 617.58)", stats)
        I._apply_stat("Rückgang Equity absolut:", "923.54", stats)
        I._apply_stat("Rückgang Equity maximal:", "7 284.04 (6.06%)", stats)
        I._apply_stat("Rückgang Equity relativ:", "6.06% (7 284.04)", stats)

        assert stats["max_drawdown_abs"] == pytest.approx(499.6)
        assert stats["max_drawdown_max_abs"] == pytest.approx(6617.58)
        assert stats["max_drawdown_max_pct"] == pytest.approx(5.52)
        assert stats["max_drawdown_pct"] == pytest.approx(5.52)
        assert stats["max_drawdown_equity_abs"] == pytest.approx(923.54)
        assert stats["max_drawdown_equity_max_abs"] == pytest.approx(7284.04)
        assert stats["max_drawdown_equity_max_pct"] == pytest.approx(6.06)

    @pytest.mark.parametrize(
        ("maximal_label", "relative_label"),
        [
            ("Rückgang Kontostand maximal:", "Rückgang Kontostand relativ:"),
            ("Balance Drawdown Maximal:", "Balance Drawdown Relative:"),
            ("Rückgang Equity maximal:", "Rückgang Equity relativ:"),
            ("Equity Drawdown Maximal:", "Equity Drawdown Relative:"),
        ],
    )
    def test_drawdown_money_is_the_number_without_percent(
        self, maximal_label, relative_label
    ):
        """In each compound cell the '%' marker — not the position —
        decides percent vs money, in either order (Opus #497 re-check A).
        Maximal -> *_max_*, relative -> *_pct + *_rel_abs."""
        from validation.importers.mt5_html import MT5HTMLImporter as I

        equity = "Equity" in maximal_label or "equity" in maximal_label.lower()
        pct_key = "max_drawdown_equity_pct" if equity else "max_drawdown_pct"
        rel_abs_key = (
            "max_drawdown_equity_rel_abs" if equity else "max_drawdown_rel_abs"
        )
        max_pct_key = (
            "max_drawdown_equity_max_pct" if equity else "max_drawdown_max_pct"
        )
        max_abs_key = (
            "max_drawdown_equity_max_abs" if equity else "max_drawdown_max_abs"
        )

        for maximal_cell, relative_cell in (
            # MT5's own orders: maximal money-first, relative percent-first.
            ("7 000.00 (5.00%)", "6.00% (6 000.00)"),
            # The rule must not depend on cell order.
            ("5.00% (7 000.00)", "6 000.00 (6.00%)"),
        ):
            stats: dict = {}
            I._apply_stat(maximal_label, maximal_cell, stats)
            I._apply_stat(relative_label, relative_cell, stats)
            assert stats[max_abs_key] == pytest.approx(7000.0)
            assert stats[max_pct_key] == pytest.approx(5.0)
            assert stats[pct_key] == pytest.approx(6.0)
            assert stats[rel_abs_key] == pytest.approx(6000.0)

    def test_drawdown_decimal_comma_cells(self):
        """Same rule under decimal-comma evidence."""
        from validation.importers.mt5_html import MT5HTMLImporter as I

        stats: dict = {}
        I._apply_stat(
            "Rückgang Kontostand maximal:", "7 000,00 (5,00%)", stats,
            decimal_comma=True,
        )
        I._apply_stat(
            "Rückgang Kontostand relativ:", "6,00% (6 000,00)", stats,
            decimal_comma=True,
        )
        assert stats["max_drawdown_max_abs"] == pytest.approx(7000.0)
        assert stats["max_drawdown_max_pct"] == pytest.approx(5.0)
        assert stats["max_drawdown_pct"] == pytest.approx(6.0)
        assert stats["max_drawdown_rel_abs"] == pytest.approx(6000.0)


class TestSltpMapWhitespace:
    """Pre-mortem: a padded order id in a raw row list must key the SL/TP
    map the same way the stripped deal-side lookup expects."""

    def test_padded_order_id_still_maps(self):
        from validation.importers.mt5_html import MT5HTMLImporter as I

        rows = [
            ["Auftrag", "S / L", "T / P"],
            [" 42 ", "1.5", "2.5"],
        ]
        mapping = I._build_sltp_map(rows, decimal_comma=False)
        assert mapping["42"] == {"sl": 1.5, "tp": 2.5}


class TestStatLabelCoverage:
    """Pre-mortem: every registered stat label must resolve, and a
    colon-terminated label that matches nothing must warn instead of
    being silently dropped."""

    def test_every_stat_label_resolves(self):
        from validation.importers import mt5_html as m

        for label, key in m._STAT_LABELS:
            assert m._STAT_LABEL_MAP[label.rstrip(":")] == key
            # A real report cell carries a trailing colon; _apply_stat
            # strips it before lookup, so "Label:" resolves identically.
            assert m._STAT_LABEL_MAP[(label + ":").rstrip(":")] == key

    def test_unrecognised_colon_label_warns(self, caplog):
        import logging

        from validation.importers.mt5_html import MT5HTMLImporter as I

        with caplog.at_level(
            logging.WARNING, logger="validation.importers.mt5_html"
        ):
            stats: dict = {}
            I._apply_stat("Irgendein neuer Stat:", "1", stats)
        assert stats == {}
        assert "Irgendein neuer Stat" in caplog.text

    def test_meta_and_tester_labels_do_not_warn(self, caplog):
        import logging

        from validation.importers.mt5_html import MT5HTMLImporter as I

        with caplog.at_level(
            logging.WARNING, logger="validation.importers.mt5_html"
        ):
            stats: dict = {}
            for label, val in (
                ("Symbol:", "EURUSD"),
                ("Periode:", "M15 (2018.01.01 - 2026.06.23)"),
                ("Ersteinlage:", "100 000.00"),
                ("History Quality:", "100%"),
                ("Margin Level:", "1930.12%"),
                ("OnTester result:", "0"),
            ):
                I._apply_stat(label, val, stats)
        assert "unrecognised stat label" not in caplog.text


class TestPositionIdHeaderSpellings:
    """Pre-mortem: pin the accepted position-id header spellings."""

    _BASE = [
        "Zeit", "Trade", "Symbol", "Typ", "Richtung", "Volumen",
        "Preis", "Auftrag", "Kommission", "Swap", "Gewinn", "Kommentar",
    ]

    @pytest.mark.parametrize("pid_header", ["Trade", "Deal"])
    def test_accepted_spellings(self, pid_header):
        from validation.importers.mt5_html import _DealsView

        header = list(self._BASE)
        header[1] = pid_header
        view = _DealsView(header, False)
        assert view.col_position_id == 1

    @pytest.mark.parametrize("pid_header", ["Trade #", "Deal ID", "Position"])
    def test_variants_refused(self, pid_header):
        from validation.importers.mt5_html import _DealsView

        header = list(self._BASE)
        header[1] = pid_header
        with pytest.raises(ValueError, match="Trade\\|Deal"):
            _DealsView(header, False)


class TestInferExitReasonContract:
    """Pre-mortem: pin the three accepted exit-comment prefixes."""

    def test_trailing_stop(self):
        assert (
            MT5HTMLImporter._infer_exit_reason("trailing 1.21000")
            == "trailing_stop"
        )

    @pytest.mark.parametrize(
        "comment",
        ["sl", "tp", "SL:", "slightly off", "take profit hit"],
    )
    def test_non_marker_comments_return_none(self, comment):
        assert MT5HTMLImporter._infer_exit_reason(comment) is None


class TestLookupSltpMultiFill:
    """Pre-mortem: the SL/TP ticket may sit on any entry fill's order."""

    def test_later_fill_order_resolves(self):
        from validation.importers.mt5_html import MT5HTMLImporter as I

        sltp_map = {"777": {"sl": 1.5, "tp": 2.5}}
        assert I._lookup_sltp(sltp_map, ["111", "777"]) == (1.5, 2.5)

    def test_first_mapped_value_wins_per_side(self):
        from validation.importers.mt5_html import MT5HTMLImporter as I

        sltp_map = {
            "111": {"sl": 1.4, "tp": None},
            "222": {"sl": 1.5, "tp": 2.5},
        }
        assert I._lookup_sltp(sltp_map, ["111", "222"]) == (1.4, 2.5)

    def test_unmatched_ids_warn(self, caplog):
        import logging

        from validation.importers.mt5_html import MT5HTMLImporter as I

        with caplog.at_level(
            logging.WARNING, logger="validation.importers.mt5_html"
        ):
            assert I._lookup_sltp({"9": {"sl": 1.0, "tp": None}}, ["1", "2"]) == (
                None,
                None,
            )
        assert "matched no SL/TP order" in caplog.text

    def test_empty_map_and_order_without_stops_stay_silent(self, caplog):
        import logging

        from validation.importers.mt5_html import MT5HTMLImporter as I

        with caplog.at_level(
            logging.WARNING, logger="validation.importers.mt5_html"
        ):
            assert I._lookup_sltp({}, ["1"]) == (None, None)
            assert I._lookup_sltp({"1": {"sl": None, "tp": None}}, ["1"]) == (
                None,
                None,
            )
        assert "matched no SL/TP order" not in caplog.text


class TestMutationSurvivorGuards:
    """Coverage for mutation-testing survivors on head 239cf14e."""

    def test_locale_float_ambiguous_dot_grouped_fails_closed(self):
        """SL/TP path: ``_locale_float`` must refuse ambiguous bare
        dot-grouped values under German detection, not ASCII-fallback."""
        from validation.importers.mt5_html import MT5HTMLImporter as I

        assert I._locale_float("151.085", True) is None
        assert I._locale_float("2.500", True) is None
        # ASCII-detected reports still read it as a decimal.
        assert I._locale_float("151.085", False) == pytest.approx(151.085)

    def test_exit_price_zero_raises(self):
        from validation.importers.mt5_html import _DealsView

        header = [
            "Zeit", "Trade", "Symbol", "Typ", "Richtung", "Volumen",
            "Preis", "Auftrag", "Kommission", "Swap", "Gewinn", "Kommentar",
        ]
        view = _DealsView(header, False)
        row = ["2024.01.02 10:00:00", "2", "EURUSD", "sell", "out",
               "0.10", "0", "903", "0", "0", "-1.00", "Exit"]
        times = MT5HTMLImporter._iso_time_map([row[0]])
        with pytest.raises(ValueError, match="positive and finite"):
            MT5HTMLImporter._build_exits([row], view, times)

    def test_exit_volume_zero_raises(self):
        from validation.importers.mt5_html import _DealsView

        header = [
            "Zeit", "Trade", "Symbol", "Typ", "Richtung", "Volumen",
            "Preis", "Auftrag", "Kommission", "Swap", "Gewinn", "Kommentar",
        ]
        view = _DealsView(header, False)
        row = ["2024.01.02 10:00:00", "2", "EURUSD", "sell", "out",
               "0", "1.09", "903", "0", "0", "-1.00", "Exit"]
        times = MT5HTMLImporter._iso_time_map([row[0]])
        with pytest.raises(ValueError, match="positive and finite"):
            MT5HTMLImporter._build_exits([row], view, times)

    def test_missing_optional_columns_warn(self, caplog):
        import logging

        from validation.importers.mt5_html import _DealsView

        header = [
            "Zeit", "Trade", "Symbol", "Typ", "Richtung", "Volumen",
            "Preis", "Gewinn",
        ]
        with caplog.at_level(
            logging.WARNING, logger="validation.importers.mt5_html"
        ):
            _DealsView(header, False)
        assert "Kommission" in caplog.text
        assert "Swap" in caplog.text

    def test_entry_price_volume_empty_fills_raises(self):
        """The aggregate non-positive-volume guard is the last line for an
        empty fill list (per-fill ``positive=True`` cannot fire there)."""
        from validation.importers.mt5_html import _DealsView

        header = [
            "Zeit", "Trade", "Symbol", "Typ", "Richtung", "Volumen",
            "Preis", "Auftrag", "Kommission", "Swap", "Gewinn", "Kommentar",
        ]
        view = _DealsView(header, False)
        with pytest.raises(ValueError, match="non-positive total volume"):
            MT5HTMLImporter._entry_price_volume([], view)

    def test_ascii_comma_grouped_integer_is_thousands(self):
        """``1,234`` under ASCII detection is 1234 (comma = thousands),
        not 1.234 — the dot is the only decimal mark in this convention."""
        from validation.importers._numbers import parse_locale_number

        assert parse_locale_number("1,234", decimal_comma=False) == 1234.0
        assert parse_locale_number("12,345,678", decimal_comma=False) == 12345678.0
        # A non-grouped comma is not a valid ASCII decimal mark — rejected
        # so the locale fallback handles it observably.
        assert parse_locale_number("1,5", decimal_comma=False) is None
        assert parse_locale_number("1,2345", decimal_comma=False) is None
        # German mode is unaffected: comma stays the decimal mark.
        assert parse_locale_number("1,234", decimal_comma=True) == 1.234


def test_quantity_of_rejects_non_positive_fill_volume() -> None:
    """``quantity_of`` must fail closed on zero/negative fill volumes —
    the guard cannot rely on the downstream weighted-average check
    (mutation survivor)."""
    from validation.importers.mt5_html import _DealsView

    header = [
        "Zeit", "Trade", "Symbol", "Typ", "Richtung", "Volumen",
        "Preis", "Auftrag", "Kommission", "Swap", "Gewinn", "Kommentar",
    ]
    view = _DealsView(header, False)
    base = ["2024.01.02 08:00:00", "1", "EURUSD", "buy", "in",
            "1.0", "1.08", "902", "0", "0", "0", "Entry"]
    for bad in ("0", "-0.1", "abc"):
        row = list(base)
        row[5] = bad
        with pytest.raises(ValueError, match="positive finite number"):
            view.quantity_of(row)


def test_real_mt5_report_has_grouped_ascii_evidence_no_locale_warning(
    caplog,
) -> None:
    """MT5's real space-grouped numbers ("6 617.58") are ASCII evidence,
    so importing a genuine-format report must not log the 'assuming ASCII'
    fallback warning (Opus #497 re-check C)."""
    import logging

    from validation.importers.mt5_html import MT5HTMLImporter

    report = (
        Path("strategies/intraday_volatility_breakout/reference/EURUSD_H1.htm")
    )
    with caplog.at_level(logging.WARNING):
        MT5HTMLImporter().load(report)
    assert "assuming ASCII" not in caplog.text


def test_req_num_ambiguous_cell_reports_ambiguous_not_missing() -> None:
    """An ambiguous dot-grouped cell under German detection must surface
    as 'ambiguous', not 'missing' (Opus #497 re-check nit)."""
    from validation.importers.mt5_html import _DealsView

    header = [
        "Zeit", "Trade", "Symbol", "Typ", "Richtung", "Volumen",
        "Preis", "Auftrag", "Kommission", "Swap", "Gewinn", "Kommentar",
    ]
    view = _DealsView(header, True)
    row = ["2024.01.02 08:00:00", "1", "EURUSD", "buy", "out",
           "1.0", "151.085", "902", "0", "0", "0", "Exit"]
    with pytest.raises(ValueError, match="ambiguous"):
        view.req_num(row, view.col_price, "exit price")


class TestReportTimesInOnePass:
    """A deals table's time cells are converted in one broker-clock pass.

    ``_iso_time_map`` converts the whole column at once (also the path
    ``_to_iso`` takes for a single value) so a report with thousands of fills
    does not pay one pandas round trip per cell.
    """

    @staticmethod
    def _table(*pairs: tuple[str, str]):
        rows = "".join(
            f"""<tr><td>{entry}</td><td>{trade}</td><td>EURUSD</td>
            <td>buy</td><td>in</td><td>0.10</td><td>1.08</td><td>902</td>
            <td>0</td><td>0</td><td>0</td><td>Entry</td></tr>
            <tr><td>{exit_time}</td><td>{trade}</td><td>EURUSD</td>
            <td>sell</td><td>out</td><td>0.10</td><td>1.09</td><td>903</td>
            <td>0</td><td>0</td><td>100</td><td>TP</td></tr>"""
            for trade, (entry, exit_time) in enumerate(pairs, start=1)
        )
        return BeautifulSoup(
            f"""
            <table><thead><tr>
              <th>Zeit</th><th>Trade</th><th>Symbol</th><th>Typ</th>
              <th>Richtung</th><th>Volumen</th><th>Preis</th><th>Auftrag</th>
              <th>Kommission</th><th>Swap</th><th>Gewinn</th><th>Kommentar</th>
            </tr></thead><tbody>{rows}</tbody></table>
            """,
            "lxml",
        ).find("table")

    def test_batched_conversion_matches_the_single_value_conversion(self):
        """Every clock: around each offset change and each year boundary the
        one-pass map gives exactly the string ``_to_iso`` gives for the value,
        and both refuse the same skipped wall times."""
        import pandas as pd

        from shared.broker_clock import BROKER_CLOCKS

        for name, clock in BROKER_CLOCKS.items():
            sampled = pd.date_range("2019-01-01", "2027-12-31", freq="6h", tz="UTC")
            offsets = clock.offset_hours(sampled)
            walls = []
            for moment, before, after in zip(
                sampled[1:], offsets[:-1], offsets[1:], strict=True
            ):
                if after == before:
                    continue
                window = pd.date_range(
                    moment - pd.Timedelta(hours=6),
                    moment + pd.Timedelta(hours=6),
                    freq="h",
                    tz="UTC",
                )
                walls.extend(clock.to_server_time(window))
            for year in range(2019, 2028):
                for day, hour in (("01-01", 0), ("12-31", 23)):
                    walls.extend(
                        pd.Timestamp(f"{year}-{day} {hour:02d}:00:00")
                        + pd.Timedelta(hours=back)
                        for back in range(-2, 3)
                    )
            texts = [
                moment.strftime("%Y.%m.%d %H:%M:%S") for moment in dict.fromkeys(walls)
            ]
            good: dict[str, str] = {}
            skipped: list[str] = []
            for text in texts:
                try:
                    good[text] = MT5HTMLImporter._to_iso(text, None, clock)
                except ValueError:
                    skipped.append(text)
            assert len(good) > 100, name
            batch = MT5HTMLImporter._iso_time_map(list(good), None, clock)
            assert batch == good, name
            for text in skipped:
                with pytest.raises(ValueError, match="never shows the server wall time"):
                    MT5HTMLImporter._iso_time_map([text], None, clock)

    def test_an_exit_row_at_a_skipped_wall_time_still_raises(self):
        from shared.broker_clock import DUKASCOPY_MT5_INDEX

        # The index clock steps from UTC+2 to UTC+3 on 2024-04-06, so
        # 02:00-02:59 server wall time never happened.
        table = self._table(("2024.04.05 12:00:00", "2024.04.06 02:30:00"))
        with pytest.raises(ValueError, match="never shows the server wall time"):
            MT5HTMLImporter._build_trades(
                table, {}, broker_clock=DUKASCOPY_MT5_INDEX
            )

    def test_an_unparseable_exit_time_raises_the_to_iso_message(self):
        bad = "2024.01.02 25:00:00"
        with pytest.raises(ValueError) as single:
            MT5HTMLImporter._to_iso(bad)
        table = self._table(("2024.01.02 08:00:00", bad))
        with pytest.raises(ValueError) as batched:
            MT5HTMLImporter._build_trades(table, {})
        assert str(batched.value) == str(single.value)

    def test_only_the_first_entry_time_of_a_position_is_read(self):
        """A trade reports its first entry time; a scale-in's time is not used,
        so a value the clock refuses there must not fail the import."""
        from shared.broker_clock import DUKASCOPY_MT5_INDEX

        def row(when, kind, direction, volume, order):
            return (
                f"<tr><td>{when}</td><td>{order}</td><td>EURUSD</td><td>{kind}</td>"
                f"<td>{direction}</td><td>{volume}</td><td>1.08</td><td>{order}</td>"
                "<td>0</td><td>0</td><td>0</td><td></td></tr>"
            )

        table = self._table()
        rows = BeautifulSoup(
            "<table><tbody>"
            + row("2024.04.05 12:00:00", "buy", "in", "0.10", 1)
            # 02:00-02:59 server wall time never happened on 2024-04-06.
            + row("2024.04.06 02:30:00", "buy", "in", "0.10", 2)
            + row("2024.04.08 12:00:00", "sell", "out", "0.20", 3)
            + "</tbody></table>",
            "lxml",
        ).find("tbody")
        table.find("tbody").replace_with(rows)
        trades, _ = MT5HTMLImporter._build_trades(
            table, {}, broker_clock=DUKASCOPY_MT5_INDEX
        )
        assert [trade.entry_time for trade in trades] == ["2024-04-05T10:00:00Z"]
        assert [e.time for e in trades[0].exits] == ["2024-04-08T09:00:00Z"]

    def test_the_broker_clock_converts_a_table_in_one_call(self, monkeypatch):
        from shared.broker_clock import DUKASCOPY_MT5_INDEX, BrokerClock

        calls: list[int] = []
        original = BrokerClock.to_utc

        def spy(self, timestamps):
            calls.append(len(timestamps))
            return original(self, timestamps)

        monkeypatch.setattr(BrokerClock, "to_utc", spy)
        table = self._table(
            ("2024.01.02 08:00:00", "2024.01.02 16:00:00"),
            ("2024.01.03 08:00:00", "2024.01.03 16:00:00"),
        )
        trades, _ = MT5HTMLImporter._build_trades(
            table, {}, broker_clock=DUKASCOPY_MT5_INDEX
        )
        assert len(trades) == 2
        # Four time cells, one conversion for the whole table.
        assert len(calls) == 1
        assert calls[0] == 4

    @staticmethod
    def _map_without(monkeypatch, dropped: str):
        original = MT5HTMLImporter._iso_time_map

        def partial(raw_texts, source_tz=None, broker_clock=None):
            full = original(raw_texts, source_tz, broker_clock)
            return {k: v for k, v in full.items() if k != dropped}

        monkeypatch.setattr(
            MT5HTMLImporter, "_iso_time_map", staticmethod(partial)
        )

    def test_a_map_missing_an_entry_cell_refuses_it_by_name(self, monkeypatch):
        """A time map that does not cover a row fails loudly, naming the cell."""
        table = self._table(("2024.01.02 08:00:00", "2024.01.02 16:00:00"))
        self._map_without(monkeypatch, "2024.01.02 08:00:00")
        with pytest.raises(
            ValueError, match=re.escape("MT5 report entry time '2024.01.02 08:00:00'")
        ):
            MT5HTMLImporter._build_trades(table, {})

    def test_a_map_missing_an_exit_cell_refuses_it_by_name(self, monkeypatch):
        table = self._table(("2024.01.02 08:00:00", "2024.01.02 16:00:00"))
        self._map_without(monkeypatch, "2024.01.02 16:00:00")
        with pytest.raises(
            ValueError, match=re.escape("MT5 report exit time '2024.01.02 16:00:00'")
        ):
            MT5HTMLImporter._build_trades(table, {})
