"""Tests for validation.reporting.json_report gate wiring and stat comparison.

Covers:
- DV-B33: ``TradeComparisonConfig`` must be importable from the module's runtime
  annotations (public signatures name it; a missing import is a latent NameError).
- DV-B34: infinity handling must be symmetric for ``+inf`` and ``-inf``.
- DV-B35: stat gates must require every computed tolerance to hold (AND, not OR).
"""

from __future__ import annotations

import json
import typing

import pytest

from tests.validation.data_factory import (
    make_passing_risk_evidence,
    make_reference,
    make_trade,
)
from validation.reporting import json_report
from validation.reporting.json_report import (
    StatDelta,
    TradeStatistics,
    _compare_stats,
    _stats_from_values,
    generate_json_report,
)


def _delta(deltas: list[StatDelta], field: str) -> StatDelta:
    return next(d for d in deltas if d.field == field)


class TestTradeComparisonConfigWiring:
    def test_public_signatures_resolve_trade_comparison_config(self) -> None:
        """DV-B33: the annotation must resolve at runtime (no latent NameError)."""
        hints = typing.get_type_hints(json_report.generate_json_report)
        assert "trade_comparison_config" in hints
        assert hints["trade_comparison_config"] is not None

        md_hints = typing.get_type_hints(json_report.generate_markdown_report)
        assert "trade_comparison_config" in md_hints

    def test_builder_signature_resolves_trade_comparison_config(self) -> None:
        hints = typing.get_type_hints(json_report._build_trade_delta_report)
        assert "trade_comparison_config" in hints


class TestInfinitySymmetry:
    def test_negative_infinity_matches_itself(self) -> None:
        """DV-B34: two identical -inf values must not be reported as a mismatch."""
        expected = TradeStatistics(profit_factor=float("-inf"))
        actual = TradeStatistics(profit_factor=float("-inf"))

        deltas = _compare_stats(expected, actual)
        pf = _delta(deltas, "profit_factor")

        assert pf.passed is True
        assert pf.absolute_diff == 0.0
        assert pf.relative_diff == 0.0

    def test_negative_infinity_recovery_factor_matches_itself(self) -> None:
        expected = TradeStatistics(recovery_factor=float("-inf"))
        actual = TradeStatistics(recovery_factor=float("-inf"))

        pf = _delta(_compare_stats(expected, actual), "recovery_factor")
        assert pf.passed is True

    def test_positive_and_negative_infinity_mismatch(self) -> None:
        expected = TradeStatistics(profit_factor=float("inf"))
        actual = TradeStatistics(profit_factor=float("-inf"))

        pf = _delta(_compare_stats(expected, actual), "profit_factor")
        assert pf.passed is False
        assert pf.explanation != ""

    def test_negative_infinity_vs_finite_mismatch(self) -> None:
        expected = TradeStatistics(profit_factor=float("-inf"))
        actual = TradeStatistics(profit_factor=1.5)

        pf = _delta(_compare_stats(expected, actual), "profit_factor")
        assert pf.passed is False


class TestAndToleranceGate:
    def test_pct_diff_of_one_is_not_rescued_by_absolute_tolerance(self) -> None:
        """DV-B35: abs tolerance must not absorb a completely wrong value."""
        expected = TradeStatistics(net_profit=0.0)
        actual = TradeStatistics(net_profit=0.001)

        net = _delta(_compare_stats(expected, actual), "net_profit")
        assert net.passed is False

    def test_gate_requires_all_tolerances_to_hold(self) -> None:
        """A value inside rel tolerance but outside abs tolerance must fail."""
        expected = TradeStatistics(net_profit=1_000_000.0)
        actual = TradeStatistics(net_profit=1_000_000.5)
        # abs diff 0.5 > 0.01 abs tol, rel diff 5e-7 < 1e-3 rel tol
        net = _delta(_compare_stats(expected, actual), "net_profit")
        assert net.passed is False
        assert net.severity == "error"

    def test_gate_passes_when_all_tolerances_hold(self) -> None:
        expected = TradeStatistics(net_profit=100.0)
        actual = TradeStatistics(net_profit=100.005)
        # abs diff 0.005 <= 0.01 AND rel diff 5e-5 <= 1e-3
        net = _delta(_compare_stats(expected, actual), "net_profit")
        assert net.passed is True

    def test_win_rate_scale_free_gate_not_weakened(self) -> None:
        expected = TradeStatistics(win_rate=0.5)
        actual = TradeStatistics(win_rate=0.75)

        wr = _delta(_compare_stats(expected, actual), "win_rate")
        assert wr.passed is False


class TestCanonicalStats:
    def test_mt5_percentage_fields_are_normalized_to_fractions(self) -> None:
        stats = _stats_from_values(
            {"win_rate": 45.12, "max_drawdown_pct": 5.52},
            source_framework="mt5_html",
        )
        assert stats.win_rate == pytest.approx(0.4512)
        assert stats.max_drawdown_pct == pytest.approx(0.0552)

    def test_legacy_mt5_xlsx_alias_still_scales_percent_stats(self) -> None:
        """Stored ``mt5_xlsx`` references keep percent→fraction scaling."""
        stats = _stats_from_values(
            {"win_rate": 45.12, "max_drawdown_pct": 5.52},
            source_framework="mt5_xlsx",
        )
        assert stats.win_rate == pytest.approx(0.4512)
        assert stats.max_drawdown_pct == pytest.approx(0.0552)

    def test_mt5_percent_frameworks_cover_all_mt5_frameworks(self) -> None:
        """Every ``mt5*`` framework must opt into percent→fraction scaling.

        Guards the registration contract: adding an MT5 importer framework
        to ``ALLOWED_FRAMEWORKS`` without listing it in
        ``PERCENT_SCALE_FRAMEWORKS`` would silently keep percent-scale stats.
        """
        from validation.reference import ALLOWED_FRAMEWORKS, PERCENT_SCALE_FRAMEWORKS

        mt5_frameworks = {f for f in ALLOWED_FRAMEWORKS if f.startswith("mt5")}
        assert mt5_frameworks <= PERCENT_SCALE_FRAMEWORKS

    def test_every_allowed_framework_is_classified_for_stat_scaling(self) -> None:
        """A new framework must declare its stat scale, not drift silently.

        ``PERCENT_SCALE_FRAMEWORKS`` and ``FRACTION_SCALE_FRAMEWORKS`` hold
        the two stat scales; every ``ALLOWED_FRAMEWORKS`` member must be
        named in one of them, so adding a framework without choosing a
        scale fails this test instead of guessing wrong in
        ``_stats_from_values``.
        """
        from validation.reference import (
            ALLOWED_FRAMEWORKS,
            FRACTION_SCALE_FRAMEWORKS,
            PERCENT_SCALE_FRAMEWORKS,
        )

        classified = PERCENT_SCALE_FRAMEWORKS | FRACTION_SCALE_FRAMEWORKS
        assert ALLOWED_FRAMEWORKS <= classified
        assert PERCENT_SCALE_FRAMEWORKS <= ALLOWED_FRAMEWORKS
        assert not (PERCENT_SCALE_FRAMEWORKS & FRACTION_SCALE_FRAMEWORKS)

    def test_stat_scale_classification_matches_expected_frameworks(self) -> None:
        """Pin which scale each known framework uses: the partition tests
        prove coverage and disjointness but not that a framework landed in
        the *correct* set."""
        from validation.reference import (
            FRACTION_SCALE_FRAMEWORKS,
            PERCENT_SCALE_FRAMEWORKS,
        )

        # MT5 report stats print win_rate/max_drawdown_pct on a 0-100
        # scale; every other importer normalises to fractions.
        assert PERCENT_SCALE_FRAMEWORKS == {"mt5_html", "mt5_xlsx"}
        assert FRACTION_SCALE_FRAMEWORKS == {
            "native",
            "lean",
            "stockkit",
            "vectorbt",
            "pynecore",
            "unknown",
        }

    def test_unclassified_framework_fails_closed(self) -> None:
        """A framework outside both scale sets is a registration bug."""
        with pytest.raises(ValueError, match="not classified"):
            _stats_from_values(
                {"win_rate": 45.0}, source_framework="not_a_real_framework"
            )


class TestRiskEvidenceGate:
    def test_empty_statistics_evidence_fails_report(self) -> None:
        reference = make_reference([])
        data = json.loads(
            json_report.generate_json_report(
                reference,
                reference,
                risk_delta_report=make_passing_risk_evidence(),
            )
        )
        assert data["stat_passed"] is False
        assert any(
            delta["field"] == "statistics_evidence"
            for delta in data["stat_deltas"]
        )

    def test_missing_equity_evidence_fails_certification(self) -> None:
        reference = make_reference([make_trade()])
        reference.equity_curve = []
        reference.equity_evidence_status = "missing"
        data = json.loads(
            json_report.generate_json_report(
                reference,
                reference,
                risk_delta_report=make_passing_risk_evidence(),
            )
        )
        assert data["passed"] is False
        assert data["equity_passed"] is False
        assert data["equity_evidence_status"] == "missing"

    def test_missing_risk_evidence_fails_report(self) -> None:
        reference = make_reference([make_trade()])
        data = json.loads(json_report.generate_json_report(reference, reference))
        assert data["passed"] is False
        assert data["risk_passed"] is False
        assert data["risk_evidence_status"] == "missing"

    def test_empty_risk_evidence_fails_report(self) -> None:
        reference = make_reference([make_trade()])
        data = json.loads(
            json_report.generate_json_report(reference, reference, risk_delta_report=[])
        )
        assert data["passed"] is False
        assert data["risk_evidence_status"] == "empty"

    def test_failed_risk_evidence_fails_report(self) -> None:
        reference = make_reference([make_trade()])
        risk = make_passing_risk_evidence()
        risk[0].passed = False
        data = json.loads(
            json_report.generate_json_report(
                reference, reference, risk_delta_report=risk
            )
        )
        assert data["passed"] is False
        assert data["risk_evidence_status"] == "failed"

    def test_failed_risk_field_is_a_warning_delta(self) -> None:
        """A failing risk field is emitted at severity=warning, never info.

        The gate still reports the risk evidence as failed, so an info-level
        delta under-reports the mismatch in the structured and markdown report:
        consumers counting warnings miss a risk field that did not match.
        """
        from validation.comparison.comparison import FieldComparisonResult
        from validation.risk.comparison import RiskComparisonReport, RiskComparisonResult

        reference = make_reference([make_trade()])
        result = RiskComparisonResult(
            field_results={
                "position_size": FieldComparisonResult(
                    field="position_size",
                    expected=1.0,
                    actual=2.0,
                    tolerance=0.01,
                    passed=False,
                    message="position size differs",
                )
            },
            passed=False,
        )
        risk = RiskComparisonReport(trade_results=[result], passed=False)

        data = json.loads(
            json_report.generate_json_report(reference, reference, risk_delta_report=risk)
        )

        deltas = {delta["field"]: delta for delta in data["risk_deltas"]}
        assert deltas["risk_position_size"]["passed"] is False
        assert deltas["risk_position_size"]["severity"] == "warning"
        assert data["risk_passed"] is False
        assert data["risk_evidence_status"] == "failed"


class TestStatDeltaDefaults:
    def test_infinite_match_explanation_names_the_sign(self) -> None:
        expected = TradeStatistics(profit_factor=float("-inf"))
        actual = TradeStatistics(profit_factor=float("-inf"))

        pf = _delta(_compare_stats(expected, actual), "profit_factor")
        assert "both infinite" in pf.explanation

    @pytest.mark.parametrize("field", ["win_rate", "net_profit", "sharpe_ratio"])
    def test_missing_fields_still_compared(self, field: str) -> None:
        deltas = _compare_stats(TradeStatistics(), TradeStatistics())
        assert field in {d.field for d in deltas}


class TestCanonicalStatsPath:
    def test_stored_platform_stats_never_preferred(self) -> None:
        """C4: single canonical computation path — recompute from trades.

        A platform result with empty trades but curated stored stats must
        compare recomputed zeros, never the stored numbers.
        """
        import json

        from shared.models import Trade, TradeExit
        from tests.validation.data_factory import make_reference
        from validation.reference import ValidationReference

        winning = Trade(
            id=1,
            symbol="EURUSD",
            direction="LONG",
            entry_time="2024-01-01T10:00:00Z",
            entry_price=1.1000,
            quantity=1000.0,
            exits=[
                TradeExit(
                    time="2024-01-01T11:00:00Z",
                    price=1.1050,
                    quantity=1000.0,
                    pnl=50.0,
                )
            ],
            pnl=50.0,
        )
        ref = make_reference([winning])
        platform = ValidationReference(
            strategy_name="test_strategy",
            source_framework="unknown",
            symbol="EURUSD",
            timeframe="1h",
            settings={},
            trades=[],
            stats={"net_profit": 999999.0},
            raw_metadata={},
            allow_empty=True,
        )
        data = json.loads(generate_json_report(ref, platform))
        net = _delta(
            [StatDelta(**d) for d in data["stat_deltas"]],
            "net_profit",
        )
        assert net.actual == 0.0
        assert net.passed is False


class TestMt5HtmlPercentScaleRegistration:
    """``mt5_html`` must stay registered percent-scale end to end: a real
    fixture import normalizes win_rate/drawdown to fractions (mutation
    survivor: removing the framework from PERCENT_SCALE_FRAMEWORKS)."""

    def test_fixture_stats_normalize_to_fractions(self) -> None:
        from pathlib import Path

        from validation.importers.mt5_html import MT5HTMLImporter
        from validation.reporting.json_report import _stats_from_values

        ref = MT5HTMLImporter().load(
            Path("tests/fixtures/validation/mt5_html/sample_report.html")
        )
        raw_win_rate = ref.stats["win_rate"]
        assert raw_win_rate > 1.0  # percent scale as printed by MT5
        stats = _stats_from_values(ref.stats, ref.source_framework)
        assert stats.win_rate == pytest.approx(raw_win_rate / 100.0)
        assert stats.max_drawdown_pct == pytest.approx(
            ref.stats["max_drawdown_pct"] / 100.0
        )
