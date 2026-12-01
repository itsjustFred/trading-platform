"""Characterization tests for the live entry gate (G27).

These tests pin the *current* behaviour of the entry-authorization path on
main before ``live_runner/entry_gate.py`` exists: every rejection reason, its
observable outcome (no order reaches the broker), and the two ordering
properties that have been wrong before - an exit is never blocked by an
entry-only halt, and a halt written during the broker awaits is re-checked
before submit. They deliberately exercise the public daemon entry points
(``submit_order_with_risk`` and ``_prepare_claim_and_submit_signal``) rather
than the gate module, so they pass identically before and after the move.
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest

import live_runner.daemon as daemon
from live_runner.base_adapter import LivePipValue, LiveQuote
from live_runner.entry_gate import Allow, EntryGate, Reject
from live_runner.kill_switch import KILL_SWITCH_GLOBAL_SCOPE, KillSwitchMode, LiveHaltError
from live_runner.loss_breaker import LossBreakerBreachError, LossBreakerLimits
from live_runner.pre_submit_caps import PreSubmitCapViolation
from risk import TradeSignal
from runner.promotion_gate import StrategyNotPromotedError
from shared.database import (
    LiveAccountModel,
    get_live_deployment,
    set_live_kill_switch,
)
from shared.models import LiveDeploymentConfig, LiveSignal

ACCOUNT = "acc-entry-gate"
DEPLOYMENT_ID = "22222222-2222-2222-2222-222222222222"


class _Adapter:
    """Provably-demo adapter double: flat account, fresh quote, records submits."""

    def __init__(
        self,
        *,
        positions: list[dict[str, Any]] | None = None,
        quote: LiveQuote | None = None,
        demo: bool = True,
    ) -> None:
        self.positions = list(positions or [])
        self.quote = quote
        self.demo = demo
        self.submitted: list[tuple[LiveSignal, float | None]] = []

    async def submit_order(self, signal, *, qty=None):
        self.submitted.append((signal, qty))
        return "order-1"

    async def get_positions(self):
        return list(self.positions)

    async def get_balance(self):
        return 100_000.0, 100_000.0

    async def get_equity(self):
        return 100_000.0

    async def get_used_margin(self):
        return 0.0

    async def get_pip_value(self, symbol):
        return LivePipValue(
            value=1.0,
            units_per_qty=1.0,
            conversion_rate=1.0,
            quote_asset="USD",
            account_asset="USD",
            source="test",
        )

    async def get_quote(self, symbol):
        if self.quote is not None:
            return self.quote
        return LiveQuote(
            bid=100.0,
            ask=100.0,
            timestamp=datetime.now(timezone.utc),
            source="test",
            timestamp_source="broker",
        )


def _stale_quote() -> LiveQuote:
    return LiveQuote(
        bid=100.0,
        ask=100.0,
        timestamp=datetime.now(timezone.utc) - timedelta(hours=1),
        source="test",
        timestamp_source="broker",
    )


def _deployment(
    account_id: str = ACCOUNT, *, status: str = "ACTIVE", **settings: Any
) -> LiveDeploymentConfig:
    return LiveDeploymentConfig(
        id=str(uuid.uuid4()),
        strategy_name="demo",
        account_id=account_id,
        symbols=["AAPL"],
        timeframe="1h",
        status=status,
        signal_source="internal",
        signal_source_type="internal",
        signal_config={"channel_id": "100000000000000999"},
        settings=dict(settings),
    )


def _entry_signal(
    deployment: LiveDeploymentConfig, metadata: dict[str, Any] | None = None
) -> LiveSignal:
    return LiveSignal(
        deployment_id=str(deployment.id),
        symbol="AAPL",
        action="buy",
        theoretical_price=100.0,
        timestamp=datetime.now(timezone.utc),
        metadata={"stop_loss": 95.0, "take_profit": 110.0, **dict(metadata or {})},
    )


def _exit_signal(deployment: LiveDeploymentConfig) -> LiveSignal:
    return LiveSignal(
        deployment_id=str(deployment.id),
        symbol="AAPL",
        action="sell",
        theoretical_price=100.0,
        timestamp=datetime.now(timezone.utc),
        metadata={
            "exit_only": True,
            "signal_intent": "exit",
            "risk_sizing_mode": "exit_only",
            "exit_fraction": 1.0,
            "qty": 5.0,
            "explicit_qty": 5.0,
        },
    )


def _trade_signal(live_signal: LiveSignal) -> TradeSignal:
    return TradeSignal(
        action=live_signal.action,
        symbol=live_signal.symbol,
        entry_price=float(live_signal.theoretical_price),
        stop_loss=95.0,
        take_profit=110.0,
        timeframe="1h",
        metadata={},
    )


@pytest.fixture
def account(isolated_db_sandbox):
    database, _engine, _data_dir = isolated_db_sandbox
    database.init_db()
    with database.get_session() as session:
        session.add(LiveAccountModel(id=ACCOUNT, broker="alpaca", name=ACCOUNT))
        session.commit()
    return ACCOUNT


def _seed_deployment(database, *, status: str) -> LiveDeploymentConfig:
    database.init_db()
    with database.get_session() as session:
        session.add(LiveAccountModel(id=ACCOUNT, broker="alpaca", name=ACCOUNT))
        session.add(
            database.LiveDeploymentModel(
                id=DEPLOYMENT_ID,
                strategy_name="demo",
                account_id=ACCOUNT,
                symbols_json=["AAPL"],
                timeframe="1h",
                status=status,
            )
        )
        session.commit()
    deployment = get_live_deployment(DEPLOYMENT_ID)
    assert deployment is not None
    return deployment


def _patch_exit_ledger(monkeypatch: pytest.MonkeyPatch, deployment, qty: float) -> None:
    monkeypatch.setattr(
        daemon,
        "get_account_net_filled_qty_by_deployment",
        lambda *_a, **_k: {str(deployment.id): qty},
        raising=False,
    )
    monkeypatch.setattr(
        daemon,
        "list_live_deployment_unfilled_exit_orders",
        lambda *_a, **_k: [],
        raising=False,
    )
    monkeypatch.setattr(
        daemon,
        "list_account_unfilled_exit_orders",
        lambda *_a, **_k: [],
        raising=False,
    )


# ── Table 1: direct submit_order_with_risk rejections ─────────────────────────
#
# One row per rejection reason. Each row arranges the refusal, names the
# exception the path raises today, and asserts nothing reached the broker.


def _arrange_halt(mode: str):
    def arrange(_monkeypatch, _deployment, _signal, _adapter):
        set_live_kill_switch(KILL_SWITCH_GLOBAL_SCOPE, mode, actor="operator")

    return arrange


def _arrange_loss_breaker(monkeypatch, deployment, _signal, _adapter):
    monkeypatch.setattr(
        daemon,
        "account_loss_breaker_limits",
        lambda *_a, **_k: LossBreakerLimits(
            enabled=True, daily_loss_fraction=0.05, max_drawdown_fraction=0.10
        ),
    )

    def _tripped(*_a: Any, **_k: Any) -> None:
        raise LossBreakerBreachError(
            "daily loss breaker tripped",
            scope=f"account:{ACCOUNT}",
            kind="daily_loss",
            account_id=ACCOUNT,
            deployment_id=str(deployment.id),
            state_unreadable=False,
        )

    monkeypatch.setattr(
        daemon, "refuse_entry_if_loss_breaker_tripped", _tripped, raising=False
    )


def _arrange_qty_cap(_monkeypatch, deployment, _signal, _adapter):
    deployment.settings["pre_submit_max_qty"] = 0.5


def _arrange_notional_cap(_monkeypatch, deployment, _signal, _adapter):
    deployment.settings["pre_submit_max_notional_equity_fraction"] = 0.0001


def _arrange_stale_quote(_monkeypatch, _deployment, _signal, adapter):
    adapter.quote = _stale_quote()


def _arrange_missing_quote_time(_monkeypatch, _deployment, _signal, adapter):
    adapter.quote = LiveQuote(
        bid=100.0, ask=100.0, timestamp=None, source="test"
    )


def _arrange_missing_take_profit(_monkeypatch, _deployment, signal, _adapter):
    signal.metadata.pop("take_profit", None)


def _arrange_bad_trailing(_monkeypatch, _deployment, signal, _adapter):
    signal.metadata["trailing_sl_config"] = {"mode": "not-a-mode"}


def _arrange_real_money(_monkeypatch, _deployment, _signal, adapter):
    adapter.demo = False


DIRECT_REJECTION_ROWS = [
    pytest.param(
        "entries_halt",
        _arrange_halt("entries"),
        LiveHaltError,
        "entries",
        id="entries-halt",
    ),
    pytest.param(
        "orders_halt",
        _arrange_halt("orders"),
        LiveHaltError,
        "orders",
        id="orders-halt",
    ),
    pytest.param(
        "flatten_halt",
        _arrange_halt("flatten"),
        LiveHaltError,
        "flatten",
        id="flatten-halt",
    ),
    pytest.param(
        "loss_breaker",
        _arrange_loss_breaker,
        LossBreakerBreachError,
        "loss breaker",
        id="loss-breaker",
    ),
    pytest.param(
        "qty_cap",
        _arrange_qty_cap,
        PreSubmitCapViolation,
        "qty_cap",
        id="qty-cap",
    ),
    pytest.param(
        "notional_cap",
        _arrange_notional_cap,
        PreSubmitCapViolation,
        "notional_cap",
        id="notional-cap",
    ),
    pytest.param(
        "stale_quote",
        _arrange_stale_quote,
        ValueError,
        "quote_stale",
        id="stale-quote",
    ),
    pytest.param(
        "missing_quote_time",
        _arrange_missing_quote_time,
        ValueError,
        "quote_time_missing",
        id="missing-quote-time",
    ),
    pytest.param(
        "missing_take_profit",
        _arrange_missing_take_profit,
        ValueError,
        "take profit",
        id="missing-take-profit",
    ),
    pytest.param(
        "bad_trailing",
        _arrange_bad_trailing,
        ValueError,
        "trailing",
        id="bad-trailing",
    ),
    pytest.param(
        "real_money_promotion",
        _arrange_real_money,
        StrategyNotPromotedError,
        "Promotion gate",
        id="real-money-promotion",
    ),
]


@pytest.mark.parametrize(
    ("_name", "arrange", "exc_type", "exc_match"), DIRECT_REJECTION_ROWS
)
def test_direct_submit_rejections(
    account, monkeypatch, _name, arrange, exc_type, exc_match
) -> None:
    """Each entry rejection raises its domain error and submits nothing."""
    deployment = _deployment()
    adapter = _Adapter()
    signal = _entry_signal(deployment)
    arrange(monkeypatch, deployment, signal, adapter)

    with pytest.raises(exc_type, match=exc_match):
        asyncio.run(daemon.submit_order_with_risk(adapter, deployment, signal))

    assert adapter.submitted == []


# ── Table 2: leased _prepare_claim_and_submit_signal outcomes ─────────────────


def _leased_run(
    monkeypatch: pytest.MonkeyPatch,
    *,
    deployment: LiveDeploymentConfig,
    live_signal: LiveSignal,
    is_exit: bool,
    use_real_claim: bool = False,
    on_claim=None,
    patch_exit_ledger: bool = False,
):
    adapter = _Adapter(
        positions=[{"symbol": "AAPL", "qty": 5.0}] if is_exit else []
    )
    events: list[str] = []

    if not use_real_claim:

        def _claim(*_a: Any, **_k: Any) -> str:
            if on_claim is not None:
                on_claim()
            events.append("claimed")
            return "token"

        monkeypatch.setattr(
            daemon, "claim_live_deployment_submission", _claim, raising=False
        )
    monkeypatch.setattr(
        daemon,
        "release_live_deployment_submission",
        lambda *_a, **_k: events.append("released") or True,
        raising=False,
    )
    monkeypatch.setattr(
        daemon, "renew_live_deployment_submission", lambda *_a, **_k: True,
        raising=False,
    )
    if patch_exit_ledger:
        _patch_exit_ledger(monkeypatch, deployment, 5.0)

    outcome = asyncio.run(
        daemon._prepare_claim_and_submit_signal(
            ACCOUNT,
            adapter,
            deployment,
            _trade_signal(live_signal),
            live_signal,
            is_exit=is_exit,
        )
    )
    return outcome, events, adapter


@pytest.mark.parametrize(
    ("_name", "kwargs", "expected_outcome", "expected_events", "submitted"),
    [
        pytest.param(
            "paused_entry_claim_refused",
            {"use_real_claim": True, "is_exit": False},
            "refused",
            [],
            0,
            id="paused-entry-claim-refused",
        ),
        pytest.param(
            "halt_during_broker_awaits",
            {"is_exit": False, "halt_on_second_read": True},
            "refused",
            [],
            0,
            id="halt-during-broker-awaits",
        ),
        pytest.param(
            "halt_during_claim",
            {"is_exit": False, "halt_on_claim": True},
            "refused",
            ["claimed", "released"],
            0,
            id="halt-during-claim",
        ),
        pytest.param(
            "exit_not_blocked_by_entries_halt",
            {
                "is_exit": True,
                "entries_halt": True,
                "patch_exit_ledger": True,
            },
            "submitted",
            ["claimed", "released"],
            1,
            id="exit-not-blocked-by-entries-halt",
        ),
        pytest.param(
            "pre_submit_cap_refusal",
            {"is_exit": False, "qty_cap": True},
            "refused",
            ["claimed", "released"],
            0,
            id="pre-submit-cap-refusal",
        ),
    ],
)
def test_leased_entry_gate_rows(
    isolated_db_sandbox,
    monkeypatch,
    _name,
    kwargs,
    expected_outcome,
    expected_events,
    submitted,
) -> None:
    """One row per leased-path outcome: status, halt timing, caps, exits."""
    database, _engine, _data_dir = isolated_db_sandbox
    database.init_db()

    use_real_claim = kwargs.get("use_real_claim", False)
    is_exit = kwargs["is_exit"]

    if use_real_claim:
        deployment = _seed_deployment(database, status="PAUSED")
    else:
        settings = {}
        if kwargs.get("qty_cap"):
            settings["pre_submit_max_qty"] = 0.5
        deployment = _deployment(**settings)

    live_signal = _exit_signal(deployment) if is_exit else _entry_signal(deployment)

    if kwargs.get("entries_halt"):
        set_live_kill_switch(KILL_SWITCH_GLOBAL_SCOPE, "entries", actor="operator")

    on_claim = None
    if kwargs.get("halt_on_claim"):

        def on_claim():
            set_live_kill_switch(KILL_SWITCH_GLOBAL_SCOPE, "entries", actor="operator")

    if kwargs.get("halt_on_second_read"):
        real_refuse = daemon.refuse_entry_while_halted
        reads = {"count": 0}

        async def _refuse(*args: Any, **kw: Any) -> None:
            reads["count"] += 1
            if reads["count"] > 1:
                raise LiveHaltError(
                    "halted during broker awaits",
                    account_id=ACCOUNT,
                    mode=KillSwitchMode.ENTRIES,
                    state_unreadable=False,
                )
            return await real_refuse(*args, **kw)

        monkeypatch.setattr(daemon, "refuse_entry_while_halted", _refuse)

    outcome, events, adapter = _leased_run(
        monkeypatch,
        deployment=deployment,
        live_signal=live_signal,
        is_exit=is_exit,
        use_real_claim=use_real_claim,
        on_claim=on_claim,
        patch_exit_ledger=kwargs.get("patch_exit_ledger", False),
    )

    assert outcome == expected_outcome
    assert events == expected_events
    assert len(adapter.submitted) == submitted


# ── Table 3: EntryGate.check() names the step that refused ────────────────────
#
# The daemon-level tables above pin the observable outcome; this table pins
# the gate's own contract: ``check()`` returns ``Reject(reason, exc)`` where
# ``reason`` is the named step that refused and ``exc`` is the exact exception
# the pre-refactor code raised.

GATE_REASON_ROWS = [
    pytest.param(
        "entries_halt",
        _arrange_halt("entries"),
        "entry_halt",
        LiveHaltError,
        id="entry-halt",
    ),
    pytest.param(
        "orders_halt",
        _arrange_halt("orders"),
        "entry_halt",
        LiveHaltError,
        id="orders-halt",
    ),
    pytest.param(
        "flatten_halt",
        _arrange_halt("flatten"),
        "entry_halt",
        LiveHaltError,
        id="flatten-halt",
    ),
    pytest.param(
        "loss_breaker",
        _arrange_loss_breaker,
        "loss_breaker_gate",
        LossBreakerBreachError,
        id="loss-breaker",
    ),
    pytest.param(
        "stale_quote",
        _arrange_stale_quote,
        "entry_deviation",
        ValueError,
        id="stale-quote",
    ),
    pytest.param(
        "missing_quote_time",
        _arrange_missing_quote_time,
        "entry_deviation",
        ValueError,
        id="missing-quote-time",
    ),
    pytest.param(
        "missing_take_profit",
        _arrange_missing_take_profit,
        "stop_loss_take_profit_guard",
        ValueError,
        id="missing-take-profit",
    ),
    pytest.param(
        "bad_trailing",
        _arrange_bad_trailing,
        "trailing_config",
        ValueError,
        id="bad-trailing",
    ),
    pytest.param(
        "real_money_promotion",
        _arrange_real_money,
        "promotion_gate",
        StrategyNotPromotedError,
        id="real-money-promotion",
    ),
]


@pytest.mark.parametrize(
    ("_name", "arrange", "reason", "exc_type"), GATE_REASON_ROWS
)
def test_gate_check_reject_reasons(
    account, monkeypatch, _name, arrange, reason, exc_type
) -> None:
    """Each refusal surfaces as ``Reject`` naming the step that fired."""
    deployment = _deployment()
    adapter = _Adapter()
    signal = _entry_signal(deployment)
    arrange(monkeypatch, deployment, signal, adapter)

    decision = asyncio.run(EntryGate(adapter, deployment, signal).check())

    assert isinstance(decision, Reject)
    assert decision.reason == reason
    assert isinstance(decision.exc, exc_type)


def test_gate_check_allows_a_clean_entry(account) -> None:
    """A clean entry returns ``Allow`` carrying the sized order and qty."""
    deployment = _deployment()
    adapter = _Adapter()
    signal = _entry_signal(deployment)

    decision = asyncio.run(EntryGate(adapter, deployment, signal).check())

    assert isinstance(decision, Allow)
    assert decision.qty > 0
    assert decision.prepared_signal is not None
    assert decision.prepared_signal.metadata["qty"] == decision.qty
