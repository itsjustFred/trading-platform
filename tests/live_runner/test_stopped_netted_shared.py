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

from dataclasses import dataclass, field
from datetime import datetime, timezone

import pytest

import live_runner.daemon as daemon
from live_runner.base_adapter import ControlOutcome
from live_runner.runtime import current_runtime
from shared.database import list_stopped_enforced_deployment_ids
from shared.models import LiveAccountConfig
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

    async def account_type(self) -> str | None:
        return self.account_kind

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
    with database.get_session() as session:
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


def _enforce_shared(database, adapter: _NettedAdapter) -> set[str]:
    ledger: set[str] = set()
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
    with database.get_session() as session:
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
