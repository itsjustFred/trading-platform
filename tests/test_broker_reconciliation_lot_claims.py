"""Contract of ``BrokerReconciliationManager._resolve_lot_claims`` (#629).

The resolver/claim loop of the per-position pass, pinned in isolation: the
end-to-end behaviour stays covered by ``tests/test_broker_reconciliation.py``;
these tests fix what the extraction itself promises - what the helper returns,
what it leaves to the caller, and the degraded reasons it owns.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest

from live_runner.broker_reconciliation import (
    MAX_POSITION_RESOLVER_LOOKUPS,
    BrokerReconciliationManager,
    _LotClaimPass,
)

ACCOUNT_ID = "acct-1"


class _ResolverAdapter:
    """Only the one adapter method the helper touches."""

    def __init__(self, answers: dict[str, Any] | None = None, *, error: Exception | None = None):
        self.answers = answers or {}
        self.error = error
        self.calls: list[tuple[str, str]] = []

    async def resolve_exit_position_target(self, symbol: str, signal_id: str) -> Any:
        self.calls.append((symbol, signal_id))
        if self.error is not None:
            raise self.error
        return self.answers.get(signal_id)


def _lot(signal_id: str, *, symbol: str = "AAPL", deployment_id: str = "dep-1", qty: Any = 10.0):
    return {
        "symbol": symbol,
        "deployment_id": deployment_id,
        "signal_id": signal_id,
        "action": "buy",
        "qty": qty,
    }


def _position(position_id: int, qty: float = 10.0, symbol: str = "AAPL") -> dict[str, Any]:
    return {"symbol": symbol, "qty": qty, "position_id": position_id}


def _resolve(
    tmp_path: Path,
    *,
    lots: list[dict[str, Any]],
    adapter: _ResolverAdapter | None = None,
    persisted: dict[str, set[int]] | None = None,
    positions: list[dict[str, Any]] | None = None,
    pending: set[asyncio.Task[Any]] | None = None,
    deadline_in: float = 60.0,
) -> tuple[_LotClaimPass, _ResolverAdapter]:
    adapter = adapter or _ResolverAdapter()
    positions_by_id = {row["position_id"]: row for row in positions or []}
    open_symbols = {str(row["symbol"]).strip().upper() for row in positions or []}
    manager = BrokerReconciliationManager(report_path=tmp_path / "report.json")

    async def run() -> _LotClaimPass:
        deadline = asyncio.get_running_loop().time() + deadline_in
        return await manager._resolve_lot_claims(
            account_id=ACCOUNT_ID,
            adapter=adapter,  # type: ignore[arg-type]
            lots=lots,
            persisted_by_signal=persisted or {},
            positions_by_id=positions_by_id,
            open_position_symbols=open_symbols,
            pending=pending if pending is not None else set(),
            resolver_deadline=deadline,
            tolerance_for=lambda _symbol: 1e-9,
        )

    return asyncio.run(run()), adapter


def test_persisted_id_claims_without_spending_the_resolver(tmp_path) -> None:
    result, adapter = _resolve(
        tmp_path,
        lots=[_lot("s1")],
        persisted={"s1": {101}},
        positions=[_position(101)],
    )

    assert result.findings == []
    assert result.claims == {
        101: [{"deployment_id": "dep-1", "signal_id": "s1", "resolved_via": "persisted"}]
    }
    assert result.unverified_lots == []
    assert (result.resolver_lookups, result.claims_via_persisted, result.claims_via_resolver) == (
        0,
        1,
        0,
    )
    assert adapter.calls == []


def test_resolver_answer_claims_and_counts_the_lookup(tmp_path) -> None:
    result, adapter = _resolve(
        tmp_path,
        lots=[_lot("s1")],
        adapter=_ResolverAdapter({"s1": 101}),
        positions=[_position(101)],
    )

    assert result.findings == []
    assert result.claims[101][0]["resolved_via"] == "resolver"
    assert (result.resolver_lookups, result.claims_via_persisted, result.claims_via_resolver) == (
        1,
        0,
        1,
    )
    assert adapter.calls == [("AAPL", "s1")]


def test_quantity_mismatch_still_claims_the_position(tmp_path) -> None:
    result, _ = _resolve(
        tmp_path,
        lots=[_lot("s1", qty=10.0)],
        persisted={"s1": {101}},
        positions=[_position(101, qty=7.0)],
    )

    assert set(result.claims) == {101}
    [finding] = result.findings
    assert finding.kind == "position_lot_qty_mismatch"
    assert finding.detail["broker_qty"] == 7.0
    assert finding.detail["ledger_qty"] == 10.0
    assert finding.detail["resolved_via"] == "persisted"


def test_several_persisted_ids_are_ambiguous_and_claim_nothing(tmp_path) -> None:
    result, adapter = _resolve(
        tmp_path,
        lots=[_lot("s1")],
        persisted={"s1": {101, 102}},
        positions=[_position(101), _position(102)],
    )

    [finding] = result.findings
    assert finding.kind == "position_attribution_ambiguous"
    assert finding.detail["broker_position_ids"] == [101, 102]
    assert result.claims == {}
    assert result.unverified_lots == []
    assert adapter.calls == []


def test_lots_are_processed_in_symbol_deployment_signal_order(tmp_path) -> None:
    lots = [
        _lot("s3", symbol="MSFT"),
        _lot("s2", deployment_id="dep-2"),
        _lot("s1"),
    ]

    result, adapter = _resolve(tmp_path, lots=lots)

    assert adapter.calls == [("AAPL", "s1"), ("AAPL", "s2"), ("MSFT", "s3")]
    assert [f.detail["signal_id"] for f in result.findings] == ["s1", "s2", "s3"]


def test_lookup_cap_leaves_the_rest_unverified(tmp_path) -> None:
    lots = [_lot(f"s{i:03d}") for i in range(MAX_POSITION_RESOLVER_LOOKUPS + 1)]

    result, adapter = _resolve(tmp_path, lots=lots, positions=[_position(101)])

    assert result.resolver_lookups == MAX_POSITION_RESOLVER_LOOKUPS
    assert len(adapter.calls) == MAX_POSITION_RESOLVER_LOOKUPS
    [budget] = [f for f in result.findings if f.detail.get("reason") == "resolver_budget_exhausted"]
    assert budget.kind == "position_attribution_unreadable"
    assert budget.detail["budget_cause"] == "lookup_cap"
    assert budget.detail["signal_id"] == lots[-1]["signal_id"]
    assert {
        "symbol": "AAPL",
        "expected_signed_qty": 10.0,
        "signal_id": lots[-1]["signal_id"],
        "reason": "resolver_budget_exhausted",
    } in result.unverified_lots


def test_a_spent_phase_deadline_reports_the_phase_deadline_cause(tmp_path) -> None:
    result, adapter = _resolve(tmp_path, lots=[_lot("s1")], deadline_in=-1.0)

    [finding] = result.findings
    assert finding.detail["reason"] == "resolver_budget_exhausted"
    assert finding.detail["budget_cause"] == "phase_deadline"
    assert adapter.calls == []
    assert result.resolver_lookups == 0
    assert [lot["reason"] for lot in result.unverified_lots] == ["resolver_budget_exhausted"]


def test_a_read_still_in_flight_reports_the_read_in_flight_cause(tmp_path) -> None:
    async def scenario() -> _LotClaimPass:
        never = asyncio.get_running_loop().create_future()
        task = asyncio.ensure_future(never)
        manager = BrokerReconciliationManager(report_path=tmp_path / "report.json")
        try:
            return await manager._resolve_lot_claims(
                account_id=ACCOUNT_ID,
                adapter=_ResolverAdapter(),  # type: ignore[arg-type]
                lots=[_lot("s1")],
                persisted_by_signal={},
                positions_by_id={},
                open_position_symbols=set(),
                pending={task},
                resolver_deadline=asyncio.get_running_loop().time() + 60.0,
                tolerance_for=lambda _symbol: 1e-9,
            )
        finally:
            task.cancel()

    result = asyncio.run(scenario())

    [finding] = result.findings
    assert finding.detail["budget_cause"] == "read_in_flight"
    assert result.resolver_lookups == 0


def test_a_failing_resolver_read_leaves_the_lot_unverified(tmp_path) -> None:
    result, _ = _resolve(
        tmp_path,
        lots=[_lot("s1")],
        adapter=_ResolverAdapter(error=RuntimeError("boom")),
        positions=[_position(101)],
    )

    [finding] = result.findings
    assert finding.kind == "position_attribution_unreadable"
    assert finding.detail["reason"] == "resolver_unreadable"
    assert "boom" in finding.detail["error"]
    assert result.claims == {}
    assert result.resolver_lookups == 1
    assert [lot["reason"] for lot in result.unverified_lots] == ["resolver_unreadable"]


def test_no_match_on_a_symbol_with_open_positions_is_unverified(tmp_path) -> None:
    result, _ = _resolve(tmp_path, lots=[_lot("s1")], positions=[_position(101)])

    [finding] = result.findings
    assert finding.detail["reason"] == "resolver_no_match"
    assert [lot["reason"] for lot in result.unverified_lots] == ["resolver_no_match"]
    assert result.claims == {}


@pytest.mark.parametrize("answer", [None, 0, -5, "not-an-id"])
def test_no_match_on_a_symbol_without_open_positions_is_missing(tmp_path, answer) -> None:
    """``None``, a non-positive id and an id that is not an integer all name no
    position: with nothing open on the symbol the lot is missing, not degraded."""
    result, _ = _resolve(tmp_path, lots=[_lot("s1")], adapter=_ResolverAdapter({"s1": answer}))

    [finding] = result.findings
    assert finding.kind == "position_lot_missing"
    assert finding.detail["broker_position_id"] is None
    assert finding.detail["resolved_via"] == "resolver"
    assert result.unverified_lots == []
    assert result.claims == {}


def test_a_position_that_left_the_snapshot_is_missing(tmp_path) -> None:
    result, _ = _resolve(tmp_path, lots=[_lot("s1")], persisted={"s1": {101}})

    [finding] = result.findings
    assert finding.kind == "position_lot_missing"
    assert finding.detail["broker_position_id"] == 101
    assert finding.detail["resolved_via"] == "persisted"
    assert result.claims == {}


def test_a_position_of_another_symbol_is_never_claimed(tmp_path) -> None:
    result, _ = _resolve(
        tmp_path,
        lots=[_lot("s1")],
        persisted={"s1": {101}},
        positions=[_position(101, symbol="MSFT")],
    )

    [finding] = result.findings
    assert finding.kind == "position_lot_missing"
    assert "MSFT" in finding.detail["reason"]
    assert result.claims == {}
    assert result.claims_via_persisted == 0


def test_a_hung_resolver_read_stays_registered_in_the_callers_pending_set(
    tmp_path,
) -> None:
    """#708 verify: the helper registers its shielded reads in the caller's
    own ``pending`` set, never a copy. A read that outlives the phase must
    stay visible there, so the next pass fails closed instead of stacking
    another thread on a wedged executor."""

    class _HungAdapter(_ResolverAdapter):
        async def resolve_exit_position_target(self, symbol: str, signal_id: str) -> Any:
            self.calls.append((symbol, signal_id))
            await asyncio.Event().wait()

    pending: set[asyncio.Task[Any]] = set()

    async def run() -> _LotClaimPass:
        manager = BrokerReconciliationManager(report_path=tmp_path / "report.json")
        try:
            return await manager._resolve_lot_claims(
                account_id=ACCOUNT_ID,
                adapter=_HungAdapter(),  # type: ignore[arg-type]
                lots=[_lot("s1")],
                persisted_by_signal={},
                positions_by_id={101: _position(101)},
                open_position_symbols={"AAPL"},
                pending=pending,
                resolver_deadline=asyncio.get_running_loop().time() + 0.05,
                tolerance_for=lambda _symbol: 1e-9,
            )
        finally:
            assert any(not task.done() for task in pending), pending
            for task in pending:
                task.cancel()

    result = asyncio.run(run())
    assert result.unverified_lots, result


def test_the_quantity_tolerance_is_read_for_the_lots_symbol(tmp_path) -> None:
    """#708 verify: ``tolerance_for`` is asked for the lot's own symbol."""
    asked: list[str] = []
    manager = BrokerReconciliationManager(report_path=tmp_path / "report.json")

    async def run() -> _LotClaimPass:
        return await manager._resolve_lot_claims(
            account_id=ACCOUNT_ID,
            adapter=_ResolverAdapter(),  # type: ignore[arg-type]
            lots=[_lot("s1", symbol="MSFT")],
            persisted_by_signal={"s1": {101}},
            positions_by_id={101: _position(101, symbol="MSFT")},
            open_position_symbols={"MSFT"},
            pending=set(),
            resolver_deadline=asyncio.get_running_loop().time() + 60.0,
            tolerance_for=lambda symbol: asked.append(symbol) or 1e-9,
        )

    asyncio.run(run())
    assert asked == ["MSFT"]
