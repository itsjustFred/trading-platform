"""``POST /api/portfolios`` and runs that each had their own loss breaker (#901)."""

from __future__ import annotations

import json
from typing import Any

import pytest

from shared.models import BacktestMeta, BacktestResult, EquityPoint

_RESOLVED = {"rules": {"loss_breaker": {"SYM": {"enabled": True, "daily_loss_fraction": 0.05}}}}
_CONFIGURED = {"rules_config": {"loss_breaker": {"enabled": True, "daily_loss_fraction": 0.05}}}


def _save_run(tmp_path, backtest_id: str, data: dict[str, Any] | None = None) -> None:
    backtests_dir = tmp_path / "backtests"
    backtests_dir.mkdir(parents=True, exist_ok=True)
    BacktestResult(
        meta=BacktestMeta(
            id=backtest_id,
            created_at="2026-01-01T00:00:00+00:00",
            engine="native",
            strategies=[backtest_id],
            backtest_start="2024-01-01",
            backtest_end="2024-01-28",
            data={"symbols": ["SYM"], "timeframes": ["1d"], **(data or {})},
        ),
        trades=[],
        equity_curve=[
            EquityPoint(time=f"2024-01-{day:02d}T00:00:00+00:00", equity=100000.0 + day)
            for day in range(1, 29)
        ],
    ).save(backtests_dir / f"{backtest_id}.trades.json")


def _create(client, *backtest_ids: str, legacy: bool = False):
    if legacy:
        rows = {"strategies": [{"name": run, "backtest_id": run} for run in backtest_ids]}
    else:
        rows = {
            "components": [
                {"strategy_name": run, "symbol": "SYM", "timeframe": "1d", "backtest_id": run}
                for run in backtest_ids
            ]
        }
    return client.post("/api/portfolios", json={"name": "Basket", **rows})


@pytest.mark.parametrize("legacy", [False, True], ids=["components", "strategies"])
@pytest.mark.parametrize("meta", [_RESOLVED, _CONFIGURED], ids=["rules", "rules_config"])
def test_a_combined_portfolio_refuses_runs_with_a_loss_breaker(
    viewer_client, tmp_path, meta, legacy
) -> None:
    _save_run(tmp_path, "plain")
    _save_run(tmp_path, "gated-one", meta)
    _save_run(tmp_path, "gated-two", meta)

    response = _create(viewer_client, "gated-one", "plain", "gated-two", legacy=legacy)

    assert response.status_code == 400
    detail = response.json()["detail"]
    assert "'gated-one', 'gated-two' ran with rules.loss_breaker" in detail
    assert "'plain'" not in detail
    # Nothing was stored.
    assert viewer_client.get("/api/portfolios").json() == []
    assert not list((tmp_path / "portfolios").glob("*.json"))


@pytest.mark.parametrize(
    "meta",
    [_RESOLVED, _CONFIGURED, {"rules": "garbage"}],
    ids=["rules", "rules_config", "unreadable"],
)
def test_a_single_component_portfolio_keeps_its_loss_breaker(
    viewer_client, tmp_path, meta
) -> None:
    """One component is the account the breaker was measured on."""
    _save_run(tmp_path, "gated", meta)

    assert _create(viewer_client, "gated").status_code == 201


@pytest.mark.parametrize(
    "meta",
    [
        {},
        {"rules": {}, "rules_config": {}},
        {"rules": {"broker_volume": {"SYM": {}}}, "rules_config": {"broker_volume": {}}},
        {
            "rules": {"loss_breaker": {"SYM": {"enabled": False}}},
            "rules_config": {"loss_breaker": {"enabled": False}},
        },
    ],
    ids=["no-rules", "empty-rules", "other-rule", "disabled"],
)
def test_runs_without_an_active_loss_breaker_combine(viewer_client, tmp_path, meta) -> None:
    _save_run(tmp_path, "plain")
    _save_run(tmp_path, "other", meta)

    response = _create(viewer_client, "plain", "other")

    assert response.status_code == 201
    assert len(response.json()["components"]) == 2


def test_unreadable_rules_are_refused_as_unknown(viewer_client, tmp_path) -> None:
    """Neither a 500 nor a silent "had no breaker"."""
    _save_run(tmp_path, "plain")
    _save_run(tmp_path, "gated", _RESOLVED)
    _save_run(tmp_path, "broken", {"rules": "garbage"})

    response = _create(viewer_client, "plain", "gated", "broken")

    assert response.status_code == 400
    detail = response.json()["detail"]
    assert "'gated' ran with rules.loss_breaker" in detail
    assert "'broken'" in detail
    assert "cannot be read" in detail


def test_an_existing_combined_portfolio_stays_readable_and_renamable(
    viewer_client, tmp_path
) -> None:
    _save_run(tmp_path, "one")
    _save_run(tmp_path, "two")
    created = _create(viewer_client, "one", "two").json()
    # The stored runs turn out to have used the rule: a portfolio from before the check.
    _save_run(tmp_path, "one", _RESOLVED)
    _save_run(tmp_path, "two", _RESOLVED)
    url = f"/api/portfolios/{created['id']}"

    assert viewer_client.get(url).json()["components"] == created["components"]
    assert viewer_client.patch(url, json={"name": "Renamed"}).status_code == 200
    stored = json.loads((tmp_path / "portfolios" / f"{created['id']}.json").read_text())
    assert stored["name"] == "Renamed"
    assert stored["components"] == created["components"]
    assert stored["combined_stats"] == created["combined_stats"]
