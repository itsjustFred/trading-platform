import numpy as np
import pandas as pd
import pytest

from runner.risk_parity_optimizer import (
    candidate_universes,
    risk_contributions,
    score_risk_parity_universe,
    select_best_risk_parity_universe,
    solve_risk_parity_weights,
)


def test_solve_risk_parity_weights_equalizes_risk_contributions() -> None:
    covariance = np.diag([0.04, 0.01, 0.0025])
    weights = solve_risk_parity_weights(covariance)
    contributions = risk_contributions(weights, covariance)

    assert weights.sum() == pytest.approx(1.0)
    assert np.all(weights >= 0.0)
    assert contributions.sum() == pytest.approx(1.0)
    assert np.max(contributions) - np.min(contributions) < 0.01


def test_select_best_risk_parity_universe_returns_diagnostics() -> None:
    frame = pd.DataFrame(
        {
            "SPY": [0.01, 0.02, -0.01, 0.015, 0.004],
            "TLT": [0.002, -0.001, 0.002, 0.001, 0.003],
            "GLD": [0.004, 0.003, 0.001, -0.002, 0.002],
        }
    )

    result = select_best_risk_parity_universe(frame, [["SPY", "TLT"], ["SPY", "GLD"]])

    assert set(result["best_symbols"]) in [{"SPY", "TLT"}, {"SPY", "GLD"}]
    assert sum(result["best_weights"].values()) == pytest.approx(1.0)
    assert result["evaluated_universes"]
    assert "best_risk_contributions" in result


def test_score_risk_parity_universe_rejects_a_symbol_without_a_weight() -> None:
    """A universe whose symbols outnumber its covariance columns must raise.

    The published weights pair each symbol with a risk contribution by
    ``strict=True``: a mismatch (a universe/covariance disagreement) used to
    truncate, silently dropping a symbol from the mapping instead of attributing
    one symbol's risk to another.
    """
    returns = np.array(
        [
            [0.010, 0.020],
            [-0.005, 0.015],
            [0.012, -0.008],
            [0.004, 0.009],
        ]
    )

    with pytest.raises(ValueError, match=r"shorter"):
        score_risk_parity_universe(["SPY", "TLT", "GLD"], returns)


def test_candidate_universes_are_deterministic_and_deduped() -> None:
    assert candidate_universes(["spy", "SPY", "tlt", "gld"], max_assets=2) == [
        ["SPY", "TLT"],
        ["SPY", "GLD"],
        ["TLT", "GLD"],
    ]


def test_a_flat_asset_does_not_turn_the_correlation_penalty_into_a_bonus() -> None:
    """A halted series has no correlation; its diagonal is still 1, so the average is 0."""
    returns = np.array([[0.0, 0.01], [0.0, -0.02], [0.0, 0.015], [0.0, 0.004]])

    selection = score_risk_parity_universe(["HALTED", "SPY"], returns)

    assert selection.avg_abs_correlation == 0.0
    risk_error = sum((value - 0.5) ** 2 for value in selection.risk_contributions.values())
    assert selection.score == pytest.approx(
        0.35 * selection.diversification_ratio - 2.0 * risk_error
    )
