"""Maintainer decision 2026-11-29 (improvement-run N01 + semantics follow-up):
the per-trade notional ceiling — position notional as a fraction of
balance/equity — defaults differently per path and stays configurable on
every path:

- **Live deployments:** unset resolves to ``DEFAULT_MAX_NOTIONAL_PER_TRADE``
  (1.0 = 100% of equity); an explicit value above 1 is bounded by the
  broker's maximum leverage (``effective_max_notional_per_trade``,
  fail-closed 1x). Live never auto-takes the broker leverage as default.
- **Native backtest engine:** unset means "bounded by ``max_leverage``" —
  the leverage-only bound the engine applied before N01 (restored): 1.0x
  equity when leverage is unset/1, up to ``max_leverage``x when set.
  An explicit ``max_position_exposure_pct`` always wins.
- **Signal replay / portfolio backtests:** unset ``max_notional_per_trade``
  means the same leverage bound — ``effective_max_leverage`` (1.0 when the
  declared ``max_leverage`` is unset/unknown).
- **vectorbt / pynecore (frozen, removed by #490):** unset resolves to 1.0
  for every asset class via ``resolve_max_position_exposure_pct``.

``RiskConfig.max_notional_per_trade`` is ``None`` when unset; each path
resolves it. The pre-submit notional cap
(``pre_submit_max_notional_equity_fraction``) is a separate optional
operator cap and is deliberately untouched.
"""

from __future__ import annotations

import math

import pytest

import live_runner.daemon as daemon
from risk.config import (
    DEFAULT_MAX_NOTIONAL_PER_TRADE,
    RiskConfig,
    effective_max_notional_per_trade,
)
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
from tests.test_signal_replay_adapter import (
    _one_bar_frame,
    _tight_stop_replay_signal,
)


def _deployment(**settings: object) -> LiveDeploymentConfig:
    return LiveDeploymentConfig(
        strategy_name="notional-default",
        account_id="acc-1",
        symbols=["AAPL"],
        timeframe="1h",
        status="ACTIVE",
        settings=dict(settings),
    )


def _live_signal(*, stop_loss: float = 98.0) -> LiveSignal:
    return make_live_signal(
        deployment_id="dep-1",
        symbol="AAPL",
        action="buy",
        theoretical_price=100.0,
        metadata={
            "entry_price": 100.0,
            "stop_loss": stop_loss,
            "take_profit": 104.0,
        },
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
    # Unset stays unset (None) on the config; the live path resolves it to
    # 1.0 — never to the leverage bound the backtest paths use.
    assert RiskConfig().max_notional_per_trade is None
    assert RiskConfig.from_settings({}).max_notional_per_trade is None
    assert effective_max_notional_per_trade(None, None) == 1.0
    assert effective_max_notional_per_trade(None, 30.0) == 1.0
    assert effective_max_notional_per_trade(None, 0.5) == 0.5
    # Direct callers bypassing RiskConfig validation fail fast on garbage
    # instead of propagating NaN/inf into sizing.
    for bad in (float("nan"), float("inf"), 0.0, -1.0, "abc"):
        with pytest.raises(ValueError):
            effective_max_notional_per_trade(bad, None)  # type: ignore[arg-type]
    config = daemon._risk_config_for_deployment(_deployment())
    assert config.max_notional_per_trade is None
    assert effective_max_notional_per_trade(config.max_notional_per_trade, None) == 1.0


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


def test_live_sizing_explicit_cap_above_one_bounded_by_broker_max() -> None:
    """``max_notional_per_trade=3.0`` on live sizes at ``min(3.0, broker_max)``:
    a declared broker maximum of 2 caps at 2x equity; an undeterminable
    broker maximum fails closed to 1x. Live never auto-takes broker
    leverage as the default."""
    deployment = _deployment(max_notional_per_trade=3.0)
    # Tight 0.1 stop: risk budget wants 1,000 shares (100k notional on 10k),
    # so the caps bind: broker_max=2 -> 2*10k/100 = 200 shares; unknown ->
    # 1x -> 100.
    tight = _live_signal(stop_loss=99.9)
    sized = daemon.size_live_signal_for_submission(
        tight,
        deployment,
        account_balance=10_000.0,
        broker_max_leverage=2.0,
    )
    assert sized.metadata["qty"] == pytest.approx(200.0)
    sized = daemon.size_live_signal_for_submission(
        tight, deployment, account_balance=10_000.0
    )
    assert sized.metadata["qty"] == pytest.approx(100.0)


def test_direct_risk_engine_unset_cap_resolves_to_1x() -> None:
    """A direct ``RiskEngine`` caller passing no caller ceiling and leaving
    the config unset gets the fail-closed 1.0 fallback — NOT the leverage
    bound. Callers wanting leverage must pass ``math.inf`` or the resolved
    leverage explicitly (the engines do)."""
    from risk.engine import RiskEngine
    from risk.models import TradeSignal

    engine = RiskEngine(RiskConfig())
    signal = TradeSignal(
        action="buy",
        symbol="X",
        entry_price=100.0,
        stop_loss=99.95,
        take_profit=None,
        timeframe="1d",
        metadata={},
    )
    # 0.05 stop: risk sizing wants 2,000 shares (200k notional on 10k) —
    # the 1.0 fallback caps at 100 shares (10k notional).
    sized = engine.calculate_position_size(
        signal=signal,
        account_balance=10_000.0,
        pip_value=1.0,
        current_exposure=0.0,
    )
    assert sized.position_size == pytest.approx(100.0)
    assert sized.decision.metadata["max_notional_per_trade"] == 1.0

    # Passing the leverage bound explicitly uncaps it (the engine contract).
    uncapped = engine.calculate_position_size(
        signal=signal,
        account_balance=10_000.0,
        pip_value=1.0,
        current_exposure=0.0,
        max_notional_per_trade=math.inf,
    )
    assert uncapped.position_size == pytest.approx(2_000.0)


# ─── Single backtests (native engine) ────────────────────────────────────────


def test_backtest_notional_constant_is_the_shared_default() -> None:
    """The backtest ``RiskConfig`` fallback and the live default share one
    constant — no drift.

    Identity, not just equality: a hardcoded ``= 1.0`` literal would keep the
    values equal today but silently drift the day the shared constant moves.
    """
    assert BACKTEST_MAX_NOTIONAL_PER_TRADE == DEFAULT_MAX_NOTIONAL_PER_TRADE
    assert BACKTEST_MAX_NOTIONAL_PER_TRADE is DEFAULT_MAX_NOTIONAL_PER_TRADE


def test_native_engine_risk_config_uses_shared_default() -> None:
    """The engine's ``RiskConfig`` fallback carries the shared 1.0 default,
    not a hardcoded copy — a literal here would drift from live."""
    engine = _engine()
    assert (
        engine._risk_engine.config.max_notional_per_trade
        == DEFAULT_MAX_NOTIONAL_PER_TRADE
    )


def test_native_backtest_unset_is_bounded_by_leverage() -> None:
    """Unset ``max_position_exposure_pct`` means "bounded by ``max_leverage``"
    — the maintainer-decided semantics: 1.0x equity when leverage is unset,
    up to ``max_leverage``x when declared. Every strategy may take as much
    as it needs, even above 100% with leverage; risk sizing limits exposure."""
    assert _native_size(_engine(max_leverage=3.0)) == pytest.approx(3_000.0)
    assert _native_size(_engine()) == pytest.approx(1_000.0)


def test_native_backtest_unset_with_high_leverage_sizes_above_1x() -> None:
    """Pin the MT5-parity-audit shape (``max_leverage=100``, no cap): an
    unset cap must not clip sizing to 1x equity — the audit's fixed-risk
    lots exceed 1x notional and parity depends on the leverage bound."""
    assert _native_size(_engine(max_leverage=100.0)) > 1_000.0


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


def _run_unset_replay(*, max_leverage: float | None):
    adapter = SignalReplayAdapter(
        max_leverage=max_leverage,
        initial_capital=100_000.0,
        default_timeframe="1m",
        fee_params={"fees": "zero"},
        slippage_params={"slippage": "none"},
    )
    return adapter.run(
        signals=[_tight_stop_replay_signal()],
        ohlcv_by_symbol={"AAPL": _one_bar_frame()},
        timeframe="1m",
        backtest_start="2026-01-01",
        backtest_end="2026-01-01",
    )


def test_signal_replay_unset_is_bounded_by_leverage() -> None:
    """Unset ``max_notional_per_trade`` in replay means the leverage bound:
    the tight-stop signal wants ~10x equity notional, so the sized quantity
    shows the effective ceiling — ``max_leverage``x equity when declared,
    1.0x when unknown (fail-closed)."""
    adapter = SignalReplayAdapter()
    assert adapter.risk_config.max_notional_per_trade is None

    bounded = _run_unset_replay(max_leverage=3.0)
    # ceiling = 3.0 -> qty = 3 * 100_000 / 100.5 (fill at bar-1 open).
    assert bounded.trades[0].quantity == pytest.approx(300_000.0 / 100.5, rel=0.01)
    assert bounded.meta.max_leverage == 3.0
    assert bounded.meta.parameters["effective_max_notional_per_trade"] == pytest.approx(3.0)

    unknown = _run_unset_replay(max_leverage=None)
    # Undeclared leverage fails closed to 1x — and stays recorded as unset
    # (None), not silently rewritten to 1.0.
    assert unknown.trades[0].quantity == pytest.approx(100_000.0 / 100.5, rel=0.01)
    assert unknown.meta.max_leverage is None
    assert unknown.meta.parameters["effective_max_notional_per_trade"] == pytest.approx(1.0)


def test_signal_replay_explicit_notional_cap_wins() -> None:
    """An explicit ``max_notional_per_trade`` always wins over the leverage
    bound: 0.5 caps below the 3x leverage ceiling."""
    adapter = SignalReplayAdapter(
        risk_config=RiskConfig(max_notional_per_trade=0.5),
        max_leverage=3.0,
        initial_capital=100_000.0,
        default_timeframe="1m",
        fee_params={"fees": "zero"},
        slippage_params={"slippage": "none"},
    )
    result = adapter.run(
        signals=[_tight_stop_replay_signal()],
        ohlcv_by_symbol={"AAPL": _one_bar_frame()},
        timeframe="1m",
        backtest_start="2026-01-01",
        backtest_end="2026-01-01",
    )
    assert result.trades[0].quantity == pytest.approx(50_000.0 / 100.5, rel=0.01)


def test_run_signals_api_default_notional_is_unset(viewer_client, monkeypatch) -> None:
    """``POST /api/backtests/run-signals`` without ``max_notional_per_trade``
    leaves the cap unset — replay resolves it to the leverage bound."""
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
    assert adapter_init_kwargs["risk_config"].max_notional_per_trade is None  # type: ignore[union-attr]


def test_run_signals_api_explicit_notional_reaches_risk_config(
    viewer_client, monkeypatch
) -> None:
    """``max_notional_per_trade: 0.5`` on the request reaches the adapter's
    ``RiskConfig`` — the request path, not just construction."""
    import viewer.main as viewer_app_module
    from tests.test_viewer_features import (
        _leverage_replay_payload,
        _stub_signal_replay_pipeline,
        _wait_for_viewer_task,
    )

    adapter_init_kwargs: dict[str, object] = {}
    _stub_signal_replay_pipeline(viewer_app_module, monkeypatch, adapter_init_kwargs)

    response = viewer_client.post(
        "/api/backtests/run-signals",
        json=_leverage_replay_payload(max_notional_per_trade=0.5),
    )
    assert response.status_code == 202
    task = _wait_for_viewer_task(viewer_app_module, response.json()["task_id"])
    assert task["status"] == "completed"
    assert adapter_init_kwargs["risk_config"].max_notional_per_trade == 0.5  # type: ignore[union-attr]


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


def test_optimization_unset_cap_stays_unset_into_the_engine() -> None:
    """A base backtest recorded without the setting passes ``None`` through
    ``_runtime_config_from_base_result`` into ``BacktestConfig`` — the native
    engine then applies its own unset rule (bounded by ``max_leverage``),
    not a hardcoded cap."""
    from runner.optimizer import _runtime_config_from_base_result

    runtime = _runtime_config_from_base_result(
        _base_result(max_position_exposure_pct=None)
    )
    assert runtime["max_position_exposure_pct"] is None
    engine = _engine(
        max_position_exposure_pct=runtime["max_position_exposure_pct"],
        max_leverage=3.0,
    )
    assert _native_size(engine) == pytest.approx(3_000.0)
