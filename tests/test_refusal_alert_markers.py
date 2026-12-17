"""Fail-closed refusals that log at WARNING must page the ops channel (#304).

The alert sink (``shared/alerts.py``) pages on ERROR/CRITICAL records and on any
record carrying a ``data.alert`` marker. The maintainer decided that the live
path's WARNING-level fail-closed refusals (an entry refused because a quote,
pip value, cap or gate said no) must page too. Each site therefore carries a
marker; none raises its level and none changes the trading decision. Every test
here triggers the real refusal and inspects the emitted log record, so a site
that loses its marker fails here.

Deliberate non-sites (they stay unmarked, with the reason in the PR):

* the generic "refused before submission" catch-all - every refusal reaching it
  already logged at its origin (and a cap refusal at ERROR), so a marker there
  would page twice for one event;
* kill switch and loss breaker refusals when the state is READABLE - the
  operator set the halt, or the breaker already paged its latch; only an
  UNREADABLE state (fail-closed because the state cannot be read) pages.
"""

from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import pytest

import live_runner.daemon as daemon
from live_runner.account_order_lock import AccountOrderLockTimeoutError
from live_runner.base_adapter import BaseLiveAdapter, LiveQuote
from live_runner.kill_switch import KillSwitchMode, LiveHaltError
from live_runner.loss_breaker import LossBreakerBreachError
from risk import TradeSignal
from risk.engine import RiskEngine
from shared.alerts import AlertLogHandler, AlertSink
from shared.models import LiveDeploymentConfig, LiveSignal
from tests.builders import make_live_deployment, make_live_signal


def _alert_records(caplog: pytest.LogCaptureFixture, marker: str) -> list[logging.LogRecord]:
    return [
        record
        for record in caplog.records
        if isinstance(getattr(record, "data", None), dict)
        and record.data.get("alert") == marker
    ]


def _assert_marked_warning(caplog: pytest.LogCaptureFixture, marker: str) -> logging.LogRecord:
    """The refusal logged exactly one WARNING carrying ``marker`` - level unchanged."""
    records = _alert_records(caplog, marker)
    assert len(records) == 1, [r.getMessage() for r in caplog.records]
    assert records[0].levelno == logging.WARNING
    return records[0]


# ── adapters and builders ────────────────────────────────────────────────────


@dataclass
class _Adapter(BaseLiveAdapter):
    demo = True

    quote: Any = None
    quote_error: Exception | None = None
    pip: Any = None
    pip_error: Exception | None = None
    submitted: list[Any] = field(default_factory=list)

    async def connect(self) -> None:
        return None

    async def disconnect(self) -> None:
        return None

    async def submit_order(self, signal: LiveSignal, *, qty: float | None = None) -> str:
        self.submitted.append((signal, qty))
        return "order-1"

    async def listen_executions(self) -> None:
        return None

    async def get_balance(self) -> tuple[float, float]:
        return 100_000.0, 100_000.0

    async def get_positions(self) -> list[dict[str, Any]]:
        return []

    async def get_quote(self, symbol: str) -> Any:
        if self.quote_error is not None:
            raise self.quote_error
        return self.quote

    async def get_pip_value(self, symbol: str) -> Any:
        if self.pip_error is not None:
            raise self.pip_error
        return self.pip


def _fresh_quote(**kwargs: Any) -> LiveQuote:
    return LiveQuote(
        bid=kwargs.pop("bid", 99.99),
        ask=kwargs.pop("ask", 100.0),
        timestamp=kwargs.pop("timestamp", datetime.now(timezone.utc)),
        **kwargs,
    )


def _deployment(**settings: Any) -> LiveDeploymentConfig:
    return make_live_deployment(
        id=uuid4(),
        strategy_name="demo",
        account_id="acc-1",
        symbols=["AAPL"],
        timeframe="1h",
        status="ACTIVE",
        signal_source="internal",
        signal_config={},
        settings={"max_notional_per_trade": 1.0, **settings},
    )


def _live_signal(deployment: LiveDeploymentConfig) -> LiveSignal:
    return make_live_signal(
        deployment_id=str(deployment.id),
        symbol="AAPL",
        action="buy",
        theoretical_price=100.0,
        timestamp=datetime.now(timezone.utc),
        metadata={"entry_price": 100.0, "stop_loss": 96.0, "take_profit": 112.0},
    )


def _check_entry(adapter: _Adapter, deployment: LiveDeploymentConfig) -> None:
    asyncio.run(
        daemon._check_entry_deviation(
            adapter,
            deployment,
            _live_signal(deployment),
            entry_price=100.0,
            stop_loss=96.0,
            take_profit=112.0,
        )
    )


def _check_pending(adapter: _Adapter, deployment: LiveDeploymentConfig) -> None:
    asyncio.run(
        daemon._check_pending_entry_quote(
            adapter, deployment, _live_signal(deployment), pending_level=101.0
        )
    )


# ── entry deviation gate (market entries) ────────────────────────────────────


def test_entry_quote_unavailable_refusal_carries_the_alert_marker(caplog):
    deployment = _deployment()
    adapter = _Adapter(quote_error=RuntimeError("feed down"))

    with caplog.at_level(logging.WARNING), pytest.raises(ValueError, match="no live broker quote"):
        _check_entry(adapter, deployment)

    record = _assert_marked_warning(caplog, "entry_quote_unavailable")
    assert record.data["deployment_id"] == str(deployment.id)
    assert record.data["symbol"] == "AAPL"


def test_entry_quote_unusable_refusal_carries_the_alert_marker(caplog):
    deployment = _deployment()
    adapter = _Adapter(quote=_fresh_quote(bid=0.0, ask=0.0))

    with caplog.at_level(logging.WARNING), pytest.raises(ValueError):
        _check_entry(adapter, deployment)

    _assert_marked_warning(caplog, "entry_quote_unusable")


def test_entry_deviation_gate_rejection_carries_the_alert_marker(caplog):
    deployment = _deployment()
    stale = datetime.now(timezone.utc) - timedelta(hours=1)
    adapter = _Adapter(quote=_fresh_quote(timestamp=stale))

    with caplog.at_level(logging.WARNING), pytest.raises(ValueError, match="entry deviation gate"):
        _check_entry(adapter, deployment)

    record = _assert_marked_warning(caplog, "entry_deviation_gate_rejected")
    assert record.data["entry_gate_rejection_rule"] == "quote_stale"


# ── pending entry quote gate ─────────────────────────────────────────────────


def test_pending_entry_quote_unavailable_refusal_carries_the_alert_marker(caplog):
    deployment = _deployment()
    adapter = _Adapter(quote_error=RuntimeError("feed down"))

    with caplog.at_level(logging.WARNING), pytest.raises(ValueError, match="no live broker"):
        _check_pending(adapter, deployment)

    _assert_marked_warning(caplog, "pending_entry_quote_unavailable")


def test_pending_entry_quote_unusable_refusal_carries_the_alert_marker(caplog):
    deployment = _deployment()
    adapter = _Adapter(quote=_fresh_quote(bid=0.0, ask=0.0))

    with caplog.at_level(logging.WARNING), pytest.raises(ValueError):
        _check_pending(adapter, deployment)

    _assert_marked_warning(caplog, "pending_entry_quote_unusable")


def test_pending_entry_quote_freshness_rejection_carries_the_alert_marker(caplog):
    deployment = _deployment()
    stale = datetime.now(timezone.utc) - timedelta(hours=1)
    adapter = _Adapter(quote=_fresh_quote(timestamp=stale))

    with caplog.at_level(logging.WARNING), pytest.raises(ValueError, match="freshness"):
        _check_pending(adapter, deployment)

    record = _assert_marked_warning(caplog, "pending_entry_quote_stale")
    assert record.data["entry_gate_rejection_rule"] == "quote_stale"


# ── pip value (sizing fails closed) ──────────────────────────────────────────


def test_pip_value_unavailable_refusal_carries_the_alert_marker(caplog):
    deployment = _deployment()
    adapter = _Adapter(pip_error=RuntimeError("no rate"))

    with caplog.at_level(logging.WARNING), pytest.raises(ValueError, match="no trusted pip value"):
        asyncio.run(
            daemon._resolve_live_pip_value(adapter, deployment, _live_signal(deployment))
        )

    record = _assert_marked_warning(caplog, "entry_pip_value_unavailable")
    assert "no rate" in record.data["reason"]


# ── dispatch-level refusals ──────────────────────────────────────────────────


def _trade_and_live_signal(
    deployment: LiveDeploymentConfig,
) -> tuple[TradeSignal, LiveSignal]:
    trade_signal = TradeSignal(
        action="buy",
        symbol="AAPL",
        entry_price=100.0,
        stop_loss=95.0,
        take_profit=110.0,
        timeframe="1h",
        metadata={"received_at": datetime.now(timezone.utc).isoformat()},
    )
    return trade_signal, daemon.trade_signal_to_live_signal(trade_signal, deployment)


def _dispatch(deployment: LiveDeploymentConfig, adapter: _Adapter | None = None) -> str:
    trade_signal, live_signal = _trade_and_live_signal(deployment)
    return asyncio.run(
        daemon._prepare_claim_and_submit_signal(
            "acc-1",
            adapter if adapter is not None else _Adapter(),
            deployment,
            trade_signal,
            live_signal,
            is_exit=False,
        )
    )


@pytest.fixture
def _bookkeeping_stubbed(monkeypatch):
    """Rejection persistence is DB bookkeeping, not under test here."""

    async def _noop(*_args: Any, **_kwargs: Any) -> None:
        return None

    monkeypatch.setattr(daemon, "_persist_submission_rejection", _noop)
    monkeypatch.setattr(daemon, "release_live_deployment_submission", lambda *a, **k: True)


def _prepare_raises(monkeypatch, exc: BaseException) -> None:
    async def _raise(*_args: Any, **_kwargs: Any) -> Any:
        raise exc

    monkeypatch.setattr(daemon, "prepare_order_with_risk", _raise)


def test_order_lock_timeout_refusal_carries_the_alert_marker(
    monkeypatch, caplog, _bookkeeping_stubbed
):
    @asynccontextmanager
    async def _timeout(_account_id: str):
        raise AccountOrderLockTimeoutError("busy")
        yield  # pragma: no cover

    monkeypatch.setattr(daemon, "_account_order_placement", _timeout)

    with caplog.at_level(logging.WARNING):
        outcome = _dispatch(_deployment())

    assert outcome == daemon.SUBMIT_OUTCOME_REFUSED
    _assert_marked_warning(caplog, "entry_refused_order_lock_timeout")


def test_signal_aged_out_after_lock_wait_refusal_carries_the_alert_marker(
    monkeypatch, caplog, _bookkeeping_stubbed
):
    def _aged(*_args: Any, **_kwargs: Any) -> None:
        raise ValueError("signal too old")

    monkeypatch.setattr(daemon, "_validate_signal_age_before_wait", _aged)

    with caplog.at_level(logging.WARNING):
        outcome = _dispatch(_deployment())

    assert outcome == daemon.SUBMIT_OUTCOME_REFUSED
    _assert_marked_warning(caplog, "entry_refused_signal_aged_out")


def test_position_cap_refusal_carries_the_alert_marker(
    monkeypatch, caplog, _bookkeeping_stubbed
):
    deployment = _deployment()
    _prepare_raises(
        monkeypatch,
        daemon.PositionLimitError(
            scope="account",
            count=3,
            limit=3,
            account_id="acc-1",
            deployment_id=str(deployment.id),
            symbol="AAPL",
        ),
    )

    with caplog.at_level(logging.WARNING):
        outcome = _dispatch(deployment)

    assert outcome == daemon.SUBMIT_OUTCOME_REFUSED
    record = _assert_marked_warning(caplog, "entry_refused_position_cap")
    assert record.data["position_cap_scope"] == "account"


def _halt(*, unreadable: bool) -> LiveHaltError:
    return LiveHaltError(
        "halted", account_id="acc-1", mode=KillSwitchMode.ORDERS, state_unreadable=unreadable
    )


def _breaker(*, unreadable: bool) -> LossBreakerBreachError:
    return LossBreakerBreachError(
        "tripped", scope="account", kind="daily", state_unreadable=unreadable
    )


def test_unreadable_kill_switch_state_refusal_carries_the_alert_marker(
    monkeypatch, caplog, _bookkeeping_stubbed
):
    _prepare_raises(monkeypatch, _halt(unreadable=True))

    with caplog.at_level(logging.WARNING):
        outcome = _dispatch(_deployment())

    assert outcome == daemon.SUBMIT_OUTCOME_REFUSED
    _assert_marked_warning(caplog, "entry_refused_halt_state_unreadable")


def test_readable_kill_switch_halt_refusal_stays_unmarked(
    monkeypatch, caplog, _bookkeeping_stubbed
):
    """The operator set this halt; one page per blocked signal would be noise."""
    _prepare_raises(monkeypatch, _halt(unreadable=False))

    with caplog.at_level(logging.WARNING):
        outcome = _dispatch(_deployment())

    assert outcome == daemon.SUBMIT_OUTCOME_REFUSED
    refusals = [r for r in caplog.records if "Entry refused by the kill switch" in r.getMessage()]
    assert len(refusals) == 1 and refusals[0].levelno == logging.WARNING
    assert "alert" not in refusals[0].data


def test_unreadable_loss_breaker_state_refusal_carries_the_alert_marker(
    monkeypatch, caplog, _bookkeeping_stubbed
):
    _prepare_raises(monkeypatch, _breaker(unreadable=True))

    with caplog.at_level(logging.WARNING):
        outcome = _dispatch(_deployment())

    assert outcome == daemon.SUBMIT_OUTCOME_REFUSED
    _assert_marked_warning(caplog, "entry_refused_loss_breaker_state_unreadable")


def test_readable_loss_breaker_refusal_stays_unmarked(
    monkeypatch, caplog, _bookkeeping_stubbed
):
    """A tripped breaker already paged its latch; the per-signal record is not a second page."""
    _prepare_raises(monkeypatch, _breaker(unreadable=False))

    with caplog.at_level(logging.WARNING):
        outcome = _dispatch(_deployment())

    assert outcome == daemon.SUBMIT_OUTCOME_REFUSED
    refusals = [
        r for r in caplog.records if "Entry refused by the loss circuit breaker" in r.getMessage()
    ]
    assert len(refusals) == 1 and refusals[0].levelno == logging.WARNING
    assert "alert" not in refusals[0].data


def _stub_prepare_ok(monkeypatch, deployment: LiveDeploymentConfig) -> None:
    async def _prepared(adapter, dep, signal, **_kwargs):
        return signal, 1.0

    monkeypatch.setattr(daemon, "prepare_order_with_risk", _prepared)


def test_unreadable_kill_switch_at_the_submission_gate_carries_the_alert_marker(
    monkeypatch, caplog, _bookkeeping_stubbed
):
    from live_runner import entry_gate

    deployment = _deployment()
    _stub_prepare_ok(monkeypatch, deployment)

    async def _recheck(self: Any, account_id: str) -> Any:
        return SimpleNamespace(exc=_halt(unreadable=True))

    monkeypatch.setattr(entry_gate.EntryGate, "check_halt_recheck", _recheck)

    with caplog.at_level(logging.WARNING):
        outcome = _dispatch(deployment)

    assert outcome == daemon.SUBMIT_OUTCOME_REFUSED
    _assert_marked_warning(caplog, "entry_refused_halt_state_unreadable")


def test_readable_kill_switch_at_the_submission_gate_stays_unmarked(
    monkeypatch, caplog, _bookkeeping_stubbed
):
    from live_runner import entry_gate

    deployment = _deployment()
    _stub_prepare_ok(monkeypatch, deployment)

    async def _recheck(self: Any, account_id: str) -> Any:
        return SimpleNamespace(exc=_halt(unreadable=False))

    monkeypatch.setattr(entry_gate.EntryGate, "check_halt_recheck", _recheck)

    with caplog.at_level(logging.WARNING):
        _dispatch(deployment)

    refusals = [
        r for r in caplog.records if "at the submission gate" in r.getMessage()
    ]
    assert len(refusals) == 1 and "alert" not in refusals[0].data


@pytest.mark.parametrize(("unreadable", "marked"), [(True, True), (False, False)])
def test_kill_switch_refusal_after_the_lease_claim_alerts_only_when_unreadable(
    monkeypatch, caplog, _bookkeeping_stubbed, unreadable, marked
):
    deployment = _deployment()
    _, live_signal = _trade_and_live_signal(deployment)

    with caplog.at_level(logging.WARNING):
        outcome = asyncio.run(
            daemon._refuse_entry_halted_with_lease(
                "acc-1",
                deployment,
                live_signal,
                claim_token="tok",
                halt_exc=_halt(unreadable=unreadable),
                decision=None,
                checkpoint="at the claim checkpoint",
            )
        )

    assert outcome == daemon.SUBMIT_OUTCOME_REFUSED
    if marked:
        _assert_marked_warning(caplog, "entry_refused_halt_state_unreadable")
    else:
        refusals = [r for r in caplog.records if "released the lease" in r.getMessage()]
        assert len(refusals) == 1 and "alert" not in refusals[0].data


# ── risk engine: missing stop ────────────────────────────────────────────────


def test_risk_engine_missing_stop_refusal_carries_the_alert_marker(caplog):
    engine = RiskEngine()
    signal = TradeSignal(
        action="buy",
        symbol="AAPL",
        entry_price=100.0,
        stop_loss=None,
        take_profit=110.0,
        timeframe="1h",
        metadata={},
    )

    with caplog.at_level(logging.WARNING):
        sized = engine.calculate_position_size(
            signal, 100_000.0, 1.0, 0.0, reject_missing_stop=True
        )

    assert sized.decision.rejection_reason == "missing_stop"
    record = _assert_marked_warning(caplog, "risk_refused_missing_stop")
    assert record.data["symbol"] == "AAPL"


# ── internal strategy runner: entry skipped on unreadable engine output ──────


def _run_internal_entry(tmp_path, monkeypatch, *, patch: str) -> None:
    from runner.engine_pkg.trading_engine import TradeEngine
    from tests.live_runner import test_internal_strategy_runner as runner_tests

    def _boom(self: Any, row: Any) -> Any:
        raise ValueError("unreadable")

    monkeypatch.setattr(TradeEngine, patch, _boom)
    runner_tests._run_one_entry(
        tmp_path,
        runner_tests._module_with(runner_tests._entry_strategy),
        runner_tests._deployment(),
    )


def test_internal_entry_unresolvable_direction_carries_the_alert_marker(
    tmp_path, monkeypatch, caplog
):
    with caplog.at_level(logging.WARNING):
        _run_internal_entry(tmp_path, monkeypatch, patch="_resolve_direction")

    record = _assert_marked_warning(caplog, "internal_entry_direction_unresolvable")
    assert record.data["symbol"] == "AAPL"


def test_internal_entry_unreadable_levels_carries_the_alert_marker(
    tmp_path, monkeypatch, caplog
):
    with caplog.at_level(logging.WARNING):
        _run_internal_entry(tmp_path, monkeypatch, patch="_extract_levels")

    _assert_marked_warning(caplog, "internal_entry_levels_unreadable")


# ── end to end: a marked WARNING pages, an unmarked one does not ─────────────


class _Backend:
    def __init__(self) -> None:
        self.sent: list[Any] = []

    def send(self, alert: Any) -> None:
        self.sent.append(alert)


def test_a_marked_refusal_reaches_the_sink_at_the_default_level_floor():
    backend = _Backend()
    sink = AlertSink(backend, dedup_seconds=0)
    handler = AlertLogHandler(sink)  # default floor: ERROR
    deployment = _deployment()
    adapter = _Adapter(quote_error=RuntimeError("feed down"))
    logger = logging.getLogger("trading.live-runner")
    logger.addHandler(handler)
    try:
        with pytest.raises(ValueError):
            _check_entry(adapter, deployment)
    finally:
        logger.removeHandler(handler)
        sink.close()

    assert [alert["alert"] for alert in backend.sent] == ["entry_quote_unavailable"]
    assert backend.sent[0]["level"] == "WARNING"


def test_the_risk_engine_missing_stop_refusal_reaches_the_sink_through_a_trading_logger():
    """The alert handler is attached to ``trading.*`` loggers only.

    ``risk/engine.py`` used to log through ``logging.getLogger(__name__)``
    (``risk.engine``), so its marked refusal never reached the sink even though
    the record carried ``data.alert``.
    """
    from shared.logging import get_logger

    backend = _Backend()
    sink = AlertSink(backend, dedup_seconds=0)
    handler = AlertLogHandler(sink)
    # What ``install_alert_sink`` does to every managed logger of the daemon process.
    logger = get_logger("risk")
    logger.addHandler(handler)
    signal = TradeSignal(
        action="buy",
        symbol="AAPL",
        entry_price=100.0,
        stop_loss=None,
        take_profit=110.0,
        timeframe="1h",
        metadata={},
    )
    try:
        RiskEngine().calculate_position_size(
            signal, 100_000.0, 1.0, 0.0, reject_missing_stop=True
        )
    finally:
        logger.removeHandler(handler)
        sink.close()

    assert [alert["alert"] for alert in backend.sent] == ["risk_refused_missing_stop"]
    assert backend.sent[0]["level"] == "WARNING"
