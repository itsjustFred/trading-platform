"""Two open-position caps on the live entry path (#422).

Maintainer decision (2026-12-03): "two limits — one per deployment, one per
account". ``max_positions`` stays the ACCOUNT-wide cap: it counts every open
broker position, exactly as before. The new ``max_deployment_positions``
setting is the PER-DEPLOYMENT cap: it counts this deployment's positions -
the attributed ones plus every position attribution cannot classify on a
shared hedged book, the account count everywhere else.

Attribution rules pinned here:

* Netted books and single-deployment accounts: every open position counts as
  the deployment's (the account count IS the deployment count).
* A proven-hedged account shared by several deployments: positions whose
  opening orders resolve exclusively to this deployment's entry signals
  count (``resolve_owned_positions``), and so does every UNRESOLVED position
  - one that cannot be proven foreign may be this deployment's own, so it is
  charged to the deployment cap fail-closed. Only positions provably foreign
  count against the account cap alone.
* Attribution that cannot be read refuses the entry, like
  ``UnreadableBrokerPositionQtyError``.
* Unset ``max_deployment_positions`` resolves to ``max_positions``, so every
  existing deployment keeps today's behaviour bit-for-bit: the deployment
  cap can never bind before the account cap.
"""

from __future__ import annotations

import ast
import asyncio
import logging
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest

import live_runner.daemon as daemon
from live_runner.account_order_lock import (
    account_lock_held_by_current_task,
    account_order_lock,
    account_order_placement,
)
from live_runner.base_adapter import (
    BaseLiveAdapter,
    LivePipValue,
    LiveQuote,
    OwnedPositionsResolution,
)
from shared.models import LiveDeploymentConfig, LiveSignal
from tests.builders import make_live_deployment, make_live_signal

ACCOUNT = "acc-poslimits"
NOW = datetime(2026, 12, 4, tzinfo=timezone.utc)


def _deployment(**settings: Any) -> LiveDeploymentConfig:
    return make_live_deployment(
        id=uuid4(),
        strategy_name="demo",
        account_id=ACCOUNT,
        symbols=["AAPL"],
        timeframe="1h",
        status="ACTIVE",
        settings=settings,
    )


def _other_deployment(**settings: Any) -> LiveDeploymentConfig:
    """A second deployment on the same account: what makes the book shared."""
    return make_live_deployment(
        id=uuid4(),
        strategy_name="sibling",
        account_id=ACCOUNT,
        symbols=["MSFT"],
        timeframe="1h",
        settings=settings,
    )


def _signal(deployment: LiveDeploymentConfig) -> LiveSignal:
    return make_live_signal(
        deployment_id=str(deployment.id),
        symbol="AAPL",
        action="buy",
        theoretical_price=100.0,
        timestamp=NOW,
        metadata={"stop_loss": 95.0, "take_profit": 110.0},
    )


def _positions(*qtys: float) -> list[dict[str, Any]]:
    return [
        {"symbol": f"SYM{i}", "qty": qty, "position_id": 100 + i}
        for i, qty in enumerate(qtys)
    ]


@dataclass
class _Adapter(BaseLiveAdapter):
    """Flat-ish broker double with configurable positions and attribution."""

    async def disconnect(self) -> None:
        return None

    demo = True

    positions: list[dict[str, Any]] = field(default_factory=list)
    account_type_value: str | None = None
    resolution: OwnedPositionsResolution | None = None
    resolve_error: Exception | None = None
    submitted: list[tuple[LiveSignal, float | None]] = field(default_factory=list)
    resolve_calls: list[set[str]] = field(default_factory=list)
    # The broker's working-order ids: #562 counts a persisted unfilled entry
    # against the caps only while the broker still works it.
    working: set[str] = field(default_factory=set)
    # How many ``working_order_ids()`` round-trips the path spent. The account
    # count and the deployment count share ONE read, so an attributed entry
    # costs one, not two.
    working_reads: int = 0

    async def connect(self) -> None:
        return None

    async def submit_order(self, signal: LiveSignal, *, qty: float | None = None) -> str:
        self.submitted.append((signal, qty))
        return "order-1"

    async def listen_executions(self) -> None:
        return None

    async def get_balance(self) -> tuple[float, float]:
        return 100_000.0, 100_000.0

    async def get_equity(self) -> float:
        return 100_000.0

    async def get_positions(self) -> list[dict[str, Any]]:
        return list(self.positions)

    async def get_used_margin(self) -> float:
        return 0.0

    async def get_pip_value(self, symbol: str) -> LivePipValue:
        return LivePipValue(
            value=1.0,
            units_per_qty=1.0,
            conversion_rate=1.0,
            quote_asset="USD",
            account_asset="USD",
            source="test",
        )

    async def get_quote(self, symbol: str) -> LiveQuote:
        return LiveQuote(
            bid=100.0,
            ask=100.0,
            timestamp=datetime.now(timezone.utc),
            source="test",
            timestamp_source="broker",
        )

    async def account_type(self) -> str | None:
        return self.account_type_value

    async def working_order_ids(self) -> set[str]:
        self.working_reads += 1
        return set(self.working)

    async def resolve_owned_positions(
        self, owned_entry_signal_ids: Any
    ) -> OwnedPositionsResolution:
        self.resolve_calls.append({str(s) for s in owned_entry_signal_ids})
        if self.resolve_error is not None:
            raise self.resolve_error
        assert self.resolution is not None
        return self.resolution


@dataclass
class _UnattributingAdapter(_Adapter):
    """A hedged-capable account whose adapter cannot attribute positions."""

    resolve_owned_positions = BaseLiveAdapter.resolve_owned_positions


async def _prepare_async(adapter: _Adapter, deployment: LiveDeploymentConfig):
    # Production shape: the callers of ``prepare_order_with_risk`` hold the
    # account order-placement lock around it, and "attribution" asserts it. The
    # helper runs under the lock too, so a lock-free call fails here instead of
    # silently reaching a live path that requires it.
    async with account_order_placement(ACCOUNT):
        return await daemon.prepare_order_with_risk(
            adapter, deployment, _signal(deployment)
        )


def _prepare(adapter: _Adapter, deployment: LiveDeploymentConfig):
    return asyncio.run(_prepare_async(adapter, deployment))


def _siblings(monkeypatch: pytest.MonkeyPatch, deployments: list[LiveDeploymentConfig]) -> None:
    monkeypatch.setattr(
        daemon, "list_live_deployments_for_account", lambda _a: list(deployments)
    )


def _entry_ids(monkeypatch: pytest.MonkeyPatch, ids: list[str]) -> None:
    monkeypatch.setattr(
        daemon, "list_live_deployment_entry_signal_ids", lambda _d: list(ids)
    )


def _unfilled_entry_refs(
    monkeypatch: pytest.MonkeyPatch,
    orders_by_deployment: dict[str, list[tuple[str, ...]]],
) -> None:
    """The ledger's unfilled entry ORDERS per deployment id (#562 cap count).

    One entry per tuple, in the production shape: the signal id (the broker's
    canonical client order id) plus the broker order id the placement
    persisted - both of which the adapter lists for a working order."""
    monkeypatch.setattr(
        daemon,
        "list_live_deployment_unfilled_entry_orders",
        lambda deployment_id, symbol=None: [
            daemon.LiveUnfilledEntryOrder(
                signal_id=refs[0], symbol="AAPL", refs=tuple(refs)
            )
            for refs in orders_by_deployment.get(str(deployment_id), ())
        ],
    )


# ── the account cap keeps today's semantics, with a named reason ─────────────


def test_account_cap_refusal_names_the_cap_and_counts() -> None:
    """``max_positions`` counts every open broker position (account-wide) and
    the refusal says so, with the count and the cap."""
    deployment = _deployment(max_positions=2)
    adapter = _Adapter(positions=_positions(1.0, 1.0))

    with pytest.raises(daemon.PositionLimitError) as excinfo:
        _prepare(adapter, deployment)

    assert excinfo.value.scope == "account"
    assert excinfo.value.count == 2
    assert excinfo.value.limit == 2
    assert "max_positions" in str(excinfo.value)
    assert adapter.submitted == []


def test_account_cap_still_binds_with_a_deployment_cap_configured(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The account cap is unchanged: siblings' positions still count against
    it even when a tighter per-deployment cap is set."""
    deployment = _deployment(max_positions=2, max_deployment_positions=5)
    adapter = _Adapter(positions=_positions(1.0, 1.0))
    _siblings(monkeypatch, [deployment])

    with pytest.raises(daemon.PositionLimitError) as excinfo:
        _prepare(adapter, deployment)

    assert excinfo.value.scope == "account"


def test_account_cap_binds_before_a_higher_deployment_cap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``max_deployment_positions`` above ``max_positions`` cannot bind
    first: on a shared book only the ACCOUNT cap is left to refuse, so the
    refusal names the account scope and no attribution is attempted. Without
    this the account-cap comparison could be weakened in either direction
    (``>`` instead of ``>=``, or the deployment cap firing first) and nothing
    would notice."""
    deployment = _deployment(max_positions=2, max_deployment_positions=5)
    adapter = _Adapter(positions=_positions(1.0, 1.0), account_type_value="hedged")
    _siblings(monkeypatch, [deployment, _other_deployment()])

    with pytest.raises(daemon.PositionLimitError) as excinfo:
        _prepare(adapter, deployment)

    assert excinfo.value.scope == "account"
    assert excinfo.value.count == 2
    assert excinfo.value.limit == 2
    assert adapter.resolve_calls == []
    assert adapter.submitted == []


# ── the deployment cap: netted / single-deployment fallback ──────────────────


def test_deployment_cap_binds_on_the_account_count_when_not_hedged(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """On a netted (unproven) book the account count IS the deployment count:
    ``max_deployment_positions`` below ``max_positions`` binds first."""
    deployment = _deployment(max_positions=5, max_deployment_positions=2)
    adapter = _Adapter(positions=_positions(1.0, 1.0))
    _siblings(monkeypatch, [deployment])

    with pytest.raises(daemon.PositionLimitError) as excinfo:
        _prepare(adapter, deployment)

    assert excinfo.value.scope == "deployment"
    assert excinfo.value.count == 2
    assert excinfo.value.limit == 2
    assert adapter.submitted == []


def test_netted_account_shared_by_siblings_uses_the_account_count(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A book that does not hedge cannot be split per deployment, so siblings
    sharing the account do not change anything: the account count is still
    the deployment count and no attribution machinery runs. A netted book with
    several deployments is the case that proves the "not proven hedged"
    shortcut - a single-deployment account returns early on "no siblings"
    and would hide its removal."""
    deployment = _deployment(max_positions=5, max_deployment_positions=2)
    adapter = _Adapter(positions=_positions(1.0, 1.0, 1.0))
    _siblings(monkeypatch, [deployment, _other_deployment()])

    with pytest.raises(daemon.PositionLimitError) as excinfo:
        _prepare(adapter, deployment)

    assert excinfo.value.scope == "deployment"
    assert excinfo.value.count == 3
    assert excinfo.value.limit == 2
    assert adapter.resolve_calls == []
    assert adapter.submitted == []


def test_deployment_cap_uses_the_account_count_on_a_single_deployment_account(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Even on a proven-hedged account, one deployment means the account
    count is the deployment count - no attribution call is made."""
    deployment = _deployment(max_positions=5, max_deployment_positions=2)
    adapter = _Adapter(
        positions=_positions(1.0, 1.0, 1.0),
        account_type_value="hedged",
        resolution=OwnedPositionsResolution(
            owned_position_ids=(100,), unresolved=(), foreign_position_ids=(101, 102)
        ),
    )
    _siblings(monkeypatch, [deployment])

    with pytest.raises(daemon.PositionLimitError) as excinfo:
        _prepare(adapter, deployment)

    assert excinfo.value.scope == "deployment"
    assert excinfo.value.count == 3
    assert adapter.resolve_calls == []


# ── the deployment cap: shared hedged account attribution ────────────────────


def _shared_hedged(
    monkeypatch: pytest.MonkeyPatch,
    deployment: LiveDeploymentConfig,
    *,
    owned: tuple[int, ...] = (),
    unresolved: tuple[str, ...] = (),
    foreign: tuple[int, ...] = (),
) -> _Adapter:
    sibling = make_live_deployment(
        id=uuid4(), account_id=ACCOUNT, symbols=["MSFT"], timeframe="1h"
    )
    _siblings(monkeypatch, [deployment, sibling])
    _entry_ids(monkeypatch, ["entry-signal-1"])
    return _Adapter(
        positions=_positions(1.0, 1.0, 1.0),
        account_type_value="hedged",
        resolution=OwnedPositionsResolution(
            owned_position_ids=owned,
            unresolved=unresolved,
            foreign_position_ids=foreign,
        ),
    )


def test_owned_and_unresolved_positions_count_against_the_deployment_cap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """On a shared hedged account the deployment cap counts this
    deployment's attributed positions AND every position attribution could
    not classify - an unresolved one may be its own. The foreign position
    is the control: provably not this deployment's, it does not count, so
    the measured 2 (not 3) proves the foreign bucket stayed out."""
    deployment = _deployment(max_positions=10, max_deployment_positions=1)
    adapter = _shared_hedged(
        monkeypatch,
        deployment,
        owned=(100,),
        foreign=(101,),
        unresolved=("position-id:102:no-opening-order",),
    )

    with pytest.raises(daemon.PositionLimitError) as excinfo:
        _prepare(adapter, deployment)

    assert excinfo.value.scope == "deployment"
    assert excinfo.value.count == 2
    assert excinfo.value.limit == 1
    assert adapter.resolve_calls == [{"entry-signal-1"}]
    assert adapter.submitted == []


def test_foreign_positions_do_not_consume_the_deployment_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Positions provably foreign to this deployment count against the
    account cap only - the entry still goes out. Unresolved positions are
    NOT in this fixture on purpose: they are charged fail-closed, pinned by
    ``test_unresolved_position_counts_against_the_deployment_cap``."""
    deployment = _deployment(max_positions=10, max_deployment_positions=1)
    adapter = _shared_hedged(
        monkeypatch,
        deployment,
        owned=(),
        foreign=(101,),
    )

    _, qty = _prepare(adapter, deployment)

    assert qty > 0


def test_unresolved_position_counts_against_the_deployment_cap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fail closed: a position attribution cannot classify may be this
    deployment's own - ``unresolved`` also collects per-position broker read
    failures and openers outside the order window, not just provably manual
    positions - so it is charged to the deployment cap too. Under-counting a
    configured risk limit on a degraded broker read is the fail-open
    direction; the cost is a spurious refusal while a genuinely manual
    position sits on the shared book, which is the safe direction and is
    WARNING-logged."""
    shared_book = dict(owned=(), foreign=(101,), unresolved=(
        "position-id:102:no-opening-order",
    ))

    # Deployment cap 1: the unclassifiable position may be this deployment's
    # own, so it consumes the whole budget and the entry is refused even
    # though nothing is provably owned.
    tight = _deployment(max_positions=10, max_deployment_positions=1)
    # The adapter is built outside pytest.raises so the guarded block holds only
    # the invocation that must raise (S5778).
    tight_adapter = _shared_hedged(monkeypatch, tight, **shared_book)
    with pytest.raises(daemon.PositionLimitError) as excinfo:
        _prepare(tight_adapter, tight)

    assert excinfo.value.scope == "deployment"
    assert excinfo.value.count == 1
    assert excinfo.value.limit == 1

    # Deployment cap 2: the unclassifiable position fits, and the account
    # cap - which counts every open position - is still the bound that
    # holds once the book is full.
    loose = _deployment(max_positions=3, max_deployment_positions=2)
    full_adapter = _shared_hedged(monkeypatch, loose, **shared_book)
    with pytest.raises(daemon.PositionLimitError) as excinfo:
        _prepare(full_adapter, loose)

    assert excinfo.value.scope == "account"
    assert excinfo.value.count == 3
    assert excinfo.value.limit == 3


def test_unresolved_attribution_is_logged_not_silently_dropped(
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An unresolved position is charged to the deployment cap fail-closed,
    so this deployment's cap is never understated by it. The split is still
    logged, at WARNING, whenever attribution cannot classify every open
    position - the over-count is a documented choice, not a rounding
    detail."""
    deployment = _deployment(max_positions=10, max_deployment_positions=2)
    adapter = _shared_hedged(
        monkeypatch,
        deployment,
        foreign=(101,),
        unresolved=("position-id:102:no-opening-order",),
    )

    with caplog.at_level(logging.WARNING):
        _, qty = _prepare(adapter, deployment)

    assert qty > 0
    attribution_logs = [
        record
        for record in caplog.records
        if "Per-deployment position attribution" in record.getMessage()
    ]
    assert len(attribution_logs) == 1
    assert attribution_logs[0].levelname == "WARNING"
    assert getattr(attribution_logs[0], "data", {})[
        "unresolved_positions"
    ] == 1


def test_own_working_pending_entries_count_against_the_deployment_cap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#562 x #588: on a shared hedged book the deployment cap counts this
    deployment's OWN working pending entries - attributable exactly via the
    ledger - while a sibling's resting pendings stay out of the deployment
    count (they still count against the account cap)."""
    deployment = _deployment(max_positions=10, max_deployment_positions=2)
    sibling = make_live_deployment(
        id=uuid4(), account_id=ACCOUNT, symbols=["MSFT"], timeframe="1h"
    )
    _siblings(monkeypatch, [deployment, sibling])
    _entry_ids(monkeypatch, ["entry-signal-1"])
    _unfilled_entry_refs(
        monkeypatch,
        {
            # Production shape: the ledger names one resting order twice - the
            # signal id (the broker's client order id) and the broker order id
            # the placement persisted - and the adapter lists both.
            str(deployment.id): [
                ("pend-own-1-signal", "pend-own-1-broker"),
                ("pend-own-2-signal", "pend-own-2-broker"),
            ],
            str(sibling.id): [
                ("pend-sibling-signal", "pend-sibling-broker"),
            ],
        },
    )
    adapter = _Adapter(
        positions=_positions(1.0, 1.0, 1.0),
        account_type_value="hedged",
        resolution=OwnedPositionsResolution(
            owned_position_ids=(),
            unresolved=(),
            foreign_position_ids=(100, 101, 102),
        ),
        working={
            "pend-own-1-signal",
            "pend-own-1-broker",
            "pend-own-2-signal",
            "pend-own-2-broker",
            "pend-sibling-signal",
            "pend-sibling-broker",
        },
    )

    with pytest.raises(daemon.PositionLimitError) as excinfo:
        _prepare(adapter, deployment)

    assert excinfo.value.scope == "deployment"
    # 0 owned + 0 unresolved + 2 own working pendings - one slot PER ORDER,
    # not per ref, though the ledger names each one twice.
    assert excinfo.value.count == 2
    assert excinfo.value.limit == 2
    assert adapter.submitted == []


def test_one_own_working_pending_entry_charges_one_deployment_slot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The sibling's resting pendings stay out of the deployment count on
    the same ledger shape as above - so this is also what proves one own
    pending charged ONE slot of ``max_deployment_positions: 2`` and the next
    entry still fits (charging two would have refused it)."""
    deployment = _deployment(max_positions=10, max_deployment_positions=2)
    sibling = make_live_deployment(
        id=uuid4(), account_id=ACCOUNT, symbols=["MSFT"], timeframe="1h"
    )
    _siblings(monkeypatch, [deployment, sibling])
    _entry_ids(monkeypatch, ["entry-signal-1"])
    _unfilled_entry_refs(
        monkeypatch,
        {
            str(deployment.id): [("pend-own-signal", "pend-own-broker")],
            str(sibling.id): [("pend-sibling-signal", "pend-sibling-broker")],
        },
    )
    adapter = _Adapter(
        positions=_positions(1.0, 1.0, 1.0),
        account_type_value="hedged",
        resolution=OwnedPositionsResolution(
            owned_position_ids=(),
            unresolved=(),
            foreign_position_ids=(100, 101, 102),
        ),
        working={"pend-own-signal", "pend-own-broker"},
    )

    _, qty = _prepare(adapter, deployment)

    assert qty > 0


class _FillDuringResolveAdapter(_Adapter):
    """The pending's stop triggers while the position book is read (#562).

    ``resolve_owned_positions`` answers with a resolution built from the
    pre-fill snapshot and lands the fill on the way out: a position appears
    and the order leaves the working book. A pending read that runs AFTER
    this therefore counts the order zero times while a real position sits at
    the broker - the direction the caps must never take."""

    async def resolve_owned_positions(self, owned_entry_signal_ids):
        self.resolve_calls.append(
            {str(signal_id) for signal_id in owned_entry_signal_ids}
        )
        resolution = self.resolution
        self.positions = _positions(1.0)
        self.working = set()
        return resolution


def _attributed_pending_setup(
    monkeypatch: pytest.MonkeyPatch, deployment_cap: int = 1
) -> tuple[LiveDeploymentConfig, _FillDuringResolveAdapter]:
    """One resting own pending on a hedged shared book, ready to be counted.

    Returns the deployment the ledger rows were written for, so a caller that
    counts a different row counts another deployment's pendings as foreign.
    ``deployment_cap`` is the per-deployment cap the pending is charged to; the
    default of 1 refuses the entry, which is what the fill-order tests need."""
    deployment = _deployment(max_positions=10, max_deployment_positions=deployment_cap)
    sibling = make_live_deployment(
        id=uuid4(), account_id=ACCOUNT, symbols=["MSFT"], timeframe="1h"
    )
    _siblings(monkeypatch, [deployment, sibling])
    _entry_ids(monkeypatch, ["entry-signal-1"])
    _unfilled_entry_refs(
        monkeypatch,
        {
            str(deployment.id): [("pend-own-signal", "pend-own-broker")],
            str(sibling.id): [],
        },
    )
    adapter = _FillDuringResolveAdapter(
        positions=_positions(1.0, 1.0, 1.0),
        account_type_value="hedged",
        resolution=OwnedPositionsResolution(
            owned_position_ids=(),
            unresolved=(),
            foreign_position_ids=(100, 101, 102),
        ),
        working={"pend-own-signal", "pend-own-broker"},
    )
    return deployment, adapter


def test_own_pending_filling_during_attribution_still_counts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#562 fix round: on the attributed path this deployment's own working
    pendings are read BEFORE ``resolve_owned_positions`` reads the position
    book - the same fill-between-reads rule as the account count. A pending
    whose stop triggers inside that read must count: read position-first,
    the snapshot predates the fill and the working read no longer sees the
    order, so the deployment cap counted 0 while a real position existed."""
    deployment, adapter = _attributed_pending_setup(monkeypatch)

    with pytest.raises(daemon.PositionLimitError) as excinfo:
        _prepare(adapter, deployment)

    assert excinfo.value.scope == "deployment"
    assert excinfo.value.count >= 1
    assert adapter.submitted == []


def test_the_pending_read_is_fresh_for_every_entry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#562: the shared account read is per ENTRY, never reused.

    Two entries on one adapter must each pay their own
    ``working_order_ids()`` read: a cached list would keep charging a pending
    that already filled (hiding the position that replaced it) or miss one
    that started resting after the first entry was gated. Both numbers below
    are the truth after the fill - four positions, no resting pending."""
    deployment = _deployment(max_positions=10, max_deployment_positions=5)
    sibling = make_live_deployment(
        id=uuid4(), account_id=ACCOUNT, symbols=["MSFT"], timeframe="1h"
    )
    _siblings(monkeypatch, [deployment, sibling])
    _entry_ids(monkeypatch, ["entry-signal-1"])
    _unfilled_entry_refs(
        monkeypatch,
        {
            str(deployment.id): [("pend-signal", "pend-broker")],
            str(sibling.id): [],
        },
    )
    adapter = _Adapter(
        positions=_positions(1.0, 1.0, 1.0),
        account_type_value="hedged",
        resolution=OwnedPositionsResolution(
            owned_position_ids=(),
            unresolved=(),
            foreign_position_ids=(100, 101, 102),
        ),
        working={"pend-signal", "pend-broker"},
    )

    first, _first_qty = _prepare(adapter, deployment)
    # Three positions plus the one working pending.
    assert first.metadata["current_positions"] == 4
    assert adapter.working_reads == 1

    # The pending fills between the two entries.
    adapter.working = set()
    adapter.positions = _positions(1.0, 1.0, 1.0, 1.0)

    second, _second_qty = _prepare(adapter, deployment)
    assert second.metadata["current_positions"] == 4
    assert adapter.working_reads == 2


def test_the_deployment_pending_read_precedes_attribution(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#562 fix round, the direct call: ``_deployment_open_positions_count``
    reads its OWN working pendings before ``resolve_owned_positions``.

    The entry gate hands the account-wide read's own-deployment slice down,
    so the gate test above cannot prove this function's own read order - a
    direct call, with no slice supplied, is the only path that exercises it.
    ``own_pending_entries`` defaults to ``None`` there, exactly like a caller
    that has nothing to share."""
    deployment, adapter = _attributed_pending_setup(monkeypatch)

    async def _count() -> tuple[int | None, str]:
        # Production callers hold the account order-placement lock around
        # attribution; so does the helper here, for the same reason.
        async with account_order_placement(ACCOUNT):
            return await daemon._deployment_open_positions_count(
                adapter, deployment, account_positions_count=3
            )

    count, basis = asyncio.run(_count())

    assert count == 1
    assert basis == daemon.ATTRIBUTED_BASIS
    # The fill landed inside the attribution read, so the position book this
    # count measured is not the snapshot the resolution answered from - which
    # is exactly why the pending read cannot come second.
    assert adapter.positions == _positions(1.0)


def test_one_working_order_read_per_attributed_entry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#562 fix round: the account pending read is SHARED with the deployment
    count, so an entry on the attributed path spends one
    ``working_order_ids()`` round-trip, not two - both inside the account's
    order-placement lock and the attribution timeout."""
    # A cap of 2 lets the entry through, so the whole gated path (gate, caps,
    # submit) runs and the count is the one a real entry pays.
    deployment, adapter = _attributed_pending_setup(monkeypatch, deployment_cap=2)

    prepared, qty = _prepare(adapter, deployment)

    assert prepared is not None
    assert qty > 0
    assert adapter.working_reads == 1


def test_a_partially_filled_pending_occupies_two_slots(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#562 pin: a pending entry that PARTIALLY filled occupies two slots
    until the remainder resolves - the filled part is a broker position AND
    the unfilled remainder is still a working order. Count == 2 is the
    documented, fail-closed over-count; a later "fix" must not swing it to
    0."""
    deployment = _deployment(max_positions=10)
    _siblings(monkeypatch, [deployment])
    _unfilled_entry_refs(
        monkeypatch,
        {str(deployment.id): [("pend-part-signal", "pend-part-broker")]},
    )
    adapter = _Adapter(
        positions=_positions(1.0),
        working={"pend-part-signal", "pend-part-broker"},
    )

    count, _exposure = asyncio.run(
        daemon._broker_exposure_estimate(adapter, deployment)
    )

    assert count == 2


@dataclass
class _LockProbeAdapter(_Adapter):
    """Records whether the account order-placement lock was held."""

    lock_held: list[bool] = field(default_factory=list)

    async def resolve_owned_positions(
        self, owned_entry_signal_ids: Any
    ) -> OwnedPositionsResolution:
        self.lock_held.append(account_order_lock(ACCOUNT).locked())
        return await super().resolve_owned_positions(owned_entry_signal_ids)


def test_attribution_without_the_order_placement_lock_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The lock requirement is executable, not prose.

    ``resolve_owned_positions`` rewrites the adapter's position maps, and a
    concurrent exit resolver or STOPPED sweep could pin a close to a position
    id from a half-rewritten map. A caller that skips the account's
    order-placement section is refused loudly here, before any map is touched,
    instead of racing in production."""
    deployment = _deployment(max_positions=10, max_deployment_positions=2)
    adapter = _LockProbeAdapter(
        positions=_positions(1.0),
        account_type_value="hedged",
        resolution=OwnedPositionsResolution(
            owned_position_ids=(100,), unresolved=()
        ),
    )
    _siblings(monkeypatch, [deployment, _other_deployment()])
    _entry_ids(monkeypatch, ["entry-signal-1"])

    unlocked = daemon.prepare_order_with_risk(
        adapter, deployment, _signal(deployment)
    )
    with pytest.raises(daemon.DeploymentAttributionError, match="without the account"):
        asyncio.run(unlocked)

    assert adapter.lock_held == []


def test_attribution_refuses_while_a_sibling_holds_the_lock(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The guard is owner-aware, not merely ``locked()``.

    A caller that forgot the account's order-placement section while a
    sibling's is running would satisfy a ``Lock.locked()`` check and read the
    adapter's position maps outside the serialised section. Holding the lock is
    not enough: THIS task has to hold it."""
    deployment = _deployment(max_positions=10, max_deployment_positions=2)
    adapter = _LockProbeAdapter(
        positions=_positions(1.0),
        account_type_value="hedged",
        resolution=OwnedPositionsResolution(
            owned_position_ids=(100,), unresolved=()
        ),
    )
    _siblings(monkeypatch, [deployment, _other_deployment()])
    _entry_ids(monkeypatch, ["entry-signal-1"])

    async def _run_beside_a_sibling_section() -> None:
        # An Event, not a sleep: the holder signals once the lock is actually
        # held, so the test never depends on how quickly the loop schedules it.
        held = asyncio.Event()

        async def _hold() -> None:
            async with account_order_placement(ACCOUNT):
                held.set()
                await asyncio.sleep(0.05)

        holder = asyncio.create_task(_hold())
        await held.wait()
        assert account_order_lock(ACCOUNT).locked()
        # The lock-free caller, exactly the shape a new call site would have.
        bystander_entry = daemon.prepare_order_with_risk(
            adapter, deployment, _signal(deployment)
        )
        with pytest.raises(
            daemon.DeploymentAttributionError, match="without the account"
        ):
            await bystander_entry
        await holder

    asyncio.run(_run_beside_a_sibling_section())

    assert adapter.lock_held == []


def test_a_lock_released_outside_the_section_records_no_owner() -> None:
    """The owner map stays an accurate record of who holds the lock.

    A stale entry is worse than a missing one: it would let an unlocked caller
    satisfy ``account_lock_held_by_current_task``. Taking and releasing the raw
    ``asyncio.Lock`` - the shape of a release path that bypassed
    ``account_order_placement`` - records no owner at all, so the precondition
    cannot be satisfied by it."""
    async def _take_and_release_raw() -> None:
        lock = account_order_lock(ACCOUNT)
        assert not account_lock_held_by_current_task(ACCOUNT)
        await lock.acquire()
        # Held, but by nobody we recorded - so the precondition still refuses.
        assert lock.locked() is True
        assert account_lock_held_by_current_task(ACCOUNT) is False
        lock.release()
        assert lock.locked() is False
        assert account_lock_held_by_current_task(ACCOUNT) is False

    asyncio.run(_take_and_release_raw())


def test_omitted_deployment_count_cannot_guess_the_cap() -> None:
    """A caller that measured the account but not this deployment's share.

    Neither answer to that omission is safe: substituting the account count is
    right on a netted book and wrong on a shared hedged one (where it charges
    siblings' and manual positions to this deployment and refuses its entries
    while it holds none of its own), and skipping the check leaves a configured
    cap silently unenforced. So the omission is refused, loudly, instead of
    being resolved into one of the two wrong answers."""
    deployment = _deployment(max_positions=5, max_deployment_positions=2)

    signal = _signal(deployment)
    with pytest.raises(ValueError, match="deployment_positions is required"):
        daemon.size_live_signal_for_submission(
            signal,
            deployment,
            account_balance=100_000.0,
            current_positions=2,
        )

    # A deployment cap at or above the account cap never needs the count: the
    # two caps are the same number, so the account count already measures both.
    equal_caps = _deployment(max_positions=2, max_deployment_positions=2)
    loose = daemon.size_live_signal_for_submission(
        _signal(equal_caps),
        equal_caps,
        account_balance=100_000.0,
        current_positions=1,
    )
    assert loose.metadata["qty"] > 0

    # ... and neither does an account count that is not supplied at all.
    unmeasured = daemon.size_live_signal_for_submission(
        _signal(equal_caps), equal_caps, account_balance=100_000.0
    )
    assert unmeasured.metadata["qty"] > 0

    # The guard is two-directional: half of the pair is not enough either way,
    # because it would leave the other cap unchecked while looking complete.
    signal = _signal(equal_caps)
    with pytest.raises(ValueError, match="current_positions is required"):
        daemon.size_live_signal_for_submission(
            signal,
            equal_caps,
            account_balance=100_000.0,
            deployment_positions=1,
        )


def test_slow_attribution_refuses_rather_than_stretching_the_lock(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Attribution costs one broker round-trip per open position.

    It runs inside the account's order-placement section, so a large hedged
    book must not stretch that section: the bound the other broker reads use
    applies here too, and a timeout is a fail-closed refusal that carries the
    documented alert - not a lock held long enough to refuse this account's
    exits."""
    deployment = _deployment(max_positions=10, max_deployment_positions=3)
    adapter = _shared_hedged(monkeypatch, deployment, owned=(100,))
    adapter.resolve_error = None

    async def _slow(_ids: Any) -> OwnedPositionsResolution:
        await asyncio.sleep(5.0)
        return OwnedPositionsResolution(
            owned_position_ids=(100,), unresolved=()
        )

    monkeypatch.setattr(adapter, "resolve_owned_positions", _slow)
    monkeypatch.setattr(daemon, "ATTRIBUTION_FETCH_TIMEOUT_SECONDS", 0.05)

    slow_entry = _prepare_async(adapter, deployment)
    with caplog.at_level(logging.WARNING):
        with pytest.raises(daemon.DeploymentAttributionError, match="exceeded"):
            asyncio.run(slow_entry)

    alerts = [
        getattr(record, "data", {}).get("alert")
        for record in caplog.records
    ]
    assert "deployment_position_attribution_unreadable" in alerts


def test_deployment_cap_above_the_account_cap_is_named_at_write_time(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A configured deployment cap the account cap already bounds is named.

    The resolver cannot say so - it runs per entry, where a warning would be
    noise - so the deployment-write validators do, and an operator who set
    ``max_deployment_positions: 10`` beside ``max_positions: 5`` learns at
    configuration time that they have one cap, not two."""
    from risk.live import warn_when_deployment_cap_resolves_to_the_account_cap

    with caplog.at_level(logging.WARNING):
        warn_when_deployment_cap_resolves_to_the_account_cap(
            {"max_positions": 5, "max_deployment_positions": 10}
        )
        warn_when_deployment_cap_resolves_to_the_account_cap({"max_positions": 5})
        warn_when_deployment_cap_resolves_to_the_account_cap(
            {"max_positions": 5, "max_deployment_positions": 2}
        )

    warnings = [
        record
        for record in caplog.records
        if "resolves to the account cap" in record.getMessage()
    ]
    assert len(warnings) == 1
    assert "max_deployment_positions=10" in warnings[0].getMessage()


def test_clamped_cap_warning_survives_a_string_valued_setting(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The write-time warning compares the COERCED cap.

    ``coerce_setting_int`` accepts ``"10"``, so a raw ``str`` reaches this
    comparison; ``str >= int`` is a TypeError, which the daemon load path
    reports as an internal validation error and quarantines over - pointing an
    operator at a code bug instead of the setting they wrote."""
    from risk.live import warn_when_deployment_cap_resolves_to_the_account_cap

    with caplog.at_level(logging.WARNING):
        warn_when_deployment_cap_resolves_to_the_account_cap(
            {"max_positions": 5, "max_deployment_positions": "10"}
        )

    assert any(
        "resolves to the account cap" in record.getMessage()
        for record in caplog.records
    )


def test_unmeasurable_account_count_is_named_when_a_cap_is_configured(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """An unknown account count skips both caps; a configured deployment cap
    that cannot be measured is named rather than skipped in silence."""
    deployment = _deployment(max_positions=5, max_deployment_positions=2)
    adapter = _Adapter(positions=[])

    with caplog.at_level(logging.WARNING):
        count, basis = asyncio.run(
            daemon._deployment_open_positions_count(
                adapter, deployment, account_positions_count=None
            )
        )

    assert (count, basis) == (None, daemon.UNKNOWN_BASIS)
    assert any(
        "neither position cap can be measured" in record.getMessage()
        for record in caplog.records
    )


def test_deployment_scope_refusal_needs_the_basis_that_measured_it() -> None:
    """The narrowing: a count without its measuring rule cannot be worded.

    ``basis`` is the only operator-facing statement of which rule produced the
    number, so a caller that supplies a count which binds the deployment cap
    but omits the rule is refused rather than worded by default - describing
    an account count as "attributable to this deployment" would send the
    operator hunting positions the deployment does not own."""
    deployment = _deployment(max_positions=5, max_deployment_positions=2)
    signal = _signal(deployment)

    with pytest.raises(
        ValueError, match="deployment_positions_basis is required"
    ):
        daemon.size_live_signal_for_submission(
            signal,
            deployment,
            account_balance=100_000.0,
            current_positions=2,
            deployment_positions=2,
        )

    # Supplying the rule words the refusal with it, and nothing else changes.
    with pytest.raises(daemon.PositionLimitError) as excinfo:
        daemon.size_live_signal_for_submission(
            signal,
            deployment,
            account_balance=100_000.0,
            current_positions=2,
            deployment_positions=2,
            deployment_positions_basis=daemon.ACCOUNT_COUNT_BASIS,
        )
    assert excinfo.value.scope == "deployment"
    assert "cannot be split per deployment" in str(excinfo.value)


def test_attribution_accounts_for_every_open_position(
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Every open position is classified exactly once.

    ``owned + unresolved + foreign`` is the account count the caps are both
    measured against, so a position can neither be double-counted nor vanish:
    a silent gap here would widen the difference between this deployment's cap
    and its real count of open positions. The count CHARGED to the deployment
    cap is ``owned + unresolved`` - unresolved fails closed, foreign stays
    out."""
    deployment = _deployment(max_positions=10, max_deployment_positions=3)
    adapter = _shared_hedged(
        monkeypatch,
        deployment,
        owned=(100,),
        foreign=(101,),
        unresolved=("position-id:102:no-opening-order",),
    )

    with caplog.at_level(logging.WARNING):
        _prepare(adapter, deployment)

    attribution_logs = [
        getattr(record, "data", {})
        for record in caplog.records
        if "Per-deployment position attribution" in record.getMessage()
    ]
    assert len(attribution_logs) == 1
    logged = attribution_logs[0]
    assert (
        logged["owned_positions"]
        + logged["unresolved_positions"]
        + logged["foreign_positions"]
        == logged["account_positions"]
        == 3
    )
    assert logged["deployment_positions"] == 2

def test_attribution_runs_under_the_account_order_placement_lock(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``resolve_owned_positions`` rewrites the adapter's position maps and its
    contract requires the caller to hold the account order-placement lock.

    The entry path inherits the lock from ``submit_order_with_risk`` / the
    leased submission rather than taking it at the call site (the lock is a
    plain non-reentrant ``asyncio.Lock`` the callers already hold), so the
    invariant is pinned here instead of living in prose only."""
    deployment = _deployment(max_positions=10, max_deployment_positions=2)
    adapter = _LockProbeAdapter(
        positions=_positions(1.0),
        account_type_value="hedged",
        resolution=OwnedPositionsResolution(
            owned_position_ids=(100,), unresolved=()
        ),
    )
    _siblings(monkeypatch, [deployment, _other_deployment()])
    _entry_ids(monkeypatch, ["entry-signal-1"])

    asyncio.run(daemon.submit_order_with_risk(adapter, deployment, _signal(deployment)))

    assert adapter.lock_held == [True]
    assert len(adapter.submitted) == 1


def test_deployment_cap_below_owned_count_refuses(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    deployment = _deployment(max_positions=10, max_deployment_positions=1)
    adapter = _shared_hedged(monkeypatch, deployment, owned=(100, 101))

    with pytest.raises(daemon.PositionLimitError) as excinfo:
        _prepare(adapter, deployment)

    assert excinfo.value.scope == "deployment"
    assert excinfo.value.count == 2


def test_deployment_cap_refusal_names_the_counting_rule() -> None:
    """On a book that cannot be split per deployment the deployment count IS
    the account count, and the refusal must say so.

    Describing a sibling's or a manual position as "attributable to this
    deployment" sends an operator hunting for positions the deployment does
    not own - and a cap that looks full on foreign positions is exactly the
    refusal an operator is most likely to "fix" by disabling the cap."""
    deployment = _deployment(max_positions=5, max_deployment_positions=2)
    adapter = _Adapter(positions=_positions(1.0, 1.0, 1.0))

    with pytest.raises(daemon.PositionLimitError) as excinfo:
        _prepare(adapter, deployment)

    assert excinfo.value.scope == "deployment"
    assert excinfo.value.basis == daemon.ACCOUNT_COUNT_BASIS
    assert "cannot be split per deployment" in str(excinfo.value)
    assert "attributable to this deployment" not in str(excinfo.value)


def test_attributed_deployment_cap_refusal_names_the_counting_rule(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The other half of the wording: once attribution actually ran, the count
    IS this deployment's, and the refusal says so."""
    deployment = _deployment(max_positions=10, max_deployment_positions=1)
    adapter = _shared_hedged(monkeypatch, deployment, owned=(100,))

    with pytest.raises(daemon.PositionLimitError) as excinfo:
        _prepare(adapter, deployment)

    assert excinfo.value.scope == "deployment"
    assert excinfo.value.basis == daemon.ATTRIBUTED_BASIS
    assert "attributable to this deployment" in str(excinfo.value)


def test_zero_quantity_row_may_overcount_the_deployment_cap_safely(
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The deployment count is the RAW attributed count, never clamped to the
    account count.

    ``resolve_owned_positions`` classifies every OPEN row while
    ``_count_open_broker_positions`` skips a row that states no usable
    quantity, so a closed-but-still-OPEN row can be counted as this
    deployment's even though the account count gives it no budget - and a
    broker fill landing between the two reads can do the same. That
    over-count only ever over-refuses, which is the fail-closed direction,
    and the split is WARNING-logged so the number is never silent."""
    deployment = _deployment(max_positions=10, max_deployment_positions=1)
    adapter = _shared_hedged(monkeypatch, deployment, owned=(100, 101))
    adapter.positions = [
        {"symbol": "SYM0", "qty": 0.0, "position_id": 100},
        {"symbol": "SYM1", "qty": 1.0, "position_id": 101},
    ]

    with caplog.at_level(logging.WARNING):
        with pytest.raises(daemon.PositionLimitError) as excinfo:
            _prepare(adapter, deployment)

    assert excinfo.value.scope == "deployment"
    assert excinfo.value.count == 2
    assert excinfo.value.limit == 1
    assert any(
        "more owned positions" in record.getMessage()
        for record in caplog.records
    )


# ── attribution that cannot be read refuses the entry ────────────────────────


def test_shared_hedged_account_without_attribution_refuses(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A proven-hedged shared account whose adapter cannot attribute
    positions fails closed: the deployment cap is unreadable, so the entry
    is refused rather than sized on a guess."""
    deployment = _deployment(max_positions=10, max_deployment_positions=1)
    sibling = make_live_deployment(
        id=uuid4(), account_id=ACCOUNT, symbols=["MSFT"], timeframe="1h"
    )
    _siblings(monkeypatch, [deployment, sibling])
    adapter = _UnattributingAdapter(
        positions=_positions(1.0), account_type_value="hedged"
    )

    with pytest.raises(daemon.DeploymentAttributionError) as excinfo:
        _prepare(adapter, deployment)

    # The explicit capability probe, not the adapter's own NotImplementedError
    # re-worded by the generic handler: an operator has to be able to tell
    # "this broker cannot attribute" from "the attribution read failed".
    assert "cannot attribute positions to entry signals" in str(excinfo.value)
    assert type(adapter).__name__ in str(excinfo.value)
    assert adapter.submitted == []


def test_attribution_read_failure_refuses_the_entry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    deployment = _deployment(max_positions=10, max_deployment_positions=1)
    adapter = _shared_hedged(monkeypatch, deployment)
    adapter.resolve_error = RuntimeError("order list unavailable")

    with pytest.raises(daemon.DeploymentAttributionError):
        _prepare(adapter, deployment)

    assert adapter.submitted == []


# ── defaults keep today's behaviour bit-for-bit ──────────────────────────────


def test_unset_deployment_cap_never_triggers_attribution(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With no ``max_deployment_positions`` the deployment cap equals the
    account cap and can never bind first: no attribution machinery runs."""
    deployment = _deployment(max_positions=5)
    adapter = _shared_hedged(monkeypatch, deployment, owned=(100,))

    _, qty = _prepare(adapter, deployment)

    assert adapter.resolve_calls == []
    assert qty > 0


def test_deployment_cap_equal_to_account_cap_never_triggers_attribution(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    deployment = _deployment(max_positions=5, max_deployment_positions=5)
    adapter = _shared_hedged(monkeypatch, deployment, owned=(100,))

    _, qty = _prepare(adapter, deployment)

    assert adapter.resolve_calls == []
    assert qty > 0


def test_deployment_cap_above_account_cap_never_triggers_attribution(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    deployment = _deployment(max_positions=5, max_deployment_positions=9)
    adapter = _shared_hedged(monkeypatch, deployment, owned=(100,))

    _, qty = _prepare(adapter, deployment)

    assert adapter.resolve_calls == []
    assert qty > 0


# ── settings validation ───────────────────────────────────────────────────────


@pytest.mark.parametrize("bad", [0, -1, 2.5, "abc", True])
@pytest.mark.parametrize("key", ["max_positions", "max_deployment_positions"])
def test_invalid_position_cap_is_refused(bad: Any, key: str) -> None:
    """Both keys are positive integers: ``0`` on either one would silently
    disable every live entry (or the deployment cap) instead of refusing it."""
    from risk.live import deployment_position_limits

    with pytest.raises(ValueError, match=key):
        deployment_position_limits({key: bad})


def test_deployment_cap_defaults_to_the_account_cap() -> None:
    from risk.config import RiskConfig
    from risk.live import deployment_position_limits

    account_cap, deployment_cap = deployment_position_limits({"max_positions": 7})
    assert (account_cap, deployment_cap) == (7, 7)

    account_cap, deployment_cap = deployment_position_limits(
        {"max_positions": 7, "max_deployment_positions": 3}
    )
    assert (account_cap, deployment_cap) == (7, 3)

    # No settings at all: the account cap is the RiskConfig default, not a
    # literal copied into the resolver.
    account_cap, deployment_cap = deployment_position_limits({})
    assert account_cap == RiskConfig().max_positions
    assert deployment_cap == RiskConfig().max_positions


@pytest.mark.parametrize(
    "settings",
    [
        {},
        {"max_positions": 7},
        {"max_positions": 7, "max_deployment_positions": 3},
        {"max_positions": "9"},
        {"max_risk_per_trade": 0.02},
    ],
)
def test_account_cap_matches_the_risk_config_it_backstops(
    settings: dict[str, Any],
) -> None:
    """The account cap this resolver reads is the one the risk engine reads.

    ``RiskConfig.from_settings`` is the documented single place live risk
    settings resolve, so an alias, clamp or env override added there must not
    leave the cap check on a different value - that drift would silently relax
    the account cap while the engine backstop still enforced the configured one.
    """
    from risk.config import RiskConfig
    from risk.live import deployment_position_limits

    account, _deployment_cap = deployment_position_limits(settings)
    assert account == RiskConfig.from_settings(settings).max_positions


# ── the cap's single enforcement site ────────────────────────────────────────


def _dotted_call_name(node: ast.Call) -> str:
    """``a.b.c(...)`` as ``a.b.c``, or the trailing call on any other expression."""
    parts: list[str] = []
    current: ast.AST = node.func
    while isinstance(current, ast.Attribute):
        parts.append(current.attr)
        current = current.value
    if isinstance(current, ast.Name):
        parts.append(current.id)
    parts.reverse()
    return ".".join(parts)


def _live_engine_calls() -> list[tuple[str, int]]:
    """Every ``calculate_position_size`` call under ``live_runner/``.

    The risk engine is reachable from the runner and the backtest engines too;
    those are out of scope because no live order can be sized through them.
    """
    root = Path(__file__).resolve().parents[2] / "live_runner"
    found: list[tuple[str, int]] = []
    for path in sorted(root.rglob("*.py")):
        found.extend(
            (path.name, node.lineno)
            for node in ast.walk(ast.parse(path.read_text()))
            if isinstance(node, ast.Call)
            and _dotted_call_name(node).endswith("calculate_position_size")
        )
    return found


def test_the_deployment_cap_has_one_enforcement_site() -> None:
    """``_check_position_caps`` is the only place the new cap can be enforced.

    ``max_positions`` has a second line of defence: the engine's own
    ``position_limit`` check refuses a zero-size order for a caller that
    bypasses the live sizing chokepoint, and
    ``test_account_cap_matches_the_risk_config_it_backstops`` pins the parity.
    ``max_deployment_positions`` has no engine equivalent, so a second live
    entry path - a fill-reverse, a viewer-placed order, another chokepoint -
    that sized through ``RiskEngine.calculate_position_size`` directly would
    enforce the account cap and silently skip this one, with no log and no
    status naming the skipped rule.

    This scan fails the moment that shape appears: exactly one live call site
    for the engine, inside ``size_live_signal_for_submission``, with the cap
    check ahead of it. A path that legitimately needs to size an order has to
    route through that function, which is what keeps the cap unconditional
    rather than remembered at each site.
    """
    engine_calls = _live_engine_calls()
    assert engine_calls, (
        "no live path sizes an order any more, so the caps are unchecked"
    )

    daemon_source = Path(__file__).resolve().parents[2] / "live_runner" / "daemon.py"
    module = ast.parse(daemon_source.read_text())
    sizing_function = None
    for node in ast.walk(module):
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            if node.name == "size_live_signal_for_submission":
                assert sizing_function is None, "the chokepoint is defined twice"
                sizing_function = node
    assert sizing_function is not None, "size_live_signal_for_submission is gone"

    engine_lines = [
        node.lineno
        for node in ast.walk(sizing_function)
        if isinstance(node, ast.Call)
        and _dotted_call_name(node).endswith("calculate_position_size")
    ]
    assert engine_lines == [line for _, line in engine_calls], (
        "a live path sizes an order outside size_live_signal_for_submission, "
        "so max_deployment_positions is unchecked there: "
        f"{engine_calls} against {engine_lines}"
    )

    cap_lines = [
        node.lineno
        for node in ast.walk(sizing_function)
        if isinstance(node, ast.Call)
        and _dotted_call_name(node).endswith("_check_position_caps")
    ]
    assert len(cap_lines) == 1
    assert cap_lines[0] < engine_lines[0], (
        "the engine sizes the order before the caps are checked, so a cap "
        "refusal cannot stop it"
    )


# ── #610: an adapter that cannot report positions ────────────────────────────


class _NoPositionsAdapter(_Adapter):
    """Keeps the base ``get_positions``: the broker cannot report positions."""

    get_positions = BaseLiveAdapter.get_positions


@pytest.mark.parametrize(
    "settings",
    [
        {"max_positions": 5},
        {"max_deployment_positions": 1},
        {"max_positions": 5, "max_deployment_positions": 1},
    ],
)
def test_entry_refused_when_a_configured_cap_cannot_be_measured(
    settings: dict[str, int], caplog: pytest.LogCaptureFixture
) -> None:
    deployment = _deployment(**settings)
    adapter = _NoPositionsAdapter()

    with caplog.at_level(logging.ERROR):
        with pytest.raises(daemon.UnmeasurablePositionsError) as excinfo:
            asyncio.run(
                daemon.submit_order_with_risk(adapter, deployment, _signal(deployment))
            )

    for key in settings:
        assert key in str(excinfo.value)
    assert adapter.submitted == []
    assert "entry_refused_positions_unmeasurable" in [
        getattr(record, "data", {}).get("alert") for record in caplog.records
    ]


@pytest.mark.parametrize("settings", [{}, {"max_deployment_positions": None}])
def test_entry_without_a_configured_cap_still_needs_no_position_read(
    settings: dict[str, Any],
) -> None:
    """The built-in ``max_positions`` default is not a configured cap."""
    deployment = _deployment(**settings)

    prepared, qty = _prepare(_NoPositionsAdapter(), deployment)

    assert qty > 0
    assert "current_positions" not in prepared.metadata


def test_a_failing_position_read_refuses_the_entry_without_a_configured_cap() -> None:
    """A read that fails is not "cannot report": it never reads as flat."""

    class _BrokenRead(_Adapter):
        async def get_positions(self) -> list[dict[str, Any]]:
            raise NotImplementedError("super()-delegating override")

    with pytest.raises(NotImplementedError):
        _prepare(_BrokenRead(), _deployment())


def test_exit_never_meets_the_unmeasurable_positions_refusal() -> None:
    """Exits branch off before the entry gate. This adapter still cannot exit,
    for the older reason that exit sizing reads the position itself."""
    deployment = _deployment(max_positions=5)
    exit_signal = _signal(deployment).model_copy(
        update={"action": "sell", "metadata": {"signal_intent": "exit", "exit_fraction": 1.0}}
    )

    with pytest.raises(ValueError, match="requires a broker adapter with get_positions"):
        asyncio.run(
            daemon.prepare_order_with_risk(_NoPositionsAdapter(), deployment, exit_signal)
        )
