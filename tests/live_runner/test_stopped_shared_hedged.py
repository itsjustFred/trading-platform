"""STOPPED enforcement on a shared, proven-hedged cTrader account (#422).

Step 4 of the shared-account plan: a STOPPED deployment on an account whose
``account_type()`` proves ``hedged`` no longer hits the account-wide refusal.
Its sweep cancels only its own unfilled order refs and closes only the
positions whose opening orders resolve exclusively to its own entry signals -
the sibling deployment's orders and positions are never named. Netted and
unproven accounts take the per-symbol sweep covered in
``test_stopped_netted_shared.py``: exclusive symbols are flattened, shared
ones keep the refusal, now logged once per STOPPED episode with a
deployment-specific message instead of every tick.

Every test uses the throwaway SQLite sandbox and fake adapters: no broker,
network, service or production database is touched.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from datetime import datetime, timezone
from uuid import UUID, uuid4

import pytest

import live_runner.daemon as daemon
from live_runner.base_adapter import ControlOutcome, OwnedPositionsResolution
from live_runner.control_state import list_stopped_enforced_deployment_ids
from live_runner.deployments_store import get_live_deployment
from live_runner.ledger.store import (
    save_live_execution,
    save_live_signal,
)
from live_runner.runtime import current_runtime
from shared.db import core as _db_core
from shared.models import LiveAccountConfig, LiveExecution
from tests.builders import make_live_signal
from tests.test_daemon_control_plane import (
    ACCOUNT_ID,
    DEPLOYMENT_ID,
    _ControlAdapter,
    _seed,
)

SIBLING_ID = "22222222-2222-2222-2222-222222222222"


@dataclass
class _ScopedAdapter(_ControlAdapter):
    """A hedged-capable sweep adapter that records what it was asked to touch."""

    account_kind: str | None = "hedged"
    owned_ids: tuple[int, ...] = ()
    unresolved: tuple[str, ...] = ()
    cancel_refs: list[tuple[frozenset[str], str]] = field(default_factory=list)
    closed_ids: list[tuple[int, ...]] = field(default_factory=list)
    resolved_with: list[set[str]] = field(default_factory=list)
    flattened_symbols: list[frozenset[str]] = field(default_factory=list)

    async def account_type(self) -> str | None:
        return self.account_kind

    async def cancel_orders(self, order_refs, *, symbol: str) -> ControlOutcome:
        self.calls.append("cancel_orders")
        self.cancel_refs.append(
            (frozenset(str(ref) for ref in order_refs), symbol)
        )
        return ControlOutcome()

    async def resolve_owned_positions(
        self, owned_entry_signal_ids
    ) -> OwnedPositionsResolution:
        self.calls.append("resolve")
        self.resolved_with.append(
            {str(signal_id) for signal_id in owned_entry_signal_ids}
        )
        return OwnedPositionsResolution(
            owned_position_ids=self.owned_ids, unresolved=self.unresolved
        )

    async def close_positions(self, position_ids) -> ControlOutcome:
        self.calls.append("close_positions")
        ids = tuple(int(position_id) for position_id in position_ids)
        self.closed_ids.append(ids)
        return ControlOutcome(completed=len(ids))

    async def flatten_symbols(self, symbols) -> ControlOutcome:
        self.calls.append("flatten_symbols")
        self.flattened_symbols.append(
            frozenset(str(symbol).strip().upper() for symbol in symbols)
        )
        return ControlOutcome()


@pytest.fixture(autouse=True)
def _clear_episode_state():
    """The refusal/pending-cancel episode state is process state, not test state."""
    runtime = current_runtime()
    runtime.pending_cancel_passes.clear()
    # Absent on the pre-#422 runtime; the tests then fail on behaviour, not setup.
    refusals = getattr(runtime, "shared_account_stop_refusals", None)
    if refusals is not None:
        refusals.clear()
    scoped_passes = getattr(runtime, "scoped_stop_blocked_passes", None)
    if scoped_passes is not None:
        scoped_passes.clear()
    scoped_alerted = getattr(runtime, "scoped_stop_blocked_alerted", None)
    if scoped_alerted is not None:
        scoped_alerted.clear()
    yield
    runtime.pending_cancel_passes.clear()
    if refusals is not None:
        refusals.clear()
    if scoped_passes is not None:
        scoped_passes.clear()
    if scoped_alerted is not None:
        scoped_alerted.clear()


def _add_sibling(
    database, *, symbols: list[str] | None = None, status: str = "ACTIVE"
) -> None:
    """A second deployment on the same account - the sibling the sweep must spare."""
    with _db_core.get_session() as session:
        session.add(
            database.LiveDeploymentModel(
                id=SIBLING_ID,
                strategy_name="sibling",
                account_id=ACCOUNT_ID,
                symbols_json=symbols if symbols is not None else ["MSFT"],
                timeframe="1h",
                status=status,
            )
        )
        session.commit()


def _entry_signal(
    database, deployment_id: str, *, symbol: str, broker_order_id: str
) -> str:
    """One unfilled entry signal: its id and broker order id are cancel refs."""
    signal = make_live_signal(
        id=uuid4(),
        deployment_id=deployment_id,
        symbol=symbol,
        action="buy",
        theoretical_price=100.0,
        timestamp=datetime(2024, 1, 1, tzinfo=timezone.utc),
        metadata={
            "idempotency_key": uuid4().hex,
            "broker_order_id": broker_order_id,
        },
    )
    signal_id, created = save_live_signal(signal)
    assert created
    return signal_id


def _enforce_shared(database, adapter: _ScopedAdapter) -> set[str]:
    ledger: set[str] = set()
    asyncio.run(
        daemon._enforce_stopped_deployments(
            database.list_live_deployments(),
            {ACCOUNT_ID: adapter},
            already_enforced=ledger,
            account_lookup={
                ACCOUNT_ID: LiveAccountConfig(id=ACCOUNT_ID, broker="ctrader")
            },
        )
    )
    return ledger


def _stamped(database) -> bool:
    return DEPLOYMENT_ID in list_stopped_enforced_deployment_ids()


def test_scoped_stop_on_shared_hedged_closes_only_its_own(
    isolated_db_sandbox,
) -> None:
    """Stopping A on a shared hedged account touches only A's orders/positions."""
    database, _, _ = isolated_db_sandbox
    _seed(database)
    _add_sibling(database)
    a_signal = _entry_signal(
        database, DEPLOYMENT_ID, symbol="AAPL", broker_order_id="BRK-A-1"
    )
    _entry_signal(database, SIBLING_ID, symbol="MSFT", broker_order_id="BRK-B-1")
    adapter = _ScopedAdapter(owned_ids=(101,))

    ledger = _enforce_shared(database, adapter)

    # Only this deployment's own refs were cancelled, per its own symbols -
    # never the account-wide cancel_open_orders/close_all_positions.
    assert "cancel" not in adapter.calls
    assert "flatten" not in adapter.calls
    assert adapter.cancel_refs == [
        (frozenset({a_signal, "BRK-A-1"}), "AAPL")
    ]
    assert adapter.resolved_with == [{a_signal}]
    assert adapter.closed_ids == [(101,)]
    assert adapter.calls == ["cancel_orders", "resolve", "close_positions", "orphan"]
    assert ledger == {DEPLOYMENT_ID}
    assert _stamped(database)
    assert get_live_deployment(SIBLING_ID).stopped_enforced_at is None


def test_scoped_stop_with_an_unresolvable_position_stays_unstamped(
    isolated_db_sandbox, caplog
) -> None:
    """A position that cannot be proven foreign-or-owned is outstanding.

    This deployment's own provably-owned positions are still closed - that is
    money-safe progress - but nothing is stamped and the pass retries, so the
    ambiguous exposure keeps an operator's attention. The orphaned-protection
    sweep still runs: the closes above may have orphaned this deployment's
    stops, and a resting stop on a closed position can still trigger.
    """
    database, _, _ = isolated_db_sandbox
    _seed(database)
    _add_sibling(database)
    _entry_signal(
        database, DEPLOYMENT_ID, symbol="AAPL", broker_order_id="BRK-A-1"
    )
    adapter = _ScopedAdapter(
        owned_ids=(101,), unresolved=("position:102:order-list-unreadable",)
    )

    with caplog.at_level("WARNING"):
        ledger = _enforce_shared(database, adapter)

    assert adapter.closed_ids == [(101,)]
    assert adapter.calls.count("orphan") == 1, (
        "closing owned positions orphans their protections even when the "
        "stamp is blocked by an unresolved position"
    )
    assert ledger == set()
    assert not _stamped(database)
    warnings = [
        record
        for record in caplog.records
        if record.levelname == "WARNING"
        and record.data.get("alert") == "stopped_scoped_unresolved"
    ]
    assert len(warnings) == 1
    assert "could not attribute every open position" in warnings[0].getMessage()
    assert not [
        record
        for record in caplog.records
        if record.levelname == "ERROR"
        and record.data.get("alert") == "stopped_scoped_unresolved"
    ], "the first blocked pass is a WARNING, not an ERROR"


def test_scoped_stop_blocked_escalates_to_one_error_per_episode(
    isolated_db_sandbox, caplog
) -> None:
    """A persistent blocker warns every pass but errors once per episode.

    One manual position on a shared hedged account blocks every scoped stop
    on that account until an operator closes it; at the poll interval that
    would be thousands of identical ERRORs a day. The count lives on the
    runtime and resets when the deployment leaves STOPPED.
    """
    from live_runner.kill_switch import SCOPED_STOP_BLOCKED_ESCALATION_PASSES

    database, _, _ = isolated_db_sandbox
    _seed(database)
    _add_sibling(database)
    _entry_signal(
        database, DEPLOYMENT_ID, symbol="AAPL", broker_order_id="BRK-A-1"
    )
    adapter = _ScopedAdapter(
        owned_ids=(101,), unresolved=("position:102:manual",)
    )

    with caplog.at_level("WARNING"):
        for _ in range(SCOPED_STOP_BLOCKED_ESCALATION_PASSES - 1):
            _enforce_shared(database, adapter)
        errors_before = [
            record
            for record in caplog.records
            if record.levelname == "ERROR"
            and record.data.get("alert") == "stopped_scoped_unresolved"
        ]
        assert errors_before == []
        _enforce_shared(database, adapter)  # the Nth pass earns the ERROR
        _enforce_shared(database, adapter)  # ...and only once per episode

    errors = [
        record
        for record in caplog.records
        if record.levelname == "ERROR"
        and record.data.get("alert") == "stopped_scoped_unresolved"
    ]
    assert len(errors) == 1
    warnings = [
        record
        for record in caplog.records
        if record.levelname == "WARNING"
        and record.data.get("alert") == "stopped_scoped_unresolved"
    ]
    assert len(warnings) == SCOPED_STOP_BLOCKED_ESCALATION_PASSES
    assert not _stamped(database)


def test_scoped_stop_escalation_resets_when_the_episode_ends(
    isolated_db_sandbox, caplog
) -> None:
    """Leaving STOPPED drops the blocked-pass count: a new episode re-escalates."""
    from live_runner.kill_switch import SCOPED_STOP_BLOCKED_ESCALATION_PASSES

    database, _, _ = isolated_db_sandbox
    _seed(database)
    _add_sibling(database)
    _entry_signal(
        database, DEPLOYMENT_ID, symbol="AAPL", broker_order_id="BRK-A-1"
    )
    adapter = _ScopedAdapter(
        owned_ids=(101,), unresolved=("position:102:manual",)
    )

    def _set_status(status: str) -> None:
        with _db_core.get_session() as session:
            row = session.get(database.LiveDeploymentModel, DEPLOYMENT_ID)
            assert row is not None
            row.status = status
            session.commit()

    with caplog.at_level("WARNING"):
        for _ in range(SCOPED_STOP_BLOCKED_ESCALATION_PASSES):
            _enforce_shared(database, adapter)
        _set_status("ACTIVE")
        _enforce_shared(database, adapter)
        _set_status("STOPPED")
        for _ in range(SCOPED_STOP_BLOCKED_ESCALATION_PASSES):
            _enforce_shared(database, adapter)

    errors = [
        record
        for record in caplog.records
        if record.levelname == "ERROR"
        and record.data.get("alert") == "stopped_scoped_unresolved"
    ]
    assert len(errors) == 2, "each STOPPED episode earns its own ERROR"


def test_scoped_stop_never_closes_a_position_it_cannot_attribute(
    isolated_db_sandbox,
) -> None:
    """A position whose opener is not exclusively this deployment's is not ours.

    The adapter's resolution is the gate: when it reports no owned positions -
    only unresolved ones - the sweep must not call close_positions at all.
    """
    database, _, _ = isolated_db_sandbox
    _seed(database)
    _add_sibling(database)
    _entry_signal(
        database, DEPLOYMENT_ID, symbol="AAPL", broker_order_id="BRK-A-1"
    )
    adapter = _ScopedAdapter(
        owned_ids=(), unresolved=("position:9:openers-not-exclusive",)
    )

    ledger = _enforce_shared(database, adapter)

    assert "close_positions" not in adapter.calls
    assert adapter.closed_ids == []
    assert ledger == set()
    assert not _stamped(database)


def test_scoped_stop_with_no_owned_positions_still_cancels_and_stamps(
    isolated_db_sandbox,
) -> None:
    """A stopped deployment with nothing open still sweeps its resting orders."""
    database, _, _ = isolated_db_sandbox
    _seed(database)
    _add_sibling(database)
    a_signal = _entry_signal(
        database, DEPLOYMENT_ID, symbol="AAPL", broker_order_id="BRK-A-1"
    )
    adapter = _ScopedAdapter(owned_ids=())

    ledger = _enforce_shared(database, adapter)

    assert adapter.cancel_refs == [
        (frozenset({a_signal, "BRK-A-1"}), "AAPL")
    ]
    assert "close_positions" not in adapter.calls
    assert "orphan" in adapter.calls
    assert ledger == {DEPLOYMENT_ID}
    assert _stamped(database)


def test_scoped_stop_cancel_failure_on_one_symbol_still_cancels_the_rest(
    isolated_db_sandbox,
) -> None:
    """A raised cancel on one symbol records its refs unknown and continues.

    The remaining symbols' orders are still cancelled this pass; the merged
    outcome stays incomplete so the deployment is not stamped.
    """
    database, _, _ = isolated_db_sandbox
    _seed(database)
    _add_sibling(database)
    _entry_signal(
        database, DEPLOYMENT_ID, symbol="AAPL", broker_order_id="BRK-A-1"
    )
    _entry_signal(
        database, DEPLOYMENT_ID, symbol="TSLA", broker_order_id="BRK-A-2"
    )

    class _FlakyCancel(_ScopedAdapter):
        async def cancel_orders(self, order_refs, *, symbol: str) -> ControlOutcome:
            self.calls.append("cancel_orders")
            self.cancel_refs.append(
                (frozenset(str(ref) for ref in order_refs), symbol)
            )
            if symbol == "AAPL":
                raise RuntimeError("broker read failed")
            return ControlOutcome()

    adapter = _FlakyCancel(owned_ids=())

    ledger = _enforce_shared(database, adapter)

    assert {symbol for _, symbol in adapter.cancel_refs} == {"AAPL", "TSLA"}
    assert ledger == set()
    assert not _stamped(database)


def test_netted_shared_account_refuses_once_per_episode(
    isolated_db_sandbox, caplog
) -> None:
    """Netted refuses only the symbols a sibling also trades - logged once.

    The deployment's exclusive symbols are still flattened per symbol; the
    shared one is refused, named in the alert, and never touched.
    """
    database, _, _ = isolated_db_sandbox
    _seed(database)
    _add_sibling(database, symbols=["AAPL"])
    _entry_signal(database, DEPLOYMENT_ID, symbol="AAPL", broker_order_id="BRK-A-1")
    _entry_signal(database, SIBLING_ID, symbol="AAPL", broker_order_id="BRK-B-1")
    adapter = _ScopedAdapter(account_kind="netted")

    with caplog.at_level("WARNING"):
        first = _enforce_shared(database, adapter)
        second = _enforce_shared(database, adapter)

    assert first == set()
    assert second == set()
    assert adapter.flattened_symbols == [], (
        "the only own symbol is shared; nothing may be flattened"
    )
    assert "flatten" not in adapter.calls
    assert not _stamped(database)
    errors = [
        record
        for record in caplog.records
        if record.levelname == "ERROR"
        and record.data.get("alert") == "stopped_shared_account_refused"
    ]
    assert len(errors) == 1, "the refusal is permanent; it logs once per episode"
    message = errors[0].getMessage()
    assert DEPLOYMENT_ID in message
    assert ACCOUNT_ID in message
    assert "AAPL" in message
    assert errors[0].data["symbols"] == ["AAPL"]


def test_shared_account_refusal_alerts_again_on_a_new_stopped_episode(
    isolated_db_sandbox, caplog
) -> None:
    """Leaving STOPPED ends the episode: a later stop alerts again."""
    database, _, _ = isolated_db_sandbox
    _seed(database)
    _add_sibling(database, symbols=["AAPL"])
    _entry_signal(database, DEPLOYMENT_ID, symbol="AAPL", broker_order_id="BRK-A-1")
    _entry_signal(database, SIBLING_ID, symbol="AAPL", broker_order_id="BRK-B-1")
    adapter = _ScopedAdapter(account_kind="netted")

    def _set_status(status: str) -> None:
        with _db_core.get_session() as session:
            row = session.get(database.LiveDeploymentModel, DEPLOYMENT_ID)
            assert row is not None
            row.status = status
            session.commit()

    with caplog.at_level("WARNING"):
        _enforce_shared(database, adapter)  # episode 1: one ERROR
        _set_status("ACTIVE")
        _enforce_shared(database, adapter)  # leaves STOPPED: state dropped
        _set_status("STOPPED")
        _enforce_shared(database, adapter)  # episode 2: fresh ERROR

    assert adapter.calls == []
    errors = [
        record
        for record in caplog.records
        if record.levelname == "ERROR"
        and record.data.get("alert") == "stopped_shared_account_refused"
    ]
    assert len(errors) == 2


def test_an_unreadable_account_type_refuses_rather_than_nets(
    isolated_db_sandbox, caplog
) -> None:
    """An unreadable account type is not proof the account nets positions.

    cTrader exposes the account type, and it is the only proof of
    per-position ownership: a hedged account read as anything else nets the
    sweep, and the netted sweep closes every position on an exclusive
    symbol - a sibling's separate hedged position on it included. The
    adapter's 60 s negative cache after a broker outage is exactly how an
    otherwise-provable account reads unreadable, so the sweep refuses
    instead. Only an adapter whose broker exposes no account type at all
    (Alpaca holds one netted position per symbol) may skip this refusal.
    """
    database, _, _ = isolated_db_sandbox
    _seed(database)
    _add_sibling(database, symbols=["AAPL"])
    _entry_signal(database, DEPLOYMENT_ID, symbol="AAPL", broker_order_id="BRK-A-1")
    _entry_signal(database, SIBLING_ID, symbol="AAPL", broker_order_id="BRK-B-1")
    adapter = _ScopedAdapter(account_kind=None)

    with caplog.at_level("WARNING"):
        _enforce_shared(database, adapter)
        _enforce_shared(database, adapter)

    assert not _stamped(database)
    assert adapter.flattened_symbols == []
    assert adapter.cancel_refs == [], "nothing may be cancelled or closed"
    assert adapter.closed_ids == []
    errors = [
        record
        for record in caplog.records
        if record.levelname == "ERROR"
        and record.data.get("alert") == "stopped_shared_account_refused"
    ]
    assert len(errors) == 1
    assert "account type" in errors[0].data["reason"]


def test_a_proven_netted_account_type_takes_the_per_symbol_sweep(
    isolated_db_sandbox,
) -> None:
    """A proven netted account keeps the per-symbol sweep it is entitled to.

    The complement of the unreadable case: ``netted`` is a proven answer,
    so the sweep still runs and flattens the exclusive symbol.
    """
    database, _, _ = isolated_db_sandbox
    _seed(database)
    _add_sibling(database, symbols=["MSFT"])
    _entry_signal(database, DEPLOYMENT_ID, symbol="AAPL", broker_order_id="BRK-A-1")
    _entry_signal(database, SIBLING_ID, symbol="MSFT", broker_order_id="BRK-B-1")
    adapter = _ScopedAdapter(account_kind="netted")

    ledger = _enforce_shared(database, adapter)

    assert adapter.flattened_symbols == [frozenset({"AAPL"})]
    assert ledger == {DEPLOYMENT_ID}
    assert _stamped(database)


def test_a_shared_account_without_scoped_capability_refuses(
    isolated_db_sandbox, caplog
) -> None:
    """Hedged but unable to name positions still cannot run the scoped sweep."""
    database, _, _ = isolated_db_sandbox
    _seed(database)
    _add_sibling(database)

    class _NoScoped(_ControlAdapter):
        async def account_type(self):
            return "hedged"

    adapter = _NoScoped()

    with caplog.at_level("WARNING"):
        ledger = set()
        asyncio.run(
            daemon._enforce_stopped_deployments(
                database.list_live_deployments(),
                {ACCOUNT_ID: adapter},
                already_enforced=ledger,
                account_lookup={
                    ACCOUNT_ID: LiveAccountConfig(id=ACCOUNT_ID, broker="ctrader")
                },
            )
        )

    assert ledger == set()
    assert adapter.calls == []
    errors = [
        record
        for record in caplog.records
        if record.levelname == "ERROR"
        and record.data.get("alert") == "stopped_shared_account_refused"
    ]
    assert len(errors) == 1
    assert "resolve_owned_positions" in errors[0].data["reason"]


def test_single_deployment_stopped_behaviour_is_unchanged(
    isolated_db_sandbox,
) -> None:
    """Regression: a lone deployment still gets the account-wide sweep."""
    database, _, _ = isolated_db_sandbox
    _seed(database)
    adapter = _ControlAdapter()

    ledger: set[str] = set()
    asyncio.run(
        daemon._enforce_stopped_deployments(
            [_for_deployment(database)],
            {ACCOUNT_ID: adapter},
            already_enforced=ledger,
            account_lookup={
                ACCOUNT_ID: LiveAccountConfig(id=ACCOUNT_ID, broker="ctrader")
            },
        )
    )

    assert adapter.calls == ["cancel", "flatten", "orphan"]
    assert ledger == {DEPLOYMENT_ID}
    assert _stamped(database)


def test_scoped_stop_cancels_a_partially_filled_entrys_remainder(
    isolated_db_sandbox,
) -> None:
    """A partial fill must not drop the entry's order refs from the sweep.

    The old unfilled-refs query excluded any entry with fills over the
    tolerance, so a partially filled entry's still-working remainder was
    never named to ``cancel_orders`` and could fill after the stamp.
    """
    database, _, _ = isolated_db_sandbox
    _seed(database)
    _add_sibling(database)
    signal_id = _entry_signal(
        database, DEPLOYMENT_ID, symbol="AAPL", broker_order_id="BRK-A-1"
    )
    save_live_execution(
        LiveExecution(
            signal_id=UUID(signal_id),
            actual_price=100.0,
            filled_qty=0.5,
            commission=0.0,
            timestamp=datetime(2024, 1, 1, 0, 0, 1, tzinfo=timezone.utc),
            broker_order_id="BRK-A-1",
        )
    )
    adapter = _ScopedAdapter()

    _enforce_shared(database, adapter)

    assert adapter.cancel_refs == [
        (frozenset({signal_id, "BRK-A-1"}), "AAPL")
    ]


def test_scoped_stop_cancels_a_fully_filled_exits_refs(
    isolated_db_sandbox,
) -> None:
    """Ledger fill accounting saying "done" does not prove the broker order
    is dead - a fully filled exit's refs must still reach ``cancel_orders``."""
    database, _, _ = isolated_db_sandbox
    _seed(database)
    _add_sibling(database)
    exit_signal = make_live_signal(
        id=uuid4(),
        deployment_id=DEPLOYMENT_ID,
        symbol="AAPL",
        action="sell",
        theoretical_price=100.0,
        timestamp=datetime(2024, 1, 1, tzinfo=timezone.utc),
        metadata={
            "idempotency_key": uuid4().hex,
            "broker_order_id": "BRK-X-1",
            "risk_sizing_mode": "exit_only",
            "qty": 1.0,
        },
    )
    exit_signal_id, created = save_live_signal(exit_signal)
    assert created
    # Fills reach the requested qty: the old unfilled-exit query would skip it.
    save_live_execution(
        LiveExecution(
            signal_id=UUID(exit_signal_id),
            actual_price=100.0,
            filled_qty=1.0,
            commission=0.0,
            timestamp=datetime(2024, 1, 1, 0, 0, 1, tzinfo=timezone.utc),
            broker_order_id="BRK-X-1",
        )
    )
    adapter = _ScopedAdapter()

    _enforce_shared(database, adapter)

    assert adapter.cancel_refs == [
        (frozenset({exit_signal_id, "BRK-X-1"}), "AAPL")
    ]


def test_owned_positions_resolution_blocks_stamp_on_any_non_owned_bucket() -> None:
    """``blocks_stamp`` is field-driven AND unclassified buckets are refused.

    A resolution subclass simulates the next non-owned bucket this build does
    not know about: ``__post_init__`` rejects it until the bucket is named in
    the neutral/blocking sets, so a future bucket can be neither silently
    ignored nor silently tolerated by the stamp gate.
    """
    @dataclass(frozen=True)
    class _FutureResolution(OwnedPositionsResolution):
        quarantined: tuple[str, ...] = ()

    assert not OwnedPositionsResolution(
        owned_position_ids=(1,), unresolved=()
    ).blocks_stamp
    # Provably-foreign positions are accounted for, not outstanding.
    assert not OwnedPositionsResolution(
        owned_position_ids=(1,), unresolved=(), foreign_position_ids=(2, 3)
    ).blocks_stamp
    assert OwnedPositionsResolution(
        owned_position_ids=(1,), unresolved=("position:2:x",)
    ).blocks_stamp
    with pytest.raises(ValueError, match="not classified"):
        _FutureResolution(
            owned_position_ids=(1,), unresolved=(), quarantined=("position:3:y",)
        )


def test_control_outcome_complete_is_field_driven() -> None:
    """A future outcome bucket must gate ``complete`` like the known ones.

    ``complete`` is the stamp contract: a sweep reporting outstanding items
    in a bucket this build does not know must not read as enforced.
    """

    @dataclass(frozen=True)
    class _FutureOutcome(ControlOutcome):
        quarantined: tuple[str, ...] = ()

    assert ControlOutcome().complete
    assert not ControlOutcome(failed=("x",)).complete
    # pending_cancel is deliberately tolerated by complete but not outstanding-free.
    assert ControlOutcome(pending_cancel=("x",)).complete
    assert ControlOutcome(pending_cancel=("x",)).outstanding
    assert not _FutureOutcome(quarantined=("x",)).complete
    assert _FutureOutcome(quarantined=("x",)).outstanding
    assert _FutureOutcome().complete


def _for_deployment(database):
    deployment = get_live_deployment(DEPLOYMENT_ID)
    assert deployment is not None
    return deployment


def test_scoped_stop_with_incomplete_orphan_sweep_stays_unstamped(
    isolated_db_sandbox,
) -> None:
    """A surviving orphaned protection gates the stamp (#422 S6/#6).

    The positions are flat and this deployment's own orders are gone, but a
    resting SL/TP whose position no longer exists can still trigger and open
    an unintended position - the deployment must stay unenforced and retry.
    """
    database, _, _ = isolated_db_sandbox
    _seed(database)
    _add_sibling(database)
    _entry_signal(
        database, DEPLOYMENT_ID, symbol="AAPL", broker_order_id="BRK-A-1"
    )
    adapter = _ScopedAdapter(
        owned_ids=(101,), orphan=ControlOutcome(failed=("stop-1",))
    )

    ledger = _enforce_shared(database, adapter)

    assert "orphan" in adapter.calls
    assert adapter.closed_ids == [(101,)]
    assert ledger == set()
    assert not _stamped(database)


def test_merge_control_outcomes_rejects_a_subclass() -> None:
    """The per-symbol fold must never silently drop a future bucket (#21).

    ``_merge_control_outcomes`` folds by ``ControlOutcome``'s declared
    fields; a subclass carrying an extra bucket would lose it, letting the
    stamp read ``complete`` while items are still outstanding.
    """

    @dataclass(frozen=True)
    class _ExtraOutcome(ControlOutcome):
        quarantined: tuple[str, ...] = ()

    with pytest.raises(TypeError, match="ControlOutcome"):
        daemon._merge_control_outcomes([_ExtraOutcome(quarantined=("x",))])


def test_scoped_stop_uses_one_grouped_cancel_when_supported(
    isolated_db_sandbox,
) -> None:
    """An adapter with ``cancel_orders_by_symbol`` gets the whole
    ``{symbol: refs}`` map in ONE call - one account snapshot for the pass
    instead of one reconcile per symbol (#422 S1)."""
    database, _, _ = isolated_db_sandbox
    _seed(database)
    _add_sibling(database)
    aapl = _entry_signal(
        database, DEPLOYMENT_ID, symbol="AAPL", broker_order_id="BRK-A-1"
    )
    msft = _entry_signal(
        database, DEPLOYMENT_ID, symbol="MSFT", broker_order_id="BRK-A-2"
    )

    class _Grouped(_ScopedAdapter):
        grouped_refs: dict[str, frozenset[str]] = field(default_factory=dict)

        async def cancel_orders_by_symbol(self, order_refs_by_symbol):
            self.calls.append("cancel_orders_by_symbol")
            self.grouped_refs = {
                symbol: frozenset(str(ref) for ref in refs)
                for symbol, refs in order_refs_by_symbol.items()
            }
            return ControlOutcome()

    adapter = _Grouped(owned_ids=(101,))

    ledger = _enforce_shared(database, adapter)

    assert "cancel_orders" not in adapter.calls
    assert adapter.grouped_refs == {
        "AAPL": frozenset({aapl, "BRK-A-1"}),
        "MSFT": frozenset({msft, "BRK-A-2"}),
    }
    assert ledger == {DEPLOYMENT_ID}
    assert _stamped(database)


def test_control_outcome_unidentified_blocks_complete() -> None:
    """An unidentified ref is outstanding work: the episode is not complete."""
    outcome = ControlOutcome(unidentified=("order:x",))
    assert not outcome.complete
    assert outcome.outstanding


def test_scoped_stop_without_position_attribution_closes_nothing(
    isolated_db_sandbox,
) -> None:
    """``resolve_owned_positions`` returning None means the adapter cannot
    attribute the book at all: no close is attempted and nothing is stamped."""
    database, _, _ = isolated_db_sandbox
    _seed(database)
    _add_sibling(database)
    _entry_signal(
        database, DEPLOYMENT_ID, symbol="AAPL", broker_order_id="BRK-A-1"
    )

    class _NoResolve(_ScopedAdapter):
        async def resolve_owned_positions(self, owned_entry_signal_ids):
            self.calls.append("resolve")
            return None

    adapter = _NoResolve(owned_ids=(101,))

    ledger = _enforce_shared(database, adapter)

    assert "close_positions" not in adapter.calls
    assert adapter.closed_ids == []
    assert ledger == set()
    assert not _stamped(database)


def test_scoped_stop_cancel_exception_still_closes_but_never_stamps(
    isolated_db_sandbox,
) -> None:
    """A raising order cancel does not stop the close (money-safe progress),
    but the deployment can never stamp while ``cancelled`` is absent."""
    database, _, _ = isolated_db_sandbox
    _seed(database)
    _add_sibling(database)
    _entry_signal(
        database, DEPLOYMENT_ID, symbol="AAPL", broker_order_id="BRK-A-1"
    )

    class _CancelRaises(_ScopedAdapter):
        async def cancel_orders(self, order_refs, *, symbol):
            self.calls.append("cancel_orders")
            raise RuntimeError("broker refused")

    adapter = _CancelRaises(owned_ids=(101,))

    ledger = _enforce_shared(database, adapter)

    assert "close_positions" in adapter.calls
    assert adapter.closed_ids == [(101,)]
    assert DEPLOYMENT_ID not in ledger
    assert not _stamped(database)


def test_scoped_stop_incomplete_close_blocks_the_stamp(
    isolated_db_sandbox,
) -> None:
    """A close that reports failures leaves the deployment unstamped: the
    next tick retries rather than stamping over surviving exposure."""
    database, _, _ = isolated_db_sandbox
    _seed(database)
    _add_sibling(database)
    _entry_signal(
        database, DEPLOYMENT_ID, symbol="AAPL", broker_order_id="BRK-A-1"
    )

    class _IncompleteClose(_ScopedAdapter):
        async def close_positions(self, position_ids):
            self.calls.append("close_positions")
            ids = tuple(int(position_id) for position_id in position_ids)
            self.closed_ids.append(ids)
            return ControlOutcome(completed=0, failed=("position:101",))

    adapter = _IncompleteClose(owned_ids=(101,))

    ledger = _enforce_shared(database, adapter)

    assert adapter.closed_ids == [(101,)]
    assert DEPLOYMENT_ID not in ledger
    assert not _stamped(database)


def test_scoped_stop_blank_symbol_signal_row_blocks_the_stamp(
    isolated_db_sandbox,
) -> None:
    """A persisted row with a blank symbol cannot be grouped into the cancel
    refs; its refs surface as ``unknown`` so the stamp is blocked rather than
    landing over a still-working order (#422)."""
    database, _, _ = isolated_db_sandbox
    _seed(database)
    _add_sibling(database)
    _entry_signal(
        database, DEPLOYMENT_ID, symbol="AAPL", broker_order_id="BRK-A-1"
    )
    with _db_core.get_session() as session:
        session.add(
            database.LiveSignalModel(
                id="sig-blank",
                deployment_id=DEPLOYMENT_ID,
                symbol="",
                action="buy",
                theoretical_price=100.0,
                timestamp=datetime(2024, 1, 1, tzinfo=timezone.utc),
                source="internal",
                broker_order_id="BRK-BLANK",
                metadata_json={},
            )
        )
        session.commit()

    adapter = _ScopedAdapter(owned_ids=())

    ledger = _enforce_shared(database, adapter)

    assert DEPLOYMENT_ID not in ledger
    assert not _stamped(database)
