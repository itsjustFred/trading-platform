"""Tests for tools/mt5_ci/inspect_report.py (#477/#564).

The report gate is the silent-failure tripwire for the whole parity flow:
it must recognise the right expert/symbol, the inputs the tester actually
applied, and — via ``--trades-csv`` — a TradeExport file whose row count
disagrees with the report's Total Trades. Fixtures are real MT5 reports
already in the repo; no OHLCV data is involved.
"""

from __future__ import annotations

from pathlib import Path

import pandas as pd
import pytest

from tools.mt5_ci import inspect_report

REPO_ROOT = Path(__file__).resolve().parents[2]
FIXTURES = REPO_ROOT / "tests" / "fixtures" / "validation" / "mt5_html"
#: A real CI parity report (MT5 build 6361, UTF-16LE): IntradayVolatilityBreakout
#: on EURUSD_CI, H1, 5 trades, 16 applied inputs.
CI_REPORT = FIXTURES / "ci_report_build6361_utf16.htm"
#: German-layout report: 5 entry orders (all `in`) followed by 10 deal fills
#: (`in`/`out`) in the Trades table.
SAMPLE_REPORT = FIXTURES / "sample_report.html"


def _summary() -> dict:
    return inspect_report.summarise(CI_REPORT)


def test_summarise_real_ci_report() -> None:
    summary = _summary()
    assert summary["expert"] == "IntradayVolatilityBreakout"
    assert summary["symbol"] == "EURUSD_CI"
    assert summary["total_trades_value"] == 5.0
    assert summary["deal_rows"] == 10
    assert summary["inputs"]["ATR_Period"] == "5"
    assert summary["inputs"]["Confirmation_Timeframe"] == "15"
    assert summary["inputs"]["Use_Candle_Close"] == "true"


def test_sample_report_german_reads_deals_not_orders() -> None:
    """The German-labelled Orders header (Zeit/Richtung/Preis + S / L) must
    not be mistaken for the deals table; the Trades table carries 10
    in/out deal fills with profits."""
    summary = inspect_report.summarise(SAMPLE_REPORT)
    assert summary["deal_rows"] == 10
    assert [deal["direction"] for deal in summary["deals"]] == ["in", "out"] * 5
    outs = [deal for deal in summary["deals"] if deal["direction"] == "out"]
    assert all(deal["profit"] is not None for deal in outs)
    assert summary["deals"][0] == {
        "time": "2024.01.03 08:00:00",
        "symbol": "EURUSD",
        "type": "buy",
        "direction": "in",
        "volume": 0.1,
        "price": 1.085,
        "order": "1001",
        "profit": None,
        "comment": "Entry Long",
    }


@pytest.mark.parametrize("extra_column", ["S / L", "T / P", "Auftrag"])
def test_find_deals_table_ignores_an_orders_header(extra_column: str) -> None:
    """An Orders-like header (Direction + Price, but no Profit) must not
    be mistaken for the deals table; the real Deals table must be returned."""
    orders_header = [
        "Trade", "Zeit", "Symbol", "Typ", "Richtung", "Volumen", "Preis", extra_column,
    ]
    orders_rows = [
        ["1", "2024.01.03 08:00:00", "EURUSD", "buy", "in", "0.10", "1.08500", "1.09500"],
    ]
    deals_header = [
        "Trade", "Zeit", "Symbol", "Typ", "Richtung", "Volumen", "Preis", "Auftrag", "Gewinn",
    ]
    deals_rows = [
        ["1", "2024.01.03 08:00:00", "EURUSD", "buy", "in", "0.10", "1.08500", "1001", ""],
        ["1", "2024.01.03 16:00:00", "EURUSD", "sell", "out", "0.10", "1.09000", "1001", "500.00"],
    ]
    tables = [
        [orders_header, *orders_rows],
        [deals_header, *deals_rows],
    ]
    found = inspect_report._find_deals_table(tables)
    assert found is not None
    header, rows = found
    assert header == deals_header
    assert rows == deals_rows


def test_check_passes_for_matching_expectations() -> None:
    summary = _summary()
    assert (
        inspect_report.check(
            summary,
            "IntradayVolatilityBreakout",
            "EURUSD_CI",
            min_trades=0,
            expect_inputs=["ATR_Period=5", "Confirmation_Timeframe=15"],
        )
        == []
    )


def test_check_flags_wrong_expert_symbol_and_inputs() -> None:
    summary = _summary()
    failures = inspect_report.check(
        summary,
        "Moving Average",  # the stock fallback the tester silently uses
        "EURUSD",
        min_trades=1,
        expect_inputs=["ATR_Period=9", "No_Such_Input=1"],
    )
    text = "\n".join(failures)
    assert "does not contain" in text
    assert "EURUSD_CI" in text
    assert "ATR_Period" in text
    assert "No_Such_Input" in text


def test_check_min_trades() -> None:
    summary = _summary()
    assert inspect_report.check(summary, None, None, min_trades=6) != []
    assert inspect_report.check(summary, None, None, min_trades=5) == []


def test_values_match_numeric_tolerance() -> None:
    assert inspect_report._values_match("500.0", "500")
    assert inspect_report._values_match("16:30", "16:30")
    assert not inspect_report._values_match("0.25", "0.3")


def test_values_match_bool_spellings() -> None:
    # .set may store 1/0 while the report renders true/false.
    assert inspect_report._values_match("true", "1")
    assert inspect_report._values_match("false", "0")
    assert inspect_report._values_match("1", "true")
    assert not inspect_report._values_match("true", "false")
    # Numeric enums are NOT bools: 0 vs 1 must stay a real mismatch.
    assert not inspect_report._values_match("0", "1")


def test_check_export_matching_rows_passes(tmp_path: Path) -> None:
    csv = tmp_path / "te_trades.csv"
    csv.write_text("h1,h2\n" + "a,b\n" * 5, encoding="utf-8")
    assert inspect_report.check(_summary(), None, None, 0, trades_csv=csv) == []


def test_check_export_row_mismatch_is_breakage(tmp_path: Path) -> None:
    csv = tmp_path / "te_trades.csv"
    csv.write_text("h1,h2\na,b\n", encoding="utf-8")  # 1 row vs 5 trades
    failures = inspect_report.check(_summary(), None, None, 0, trades_csv=csv)
    assert any("rows but the report totals" in f for f in failures)


def test_check_export_empty_file_is_breakage(tmp_path: Path) -> None:
    csv = tmp_path / "te_trades.csv"
    csv.write_bytes(b"")
    failures = inspect_report.check(_summary(), None, None, 0, trades_csv=csv)
    assert any("empty or unreadable" in f for f in failures)


def test_check_export_missing_file_is_breakage(tmp_path: Path) -> None:
    failures = inspect_report.check(
        _summary(), None, None, 0, trades_csv=tmp_path / "nope.csv"
    )
    assert any("empty or unreadable" in f for f in failures)


def test_parse_number_locale_forms() -> None:
    assert inspect_report.parse_number("1 173.41") == pytest.approx(1173.41)
    assert inspect_report.parse_number("1.173,41") == pytest.approx(1173.41)
    assert inspect_report.parse_number("1,173.41") == pytest.approx(1173.41)
    assert inspect_report.parse_number("100 000.00") == pytest.approx(100000.0)
    assert inspect_report.parse_number("n/a") is None
    assert inspect_report.parse_number("") is None


def test_extract_deals_skips_balance_rows() -> None:
    summary = _summary()
    assert all("balance" not in str(d.get("type", "")).lower() for d in summary["deals"])


def test_main_exit_codes(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    out = tmp_path / "summary.json"
    rc = inspect_report.main(
        [
            "--report", str(CI_REPORT),
            "--expect-expert", "IntradayVolatilityBreakout",
            "--expect-symbol", "EURUSD_CI",
            "--min-trades", "0",
            "--json-out", str(out),
            "--root", str(REPO_ROOT),
            "--root", str(tmp_path),
        ]
    )
    assert rc == 0
    assert out.is_file()

    rc = inspect_report.main(
        [
            "--report", str(CI_REPORT),
            "--expect-expert", "WrongExpert",
            "--min-trades", "0",
            "--root", str(REPO_ROOT),
        ]
    )
    assert rc == 1


def test_main_trades_csv_flag(tmp_path: Path) -> None:
    good = tmp_path / "te_trades.csv"
    good.write_text("h\n" + "r\n" * 5, encoding="utf-8")
    rc = inspect_report.main(
        [
            "--report", str(CI_REPORT),
            "--min-trades", "0",
            "--trades-csv", str(good),
            "--root", str(REPO_ROOT),
            "--root", str(tmp_path),
        ]
    )
    assert rc == 0

    bad = tmp_path / "bad.csv"
    bad.write_text("h\nr\n", encoding="utf-8")
    rc = inspect_report.main(
        [
            "--report", str(CI_REPORT),
            "--min-trades", "0",
            "--trades-csv", str(bad),
            "--root", str(REPO_ROOT),
            "--root", str(tmp_path),
        ]
    )
    assert rc == 1


def _write_report(path: Path, *, deals_header: str, closing: str = "</table>") -> Path:
    path.write_text(
        "<html><body><table>"
        "<tr><td>Expert:</td><td>Demo</td></tr>"
        "<tr><td>Total Trades:</td><td>1</td></tr>"
        "</table><table>"
        f"<tr><th>Time</th><th>Type</th><th>{deals_header}</th><th>Price</th><th>Profit</th></tr>"
        "<tr><td>2026.01.05 10:00:00</td><td>buy</td><td>in</td><td>1.1</td><td></td></tr>"
        "<tr><td>2026.01.05 11:00:00</td><td>sell</td><td>out</td><td>1.2</td><td>10.00</td></tr>"
        f"{closing}</body></html>",
        encoding="utf-8",
    )
    return path


def test_trades_without_a_recognised_deals_table_fail_at_min_trades_zero(tmp_path) -> None:
    """The workflow passes ``--min-trades 0``; a renamed column must still fail."""
    good = _write_report(tmp_path / "good.html", deals_header="Direction")
    renamed = _write_report(tmp_path / "renamed.html", deals_header="Entry")

    assert inspect_report.check(inspect_report.summarise(good), None, None, 0) == []
    failures = inspect_report.check(inspect_report.summarise(renamed), None, None, 0)
    assert failures == ["report totals 1 trades but no deals were found in it"]


def test_a_report_without_trades_needs_no_deals() -> None:
    summary = {**_summary(), "total_trades_value": 0.0, "deals": [], "deal_rows": 0}
    assert inspect_report.check(summary, None, None, 0) == []


def test_an_unclosed_table_is_read_and_reported(tmp_path) -> None:
    """A report cut off in the middle must not pass, nor lose its rows silently."""
    summary = inspect_report.summarise(
        _write_report(tmp_path / "cut.html", deals_header="Direction", closing="")
    )
    assert summary["deal_rows"] == 2
    assert inspect_report.check(summary, None, None, 0) == [
        "report has 1 table(s) that are never closed: the file is cut off or malformed"
    ]


def test_a_converted_xlsx_report_shows_all_its_deals(tmp_path, monkeypatch) -> None:
    """The converter once left its deals table open, so the inspector saw none."""
    from scripts import mt5_xlsx_report_to_html as converter

    deals = ["Zeit", "Deal", "Symbol", "Typ", "Richtung", "Volumen", "Preis", "Gewinn"]
    grid = [
        ["Expertenprogramm:", "Demo"],
        ["Ergebnisse"],
        ["Gesamtanzahl Trades:", "1"],
        ["Orders"],
        ["Zeit", "Auftrag", "Symbol", "Typ"],
        ["2026.01.05 10:00:00", "1", "EURUSD", "buy"],
        ["Trades"],
        deals,
        ["2026.01.05 10:00:00", "1", "EURUSD", "buy", "in", "0.1", "1.1", ""],
        ["2026.01.05 11:00:00", "2", "EURUSD", "sell", "out", "0.1", "1.2", "10.00"],
    ]
    # openpyxl is not a project dependency, so the workbook read is replaced.
    monkeypatch.setattr(
        converter.pd,
        "read_excel",
        lambda *_a, **_k: pd.DataFrame([row + [""] * (len(deals) - len(row)) for row in grid]),
    )
    converted = tmp_path / "report.htm"
    converter.convert(tmp_path / "report.xlsx", converted)

    summary = inspect_report.summarise(converted)
    assert summary["deal_rows"] == 2
    assert inspect_report.check(summary, None, None, 0) == []
