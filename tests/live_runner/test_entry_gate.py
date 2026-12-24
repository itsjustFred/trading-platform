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
import inspect
import logging
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest
from sqlmodel import select

import live_runner.daemon as daemon
from live_runner.base_adapter import LivePipValue, LiveQuote
from live_runner.control_state import set_live_kill_switch
from live_runner.deployment_validation import DeploymentValidationError
from live_runner.deployments_store import get_live_deployment
from live_runner.entry_gate import Allow, EntryGate, Reject
from live_runner.kill_switch import KILL_SWITCH_GLOBAL_SCOPE, KillSwitchMode, LiveHaltError
from live_runner.loss_breaker import LossBreakerBreachError, LossBreakerLimits
from live_runner.pre_submit_caps import PreSubmitCapViolation
from risk import TradeSignal
from risk.signal_levels import UnknownSignalLevelKeysError
from runner.promotion_gate import StrategyNotPromotedError
from shared.db import core as _db_core
from shared.db.live_models import (
    LiveAccountModel,
    LiveSignalRejectionModel,
)
from shared.models import LiveDeploymentConfig, LiveSignal
from tests.helpers.adapter import FakeLiveAdapter

ACCOUNT = "acc-entry-gate"
DEPLOYMENT_ID = "22222222-2222-2222-2222-222222222222"


class _Adapter(FakeLiveAdapter):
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
        self.broker_calls = {
            "get_positions": 0,
            "get_balance": 0,
            "get_equity": 0,
            "get_pip_value": 0,
            "get_quote": 0,
        }

    async def submit_order(self, signal, *, qty=None):
        self.submitted.append((signal, qty))
        return "order-1"

    async def get_positions(self):
        self.broker_calls["get_positions"] += 1
        return list(self.positions)

    async def get_balance(self):
        self.broker_calls["get_balance"] += 1
        return 100_000.0, 100_000.0

    async def get_equity(self):
        self.broker_calls["get_equity"] += 1
        return 100_000.0

    async def get_used_margin(self):
        return 0.0

    async def get_pip_value(self, symbol):
        self.broker_calls["get_pip_value"] += 1
        return LivePipValue(
            value=1.0,
            units_per_qty=1.0,
            conversion_rate=1.0,
            quote_asset="USD",
            account_asset="USD",
            source="test",
        )

    async def get_quote(self, symbol):
        self.broker_calls["get_quote"] += 1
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
    _database, _engine, _data_dir = isolated_db_sandbox
    _db_core.init_db()
    with _db_core.get_session() as session:
        session.add(LiveAccountModel(id=ACCOUNT, broker="alpaca", name=ACCOUNT))
        session.commit()
    return ACCOUNT


def _seed_deployment(
    database, *, status: str, settings: dict[str, Any] | None = None
) -> LiveDeploymentConfig:
    _db_core.init_db()
    with _db_core.get_session() as session:
        session.add(LiveAccountModel(id=ACCOUNT, broker="alpaca", name=ACCOUNT))
        session.add(
            database.LiveDeploymentModel(
                id=DEPLOYMENT_ID,
                strategy_name="demo",
                account_id=ACCOUNT,
                symbols_json=["AAPL"],
                timeframe="1h",
                status=status,
                settings_json=settings or {},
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


def _arrange_unknown_level_key(_monkeypatch, _deployment, signal, _adapter):
    # N08: ``stopLoss`` is SL/TP-shaped but outside the alias allowlist -
    # the resolver would ignore it and the entry would go out unbracketed.
    signal.metadata["stopLoss"] = 90.0


def _arrange_real_money(_monkeypatch, _deployment, _signal, adapter):
    adapter.demo = False


def _arrange_quarantined(_monkeypatch, deployment, _signal, _adapter):
    # G05 quarantine: the daemon's sync loop records the validation reason a
    # stored row failed with on ``DaemonRuntime.deployment_entry_quarantine``;
    # the gate refuses its entries with that reason.
    from live_runner.runtime import current_runtime

    current_runtime().deployment_entry_quarantine[str(deployment.id)] = (
        "max_entry_deviation_sl_fraction must be within [0, 1]"
    )


def _arrange_halt_during_broker_awaits(
    monkeypatch, _deployment, _signal, _adapter
):
    """The first halt read (inside ``check()``) passes; the post-prepare
    re-check sees a halt written while the broker was being read."""
    real_refuse = daemon.refuse_entry_while_halted
    reads = {"count": 0}

    async def _refuse(*args: Any, **kwargs: Any) -> None:
        reads["count"] += 1
        if reads["count"] > 1:
            raise LiveHaltError(
                "halted during broker awaits",
                account_id=ACCOUNT,
                mode=KillSwitchMode.ENTRIES,
                state_unreadable=False,
            )
        return await real_refuse(*args, **kwargs)

    monkeypatch.setattr(daemon, "refuse_entry_while_halted", _refuse)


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
        "unknown_level_keys",
        _arrange_unknown_level_key,
        UnknownSignalLevelKeysError,
        "stopLoss",
        id="unknown-level-keys",
    ),
    pytest.param(
        "real_money_promotion",
        _arrange_real_money,
        StrategyNotPromotedError,
        "Promotion gate",
        id="real-money-promotion",
    ),
    pytest.param(
        "halt_during_broker_awaits",
        _arrange_halt_during_broker_awaits,
        LiveHaltError,
        "halted during broker awaits",
        id="halt-during-broker-awaits",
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


def test_direct_submit_halt_written_during_pre_submit_caps(
    account, monkeypatch
) -> None:
    """An entries halt landing while the pre-submit caps run still stops the
    order: the halt is read one last time directly before
    ``adapter.submit_order`` (G13)."""
    deployment = _deployment()
    adapter = _Adapter()
    signal = _entry_signal(deployment)
    real_caps = daemon.enforce_pre_submit_caps

    async def _caps(*args: Any, **kwargs: Any) -> Any:
        set_live_kill_switch(
            KILL_SWITCH_GLOBAL_SCOPE, "entries", actor="operator"
        )
        return await real_caps(*args, **kwargs)

    monkeypatch.setattr(daemon, "enforce_pre_submit_caps", _caps)

    with pytest.raises(LiveHaltError):
        asyncio.run(daemon.submit_order_with_risk(adapter, deployment, signal))

    assert adapter.submitted == []


def test_direct_submit_exit_halt_written_during_pre_submit_caps(
    account, monkeypatch
) -> None:
    """The pre-submit halt re-check is entry-only on the direct path too:
    an exit with a halt landing during the caps still reaches the broker."""
    deployment = _deployment()
    adapter = _Adapter(positions=[{"symbol": "AAPL", "qty": 5.0}])
    signal = _exit_signal(deployment)
    _patch_exit_ledger(monkeypatch, deployment, 5.0)
    real_caps = daemon.enforce_pre_submit_caps

    async def _caps(*args: Any, **kwargs: Any) -> Any:
        set_live_kill_switch(
            KILL_SWITCH_GLOBAL_SCOPE, "entries", actor="operator"
        )
        return await real_caps(*args, **kwargs)

    monkeypatch.setattr(daemon, "enforce_pre_submit_caps", _caps)

    asyncio.run(daemon.submit_order_with_risk(adapter, deployment, signal))

    assert len(adapter.submitted) == 1


def _arrange_leased_unreadable_equity(
    monkeypatch: pytest.MonkeyPatch, *_args: Any
) -> None:
    """Account-scope breaker enabled + ``get_equity`` fails: the breaker
    cannot measure a loss, so the entry is refused ``state_unreadable``."""
    monkeypatch.setattr(
        daemon,
        "account_loss_breaker_limits",
        lambda *_a, **_k: LossBreakerLimits(
            enabled=True, daily_loss_fraction=0.05, max_drawdown_fraction=0.10
        ),
    )

    async def _no_equity(self: _Adapter) -> float:
        raise RuntimeError("equity endpoint down")

    monkeypatch.setattr(_Adapter, "get_equity", _no_equity)


def _arrange_leased_sized_stop_mismatch(monkeypatch: pytest.MonkeyPatch) -> None:
    """Sizing resolves stop 95; the levels step then resolves 90 - the
    sized-stop consistency check must refuse rather than submit a bracket
    the size was not computed for."""
    real_resolve = daemon.resolve_live_levels
    calls = {"count": 0}

    def _resolve(signal: LiveSignal):
        calls["count"] += 1
        entry_price, stop_loss, take_profit = real_resolve(signal)
        if calls["count"] > 1:
            return entry_price, 90.0, take_profit
        return entry_price, stop_loss, take_profit

    monkeypatch.setattr(daemon, "resolve_live_levels", _resolve)


def _arrange_leased_unreadable_attribution(
    monkeypatch: pytest.MonkeyPatch, deployment: LiveDeploymentConfig
) -> None:
    """Proven-hedged account shared with a sibling deployment whose adapter
    cannot attribute positions (#422): ``max_deployment_positions`` cannot be
    measured, so the entry fails closed instead of being sized on a guess.

    ``_Adapter`` (via ``FakeLiveAdapter``) inherits the base
    ``resolve_owned_positions``, which is exactly the "no capability" case the
    fail-closed branch is for - nothing has to be stubbed out."""

    async def _proven_hedged(_adapter: Any) -> bool:
        return True

    monkeypatch.setattr(daemon, "_adapter_proven_hedged", _proven_hedged)
    monkeypatch.setattr(
        daemon,
        "list_live_deployments_for_account",
        lambda _account_id: [deployment, _sibling_deployment()],
    )


def _sibling_deployment() -> LiveDeploymentConfig:
    """A second deployment on the same account: what makes the book shared."""
    return LiveDeploymentConfig(
        id=uuid.uuid4(),
        strategy_name="sibling",
        account_id=ACCOUNT,
        symbols=["AAPL"],
        timeframe="1h",
        settings={},
        signal_config={},
    )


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
    adapter_positions: list[dict[str, Any]] | None = None,
    decision=None,
    pre_submit=None,
):
    adapter = _Adapter(
        positions=(
            adapter_positions
            if adapter_positions is not None
            else ([{"symbol": "AAPL", "qty": 5.0}] if is_exit else [])
        )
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
            decision=decision,
            pre_submit=pre_submit,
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
            "halt_during_caps",
            {"is_exit": False, "halt_during_caps": True},
            "refused",
            ["claimed", "released"],
            0,
            id="halt-during-caps",
        ),
        pytest.param(
            "exit_halt_during_caps",
            {
                "is_exit": True,
                "patch_exit_ledger": True,
                "halt_during_caps": True,
            },
            "submitted",
            ["claimed", "released"],
            1,
            id="exit-halt-during-caps",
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
            {"is_exit": False, "settings": {"pre_submit_max_qty": 0.5}},
            "refused",
            ["claimed", "released"],
            0,
            id="pre-submit-cap-refusal",
        ),
        pytest.param(
            "account_position_cap",
            {
                "is_exit": False,
                "settings": {"max_positions": 1},
                "adapter_positions": [{"symbol": "AAPL", "qty": 1.0}],
            },
            "refused",
            [],
            0,
            id="account-position-cap",
        ),
        pytest.param(
            "deployment_position_cap",
            {
                "is_exit": False,
                "settings": {"max_positions": 5, "max_deployment_positions": 1},
                "adapter_positions": [{"symbol": "AAPL", "qty": 1.0}],
            },
            "refused",
            [],
            0,
            id="deployment-position-cap",
        ),
        pytest.param(
            "deployment_attribution_unreadable",
            {
                "is_exit": False,
                "settings": {"max_positions": 5, "max_deployment_positions": 1},
                "adapter_positions": [{"symbol": "AAPL", "qty": 1.0}],
                "arrange": "unreadable_attribution",
            },
            "refused",
            [],
            0,
            id="deployment-attribution-unreadable",
        ),
        pytest.param(
            "unreadable_broker_qty",
            {
                "is_exit": False,
                "adapter_positions": [{"symbol": "AAPL", "qty": None}],
            },
            "refused",
            [],
            0,
            id="unreadable-broker-qty",
        ),
        pytest.param(
            "unreadable_equity",
            {"is_exit": False, "arrange": "unreadable_equity"},
            "refused",
            [],
            0,
            id="unreadable-equity",
        ),
        pytest.param(
            "sized_stop_mismatch",
            {"is_exit": False, "arrange": "sized_stop_mismatch"},
            "refused",
            [],
            0,
            id="sized-stop-mismatch",
        ),
        pytest.param(
            "zero_qty",
            {"is_exit": False, "settings": {"max_risk_per_trade": 0.0}},
            "refused",
            [],
            0,
            id="zero-qty",
        ),
    ],
)
def test_leased_entry_gate_rows(
    isolated_db_sandbox,
    monkeypatch,
    caplog,
    _name,
    kwargs,
    expected_outcome,
    expected_events,
    submitted,
) -> None:
    """One row per leased-path outcome: status, halt timing, caps, exits.

    The deployment is seeded ACTIVE in the sandbox DB so the refusal's
    ``live_signal_rejections`` row and its stage are part of the
    characterization, not a silent FK failure.
    """
    database, _engine, _data_dir = isolated_db_sandbox
    _db_core.init_db()

    use_real_claim = kwargs.get("use_real_claim", False)
    is_exit = kwargs["is_exit"]

    if use_real_claim:
        deployment = _seed_deployment(database, status="PAUSED")
    else:
        deployment = _seed_deployment(
            database, status="ACTIVE", settings=kwargs.get("settings")
        )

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

    if kwargs.get("halt_during_caps"):
        # The halt lands while the pre-submit caps are reading broker facts -
        # after the post-claim re-check, before ``adapter.submit_order``.
        real_caps = daemon.enforce_pre_submit_caps

        async def _caps(*args: Any, **caps_kwargs: Any) -> Any:
            set_live_kill_switch(
                KILL_SWITCH_GLOBAL_SCOPE, "entries", actor="operator"
            )
            return await real_caps(*args, **caps_kwargs)

        monkeypatch.setattr(daemon, "enforce_pre_submit_caps", _caps)

    arrange_name = kwargs.get("arrange")
    if arrange_name == "unreadable_equity":
        _arrange_leased_unreadable_equity(monkeypatch)
    elif arrange_name == "sized_stop_mismatch":
        _arrange_leased_sized_stop_mismatch(monkeypatch)
    elif arrange_name == "unreadable_attribution":
        _arrange_leased_unreadable_attribution(monkeypatch, deployment)

    with caplog.at_level(logging.WARNING):
        outcome, events, adapter = _leased_run(
            monkeypatch,
            deployment=deployment,
            live_signal=live_signal,
            is_exit=is_exit,
            use_real_claim=use_real_claim,
            on_claim=on_claim,
            patch_exit_ledger=kwargs.get("patch_exit_ledger", False),
            adapter_positions=kwargs.get("adapter_positions"),
        )

    assert outcome == expected_outcome
    assert events == expected_events
    assert len(adapter.submitted) == submitted

    with _db_core.get_session() as session:
        rows = list(
            session.exec(select(LiveSignalRejectionModel)).all()
        )
    if expected_outcome == "submitted" or _name == "paused_entry_claim_refused":
        assert rows == []
    else:
        assert len(rows) == 1
        expected_stage = "submit" if _name == "pre_submit_cap_refusal" else "prepare"
        assert rows[0].stage == expected_stage
        assert rows[0].deployment_id == DEPLOYMENT_ID

    if _name in (
        "halt_during_broker_awaits",
        "halt_during_claim",
        "halt_during_caps",
    ):
        assert any(
            "kill switch" in record.getMessage() for record in caplog.records
        )
    if _name == "halt_during_caps":
        # Same record the post-claim halt refusal writes: stage "prepare",
        # reason naming the halt that stopped the order.
        assert "halted in 'entries' mode" in rows[0].reason
    if _name in ("account_position_cap", "deployment_position_cap"):
        # #422: the refusal names the cap that bound and the measured count,
        # so an operator sees which of the two caps is full.
        cap_key = (
            "max_positions" if _name == "account_position_cap"
            else "max_deployment_positions"
        )
        assert f"{cap_key}=1" in rows[0].reason
    if _name == "unreadable_broker_qty":
        alerts = [
            getattr(record, "data", {}).get("alert")
            for record in caplog.records
        ]
        assert "broker_position_qty_unreadable" in alerts
    if _name == "deployment_attribution_unreadable":
        # Same fail-closed alert contract as the unreadable-quantity case.
        alerts = [
            getattr(record, "data", {}).get("alert")
            for record in caplog.records
        ]
        assert "deployment_position_attribution_unreadable" in alerts


class _RecordingDecision:
    """The leased path's decision sink: it records which reason refused."""

    def __init__(self) -> None:
        self.refusals: list[str] = []

    def refused(self, reason: str, *, detail: str = "", **_record: Any) -> None:
        self.refusals.append(reason)

    def traded(self, *_a: Any, **_k: Any) -> None:
        """An order that went out is no refusal."""


@pytest.mark.parametrize(
    ("settings", "shared_hedged", "expected_reason"),
    [
        ({"max_positions": 1}, False, "account_position_cap"),
        (
            {"max_positions": 5, "max_deployment_positions": 1},
            False,
            "deployment_position_cap",
        ),
        (
            {"max_positions": 5, "max_deployment_positions": 1},
            True,
            "deployment_attribution_unreadable",
        ),
    ],
)
def test_leased_position_cap_refusal_records_the_scope(
    isolated_db_sandbox, monkeypatch, settings, shared_hedged, expected_reason
) -> None:
    """#422: the recorded refusal names WHICH cap bound.

    A generic "sizing refused" would make an operator read a traceback to
    learn whether the account-wide ``max_positions`` or this deployment's
    ``max_deployment_positions`` is full - and, in the third case, that the
    book could not be attributed at all.
    """
    database, _engine, _data_dir = isolated_db_sandbox
    deployment = _seed_deployment(database, status="ACTIVE", settings=settings)
    decision = _RecordingDecision()

    if shared_hedged:
        _arrange_leased_unreadable_attribution(monkeypatch, deployment)

    outcome, _events, adapter = _leased_run(
        monkeypatch,
        deployment=deployment,
        live_signal=_entry_signal(deployment),
        is_exit=False,
        adapter_positions=[{"symbol": "AAPL", "qty": 1.0}],
        decision=decision,
    )

    assert outcome == "refused"
    assert adapter.submitted == []
    assert decision.refusals == [expected_reason]


def test_quarantined_active_deployment_exit_still_submits(
    isolated_db_sandbox, monkeypatch
) -> None:
    """G05 review N6: quarantine refuses ENTRIES only. A stored row that
    failed validation stays managed, so the dispatch path still submits its
    strategy exit - exits return before the gate's quarantine step - while
    the same row's entry is refused with the validation reason."""
    database, _engine, _data_dir = isolated_db_sandbox
    deployment = _seed_deployment(database, status="ACTIVE")
    from live_runner.runtime import current_runtime

    current_runtime().deployment_entry_quarantine[str(deployment.id)] = (
        "max_entry_deviation_sl_fraction must be within [0, 1]"
    )

    exit_outcome, _exit_events, exit_adapter = _leased_run(
        monkeypatch,
        deployment=deployment,
        live_signal=_exit_signal(deployment),
        is_exit=True,
        patch_exit_ledger=True,
    )
    assert exit_outcome == "submitted"
    assert len(exit_adapter.submitted) == 1

    entry_outcome, _entry_events, entry_adapter = _leased_run(
        monkeypatch,
        deployment=deployment,
        live_signal=_entry_signal(deployment),
        is_exit=False,
    )
    assert entry_outcome == "refused"
    assert entry_adapter.submitted == []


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
        "deployment_quarantine",
        _arrange_quarantined,
        "deployment_quarantine",
        DeploymentValidationError,
        id="deployment-quarantine",
    ),
    pytest.param(
        "loss_breaker",
        _arrange_loss_breaker,
        "loss_breaker_gate",
        LossBreakerBreachError,
        id="loss-breaker",
    ),
    pytest.param(
        "unreadable_equity",
        _arrange_leased_unreadable_equity,
        "loss_breaker_equity",
        LossBreakerBreachError,
        id="unreadable-equity",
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
        "unknown_level_keys",
        _arrange_unknown_level_key,
        "unknown_level_keys",
        UnknownSignalLevelKeysError,
        id="unknown-level-keys",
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


# ── #527: pending (resting stop/limit) entries through the gate ──────────────


def _pending_entry_signal(
    deployment: LiveDeploymentConfig,
    *,
    order_type: str = "stop",
    level: float = 105.0,
    theoretical_price: float = 105.0,
    extra_metadata: dict[str, Any] | None = None,
) -> LiveSignal:
    """A pending entry as the runner emits it: the resting level IS the
    resolved entry (``theoretical_price``), SL/TP absolute."""
    return LiveSignal(
        deployment_id=str(deployment.id),
        symbol="AAPL",
        action="buy",
        theoretical_price=theoretical_price,
        timestamp=datetime.now(timezone.utc),
        metadata={
            "stop_loss": 95.0,
            "take_profit": 110.0,
            "pending_entry_order_type": order_type,
            "pending_entry_level": level,
            **dict(extra_metadata or {}),
        },
    )


def test_gate_allows_pending_entry_when_adapter_supports(account) -> None:
    """A resting stop entry on a capable adapter passes the whole gate: the
    deviation-vs-entry rule is replaced by the quote freshness check, and
    the pending contract survives onto the prepared signal."""
    deployment = _deployment()
    adapter = _Adapter()
    adapter._pending_entry_order_types = frozenset({"stop", "limit"})
    signal = _pending_entry_signal(deployment)

    decision = asyncio.run(EntryGate(adapter, deployment, signal).check())

    assert isinstance(decision, Allow)
    assert decision.qty > 0
    prepared = decision.prepared_signal
    assert prepared is not None
    metadata = prepared.metadata
    assert metadata["pending_entry_order_type"] == "stop"
    assert metadata["pending_entry_level"] == pytest.approx(105.0)
    assert metadata["entry_price"] == pytest.approx(105.0)


@pytest.mark.parametrize(
    "key", ["pending_entry_ended_at", "pending_entry_late_fill_alerted_at"]
)
def test_gate_drops_a_forged_pending_entry_stamp(account, key: str) -> None:
    """Only the platform may write them. A payload carrying one would hide a
    vanished order (#579) or silence the late-fill alert (#580) for good."""
    deployment = _deployment()
    adapter = _Adapter()
    adapter._pending_entry_order_types = frozenset({"stop", "limit"})
    signal = _pending_entry_signal(
        deployment, extra_metadata={key: "2026-01-01T00:00:00+00:00"}
    )

    decision = asyncio.run(EntryGate(adapter, deployment, signal).check())

    assert isinstance(decision, Allow)
    assert decision.prepared_signal is not None
    assert decision.prepared_signal.metadata["pending_entry_order_type"] == "stop"
    assert key not in decision.prepared_signal.metadata


def test_gate_rejects_pending_entry_when_adapter_lacks_capability(account) -> None:
    """An adapter that cannot carry protective SL/TP on the order type is
    refused loudly at the gate — never degraded to a market entry."""
    deployment = _deployment()
    adapter = _Adapter()  # default: no pending-entry capability
    signal = _pending_entry_signal(deployment)

    decision = asyncio.run(EntryGate(adapter, deployment, signal).check())

    assert isinstance(decision, Reject)
    assert decision.reason == "pending_entry"
    assert isinstance(decision.exc, ValueError)
    assert adapter.submitted == []


def test_gate_rejects_pending_entry_level_mismatch(account) -> None:
    """The pending level must BE the resolved entry — a mismatch means the
    metadata was altered between sizing and assembly."""
    deployment = _deployment()
    adapter = _Adapter()
    adapter._pending_entry_order_types = frozenset({"stop", "limit"})
    signal = _pending_entry_signal(
        deployment, level=105.0, theoretical_price=100.0
    )

    decision = asyncio.run(EntryGate(adapter, deployment, signal).check())

    assert isinstance(decision, Reject)
    assert decision.reason == "pending_entry"
    assert isinstance(decision.exc, ValueError)


def test_gate_rejects_malformed_pending_metadata(account) -> None:
    """A pending marker without a usable level fails closed at the gate."""
    deployment = _deployment()
    adapter = _Adapter()
    adapter._pending_entry_order_types = frozenset({"stop", "limit"})
    signal = _pending_entry_signal(
        deployment, extra_metadata={"pending_entry_level": None}
    )
    # ``None`` removes the level the helper stamped: rebuild without it.
    signal.metadata.pop("pending_entry_level")

    decision = asyncio.run(EntryGate(adapter, deployment, signal).check())

    assert isinstance(decision, Reject)
    assert decision.reason == "pending_entry"
    assert isinstance(decision.exc, ValueError)


def test_gate_rejects_unknown_pending_order_type(account) -> None:
    deployment = _deployment()
    adapter = _Adapter()
    adapter._pending_entry_order_types = frozenset({"stop", "limit"})
    signal = _pending_entry_signal(deployment, order_type="stop_limit")

    decision = asyncio.run(EntryGate(adapter, deployment, signal).check())

    assert isinstance(decision, Reject)
    assert decision.reason == "pending_entry"
    assert isinstance(decision.exc, ValueError)


def test_gate_rounds_pending_level_onto_adapter_tick(account) -> None:
    """#527 review: the resting trigger is rounded onto the instrument's
    tick, non-aggressively, by the adapter's hook; the persisted
    ``pending_entry_level`` is the rounded value while ``entry_price``
    keeps the strategy's resolved level as the sizing reference."""
    deployment = _deployment()
    adapter = _Adapter()
    adapter._pending_entry_order_types = frozenset({"stop", "limit"})

    def _round(**kwargs: Any) -> float:
        # Buy stop rounds UP to the next whole dollar: 105.4 -> 106.0.
        assert kwargs["level"] == pytest.approx(105.4)
        assert kwargs["order_type"] == "stop"
        assert kwargs["action"] == "buy"
        return 106.0

    adapter.round_pending_entry_level = _round  # type: ignore[method-assign]
    signal = _pending_entry_signal(
        deployment, level=105.4, theoretical_price=105.4
    )

    decision = asyncio.run(EntryGate(adapter, deployment, signal).check())

    assert isinstance(decision, Allow)
    prepared = decision.prepared_signal
    assert prepared is not None
    assert prepared.metadata["pending_entry_level"] == pytest.approx(106.0)
    assert prepared.metadata["entry_price"] == pytest.approx(105.4)


@pytest.mark.parametrize("rounded", [float("nan"), float("inf"), float("-inf")])
def test_gate_rejects_pending_level_rounding_to_non_finite(
    account, rounded: float
) -> None:
    """#562 code-review: a non-finite rounded trigger slips past a ``<= 0``
    comparison (``nan <= 0`` is False and ``inf`` compares greater than
    everything), so the guard has to name finiteness explicitly. A NaN or
    infinite resting level would be persisted and submitted - an order that
    can never fire honestly. The strategy level stays finite, so only the
    rounding hook can produce it."""
    deployment = _deployment()
    adapter = _Adapter()
    adapter._pending_entry_order_types = frozenset({"stop", "limit"})
    adapter.round_pending_entry_level = lambda **kwargs: rounded  # type: ignore[method-assign]
    signal = _pending_entry_signal(deployment)

    decision = asyncio.run(EntryGate(adapter, deployment, signal).check())

    assert isinstance(decision, Reject)
    assert decision.reason == "pending_entry"
    assert isinstance(decision.exc, ValueError)


@pytest.mark.parametrize("rounded", [0.0, -1.0])
def test_gate_rejects_pending_level_rounding_to_nonpositive(
    account, rounded: float
) -> None:
    """#562 review (SF1 hardening): a pending whose tick-rounded resting
    level is <= 0 can never trigger (a sell stop / buy limit at 0 rests
    forever or is broker-rejected) — refuse it at the gate. The strategy
    level stays sane so sizing passes and only the new guard can refuse."""
    deployment = _deployment()
    adapter = _Adapter()
    adapter._pending_entry_order_types = frozenset({"stop", "limit"})
    adapter.round_pending_entry_level = lambda **kwargs: rounded  # type: ignore[method-assign]
    signal = _pending_entry_signal(deployment)

    decision = asyncio.run(EntryGate(adapter, deployment, signal).check())

    assert isinstance(decision, Reject)
    assert decision.reason == "pending_entry"
    assert isinstance(decision.exc, ValueError)


def test_gate_substitutes_already_crossed_stop_with_market_entry(account) -> None:
    """#527 review (decision d): a buy stop at or below the current ask would
    trigger immediately — the order is submitted as the market entry it
    became, with the pending contract stripped and the substitution
    recorded."""
    deployment = _deployment()
    adapter = _Adapter(
        quote=LiveQuote(
            bid=99.5,
            ask=100.5,
            timestamp=datetime.now(timezone.utc),
            source="test",
            timestamp_source="broker",
        )
    )
    adapter._pending_entry_order_types = frozenset({"stop", "limit"})
    # Buy stop at 100.0 <= ask 100.5: already crossed at placement.
    signal = _pending_entry_signal(
        deployment, level=100.0, theoretical_price=100.0
    )

    decision = asyncio.run(EntryGate(adapter, deployment, signal).check())

    assert isinstance(decision, Allow)
    prepared = decision.prepared_signal
    assert prepared is not None
    metadata = prepared.metadata
    assert "pending_entry_order_type" not in metadata
    assert "pending_entry_level" not in metadata
    assert "pending_entry_expiry_time" not in metadata
    assert metadata["pending_entry_substitution"] == "stop_level_already_crossed"
    assert metadata["pending_entry_substituted_level"] == pytest.approx(100.0)


def test_gate_substitutes_stop_exactly_at_the_quote(account) -> None:
    """#562 review: the crossed check is ``<=``/``>=``, not strict — a buy
    stop AT the ask already triggers on any uptick, so it is a market entry.
    (A strict ``<`` mutant survived mutation testing on this boundary.)"""
    deployment = _deployment()
    adapter = _Adapter(
        quote=LiveQuote(
            bid=100.0,
            ask=100.0,
            timestamp=datetime.now(timezone.utc),
            source="test",
            timestamp_source="broker",
        )
    )
    adapter._pending_entry_order_types = frozenset({"stop", "limit"})
    # Buy stop at 100.0 == ask 100.0: exactly at the boundary, still crossed.
    signal = _pending_entry_signal(
        deployment, level=100.0, theoretical_price=100.0
    )

    decision = asyncio.run(EntryGate(adapter, deployment, signal).check())

    assert isinstance(decision, Allow)
    prepared = decision.prepared_signal
    assert prepared is not None
    metadata = prepared.metadata
    assert "pending_entry_order_type" not in metadata
    assert metadata["pending_entry_substitution"] == "stop_level_already_crossed"


def test_substituted_market_entry_still_faces_the_price_deviation_cap(
    account,
) -> None:
    """#562 pre-mortem (moderate): a crossed stop is submitted as the MARKET
    entry it became, so it must face the same deviation cap every market
    entry does - nothing about the substitution exempts it.

    What makes it face the cap lives in an ORDERING: the gate strips the
    pending keys at assembly, so by the time the pre-submit caps re-derive
    their figures the prepared signal is a plain market entry whose
    ``entry_price`` is the substituted level. Nothing asserts that chain,
    so a refactor that passes the raw signal to the caps (or moves the strip
    after them) would let a drifted fill land unrefused. Here the gate
    reads a tight quote, the market then runs away, and the caps refuse the
    submission on their own read.
    """
    from live_runner.pre_submit_caps import enforce_pre_submit_caps
    from risk.config import RiskConfig

    deployment = _deployment()
    adapter = _Adapter(
        quote=LiveQuote(
            bid=99.5,
            ask=100.5,
            timestamp=datetime.now(timezone.utc),
            source="test",
            timestamp_source="broker",
        )
    )
    adapter._pending_entry_order_types = frozenset({"stop", "limit"})
    # Buy stop at 100.0 <= ask 100.5: crossed at the gate's read.
    signal = _pending_entry_signal(
        deployment, level=100.0, theoretical_price=100.0
    )

    decision = asyncio.run(EntryGate(adapter, deployment, signal).check())
    assert isinstance(decision, Allow)
    prepared = decision.prepared_signal
    assert prepared is not None
    assert "pending_entry_order_type" not in prepared.metadata
    assert prepared.metadata["pending_entry_substitution"] == (
        "stop_level_already_crossed"
    )

    # The market runs 10 % between the gate's read and the pre-submit caps'.
    drifted = _Adapter(
        quote=LiveQuote(
            bid=110.0,
            ask=110.0,
            timestamp=datetime.now(timezone.utc),
            source="test",
            timestamp_source="broker",
        )
    )
    with pytest.raises(PreSubmitCapViolation, match="price_deviation"):
        asyncio.run(
            enforce_pre_submit_caps(
                drifted,
                deployment,
                prepared,
                qty=200.0,
                risk_config=RiskConfig(max_risk_per_trade=0.01),
            )
        )
    assert drifted.submitted == []


def test_gate_keeps_uncrossed_stop_pending(account) -> None:
    """The mirror of the substitution: a buy stop ABOVE the ask still rests
    as a pending order — the default quote (100/100) vs level 105."""
    deployment = _deployment()
    adapter = _Adapter()
    adapter._pending_entry_order_types = frozenset({"stop", "limit"})
    signal = _pending_entry_signal(deployment)

    decision = asyncio.run(EntryGate(adapter, deployment, signal).check())

    assert isinstance(decision, Allow)
    prepared = decision.prepared_signal
    assert prepared is not None
    assert prepared.metadata["pending_entry_order_type"] == "stop"
    assert "pending_entry_substitution" not in prepared.metadata


def test_gate_leaves_marketable_limit_pending(account) -> None:
    """Decision (d): a LIMIT already marketable is submitted as the limit —
    the broker fills at the better price; no substitution."""
    deployment = _deployment()
    adapter = _Adapter(
        quote=LiveQuote(
            bid=99.5,
            ask=100.5,
            timestamp=datetime.now(timezone.utc),
            source="test",
            timestamp_source="broker",
        )
    )
    adapter._pending_entry_order_types = frozenset({"stop", "limit"})
    # Buy limit at 101.0 >= ask 100.5: marketable, but stays a limit.
    signal = _pending_entry_signal(
        deployment, order_type="limit", level=101.0, theoretical_price=101.0
    )

    decision = asyncio.run(EntryGate(adapter, deployment, signal).check())

    assert isinstance(decision, Allow)
    prepared = decision.prepared_signal
    assert prepared is not None
    assert prepared.metadata["pending_entry_order_type"] == "limit"
    assert "pending_entry_substitution" not in prepared.metadata


# ── Table 4: the gate's call ORDER is pinned, not just its refusals ───────────
#
# Every row above triggers exactly one refusal, so a step moved to the wrong
# position still "passes" as long as its refusal fires. These tests record the
# seam calls a clean entry makes and assert the exact sequence: a step swapped
# past a broker read (or past another check) changes the recorded order and
# fails here.

_ENABLED_LIMITS = LossBreakerLimits(
    enabled=True, daily_loss_fraction=0.05, max_drawdown_fraction=0.10
)


def _async_result(value: Any):
    async def _impl(*_a: Any, **_k: Any) -> Any:
        return value

    return _impl


def _record_seam(
    monkeypatch: pytest.MonkeyPatch,
    events: list[str],
    name: str,
    impl: Any = None,
) -> None:
    """Wrap ``daemon.<name>`` so each call appends ``name`` to ``events``.

    ``impl`` replaces the wrapped function entirely (used for seams whose
    real body needs infrastructure the double does not have); ``None`` wraps
    and calls the real one, so the production path still runs.
    """
    target = getattr(daemon, name) if impl is None else impl
    if inspect.iscoroutinefunction(target):

        async def wrapper(*args: Any, **kwargs: Any) -> Any:
            events.append(name)
            return await target(*args, **kwargs)

    else:

        def wrapper(*args: Any, **kwargs: Any) -> Any:
            events.append(name)
            return target(*args, **kwargs)

    monkeypatch.setattr(daemon, name, wrapper)


def _record_adapter_seam(
    monkeypatch: pytest.MonkeyPatch,
    adapter: _Adapter,
    name: str,
    events: list[str],
) -> None:
    orig = getattr(adapter, name)
    if inspect.iscoroutinefunction(orig):

        async def wrapper(*args: Any, **kwargs: Any) -> Any:
            events.append(name)
            return await orig(*args, **kwargs)

    else:

        def wrapper(*args: Any, **kwargs: Any) -> Any:
            events.append(name)
            return orig(*args, **kwargs)

    monkeypatch.setattr(adapter, name, wrapper)


def _record_full_gate_order(
    monkeypatch: pytest.MonkeyPatch, adapter: _Adapter, events: list[str]
) -> None:
    """Record every seam ``check()`` and the post-broker re-checks call.

    Breaker scopes are enabled so the equity read, the deployment-P&L lookup
    and the breaker gate all appear in the sequence; the two seams that need
    infrastructure the double lacks (deployment P&L, the tripped-check itself)
    are stubbed but still recorded in position.
    """
    for name in (
        "refuse_entry_while_halted",
        "validate_trailing_sl_config",
        "validate_adapter_trailing_timeframe",
        "enforce_promotion_gate",
        "_account_working_pending_entries",
        "_broker_exposure_estimate",
        "_resolve_account_balance",
        "_resolve_live_pip_value",
        "safe_max_leverage",
        "size_live_signal_for_submission",
        "resolve_live_levels",
        "_check_entry_deviation",
        "enforce_pre_submit_caps",
    ):
        _record_seam(monkeypatch, events, name)
    _record_seam(
        monkeypatch, events, "account_loss_breaker_limits",
        lambda *_a, **_k: _ENABLED_LIMITS,
    )
    _record_seam(
        monkeypatch, events, "deployment_loss_breaker_limits",
        lambda *_a, **_k: _ENABLED_LIMITS,
    )
    _record_seam(
        monkeypatch, events, "account_deployment_trading_pnls",
        _async_result({}),
    )
    _record_seam(
        monkeypatch, events, "refuse_entry_if_loss_breaker_tripped",
        lambda *_a, **_k: None,
    )
    _record_adapter_seam(monkeypatch, adapter, "get_equity", events)
    _record_adapter_seam(monkeypatch, adapter, "submit_order", events)


_PREPARE_SEAM_ORDER = [
    "refuse_entry_while_halted",
    "validate_trailing_sl_config",
    "validate_adapter_trailing_timeframe",
    "enforce_promotion_gate",
    # #562: the account's working pending entries are read once, BEFORE the
    # position read, and shared with the per-deployment count.
    "_account_working_pending_entries",
    "_broker_exposure_estimate",
    "_resolve_account_balance",
    "account_loss_breaker_limits",
    "deployment_loss_breaker_limits",
    "get_equity",
    "account_deployment_trading_pnls",
    "refuse_entry_if_loss_breaker_tripped",
    "_resolve_live_pip_value",
    "safe_max_leverage",
    "size_live_signal_for_submission",
    # Sizing resolves the levels itself (same daemon seam), then the levels
    # step resolves them again for the sized-stop consistency check.
    "resolve_live_levels",
    "resolve_live_levels",
    "_check_entry_deviation",
]


def test_direct_submit_runs_the_gate_seams_in_order(account, monkeypatch) -> None:
    """Direct path: prepare seams, then the post-prepare halt re-check, caps,
    the pre-submit halt re-check, submit - the exact order
    ``submit_order_with_risk`` runs."""
    deployment = _deployment()
    adapter = _Adapter()
    signal = _entry_signal(deployment)
    events: list[str] = []
    _record_full_gate_order(monkeypatch, adapter, events)

    asyncio.run(daemon.submit_order_with_risk(adapter, deployment, signal))

    assert events == [
        *_PREPARE_SEAM_ORDER,
        "refuse_entry_while_halted",
        "enforce_pre_submit_caps",
        # The caps step re-reads broker facts (equity among them) before it
        # lets the order through - a fresh read at submit time, as before.
        "get_equity",
        # The caps' broker awaits are a halt window of their own: the halt is
        # read one last time directly before the order reaches the broker.
        "refuse_entry_while_halted",
        "submit_order",
    ]
    assert len(adapter.submitted) == 1


def test_leased_submit_runs_the_gate_seams_in_order(
    isolated_db_sandbox, monkeypatch
) -> None:
    """Leased path: the same prepare seams, then halt re-check -> claim ->
    halt re-check -> caps -> halt re-check -> submit."""
    database, _engine, _data_dir = isolated_db_sandbox
    _db_core.init_db()
    deployment = _seed_deployment(database, status="ACTIVE")
    live_signal = _entry_signal(deployment)
    adapter = _Adapter()
    events: list[str] = []
    _record_full_gate_order(monkeypatch, adapter, events)

    def _claim(*_a: Any, **_k: Any) -> str:
        events.append("claim_live_deployment_submission")
        return "token"

    monkeypatch.setattr(
        daemon, "claim_live_deployment_submission", _claim, raising=False
    )
    monkeypatch.setattr(
        daemon,
        "release_live_deployment_submission",
        lambda *_a, **_k: True,
        raising=False,
    )
    monkeypatch.setattr(
        daemon,
        "renew_live_deployment_submission",
        lambda *_a, **_k: True,
        raising=False,
    )

    outcome = asyncio.run(
        daemon._prepare_claim_and_submit_signal(
            ACCOUNT,
            adapter,
            deployment,
            _trade_signal(live_signal),
            live_signal,
            is_exit=False,
        )
    )

    assert outcome == "submitted"
    assert events == [
        *_PREPARE_SEAM_ORDER,
        "refuse_entry_while_halted",
        "claim_live_deployment_submission",
        "refuse_entry_while_halted",
        "enforce_pre_submit_caps",
        "get_equity",
        "refuse_entry_while_halted",
        "submit_order",
    ]
    assert len(adapter.submitted) == 1


def test_halted_entry_makes_no_broker_reads(account) -> None:
    """An entries halt refuses at the first step: zero broker round-trips.
    Moving the halt check after any broker read fails this test."""
    deployment = _deployment()
    adapter = _Adapter()
    signal = _entry_signal(deployment)
    set_live_kill_switch(KILL_SWITCH_GLOBAL_SCOPE, "entries", actor="operator")

    with pytest.raises(LiveHaltError):
        asyncio.run(daemon.submit_order_with_risk(adapter, deployment, signal))

    assert adapter.broker_calls == {
        name: 0 for name in adapter.broker_calls
    }
    assert adapter.submitted == []


def test_real_money_promotion_makes_no_broker_reads(account) -> None:
    """A non-demo adapter is refused by the promotion gate before any broker
    state is read; moving it after the broker-read steps fails this test."""
    deployment = _deployment()
    adapter = _Adapter(demo=False)
    signal = _entry_signal(deployment)

    with pytest.raises(StrategyNotPromotedError):
        asyncio.run(daemon.submit_order_with_risk(adapter, deployment, signal))

    assert adapter.broker_calls == {
        name: 0 for name in adapter.broker_calls
    }
    assert adapter.submitted == []


def test_missing_take_profit_makes_no_quote_request(account) -> None:
    """The SL/TP guard runs before the deviation check: a signal without a
    take profit is refused without ever requesting a broker quote."""
    deployment = _deployment()
    adapter = _Adapter()
    signal = _entry_signal(deployment)
    signal.metadata.pop("take_profit", None)

    with pytest.raises(ValueError, match="take profit"):
        asyncio.run(daemon.submit_order_with_risk(adapter, deployment, signal))

    assert adapter.broker_calls["get_quote"] == 0
    assert adapter.submitted == []


# ── N08: unknown SL/TP-shaped metadata keys refuse the entry and alert ────────


def test_entry_with_unknown_level_key_makes_no_broker_reads(account) -> None:
    """``stopLoss`` is refused before ANY broker read: the matcher is a local
    check, so a malformed payload never costs a round-trip."""
    deployment = _deployment()
    adapter = _Adapter()
    signal = _entry_signal(deployment)
    signal.metadata["stopLoss"] = 90.0

    with pytest.raises(UnknownSignalLevelKeysError, match="stopLoss"):
        asyncio.run(daemon.submit_order_with_risk(adapter, deployment, signal))

    assert adapter.broker_calls == {name: 0 for name in adapter.broker_calls}
    assert adapter.submitted == []


def test_entry_with_unknown_level_key_alerts_at_error(
    account, caplog
) -> None:
    """The refusal is operator-visible: one ERROR record carrying the
    ``unknown_signal_level_keys`` alert marker, the account, the signal id
    and the offending keys (the ops alert sink pages on it)."""
    deployment = _deployment()
    adapter = _Adapter()
    signal = _entry_signal(deployment)
    signal.metadata["stopLoss"] = 90.0
    signal.metadata["tp"] = 120.0

    with caplog.at_level(logging.ERROR):
        with pytest.raises(UnknownSignalLevelKeysError):
            asyncio.run(daemon.submit_order_with_risk(adapter, deployment, signal))

    alerts = [
        record
        for record in caplog.records
        if getattr(record, "data", {}).get("alert") == "unknown_signal_level_keys"
    ]
    assert len(alerts) == 1
    record = alerts[0]
    assert record.levelno == logging.ERROR
    data = record.data
    assert data["account_id"] == ACCOUNT
    assert data["signal_id"] == str(signal.id)
    assert data["symbol"] == "AAPL"
    assert data["unknown_level_keys"] == ["stopLoss", "tp"]


def test_leased_entry_with_unknown_level_key_is_refused_and_recorded(
    isolated_db_sandbox, monkeypatch
) -> None:
    """The leased path records the refusal like every other pre-submission
    one: outcome ``refused``, a ``live_signal_rejections`` row at stage
    ``prepare`` whose reason names the offending key, and nothing claimed."""
    database, _engine, _data_dir = isolated_db_sandbox
    _db_core.init_db()
    deployment = _seed_deployment(database, status="ACTIVE")
    live_signal = _entry_signal(deployment)
    live_signal.metadata["stopLoss"] = 90.0

    outcome, events, adapter = _leased_run(
        monkeypatch,
        deployment=deployment,
        live_signal=live_signal,
        is_exit=False,
    )

    assert outcome == "refused"
    assert events == []
    assert adapter.submitted == []

    with _db_core.get_session() as session:
        rows = list(session.exec(select(LiveSignalRejectionModel)).all())
    assert len(rows) == 1
    assert rows[0].stage == "prepare"
    assert rows[0].deployment_id == DEPLOYMENT_ID
    assert "stopLoss" in rows[0].reason


class _FakeDecision:
    """Captures the terminal ``refused`` reason the leased path records."""

    def __init__(self) -> None:
        self.reasons: list[str] = []

    def refused(self, reason: str, *, detail: str | None = None, **_extra: Any) -> None:
        self.reasons.append(reason)


def test_leased_unknown_level_key_refusal_pins_decision_reason(
    isolated_db_sandbox, monkeypatch
) -> None:
    """The dedicated ``UnknownSignalLevelKeysError`` branch records
    ``reason == "unknown_level_keys"`` on the decision - deleting it would
    fall through to the generic handler's ``pre_submission_error``."""
    database, _engine, _data_dir = isolated_db_sandbox
    _db_core.init_db()
    deployment = _seed_deployment(database, status="ACTIVE")
    live_signal = _entry_signal(deployment)
    live_signal.metadata["stopLoss"] = 90.0
    decision = _FakeDecision()

    outcome, _events, adapter = _leased_run(
        monkeypatch,
        deployment=deployment,
        live_signal=live_signal,
        is_exit=False,
        decision=decision,
    )

    assert outcome == "refused"
    assert adapter.submitted == []
    assert decision.reasons == ["unknown_level_keys"]


def test_exit_with_unknown_level_key_still_submits(
    account, monkeypatch
) -> None:
    """N08 is entry-only: an exit carrying ``stopLoss`` skips level parsing
    entirely and still reaches the broker."""
    deployment = _deployment()
    adapter = _Adapter(positions=[{"symbol": "AAPL", "qty": 5.0}])
    signal = _exit_signal(deployment)
    signal.metadata["stopLoss"] = 90.0
    _patch_exit_ledger(monkeypatch, deployment, 5.0)

    asyncio.run(daemon.submit_order_with_risk(adapter, deployment, signal))

    assert len(adapter.submitted) == 1


# ── Table 5: the step registry is the single source of order ─────────────────


def test_gate_step_registry_covers_every_step_method() -> None:
    """``_STEP_NAMES`` is the one ordered list ``check()`` runs. A ``_step_*``
    method missing from it is dead code; one listed twice would run twice."""
    assert EntryGate._STEP_NAMES == (
        "_step_entry_halt",
        "_step_deployment_quarantine",
        "_step_unknown_level_keys",
        "_step_trailing_config",
        "_step_trailing_timeframe",
        "_step_promotion_gate",
        "_step_broker_exposure",
        "_step_account_balance",
        "_step_loss_breaker_limits",
        "_step_loss_breaker_equity",
        "_step_loss_breaker_pnl",
        "_step_loss_breaker_gate",
        "_step_pip_value",
        "_step_broker_max_leverage",
        "_step_sizing",
        "_step_levels",
        "_step_pending_entry",
        "_step_stop_loss_take_profit_guard",
        "_step_entry_deviation",
        "_step_assemble_order",
    )
    methods = {
        name for name in vars(EntryGate) if name.startswith("_step_")
    }
    assert methods == set(EntryGate._STEP_NAMES)
    assert len(EntryGate._STEP_NAMES) == len(set(EntryGate._STEP_NAMES))


# ── #562 re-check 3: mutation survivors on the pending-entry path ────────────


def test_gate_rejects_pending_entry_stale_quote(account) -> None:
    """A resting level still needs a LIVE feed: a stale broker quote refuses
    the pending entry exactly like it refuses a market entry — otherwise the
    order rests against a dead feed."""
    deployment = _deployment()
    adapter = _Adapter(quote=_stale_quote())
    adapter._pending_entry_order_types = frozenset({"stop", "limit"})
    signal = _pending_entry_signal(deployment)

    decision = asyncio.run(EntryGate(adapter, deployment, signal).check())

    assert isinstance(decision, Reject)
    assert decision.reason == "entry_deviation"
    assert isinstance(decision.exc, ValueError)
    assert "stale" in str(decision.exc)


def test_leased_pre_submit_hook_refusal_submits_nothing(
    isolated_db_sandbox, monkeypatch
) -> None:
    """#527/#562: the runner's supersede hook returning ``False`` inside the
    order-placement lock refuses the order — the lease is released, nothing
    reaches the broker, and the resting pending it would have superseded
    stays untouched."""
    database, _engine, _data_dir = isolated_db_sandbox
    database.init_db()
    deployment = _seed_deployment(database, status="ACTIVE")
    live_signal = _entry_signal(deployment)

    async def _refuse() -> bool:
        return False

    outcome, events, adapter = _leased_run(
        monkeypatch,
        deployment=deployment,
        live_signal=live_signal,
        is_exit=False,
        pre_submit=_refuse,
    )

    assert outcome == "refused"
    assert adapter.submitted == []
    assert events == ["claimed", "released"]


def test_direct_submit_refuses_pending_entry_metadata(account) -> None:
    """``submit_order_with_risk`` has no pre-submit hook, so a pending-entry
    signal routed there would submit while the pending it supersedes keeps
    resting. The direct chokepoint refuses pending metadata outright — the
    internal runner always takes the leased path that carries the hook."""
    deployment = _deployment()
    adapter = _Adapter()
    adapter._pending_entry_order_types = frozenset({"stop", "limit"})
    signal = _pending_entry_signal(deployment)

    with pytest.raises(ValueError, match="pending"):
        asyncio.run(daemon.submit_order_with_risk(adapter, deployment, signal))

    assert adapter.submitted == []


def _pending_signal_with_levels(
    deployment: LiveDeploymentConfig,
    *,
    action: str = "buy",
    order_type: str = "stop",
    level: float = 105.0,
    stop_loss: float,
    take_profit: float | None,
) -> LiveSignal:
    signal = _pending_entry_signal(
        deployment,
        order_type=order_type,
        level=level,
        theoretical_price=level,
        extra_metadata={
            "stop_loss": stop_loss,
            "take_profit": take_profit,
        },
    )
    return signal.model_copy(update={"action": action})


@pytest.mark.parametrize(
    "action,order_type,stop_loss,take_profit",
    [
        # Buy: SL must sit BELOW the resting level, TP above it.
        ("buy", "stop", 110.0, 115.0),   # SL above the level
        ("buy", "stop", 95.0, 100.0),    # TP below the level
        # Sell: SL must sit ABOVE the level, TP below it.
        ("sell", "limit", 100.0, 95.0),  # SL below the level
        ("sell", "limit", 115.0, 110.0), # TP above the level
    ],
)
def test_gate_rejects_pending_entry_levels_on_wrong_side(
    account, action, order_type, stop_loss, take_profit
) -> None:
    """#562 pre-mortem: the SL/TP guard checked presence only — a pending
    whose stop sits on the wrong side of the (rounded) resting level would
    rest and fill into an immediate stop-out the size never priced. The
    side check refuses it loudly, like the deviation gate does for market
    entries."""
    deployment = _deployment()
    adapter = _Adapter()
    adapter._pending_entry_order_types = frozenset({"stop", "limit"})
    signal = _pending_signal_with_levels(
        deployment,
        action=action,
        order_type=order_type,
        stop_loss=stop_loss,
        take_profit=take_profit,
    )

    decision = asyncio.run(EntryGate(adapter, deployment, signal).check())

    assert isinstance(decision, Reject), (
        f"pending levels on the wrong side of the resting level allowed: "
        f"{decision!r}"
    )


def test_gate_allows_pending_entry_with_levels_on_correct_side(account) -> None:
    """Control: a sell limit resting above the market with SL above and TP
    below the level passes the side check (and the whole gate)."""
    deployment = _deployment()
    adapter = _Adapter()
    adapter._pending_entry_order_types = frozenset({"stop", "limit"})
    signal = _pending_signal_with_levels(
        deployment,
        action="sell",
        order_type="limit",
        level=105.0,
        stop_loss=115.0,
        take_profit=95.0,
    )

    decision = asyncio.run(EntryGate(adapter, deployment, signal).check())

    assert isinstance(decision, Allow)


@pytest.mark.parametrize(
    "action,stop_loss,take_profit",
    [
        ("buy", 105.0, 110.0),    # SL == resting level
        ("buy", 95.0, 105.0),     # TP == resting level
        ("sell", 105.0, 95.0),    # SL == resting level
        ("sell", 115.0, 105.0),   # TP == resting level
    ],
)
def test_pending_guard_refuses_levels_equal_to_resting_level(
    account, action, stop_loss, take_profit
) -> None:
    """#562 re-check #5: SL/TP exactly AT the rounded resting level is
    refused — a fill at the level would stop out or target instantly. The
    black-box path refuses a zero stop distance at sizing first, so the
    guard is exercised directly to pin the equality boundary."""
    from live_runner.pending_entries import PendingEntrySpec

    deployment = _deployment()
    signal = _pending_entry_signal(deployment).model_copy(
        update={"action": action}
    )
    gate = EntryGate(_Adapter(), deployment, signal)
    gate._pending_spec = PendingEntrySpec(order_type="stop", level=105.0)
    gate._stop_loss = stop_loss
    gate._take_profit = take_profit
    gate._unbounded_tp = False

    with pytest.raises(ValueError, match="wrong side"):
        gate._step_stop_loss_take_profit_guard()


# ── #605 item 3: no placement between the breaker trip and its cancel sweep ──


def _trip_account_breaker() -> None:
    """What the concurrent balance poll writes: the ACCOUNT daily latch."""
    from live_runner.control_state import latch_live_loss_breaker_breach
    from live_runner.loss_breaker import account_loss_breaker_scope

    assert latch_live_loss_breaker_breach(
        account_loss_breaker_scope(ACCOUNT),
        "daily",
        {"reason": "test"},
        datetime.now(timezone.utc),
    )


def _run_pending_submit(
    isolated_db_sandbox, monkeypatch, pre_submit, *, settings=None
):
    database, _engine, _data_dir = isolated_db_sandbox
    deployment = _seed_deployment(database, status="ACTIVE", settings=settings)
    # Every adapter this path builds accepts a resting stop.
    monkeypatch.setattr(
        _Adapter,
        "_pending_entry_order_types",
        frozenset({"stop", "limit"}),
        raising=False,
    )
    recorder = _RecordingDecision()
    outcome, events, adapter = _leased_run(
        monkeypatch,
        deployment=deployment,
        live_signal=_pending_entry_signal(deployment),
        is_exit=False,
        use_real_claim=False,
        on_claim=None,
        patch_exit_ledger=False,
        adapter_positions=None,
        decision=recorder,
        pre_submit=pre_submit,
    )
    return outcome, events, adapter, recorder


@pytest.mark.parametrize("trip_at", ["caps", "supersede_hook"])
def test_breaker_trip_after_the_gate_refuses_the_pending_entry(
    isolated_db_sandbox, monkeypatch, trip_at
) -> None:
    """The balance poll trips the breaker on its own task, without the order
    lock, while an entry that already passed the gate awaits the broker. The
    poll's sweep only cancels what it can list, so the order must not go out."""

    async def _pre_submit() -> bool:
        if trip_at == "supersede_hook":
            _trip_account_breaker()
        return True

    if trip_at == "caps":
        real_caps = daemon.enforce_pre_submit_caps

        async def _caps(*args: Any, **kwargs: Any) -> Any:
            _trip_account_breaker()
            return await real_caps(*args, **kwargs)

        monkeypatch.setattr(daemon, "enforce_pre_submit_caps", _caps)

    outcome, events, adapter, recorder = _run_pending_submit(
        isolated_db_sandbox, monkeypatch, _pre_submit
    )

    assert adapter.submitted == []
    assert outcome == "refused"
    assert events == ["claimed", "released"]
    assert recorder.refusals == ["loss_breaker_refused"]


def test_unreadable_breaker_state_at_submit_refuses_the_pending_entry(
    isolated_db_sandbox, monkeypatch, caplog
) -> None:
    """Fail closed: a latch that cannot be read is never "all clear"."""
    from live_runner import loss_breaker

    async def _pre_submit() -> bool:
        def _boom(scope: str) -> None:
            raise RuntimeError("database is locked")

        monkeypatch.setattr(loss_breaker, "get_live_loss_breaker_state", _boom)
        return True

    with caplog.at_level(logging.WARNING):
        outcome, events, adapter, _ = _run_pending_submit(
            isolated_db_sandbox, monkeypatch, _pre_submit
        )

    assert adapter.submitted == []
    assert (outcome, events) == ("refused", ["claimed", "released"])
    assert any(
        r.levelname == "ERROR"
        and (getattr(r, "data", None) or {}).get("alert")
        == "loss_breaker_state_unreadable"
        for r in caplog.records
    )


@pytest.mark.parametrize(
    "resolver", ["account_loss_breaker_limits", "deployment_loss_breaker_limits"]
)
def test_breaker_config_broken_during_submit_refuses_as_config_invalid(
    isolated_db_sandbox, monkeypatch, caplog, resolver
) -> None:
    """A setting that became malformed after the gate still refuses, reported
    like the gate reports it: a configuration error, not unreadable state."""
    from live_runner import loss_breaker

    recorded: list[LossBreakerBreachError] = []
    monkeypatch.setattr(
        daemon,
        "_record_loss_breaker_refusal",
        lambda _decision, exc: recorded.append(exc),
    )

    async def _pre_submit() -> bool:
        def _malformed(*_a: Any, **_k: Any) -> LossBreakerLimits:
            raise ValueError("LOSS_BREAKER_DAILY_LOSS_FRACTION is not a number")

        monkeypatch.setattr(loss_breaker, resolver, _malformed)
        return True

    with caplog.at_level(logging.WARNING):
        outcome, events, adapter, _ = _run_pending_submit(
            isolated_db_sandbox, monkeypatch, _pre_submit
        )

    assert adapter.submitted == []
    assert (outcome, events) == ("refused", ["claimed", "released"])
    assert [(e.kind, e.state_unreadable) for e in recorded] == [("config_invalid", True)]
    alerts = [
        (getattr(r, "data", None) or {}).get("alert")
        for r in caplog.records
    ]
    assert "loss_breaker_state_unreadable" not in alerts
    assert alerts.count("entry_refused_loss_breaker_state_unreadable") == 1


def test_untripped_breaker_still_submits_the_pending_entry(
    isolated_db_sandbox, monkeypatch
) -> None:
    async def _pre_submit() -> bool:
        return True

    outcome, _events, adapter, recorder = _run_pending_submit(
        isolated_db_sandbox, monkeypatch, _pre_submit
    )

    assert outcome == "submitted"
    assert len(adapter.submitted) == 1
    assert recorder.refusals == []


def test_latch_recheck_judges_each_scope_by_its_own_switch(
    isolated_db_sandbox, monkeypatch
) -> None:
    """Same rule as the gate: a latched scope whose breaker is disabled does
    not refuse; an enabled deployment scope refuses only its own deployment."""
    from live_runner import loss_breaker
    from live_runner.control_state import (
        latch_live_loss_breaker_breach,
        observe_live_loss_breaker,
    )

    now = datetime.now(timezone.utc)
    first, second = _deployment(), _deployment()
    scopes = [
        loss_breaker.account_loss_breaker_scope(ACCOUNT),
        loss_breaker.deployment_loss_breaker_scope(str(first.id)),
        loss_breaker.deployment_loss_breaker_scope(str(second.id)),
    ]
    for scope in scopes:
        observe_live_loss_breaker(scope, ACCOUNT, 100_000.0, now)

    def _limits(enabled: bool) -> LossBreakerLimits:
        return LossBreakerLimits(
            enabled=enabled, daily_loss_fraction=0.05, max_drawdown_fraction=0.2
        )

    latch_live_loss_breaker_breach(scopes[0], "daily", {}, now)
    latch_live_loss_breaker_breach(scopes[1], "drawdown", {}, now)
    monkeypatch.setattr(
        loss_breaker, "account_loss_breaker_limits", lambda *_a, **_k: _limits(False)
    )
    monkeypatch.setattr(
        loss_breaker, "deployment_loss_breaker_limits", lambda *_a, **_k: _limits(True)
    )

    loss_breaker.refuse_entry_if_loss_breaker_latched(second)
    with pytest.raises(LossBreakerBreachError) as excinfo:
        loss_breaker.refuse_entry_if_loss_breaker_latched(first)
    assert excinfo.value.scope == scopes[1]
    assert excinfo.value.kind == "drawdown"
