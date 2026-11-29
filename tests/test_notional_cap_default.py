"""Maintainer decision 2026-11-29 (improvement-run N01): the per-trade
notional ceiling — position notional as a fraction of balance/equity —
defaults to 1.0 (100 %) on every path and stays configurable on every
path: live deployments, single backtests, signal-replay portfolio runs and
optimization runs. Values above 1 remain leverage, bounded by the broker
maximum exactly as before (``risk.config.effective_max_notional_per_trade``,
fail-closed 1x); the pre-submit notional cap
(``pre_submit_max_notional_equity_fraction``) is a separate optional
operator cap and is deliberately untouched.
"""

from __future__ import annotations

import pytest

import live_runner.daemon as daemon
from risk.config import DEFAULT_MAX_NOTIONAL_PER_TRADE, RiskConfig
from runner.engine_pkg.trading_engine import (
    BACKTEST_MAX_NOTIONAL_PER_TRADE,
    TradeEngine,
)
from runner.engines._shared import resolve_max_position_exposure_pct
from runner.engines.base import BacktestConfig
from runner.engines.signal_replay_adapter import SignalReplayAdapter
from shared.models import (
    BacktestMeta,
    BacktestResult,
    LiveDeploymentConfig,
    LiveSignal,
)
from tests.builders import make_live_signal


def _deployment(**settings: object) -> LiveDeploymentConfig:
    return LiveDeploymentConfig(
        strategy_name="notional-default",
        account_id="acc-1",
        symbols=["AAPL"],
        timeframe="1h",
        status="ACTIVE",
        settings=dict(settings),
    )


def _live_signal() -> LiveSignal:
    return make_live_signal(
        deployment_id="dep-1",
        symbol="AAPL",
        action="buy",
        theoretical_price=100.0,
        metadata={"entry_price": 100.0, "stop_loss": 98.0, "take_profit": 104.0},
    )


def _engine(**overrides: object) -> TradeEngine:
    config: dict[str, object] = {
        "strategy_name": "notional-default",
        "symbols": ["T"],
        "timeframe": "1m",
        "start_date": "2024-01-01",
        "end_date": "2024-01-02",
        "initial_capital": 100_000.0,
        "risk_per_trade_pct": 0.01,
        "parameters": {"fees": "zero", "slippage": "none"},
    }
    config.update(overrides)
    return TradeEngine(BacktestConfig(**config), symbol="T")  # type: ignore[arg-type]


def _native_size(engine: TradeEngine) -> float:
    """Size a 0.1%-stop LONG at price 100 on a fresh 100k engine.

    Risk sizing alone wants 10,000 units (100k * 1% / 0.1); every notional
    ceiling below that binds, so the returned quantity IS the effective
    notional cap in units of equity.
    """
    return float(
        engine._calculate_position_size(
            entry_price=100.0,
            stop_loss_price=99.9,
            direction="LONG",
        )
    )


# ─── Live deployments ────────────────────────────────────────────────────────


def test_live_default_notional_cap_is_100pct() -> None:
    import risk

    # The constant is part of the package's public surface.
    assert "DEFAULT_MAX_NOTIONAL_PER_TRADE" in risk.__all__
    assert risk.DEFAULT_MAX_NOTIONAL_PER_TRADE == DEFAULT_MAX_NOTIONAL_PER_TRADE
    assert DEFAULT_MAX_NOTIONAL_PER_TRADE == 1.0
    assert RiskConfig().max_notional_per_trade == 1.0
    config = daemon._risk_config_for_deployment(_deployment())
    assert config.max_notional_per_trade == 1.0


def test_live_explicit_notional_cap_reaches_risk_config() -> None:
    assert (
        daemon._risk_config_for_deployment(
            _deployment(max_notional_per_trade=0.5)
        ).max_notional_per_trade
        == 0.5
    )
    assert (
        daemon._risk_config_for_deployment(
            _deployment(max_notional_per_trade=3.0)
        ).max_notional_per_trade
        == 3.0
    )


def test_live_sizing_uses_the_100pct_default() -> None:
    """A deployment without ``max_notional_per_trade`` sizes against 1.0.

    1 % of 10k = 100 risk / distance 2 = 50 shares (notional 5,000 = 50 % of
    equity — under the 100 % cap). Under the old 0.20 default the same order
    was clipped to 20 shares.
    """
    sized = daemon.size_live_signal_for_submission(
        _live_signal(), _deployment(), account_balance=10_000.0
    )
    assert sized.metadata["qty"] == pytest.approx(50.0)


def test_live_sizing_explicit_cap_still_binds() -> None:
    sized = daemon.size_live_signal_for_submission(
        _live_signal(),
        _deployment(max_notional_per_trade=0.2),
        account_balance=10_000.0,
    )
    # 0.2 * 10k / 100 = 20 shares — below the 50 the risk budget wants.
    assert sized.metadata["qty"] == pytest.approx(20.0)


# ─── Single backtests (native engine) ────────────────────────────────────────


def test_backtest_notional_constant_is_the_shared_default() -> None:
    """The backtest fallback and ``RiskConfig`` share one constant — no drift.

    Identity, not just equality: a hardcoded ``= 1.0`` literal would keep the
    values equal today but silently drift the day the shared constant moves.
    """
    assert BACKTEST_MAX_NOTIONAL_PER_TRADE == DEFAULT_MAX_NOTIONAL_PER_TRADE
    assert BACKTEST_MAX_NOTIONAL_PER_TRADE is DEFAULT_MAX_NOTIONAL_PER_TRADE


def test_native_engine_risk_config_uses_shared_default() -> None:
    """The engine's ``RiskConfig`` carries the shared 1.0 default, not a
    hardcoded copy — a literal here would drift from live the same way."""
    engine = _engine()
    assert (
        engine._risk_engine.config.max_notional_per_trade
        == DEFAULT_MAX_NOTIONAL_PER_TRADE
    )


def test_native_backtest_default_caps_notional_at_100pct() -> None:
    """Unset ``max_position_exposure_pct`` is a 1.0 cap, not "leverage only".

    With ``max_leverage=3`` declared but no position cap, the old behaviour
    let the free-margin clamp size ~3x equity notional; the maintainer
    decision makes the notional ceiling itself default to 1.0, so leverage
    above 1x now requires an explicit ``max_position_exposure_pct`` — the
    same rule live deployments follow (configured cap vs broker maximum).
    """
    assert _native_size(_engine(max_leverage=3.0)) == pytest.approx(1_000.0)


def test_native_backtest_explicit_cap_0_5() -> None:
    assert (
        _native_size(_engine(max_position_exposure_pct=0.5, max_leverage=3.0))
        == pytest.approx(500.0)
    )


def test_native_backtest_explicit_cap_3_with_leverage() -> None:
    """Values > 1 stay allowed: cap 3.0 + broker max 3x sizes ~3x equity."""
    assert (
        _native_size(_engine(max_position_exposure_pct=3.0, max_leverage=3.0))
        == pytest.approx(3_000.0)
    )


def test_native_backtest_cap_above_leverage_is_bounded() -> None:
    """``max_leverage`` unset fails closed to 1x and still bounds a 3.0 cap."""
    assert _native_size(_engine(max_position_exposure_pct=3.0)) == pytest.approx(
        1_000.0
    )


# ─── vectorbt / pynecore family (shared resolver; optimizer runs vectorbt) ──


def test_shared_resolver_default_notional_is_100pct_for_every_asset_class() -> None:
    for asset_class in ("equity", "equities", "stock", "forex", "crypto", "unknown", ""):
        assert resolve_max_position_exposure_pct(None, asset_class) == 1.0, asset_class


def test_shared_resolver_explicit_values_pass_through() -> None:
    assert resolve_max_position_exposure_pct(0.5, "forex") == 0.5
    assert resolve_max_position_exposure_pct(3.0, "forex") == 3.0


# ─── Signal-replay portfolio backtests ───────────────────────────────────────


def test_signal_replay_default_notional_is_100pct() -> None:
    adapter = SignalReplayAdapter()
    assert adapter.risk_config.max_notional_per_trade == 1.0


def test_signal_replay_explicit_notional_reaches_risk_config() -> None:
    assert (
        SignalReplayAdapter(
            risk_config=RiskConfig(max_notional_per_trade=0.5)
        ).risk_config.max_notional_per_trade
        == 0.5
    )
    assert (
        SignalReplayAdapter(
            risk_config=RiskConfig(max_notional_per_trade=3.0), max_leverage=3.0
        ).risk_config.max_notional_per_trade
        == 3.0
    )


def test_run_signals_api_default_notional_is_100pct(viewer_client, monkeypatch) -> None:
    """``POST /api/backtests/run-signals`` without ``max_notional_per_trade``
    builds the adapter's ``RiskConfig`` with the 1.0 default."""
    import viewer.main as viewer_app_module
    from tests.test_viewer_features import (
        _leverage_replay_payload,
        _stub_signal_replay_pipeline,
        _wait_for_viewer_task,
    )

    adapter_init_kwargs: dict[str, object] = {}
    _stub_signal_replay_pipeline(viewer_app_module, monkeypatch, adapter_init_kwargs)

    response = viewer_client.post(
        "/api/backtests/run-signals", json=_leverage_replay_payload()
    )
    assert response.status_code == 202
    task = _wait_for_viewer_task(viewer_app_module, response.json()["task_id"])
    assert task["status"] == "completed"
    assert adapter_init_kwargs["risk_config"].max_notional_per_trade == 1.0  # type: ignore[union-attr]


# ─── Optimization runs ───────────────────────────────────────────────────────


def _base_result(*, max_position_exposure_pct: float | None) -> BacktestResult:
    return BacktestResult(
        meta=BacktestMeta(
            id="base-1",
            created_at="2024-01-01T00:00:00+00:00",
            engine="vectorbt",
            strategies=["demo"],
            backtest_start="2024-01-01",
            backtest_end="2024-06-30",
            initial_capital=100_000.0,
            risk_per_trade_pct=0.01,
            max_position_exposure_pct=max_position_exposure_pct,
        ),
        trades=[],
        equity_curve=[],
    )


def test_optimization_inherits_base_backtest_notional_cap() -> None:
    """An optimization run takes the notional ceiling from its base backtest's
    recorded runtime config — the same way it takes ``risk_per_trade_pct``."""
    from runner.optimizer import _runtime_config_from_base_result

    runtime = _runtime_config_from_base_result(
        _base_result(max_position_exposure_pct=0.5)
    )
    assert runtime["max_position_exposure_pct"] == 0.5


def test_optimization_default_notional_is_100pct() -> None:
    """A base backtest recorded without the setting resolves to 1.0 through
    the same shared resolver every engine uses."""
    from runner.optimizer import _runtime_config_from_base_result

    runtime = _runtime_config_from_base_result(_base_result(max_position_exposure_pct=None))
    assert (
        resolve_max_position_exposure_pct(
            runtime["max_position_exposure_pct"], "forex"
        )
        == 1.0
    )
