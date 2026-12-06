"""STOPPED enforcement on a shared, netted/unproven account (#422).

Maintainer decision on #422: on Alpaca / netted cTrader a stopped deployment
closes its OWN symbols - every symbol it ever signalled that no other
trading deployment on the account also trades. Symbols a sibling trades keep
the refusal: nothing on them is touched, the deployment stays unstamped and
the ``stopped_shared_account_refused`` alert names them.

Every test uses the throwaway SQLite sandbox and fake adapters: no broker,
network, service or production database is touched.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from datetime import datetime, timezone
from uuid import uuid4

import pytest

import live_runner.daemon as daemon
from live_runner.base_adapter import ControlOutcome
from live_runner.control_state import list_stopped_enforced_deployment_ids
from live_runner.ledger.store import save_live_signal
from live_runner.runtime import current_runtime
from shared.db import core as _db_core
from shared.models import LiveAccountConfig, LiveDeploymentConfig
from tests.builders import make_live_signal
from tests.live_runner.test_stopped_shared_hedged import (
    ACCOUNT_ID,
    DEPLOYMENT_ID,
    SIBLING_ID,
    _entry_signal,
    _seed,
)
from tests.test_daemon_control_plane import _ControlAdapter


@dataclass
class _NettedAdapter(_ControlAdapter):
    """A netted/unproven sweep adapter recording ``flatten_symbols`` calls."""

    account_kind: str | None = "netted"
    flattened_symbols: list[frozenset[str]] = field(default_factory=list)
    flatten_outcome: ControlOutcome = field(default_factory=ControlOutcome)
    flatten_error: Exception | None = None
    working: set[str] = field(default_factory=set)
    cancelled_refs: list[tuple[frozenset[str], str]] = field(default_factory=list)

    async def account_type(self) -> str | None:
        return self.account_kind

    async def working_order_ids(self) -> set[str]:
        return set(self.working)

    async def cancel_orders(self, order_refs, *, symbol):
        self.calls.append("cancel_orders")
        self.cancelled_refs.append(
            (frozenset(str(ref) for ref in order_refs), symbol)
        )
        return ControlOutcome()

    async def flatten_symbols(self, symbols) -> ControlOutcome:
        self.calls.append("flatten_symbols")
        self.flattened_symbols.append(
            frozenset(str(symbol).strip().upper() for symbol in symbols)
        )
        if self.flatten_error is not None:
            raise self.flatten_error
        return self.flatten_outcome


@pytest.fixture(autouse=True)
def _clear_episode_state():
    """The refusal/pending-cancel episode state is process state, not test state."""
    runtime = current_runtime()
    runtime.pending_cancel_passes.clear()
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


def _enforce_shared(
    database,
    adapter: _NettedAdapter,
    deployments: list[LiveDeploymentConfig] | None = None,
) -> set[str]:
    """Sweep the account; ``deployments`` overrides the rows the DB holds.

    A stored status is a ``Literal``, so a row with a status this daemon cannot
    read cannot be loaded at all: such a sibling is constructed in the test and
    passed in, exactly as the daemon would see it if the row could load.
    """
    ledger: set[str] = set()
    import asyncio

    asyncio.run(
        daemon._enforce_stopped_deployments(
            deployments if deployments is not None else database.list_live_deployments(),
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


def _refusals(caplog) -> list:
    return [
        record
        for record in caplog.records
        if getattr(record, "data", {}).get("alert") == "stopped_shared_account_refused"
    ]


def test_netted_stop_flattens_exclusive_symbols_and_stamps(
    isolated_db_sandbox,
) -> None:
    """A symbol no other trading deployment touches is flattened and stamped."""
    database, _, _ = isolated_db_sandbox
    _seed(database)
    _add_sibling(database)
    _entry_signal(database, DEPLOYMENT_ID, symbol="AAPL", broker_order_id="BRK-A-1")
    adapter = _NettedAdapter()

    ledger = _enforce_shared(database, adapter)

    assert adapter.flattened_symbols == [frozenset({"AAPL"})]
    # The account-wide sweeps must never run on a shared account.
    assert "cancel" not in adapter.calls
    assert "flatten" not in adapter.calls
    assert ledger == {DEPLOYMENT_ID}
    assert _stamped(database)


def test_netted_stop_sweeps_a_resting_pending_entry_symbol(
    isolated_db_sandbox,
) -> None:
    """A resting pending entry's symbol is swept like any signalled one (#527/#562).

    The pending entry persists as an ordinary signal row whose only marker is
    ``pending_entry_order_type`` metadata; the netted plan reads every signal
    symbol, so its symbol lands in ``exclusive_symbols`` and
    ``flatten_symbols`` cancels the working LIMIT/STOP the broker still holds
    for it. A reader that filtered pending rows out of
    ``list_live_deployment_signal_symbols`` would stamp the deployment over a
    resting order - this pins the coverage.
    """
    database, _, _ = isolated_db_sandbox
    _seed(database)
    _add_sibling(database)
    signal = make_live_signal(
        id=uuid4(),
        deployment_id=DEPLOYMENT_ID,
        symbol="AAPL",
        action="buy",
        theoretical_price=95.0,
        timestamp=datetime(2024, 1, 1, tzinfo=timezone.utc),
        metadata={
            "pending_entry_order_type": "limit",
            "pending_entry_level": 95.0,
            "explicit_qty": 10.0,
        },
    )
    signal_id, created = save_live_signal(signal)
    assert created
    assert signal_id
    adapter = _NettedAdapter()

    ledger = _enforce_shared(database, adapter)

    assert adapter.flattened_symbols == [frozenset({"AAPL"})]
    assert "cancel" not in adapter.calls
    assert "flatten" not in adapter.calls
    assert ledger == {DEPLOYMENT_ID}
    assert _stamped(database)


def test_netted_stop_cancels_its_pending_on_a_shared_symbol_by_ref(
    isolated_db_sandbox,
) -> None:
    """A resting pending entry is attributable exactly by ledger ref.

    Unlike a position on a netted book, the stopped deployment's own
    pending on a symbol a sibling also trades can be cancelled BY NAME
    without touching the sibling: the shared-symbol refusal covers
    symbol-scoped flattening, never this deployment's own ledger refs.
    Without the by-ref sweep the pending stays live and can fill after
    the stop, unmanaged.
    """
    from tests.helpers.live_ledger import persist_pending_entry

    database, _, _ = isolated_db_sandbox
    _seed(database)
    _add_sibling(database, symbols=["AAPL"])
    own_pending = persist_pending_entry(
        database,
        DEPLOYMENT_ID,
        account_id=ACCOUNT_ID,
        action="buy",
        timestamp=datetime(2024, 1, 1, tzinfo=timezone.utc),
        symbol="AAPL",
        broker_order_id="BRK-PEND-OWN",
    )
    sibling_pending = persist_pending_entry(
        database,
        SIBLING_ID,
        account_id=ACCOUNT_ID,
        action="buy",
        timestamp=datetime(2024, 1, 1, tzinfo=timezone.utc),
        symbol="AAPL",
        broker_order_id="BRK-PEND-SIB",
    )
    adapter = _NettedAdapter(
        working={own_pending, "BRK-PEND-OWN", sibling_pending, "BRK-PEND-SIB"}
    )

    ledger = _enforce_shared(database, adapter)

    assert ledger == set()
    assert not _stamped(database)
    # The shared symbol's positions/orders stay refused ...
    assert adapter.flattened_symbols == []
    assert "flatten" not in adapter.calls
    # ... but the stopped deployment's own pending is cancelled by its
    # ledger refs, and the sibling's pending on the same symbol is never
    # named.
    assert adapter.cancelled_refs == [
        (frozenset({own_pending, "BRK-PEND-OWN"}), "AAPL")
    ]
    for _refs, _symbol in adapter.cancelled_refs:
        assert sibling_pending not in _refs
        assert "BRK-PEND-SIB" not in _refs


def test_netted_stop_refuses_a_shared_symbol_and_untouched(
    isolated_db_sandbox, caplog
) -> None:
    """A symbol a sibling also trades is refused: nothing touches it."""
    database, _, _ = isolated_db_sandbox
    _seed(database)
    _add_sibling(database, symbols=["AAPL"])
    _entry_signal(database, DEPLOYMENT_ID, symbol="AAPL", broker_order_id="BRK-A-1")
    _entry_signal(database, SIBLING_ID, symbol="AAPL", broker_order_id="BRK-B-1")
    adapter = _NettedAdapter()

    with caplog.at_level("WARNING"):
        first = _enforce_shared(database, adapter)
        second = _enforce_shared(database, adapter)

    assert first == set()
    assert second == set()
    assert adapter.flattened_symbols == [], "the shared symbol must not be touched"
    assert "flatten" not in adapter.calls
    assert not _stamped(database)
    errors = [r for r in _refusals(caplog) if r.levelname == "ERROR"]
    assert len(errors) == 1, "the refusal is permanent; it logs once per episode"
    assert "AAPL" in errors[0].getMessage()
    assert "AAPL" in errors[0].data["symbols"]


def test_netted_stop_mixed_symbols_flattens_exclusive_and_names_shared(
    isolated_db_sandbox, caplog
) -> None:
    """One exclusive + one shared symbol: exclusive closes, shared is refused."""
    database, _, _ = isolated_db_sandbox
    _seed(database)
    _add_sibling(database, symbols=["TSLA"])
    _entry_signal(database, DEPLOYMENT_ID, symbol="AAPL", broker_order_id="BRK-A-1")
    _entry_signal(database, DEPLOYMENT_ID, symbol="TSLA", broker_order_id="BRK-A-2")
    _entry_signal(database, SIBLING_ID, symbol="TSLA", broker_order_id="BRK-B-1")
    adapter = _NettedAdapter()

    with caplog.at_level("WARNING"):
        ledger = _enforce_shared(database, adapter)

    assert adapter.flattened_symbols == [frozenset({"AAPL"})]
    assert ledger == set()
    assert not _stamped(database)
    errors = [r for r in _refusals(caplog) if r.levelname == "ERROR"]
    assert len(errors) == 1
    assert errors[0].data["symbols"] == ["TSLA"]


def test_netted_stop_refuses_everything_when_sibling_symbols_unreadable(
    isolated_db_sandbox, caplog, monkeypatch
) -> None:
    """An unreadable sibling symbol list fails closed: nothing is touched."""
    database, _, _ = isolated_db_sandbox
    _seed(database)
    _add_sibling(database)
    _entry_signal(database, DEPLOYMENT_ID, symbol="AAPL", broker_order_id="BRK-A-1")
    adapter = _NettedAdapter()

    def _boom(_ids):
        raise RuntimeError("database is on fire")

    monkeypatch.setattr(
        daemon, "list_live_deployment_signal_symbols", _boom, raising=False
    )

    from live_runner.kill_switch import SCOPED_STOP_BLOCKED_ESCALATION_PASSES

    with caplog.at_level("WARNING"):
        for _ in range(SCOPED_STOP_BLOCKED_ESCALATION_PASSES):
            ledger = _enforce_shared(database, adapter)

    assert ledger == set()
    assert adapter.flattened_symbols == []
    assert "flatten" not in adapter.calls
    assert not _stamped(database)
    errors = [
        record
        for record in caplog.records
        if record.levelname == "ERROR"
        and getattr(record, "data", {}).get("alert")
        == "stopped_netted_plan_error"
    ]
    assert len(errors) == 1, "a failed symbol read must escalate to ERROR"


def test_netted_stop_with_no_signals_stamps_without_a_flatten(
    isolated_db_sandbox,
) -> None:
    """A deployment that never signalled has nothing of its own to close."""
    database, _, _ = isolated_db_sandbox
    _seed(database)
    _add_sibling(database)
    adapter = _NettedAdapter()

    ledger = _enforce_shared(database, adapter)

    assert adapter.flattened_symbols == []
    assert ledger == {DEPLOYMENT_ID}
    assert _stamped(database)


def test_netted_stop_incomplete_flatten_stays_unstamped(
    isolated_db_sandbox,
) -> None:
    """A flatten reporting failures keeps the deployment unenforced."""
    database, _, _ = isolated_db_sandbox
    _seed(database)
    _add_sibling(database)
    _entry_signal(database, DEPLOYMENT_ID, symbol="AAPL", broker_order_id="BRK-A-1")
    adapter = _NettedAdapter(
        flatten_outcome=ControlOutcome(failed=("AAPL:close-refused",))
    )

    ledger = _enforce_shared(database, adapter)

    assert adapter.flattened_symbols == [frozenset({"AAPL"})]
    assert ledger == set()
    assert not _stamped(database)


def test_netted_stop_unattributed_signal_blocks_the_stamp(
    isolated_db_sandbox,
) -> None:
    """A persisted signal with a blank symbol cannot be mapped to a symbol.

    Its refs can never be cancelled by the per-symbol sweep, so the
    deployment must stay unstamped even though its symbol'd work flattened.
    """
    database, _, _ = isolated_db_sandbox
    _seed(database)
    _add_sibling(database)
    _entry_signal(database, DEPLOYMENT_ID, symbol="AAPL", broker_order_id="BRK-A-1")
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
    adapter = _NettedAdapter()

    ledger = _enforce_shared(database, adapter)

    assert adapter.flattened_symbols == [frozenset({"AAPL"})]
    assert ledger == set()
    assert not _stamped(database)


def test_netted_stop_without_flatten_capability_refuses(
    isolated_db_sandbox, caplog
) -> None:
    """An adapter that cannot flatten named symbols fails closed."""
    database, _, _ = isolated_db_sandbox
    _seed(database)
    _add_sibling(database)
    _entry_signal(database, DEPLOYMENT_ID, symbol="AAPL", broker_order_id="BRK-A-1")

    class _NoFlatten(_ControlAdapter):
        async def account_type(self):
            return "netted"

    adapter = _NoFlatten()

    with caplog.at_level("WARNING"):
        ledger = set()
        import asyncio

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
    assert not _stamped(database)
    errors = [r for r in _refusals(caplog) if r.levelname == "ERROR"]
    assert len(errors) == 1
    assert "flatten_symbols" in errors[0].data["reason"]


def test_netted_stop_refuses_a_symbol_a_sibling_only_configures(
    isolated_db_sandbox,
) -> None:
    """A symbol on a sibling's configured list is shared before it signals.

    A sibling can still attract orders on a symbol it has not signalled yet,
    so a configured-but-unsignalled symbol counts as shared: the stopped
    deployment's own exposure on it stays, and nothing on it is touched.
    """
    database, _, _ = isolated_db_sandbox
    _seed(database)
    _add_sibling(database, symbols=["AAPL"])
    _entry_signal(database, DEPLOYMENT_ID, symbol="AAPL", broker_order_id="BRK-A-1")
    adapter = _NettedAdapter()

    ledger = _enforce_shared(database, adapter)

    assert adapter.flattened_symbols == []
    assert ledger == set()
    assert not _stamped(database)


def test_netted_stop_refuses_a_symbol_only_a_case_and_space_apart(
    isolated_db_sandbox,
) -> None:
    """Symbol spelling never decides what is exclusive.

    The sibling's configured symbols and the persisted signal symbols are
    normalized the same way (stripped, upper-cased) before the split, so a
    sibling configured for ``" aapl "`` shares this deployment's ``"AAPL"``.
    Reading them as two different symbols would close a sibling's netted
    position.
    """
    database, _, _ = isolated_db_sandbox
    _seed(database)
    _add_sibling(database, symbols=[" aapl "])
    _entry_signal(database, DEPLOYMENT_ID, symbol="AAPL", broker_order_id="BRK-A-1")
    adapter = _NettedAdapter()

    ledger = _enforce_shared(database, adapter)

    assert adapter.flattened_symbols == []
    assert ledger == set()
    assert not _stamped(database)


def test_netted_stop_counts_an_unreadable_sibling_status_as_trading(
    isolated_db_sandbox, monkeypatch
) -> None:
    """A sibling status outside the known three counts as trading.

    ``normalize_deployment_status`` folds every unrecognised status into
    ``UNKNOWN``, which cannot be proven terminal - it may still hold
    positions opened before its status went bad - so it counts as trading
    and every own symbol is refused. The status filter lives in the fresh
    account read inside ``_stopped_shared_account_stop``, so the test drives
    the gate: a stored row's ``Literal`` status cannot hold the bad value,
    so the account read is fed the constructed row directly.
    """
    database, _, _ = isolated_db_sandbox
    _seed(database)
    _add_sibling(database, symbols=["AAPL"])
    _entry_signal(database, DEPLOYMENT_ID, symbol="AAPL", broker_order_id="BRK-A-1")
    _entry_signal(database, SIBLING_ID, symbol="AAPL", broker_order_id="BRK-B-1")
    stopped = LiveDeploymentConfig.model_construct(
        id=DEPLOYMENT_ID,
        strategy_name="stopped",
        account_id=ACCOUNT_ID,
        symbols=["AAPL"],
        timeframe="1h",
        status="STOPPED",
    )
    # A status the daemon cannot read must reach the plan, so it is
    # constructed as a stored row can hold it; the deployment models are
    # Literal-typed and such a row is refused on load.
    sibling = LiveDeploymentConfig.model_construct(
        id=SIBLING_ID,
        strategy_name="sibling",
        account_id=ACCOUNT_ID,
        symbols=["AAPL"],
        timeframe="1h",
        status="draining",
    )
    adapter = _NettedAdapter()

    def _account_rows(account_id):
        return [stopped, sibling] if account_id == ACCOUNT_ID else []

    monkeypatch.setattr(
        daemon, "list_live_deployments_for_account", _account_rows
    )

    ledger = _enforce_shared(database, adapter, deployments=[stopped])

    assert adapter.flattened_symbols == []
    assert "flatten" not in adapter.calls
    assert ledger == set()
    assert not _stamped(database)


def test_netted_stop_refuses_everything_when_a_sibling_signal_has_no_symbol(
    isolated_db_sandbox,
) -> None:
    """A sibling's blank-symbol signal makes no own symbol exclusive.

    A signal row with no symbol could be on ANY symbol, so not one of this
    deployment's symbols can be proven exclusive: the sweep refuses the
    whole set rather than close a symbol the sibling may be trading.
    """
    database, _, _ = isolated_db_sandbox
    _seed(database)
    _add_sibling(database)
    _entry_signal(database, DEPLOYMENT_ID, symbol="AAPL", broker_order_id="BRK-A-1")
    with _db_core.get_session() as session:
        session.add(
            database.LiveSignalModel(
                id="sig-sibling-blank",
                deployment_id=SIBLING_ID,
                symbol="",
                action="buy",
                theoretical_price=100.0,
                timestamp=datetime(2024, 1, 1, tzinfo=timezone.utc),
                source="internal",
                broker_order_id="BRK-SIBLING-BLANK",
                metadata_json={},
            )
        )
        session.commit()
    adapter = _NettedAdapter()

    ledger = _enforce_shared(database, adapter)

    assert adapter.flattened_symbols == []
    assert ledger == set()
    assert not _stamped(database)


def test_netted_stop_logs_both_a_shared_symbol_and_an_unattributed_signal(
    isolated_db_sandbox,
    caplog,
) -> None:
    """A shared symbol and an unmappable signal are both named.

    The shared-symbol refusal and the unattributed-signal blocker are
    independent reasons the stamp is withheld, so an operator chasing a
    deployment that never stamps sees both instead of only the one that
    happened to be checked first.
    """
    database, _, _ = isolated_db_sandbox
    _seed(database)
    _add_sibling(database, symbols=["AAPL"])
    _entry_signal(database, DEPLOYMENT_ID, symbol="AAPL", broker_order_id="BRK-A-1")
    _entry_signal(database, DEPLOYMENT_ID, symbol="TSLA", broker_order_id="BRK-T-1")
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
    adapter = _NettedAdapter()

    with caplog.at_level("WARNING"):
        ledger = _enforce_shared(database, adapter)

    assert adapter.flattened_symbols == [frozenset({"TSLA"})]
    assert ledger == set()
    assert not _stamped(database)
    assert [r for r in _refusals(caplog) if r.levelname == "ERROR"]
    unattributed = [
        record
        for record in caplog.records
        if getattr(record, "data", {}).get("alert")
        == "stopped_netted_unattributed"
    ]
    assert unattributed, "the unmappable signal row is named, not swallowed"


def test_netted_stop_flatten_raises_still_sweeps_protections_and_stays_unstamped(
    isolated_db_sandbox,
    caplog,
) -> None:
    """A flatten that raises mid-sweep leaves the protections swept.

    Closes may already have landed before the raise, and a resting
    protection on a closed position can still trigger, so the sweep runs
    anyway - but the deployment stays unenforced and the raise is logged.
    """
    database, _, _ = isolated_db_sandbox
    _seed(database)
    _add_sibling(database)
    _entry_signal(database, DEPLOYMENT_ID, symbol="AAPL", broker_order_id="BRK-A-1")
    adapter = _NettedAdapter(flatten_error=RuntimeError("broker hung up"))

    with caplog.at_level("WARNING"):
        ledger = _enforce_shared(database, adapter)

    assert ledger == set()
    assert "orphan" in adapter.calls, "the orphaned-protection sweep still runs"
    assert not _stamped(database)
    assert any(
        "broker hung up" in str(getattr(record, "data", {}).get("error", ""))
        for record in caplog.records
    ), "the raise is logged with its repr rather than swallowed"


def test_netted_stop_refuses_a_crypto_pair_a_sibling_spells_differently(
    isolated_db_sandbox,
) -> None:
    """One pair spelled two ways is one symbol, not two exclusive ones.

    A stored signal spells a crypto pair ``BTC/USD`` while the broker and a
    sibling's configured symbol spell it ``BTCUSD``. Comparing the raw names
    would leave the pair "exclusive" and flatten the sibling's live position
    on it - the exact failure this split exists to prevent - so both sides are
    read through ``crypto_pair_key``.
    """
    database, _, _ = isolated_db_sandbox
    # The deployment's configured symbol is not what the split reads: own
    # symbols are the ones it signalled, so the alias lives in the signal row.
    _seed(database)
    _add_sibling(database, symbols=["BTCUSD"])
    _entry_signal(database, DEPLOYMENT_ID, symbol="BTC/USD", broker_order_id="BRK-C-1")
    _entry_signal(database, SIBLING_ID, symbol="BTCUSD", broker_order_id="BRK-S-1")
    adapter = _NettedAdapter()

    ledger = _enforce_shared(database, adapter)

    assert adapter.flattened_symbols == []
    assert ledger == set()
    assert not _stamped(database)


def test_netted_stop_flattens_exclusive_symbols_under_an_unreadable_sibling_status(
    isolated_db_sandbox,
) -> None:
    """A sibling whose status cannot be read gets the scoped sweep, not the
    account-wide one.

    An unrecognised status normalises to ``UNKNOWN``, which cannot be proven
    terminal - the row may still hold positions opened before its status went
    bad - so the account counts as shared and the sweep stays per-symbol. The
    account-wide cancel/flatten is what closes a sibling's book, so it must
    never run because a status row was unreadable.
    """
    database, _, _ = isolated_db_sandbox
    _seed(database)
    _add_sibling(database, symbols=["MSFT"])
    _entry_signal(database, DEPLOYMENT_ID, symbol="AAPL", broker_order_id="BRK-A-1")
    adapter = _NettedAdapter()
    stopped = LiveDeploymentConfig.model_construct(
        id=DEPLOYMENT_ID,
        strategy_name="stopped",
        account_id=ACCOUNT_ID,
        symbols=["AAPL"],
        timeframe="1h",
        status="STOPPED",
    )
    sibling = LiveDeploymentConfig.model_construct(
        id=SIBLING_ID,
        strategy_name="sibling",
        account_id=ACCOUNT_ID,
        symbols=["MSFT"],
        timeframe="1h",
        status="draining",
    )

    ledger = _enforce_shared(database, adapter, deployments=[stopped, sibling])

    assert adapter.flattened_symbols == [frozenset({"AAPL"})]
    # The account-wide sweeps would close the sibling's book with it.
    assert "cancel" not in adapter.calls
    assert "flatten" not in adapter.calls
    assert ledger == {DEPLOYMENT_ID}
    assert _stamped(database)


def test_netted_stop_reads_the_symbol_split_inside_the_account_lock(
    isolated_db_sandbox,
) -> None:
    """The symbol split is a read that decides which symbols get flattened.

    It runs inside the account order-placement lock the caller holds, so a
    sibling order cannot land between reading which symbols are exclusive and
    flattening them - the same read-then-act rule the rest of the daemon's
    broker work follows (#362).
    """
    database, _, _ = isolated_db_sandbox
    _seed(database)
    _add_sibling(database, symbols=["MSFT"])
    _entry_signal(database, DEPLOYMENT_ID, symbol="AAPL", broker_order_id="BRK-A-1")
    adapter = _NettedAdapter()
    locked_during_read: list[bool] = []
    plan_reader = daemon._stopped_netted_symbol_plan

    async def _recording_reader(deployment, deployments):
        locked_during_read.append(
            daemon.account_order_lock(str(deployment.account_id)).locked()
        )
        return await plan_reader(deployment, deployments)

    import live_runner.daemon

    original = live_runner.daemon._stopped_netted_symbol_plan
    live_runner.daemon._stopped_netted_symbol_plan = _recording_reader
    try:
        ledger = _enforce_shared(database, adapter)
    finally:
        live_runner.daemon._stopped_netted_symbol_plan = original

    assert locked_during_read == [True]
    assert ledger == {DEPLOYMENT_ID}
    assert _stamped(database)


def test_netted_stop_reads_sibling_statuses_fresh_inside_the_lock(
    isolated_db_sandbox,
) -> None:
    """A sibling resumed mid-tick is trading by the time the sweep runs.

    The deployment list is a tick-scoped snapshot, and a status is written by
    an external control plane, so a sibling this list still holds as
    ``STOPPED`` can be trading again by the time the sweep flattens. The
    split therefore re-reads the account's deployment rows rather than
    trusting the snapshot - otherwise that sibling's live exposure counts as
    "exclusive" and is flattened with the sweep reporting complete.
    """
    database, _, _ = isolated_db_sandbox
    _seed(database)
    _add_sibling(database, symbols=["AAPL"], status="STOPPED")
    _entry_signal(database, DEPLOYMENT_ID, symbol="AAPL", broker_order_id="BRK-A-1")
    _entry_signal(database, SIBLING_ID, symbol="AAPL", broker_order_id="BRK-B-1")
    adapter = _NettedAdapter()

    # This tick's list was read while the sibling was stopped...
    snapshot = database.list_live_deployments()
    with _db_core.get_session() as session:
        row = session.get(database.LiveDeploymentModel, SIBLING_ID)
        assert row is not None
        row.status = "ACTIVE"
        session.commit()

    ledger = _enforce_shared(database, adapter, deployments=snapshot)

    assert adapter.flattened_symbols == []
    assert ledger == set()
    assert not _stamped(database)


ACCOUNT_B = "acc-2"
DEPLOYMENT_B = "33333333-3333-3333-3333-333333333333"


def test_an_unreadable_account_row_read_refuses_only_that_deployment(
    isolated_db_sandbox, monkeypatch, caplog
) -> None:
    """A raising sibling read fails closed for its deployment, not the tick.

    ``_stopped_shared_account_stop`` re-reads the account's deployment rows
    inside the sweep. A database error there (sqlite busy, a row that cannot
    be validated) must not propagate into the tick's loop-survival catch:
    that would skip ``enforce_live_kill_switch`` for the tick and every
    STOPPED deployment after this one. The deployment is refused - nothing
    closed, nothing stamped - and the sweep moves on.
    """
    database, _, _ = isolated_db_sandbox
    _seed(database)
    with _db_core.get_session() as session:
        session.add(
            database.LiveAccountModel(
                id=ACCOUNT_B, broker="ctrader", name="b", is_demo=True
            )
        )
        session.add(
            database.LiveDeploymentModel(
                id=DEPLOYMENT_B,
                strategy_name="b",
                account_id=ACCOUNT_B,
                symbols_json=["MSFT"],
                timeframe="1h",
                status="STOPPED",
            )
        )
        session.commit()
    adapter_bad = _NettedAdapter()
    adapter_good = _NettedAdapter()
    ledger: set[str] = set()
    kill_switch_calls: list[bool] = []

    real_rows = database.list_live_deployments_for_account

    def _rows(account_id):
        if account_id == ACCOUNT_ID:
            raise RuntimeError("database is locked")
        return real_rows(account_id)

    async def _spy_kill_switch(*args, **kwargs):
        kill_switch_calls.append(True)
        return None

    monkeypatch.setattr(daemon, "list_live_deployments_for_account", _rows)
    monkeypatch.setattr(daemon, "enforce_live_kill_switch", _spy_kill_switch)

    async def _tick() -> None:
        # The tick's order: the STOPPED sweep, then the kill switch.
        await daemon._enforce_stopped_deployments(
            database.list_live_deployments(),
            {ACCOUNT_ID: adapter_bad, ACCOUNT_B: adapter_good},
            already_enforced=ledger,
            account_lookup={
                ACCOUNT_ID: LiveAccountConfig(id=ACCOUNT_ID, broker="ctrader"),
                ACCOUNT_B: LiveAccountConfig(id=ACCOUNT_B, broker="ctrader"),
            },
        )
        await daemon.enforce_live_kill_switch()

    with caplog.at_level("WARNING"):
        asyncio.run(_tick())

    # The unreadable account's deployment is refused: nothing touched,
    # nothing stamped - but the sweep did not die with it.
    assert adapter_bad.calls == []
    assert adapter_bad.flattened_symbols == []
    assert DEPLOYMENT_ID not in ledger
    assert not _stamped(database)
    # The next deployment still ran its whole sweep and stamped.
    assert adapter_good.calls == ["cancel", "flatten", "orphan"]
    assert DEPLOYMENT_B in ledger
    assert DEPLOYMENT_B in list_stopped_enforced_deployment_ids()
    # And the kill switch - the tick's next step - still ran.
    assert kill_switch_calls == [True]
    refusals = [
        record
        for record in caplog.records
        if getattr(record, "data", {}).get("alert")
        == "stopped_shared_account_refused"
    ]
    assert len(refusals) == 1
    assert "database is locked" in refusals[0].data["reason"]


def test_netted_stop_refuses_a_hedged_account_whose_type_read_failed(
    isolated_db_sandbox, caplog
) -> None:
    """An unreadable ``account_type`` on a hedging broker is not "proven netted".

    A hedged cTrader account runs the scoped sweep, which names this
    deployment's own positions. Read as anything else - including as
    unreadable, which the adapter negatively caches for 60 s after a broker
    outage - the sweep nets instead, and the netted sweep closes *every*
    position on an exclusive symbol, a sibling's separate hedged position on
    it included. The account type is the only proof of per-position
    ownership, so a read that could not be made refuses the deployment: an
    adapter whose broker exposes no account type at all (Alpaca: one netted
    position per symbol) is the case that may still net.
    """
    database, _, _ = isolated_db_sandbox
    _seed(database)
    _add_sibling(database, symbols=["MSFT"])
    _entry_signal(database, DEPLOYMENT_ID, symbol="AAPL", broker_order_id="BRK-A-1")
    _entry_signal(database, SIBLING_ID, symbol="MSFT", broker_order_id="BRK-B-1")
    adapter = _NettedAdapter(account_kind=None)

    with caplog.at_level("WARNING"):
        ledger = _enforce_shared(database, adapter)

    assert adapter.flattened_symbols == []
    assert "flatten_symbols" not in adapter.calls
    assert ledger == set()
    assert not _stamped(database)
    refusals = _refusals(caplog)
    assert len(refusals) == 1
    assert "account type" in refusals[0].data["reason"]


def test_netted_stop_refuses_a_sibling_whose_symbols_changed_between_reads(
    isolated_db_sandbox, monkeypatch, caplog
) -> None:
    """A sibling config edit between the two reads refuses the whole sweep.

    ``_sibling_set_changed`` compares the account's trading deployments by
    id AND configured symbols: a sibling whose ``symbols`` were edited
    between the first account read and the re-read may now trade a symbol
    the split counted exclusive - here ``AAPL`` - so the sweep refuses
    rather than flatten on a stale split.
    """
    database, _, _ = isolated_db_sandbox
    _seed(database)
    _add_sibling(database, symbols=["MSFT"])
    _entry_signal(database, DEPLOYMENT_ID, symbol="AAPL", broker_order_id="BRK-A-1")
    _entry_signal(database, SIBLING_ID, symbol="MSFT", broker_order_id="BRK-B-1")
    adapter = _NettedAdapter()

    real_rows = database.list_live_deployments_for_account
    reads: list[list[LiveDeploymentConfig]] = []

    def _rows(account_id):
        rows = real_rows(account_id)
        if reads:
            # The re-read sees the config edit the first read could not:
            # the sibling now trades AAPL too.
            rows = [
                (
                    row.model_copy(update={"symbols": ["AAPL"]})
                    if str(row.id) == SIBLING_ID
                    else row
                )
                for row in rows
            ]
        reads.append(rows)
        return rows

    monkeypatch.setattr(daemon, "list_live_deployments_for_account", _rows)

    with caplog.at_level("WARNING"):
        ledger = _enforce_shared(database, adapter)

    assert len(reads) >= 2, "the plan must re-read the account's rows"
    assert adapter.flattened_symbols == []
    assert "flatten_symbols" not in adapter.calls
    assert ledger == set()
    assert not _stamped(database)
    blocked = [
        record
        for record in caplog.records
        if getattr(record, "data", {}).get("alert")
        == "stopped_netted_sibling_set_changed"
    ]
    assert blocked, "the refusal must be logged under its own alert"


def test_netted_stop_refuses_when_the_sibling_set_reread_fails(
    isolated_db_sandbox, monkeypatch, caplog
) -> None:
    """An unreadable second account-row read refuses the whole sweep.

    ``_sibling_set_changed`` re-reads the account's deployment rows after
    the symbol split's own reads. When that read raises, the sweep cannot
    prove the sibling set it split against is still the live one, so it
    refuses - nothing closed, nothing stamped - exactly like a changed
    set. This pins the ``except`` branch: regressing it to ``False`` would
    flatten on a split it never re-verified.
    """
    database, _, _ = isolated_db_sandbox
    _seed(database)
    _add_sibling(database, symbols=["MSFT"])
    _entry_signal(database, DEPLOYMENT_ID, symbol="AAPL", broker_order_id="BRK-A-1")
    _entry_signal(database, SIBLING_ID, symbol="MSFT", broker_order_id="BRK-B-1")
    adapter = _NettedAdapter()

    real_rows = database.list_live_deployments_for_account
    reads: list[str] = []

    def _rows(account_id):
        reads.append(account_id)
        if len(reads) > 1:
            # The first read (``_stopped_shared_account_stop``) succeeds;
            # the re-read inside the plan fails.
            raise RuntimeError("second account read failed")
        return real_rows(account_id)

    monkeypatch.setattr(daemon, "list_live_deployments_for_account", _rows)

    with caplog.at_level("WARNING"):
        ledger = _enforce_shared(database, adapter)

    assert len(reads) >= 2, "the plan must re-read the account's rows"
    assert adapter.flattened_symbols == []
    assert "flatten_symbols" not in adapter.calls
    assert ledger == set()
    assert not _stamped(database)
    blocked = [
        record
        for record in caplog.records
        if getattr(record, "data", {}).get("alert")
        == "stopped_netted_sibling_set_changed"
    ]
    assert blocked, "the refusal must be logged under its own alert"


def test_netted_stop_refuses_a_crypto_pair_a_sibling_only_configures(
    isolated_db_sandbox,
) -> None:
    """One pair is one symbol however the sibling's config spells it.

    The split compares its two sides in ``crypto_pair_key`` form. The
    sibling's configured ``symbols`` come straight from its row, so they can
    arrive spelled ``BTC/USD`` while the stopped deployment's signals - and
    the broker - say ``BTCUSD``: comparing the sibling's configured list raw
    leaves the pair "exclusive" and the sweep flattens the sibling's live
    position on it, the exact failure this split exists to prevent.
    """
    database, _, _ = isolated_db_sandbox
    _seed(database)
    # Only the config carries the other spelling here: the sibling has no
    # signal row at all, so the signal sets cannot reconcile the two.
    _add_sibling(database, symbols=["BTC/USD"])
    _entry_signal(database, DEPLOYMENT_ID, symbol="BTC/USD", broker_order_id="BRK-C-2")
    adapter = _NettedAdapter()

    ledger = _enforce_shared(database, adapter)

    assert adapter.flattened_symbols == []
    assert ledger == set()
    assert not _stamped(database)


def test_netted_stop_refuses_a_spread_betting_account(
    isolated_db_sandbox, caplog
) -> None:
    """Only a *proven* ``netted`` account type takes ``flatten_symbols``.

    ``_CTRADER_ACCOUNT_TYPES`` maps cTrader account type 2 to
    ``spread_betting``, and on such an account the netted sweep also closes
    manual positions on the exclusive symbols - the same over-broad close a
    hedged account would suffer. "Not proven hedged" is not "proven netted",
    so anything the adapter reports other than ``netted`` refuses the sweep.
    """
    database, _, _ = isolated_db_sandbox
    _seed(database)
    _add_sibling(database, symbols=["MSFT"])
    _entry_signal(database, DEPLOYMENT_ID, symbol="AAPL", broker_order_id="BRK-A-1")
    _entry_signal(database, SIBLING_ID, symbol="MSFT", broker_order_id="BRK-B-1")
    adapter = _NettedAdapter(account_kind="spread_betting")

    with caplog.at_level("WARNING"):
        ledger = _enforce_shared(database, adapter)

    assert adapter.flattened_symbols == []
    assert "flatten_symbols" not in adapter.calls
    assert ledger == set()
    assert not _stamped(database)
    refusals = _refusals(caplog)
    assert len(refusals) == 1
    assert "spread_betting" in refusals[0].data["reason"]


def test_netted_stop_refuses_a_sibling_resumed_between_the_reads(
    isolated_db_sandbox, monkeypatch, caplog
) -> None:
    """A resume that lands between the two reads refuses the whole sweep.

    The account rows are read once, inside the account order-placement lock,
    and the sibling symbols come from a second read of the same table. A
    control-plane resume landing in that window leaves a sibling this sweep
    counts as stopped - so its live exposure is in neither the sibling list
    nor its symbol set, and the sweep flattens it as "exclusive". The plan
    re-reads the rows and refuses when the set of trading siblings moved.
    """
    database, _, _ = isolated_db_sandbox
    _seed(database)
    _add_sibling(database, symbols=["MSFT"])
    stopped_sibling = "44444444-4444-4444-4444-444444444444"
    with _db_core.get_session() as session:
        session.add(
            database.LiveDeploymentModel(
                id=stopped_sibling,
                strategy_name="sibling-two",
                account_id=ACCOUNT_ID,
                symbols_json=["AAPL"],
                timeframe="1h",
                status="STOPPED",
            )
        )
        session.commit()
    _entry_signal(database, DEPLOYMENT_ID, symbol="AAPL", broker_order_id="BRK-A-1")
    _entry_signal(database, SIBLING_ID, symbol="MSFT", broker_order_id="BRK-B-1")
    _entry_signal(
        database, stopped_sibling, symbol="AAPL", broker_order_id="BRK-C-1"
    )
    adapter = _NettedAdapter()

    real_rows = database.list_live_deployments_for_account
    reads: list[list[LiveDeploymentConfig]] = []

    def _rows(account_id):
        rows = real_rows(account_id)
        if reads:
            # The second read sees the resume the first one could not: the
            # stopped sibling is trading again and still holds AAPL.
            rows = [
                (
                    row.model_copy(update={"status": "ACTIVE"})
                    if str(row.id) == stopped_sibling
                    else row
                )
                for row in rows
            ]
        reads.append(rows)
        return rows

    monkeypatch.setattr(daemon, "list_live_deployments_for_account", _rows)

    # The tick's snapshot was read while the third deployment was still
    # stopped, so this tick sweeps only the deployment under test.
    deployments = [
        row
        for row in database.list_live_deployments()
        if str(row.id) == DEPLOYMENT_ID
    ]
    with caplog.at_level("WARNING"):
        ledger = _enforce_shared(database, adapter, deployments=deployments)

    assert len(reads) >= 2, "the plan must re-read the account's rows"
    assert adapter.flattened_symbols == []
    assert "flatten_symbols" not in adapter.calls
    assert ledger == set()
    assert not _stamped(database)
    blocked = [
        record
        for record in caplog.records
        if getattr(record, "data", {}).get("alert")
        == "stopped_netted_sibling_set_changed"
    ]
    assert blocked, "the refusal must be logged under its own alert"
