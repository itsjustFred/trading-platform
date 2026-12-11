"""DV-B43: split fills and multi-exit positions must survive HTML import.

The MT5 HTML importer must handle reports where:

* One position can be *entered* through several fills (several ``in`` rows
  with the same position/``Trade`` id but different ``Auftrag`` order ids).
* One position can be *exited* through several fills (several ``out`` rows
  with the same position id).
* The importer must reconstruct ONE :class:`~shared.models.Trade` per
  position with the aggregated entry quantity, one :class:`TradeExit` per
  exit fill and ``pnl`` equal to the sum of the exit PnLs — instead of
  dropping everything that does not pair 1:1.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from validation.importers.mt5_html import MT5HTMLImporter


def _split_fill_html() -> Path:
    return Path("tests/fixtures/validation/mt5_html/split_fills.html")


class TestHTMLSplitFills:
    def test_split_entry_and_exit_become_one_trade(self) -> None:
        ref = MT5HTMLImporter().load(_split_fill_html())
        assert len(ref.trades) == 2

    def test_aggregated_quantity_and_summed_pnl(self) -> None:
        ref = MT5HTMLImporter().load(_split_fill_html())
        first = ref.trades[0]
        assert first.quantity == pytest.approx(0.15)
        assert first.pnl == pytest.approx(550.0)
        assert len(first.exits) == 2

    def test_entry_price_is_the_volume_weighted_average(self) -> None:
        # Fills: 0.10 @ 1.08500 and 0.05 @ 1.08600 -> VWAP 1.085333...
        ref = MT5HTMLImporter().load(_split_fill_html())
        first = ref.trades[0]
        assert first.entry_price == pytest.approx(
            (1.08500 * 0.10 + 1.08600 * 0.05) / 0.15
        )

    def test_positional_walker_does_not_drop_split_fills(self) -> None:
        """Regression: the old in→out walker silently dropped fills."""
        ref = MT5HTMLImporter().load(_split_fill_html())
        # Both positions present, nothing dropped.
        quantities = sorted(t.quantity for t in ref.trades)
        assert quantities == pytest.approx([0.10, 0.15])

    def test_deal_numbered_reports_pair_split_fills(self, tmp_path: Path) -> None:
        """Real MT5 reports carry a unique deal id per row.

        Grouping by that id would strand every entry with no exit; the deal
        sequence must be used instead, so an in/in/out/out sequence becomes
        ONE position with the aggregated entry quantity and both exits.
        """
        path = tmp_path / "deal_numbered.htm"
        path.write_text(_split_fill_html_text(deal_ids=[2, 3, 4, 5, 6, 7]), encoding="utf-8")

        ref = MT5HTMLImporter().load(path)
        assert len(ref.trades) == 2
        first = ref.trades[0]
        assert first.quantity == pytest.approx(0.15)
        assert first.pnl == pytest.approx(550.0)
        assert len(first.exits) == 2
        assert ref.trades[1].quantity == pytest.approx(0.10)


_ORDERS_ROWS = [
    ("1001", "2024.01.03 08:00:00", "EURUSD", "buy", "in",
     "0.10", "1.08500", "1.08000", "1.09500", "Entry"),
    ("1002", "2024.01.03 09:00:00", "EURUSD", "buy", "in",
     "0.05", "1.08600", "1.08000", "1.09500", "Add"),
    ("1003", "2024.01.03 16:00:00", "EURUSD", "sell", "out",
     "0.10", "1.08800", "", "", "Partial TP"),
    ("1004", "2024.01.03 17:00:00", "EURUSD", "sell", "out",
     "0.05", "1.09000", "", "", "TP 1.09000"),
    ("1005", "2024.01.04 08:00:00", "EURUSD", "sell", "in",
     "0.10", "1.09200", "1.09700", "1.08500", "Entry Short"),
    ("1006", "2024.01.04 16:00:00", "EURUSD", "buy", "out",
     "0.10", "1.09700", "", "", "SL 1.09700"),
]

_TRADES_ROWS = [
    ("2024.01.03 08:00:00", "buy", "in", "0.10", "1.08500",
     "1001", "-0.50", "0.00", "", "Entry"),
    ("2024.01.03 09:00:00", "buy", "in", "0.05", "1.08600",
     "1002", "-0.25", "0.00", "", "Add"),
    ("2024.01.03 16:00:00", "sell", "out", "0.10", "1.08800",
     "1003", "-0.75", "0.00", "300.00", "Partial TP"),
    ("2024.01.03 17:00:00", "sell", "out", "0.05", "1.09000",
     "1004", "-0.50", "0.00", "250.00", "TP 1.09000"),
    ("2024.01.04 08:00:00", "sell", "in", "0.10", "1.09200",
     "1005", "-0.50", "0.00", "", "Entry Short"),
    ("2024.01.04 16:00:00", "buy", "out", "0.10", "1.09700",
     "1006", "-0.50", "0.00", "-250.00", "SL 1.09700"),
]


def _split_fill_html_text(deal_ids: list[int] | None = None) -> str:
    """Build the same report as tests/fixtures/validation/mt5_html/split_fills.html."""
    deal_ids = deal_ids or [1, 1, 1, 1, 2, 2]

    def row(cells: tuple[str, ...]) -> str:
        cells_html = "\n".join(f"        <td>{cell}</td>" for cell in cells)
        return f"      <tr>\n{cells_html}\n      </tr>\n"

    order_rows = "".join(row(order) for order in _ORDERS_ROWS)
    trade_rows = "".join(
        row(
            (
                zeit, str(deal), "EURUSD", typ, richtung, volumen, preis,
                auftrag, kommission, swap, gewinn, kommentar,
            )
        )
        for deal, (zeit, typ, richtung, volumen, preis, auftrag,
                   kommission, swap, gewinn, kommentar) in zip(
            deal_ids, _TRADES_ROWS, strict=True
        )
    )
    return f"""<!DOCTYPE html>
<html lang="en">
<head><meta charset="utf-8"><title>Strategietesterbericht</title></head>
<body>
<h1>Strategietesterbericht</h1>
<div class="meta">
  <table>
    <tr><th scope="col">Expertenprogramm:</th><td colspan="3">SplitFillStrategy</td></tr>
    <tr><td>Symbol:</td><td colspan="3">EURUSD</td></tr>
    <tr><td>Periode:</td><td colspan="3">H1 (2024.01.02 - 2024.02.01)</td></tr>
  </table>
</div>
<div class="orders">
  <h2>Orders</h2>
  <table>
    <thead>
      <tr>
        <th>Auftrag</th><th>Zeit</th><th>Symbol</th><th>Typ</th><th>Richtung</th>
        <th>Volumen</th><th>Preis</th><th>S / L</th><th>T / P</th><th>Kommentar</th>
      </tr>
    </thead>
    <tbody>
{order_rows}    </tbody>
  </table>
</div>
<div class="trades">
  <h2>Trades</h2>
  <table>
    <thead>
      <tr>
        <th>Zeit</th><th>Trade</th><th>Symbol</th><th>Typ</th><th>Richtung</th>
        <th>Volumen</th><th>Preis</th><th>Auftrag</th><th>Kommission</th>
        <th>Swap</th><th>Gewinn</th><th>Kommentar</th>
      </tr>
    </thead>
    <tbody>
{trade_rows}    </tbody>
  </table>
</div>
</body>
</html>
"""


def test_split_fill_html_fixture_is_deterministic(tmp_path: Path) -> None:
    built = tmp_path / "split.htm"
    built.write_text(_split_fill_html_text(), encoding="utf-8")
    ref_a = MT5HTMLImporter().load(built)
    ref_b = MT5HTMLImporter().load(_split_fill_html())
    assert len(ref_a.trades) == len(ref_b.trades)
    for a, b in zip(ref_a.trades, ref_b.trades, strict=True):
        assert a.direction == b.direction
        assert a.quantity == pytest.approx(b.quantity)
        assert a.pnl == pytest.approx(b.pnl)


class TestPairingQuantityGuard:
    """``_quantity`` fails closed on corrupt fill quantities instead of
    silently zeroing them (code-review should-fix)."""

    @pytest.mark.parametrize("bad", ["abc", "1,5x", -1.0, float("nan"), float("inf")])
    def test_corrupt_quantity_raises(self, bad) -> None:
        from validation.importers._pairing import _quantity

        with pytest.raises(ValueError, match="quantity"):
            _quantity(bad)

    @pytest.mark.parametrize("absent", [None, True, False])
    def test_absent_quantity_is_zero(self, absent) -> None:
        from validation.importers._pairing import _quantity

        assert _quantity(absent) == 0.0

    def test_valid_quantity_passes(self) -> None:
        from validation.importers._pairing import _quantity

        assert _quantity("1.5") == pytest.approx(1.5)
        assert _quantity(0.0) == 0.0


class TestPairingClassificationBoundary:
    """Mutation survivors: pin the exact partial/closed boundary and the
    entry-side derivation for hedged positions."""

    def test_exit_equal_entry_minus_tolerance_is_closed(self) -> None:
        from validation.importers._pairing import (
            PositionFills,
            _quantity_tolerance,
            classify_position_fills,
        )

        tolerance = _quantity_tolerance(1.0)
        position = PositionFills(
            position_id="p1",
            entries=[{"v": 1}],
            exits=[{"v": 1}],
            entry_quantity=1.0,
            exit_quantity=1.0 - tolerance,
        )
        result = classify_position_fills([position])
        # exit == entry - tolerance is NOT strictly below the boundary,
        # so the position is closed, not partial.
        assert result[0].status == "closed"

    @pytest.mark.parametrize(
        ("direction", "deal_type", "expected_side"),
        [
            ("in", "buy", "buy"),
            ("in", "sell", "sell"),
            ("out", "sell", "buy"),
            ("out", "buy", "sell"),
            # Unknown deal type on an exit row yields no entry side —
            # never a guessed "buy" (mutation survivor).
            ("out", "balance", ""),
            ("in", "balance", ""),
        ],
    )
    def test_entry_side_scope_derives_position_side(
        self, direction, deal_type, expected_side
    ) -> None:
        from validation.importers._pairing import entry_side_scope

        row = {"dir": direction, "type": deal_type}
        symbol_of = lambda r: "EURUSD"  # noqa: E731
        deal_type_of = lambda r: r["type"]  # noqa: E731
        direction_of = lambda r: r["dir"]  # noqa: E731
        symbol, entry_side = entry_side_scope(
            row, symbol_of, deal_type_of, direction_of
        )
        assert symbol == "EURUSD"
        assert entry_side == expected_side

    def test_small_residual_stays_partial_at_true_tolerance(self) -> None:
        """A residual above the 1e-9-relative tolerance must classify as
        partial; a 1000x larger tolerance would wrongly close it
        (mutation survivor on ``_quantity_tolerance``)."""
        from validation.importers._pairing import (
            PositionFills,
            _quantity_tolerance,
            classify_position_fills,
        )

        # Pin the tolerance magnitude itself: max(1e-9, |q| * 1e-9).
        assert _quantity_tolerance(1.0) == pytest.approx(1e-9)
        assert _quantity_tolerance(1000.0) == pytest.approx(1e-6)

        # residual 5e-7 > 1e-9 tolerance -> partial (would be closed under
        # a mutated 1e-6 tolerance).
        position = PositionFills(
            position_id="p2",
            entries=[{"v": 1}],
            exits=[{"v": 1}],
            entry_quantity=1.0,
            exit_quantity=1.0 - 5e-7,
        )
        result = classify_position_fills([position])
        assert result[0].status == "partial"

    def test_zero_quantity_without_callback_raises(self) -> None:
        """A PositionFills with unset quantities and rows carrying no
        quantity keys must not silently classify closed (mutation-style
        latent gap in the quantity_of=None fallback)."""
        from validation.importers._pairing import (
            PositionFills,
            classify_position_fills,
        )

        position = PositionFills(
            position_id="p3",
            entries=[{"v": 1}],
            exits=[{"v": 1}],
        )
        with pytest.raises(ValueError, match="Cannot derive fill quantities"):
            classify_position_fills([position])

    def test_preset_side_does_not_block_deriving_the_other(self) -> None:
        """A pre-populated entry_quantity must not skip exit derivation —
        each side derives independently when it is zero."""
        from validation.importers._pairing import (
            PositionFills,
            classify_position_fills,
        )

        position = PositionFills(
            position_id="p4",
            entries=[{"quantity": 2.0}],
            exits=[{"quantity": 1.0}, {"quantity": 0.5}],
            entry_quantity=2.0,
        )
        result = classify_position_fills([position])
        assert result[0].exit_quantity == pytest.approx(1.5)
        assert result[0].status == "partial"
