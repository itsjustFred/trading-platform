"""Live strategy runner for ``internal`` deployments (issue #348).

Evaluates every ACTIVE deployment whose signal source is ``internal`` on newly
closed bars and emits the same signals the native backtest engine would, then
hands them to the daemon's existing risk/submit chokepoint.

Timing contract (native engine parity)
--------------------------------------
The native ``TradeEngine`` evaluates ``generate_signals`` once over the whole
frame, then walks bars in order. On the signal bar it records the bar ``close``
as the order's entry reference and creates a *pending* market order that only
fills on a later bar (``i > order.created_index``) — i.e. the **next bar's
open**. Signal exits fill at the **next bar's open** too
(``BacktestConfig.signal_exit_fill="next_open"`` default; the legacy
``"close"``/``"open"`` opt-ins fill on the signal bar itself).

Live cannot know the next open in advance, so the mapping is:

* **Entries** — evaluated on the just-closed bar T, submitted immediately after
  T closes. The broker fills the market order at (or very near) the open of
  bar T+1, which is exactly the price the engine assumes. ``theoretical_price``
  and sizing geometry use bar T's ``close``, the same reference the engine
  records on the pending order.
* **Exits** — evaluated on the just-closed bar T and submitted immediately;
  the market order fills at approximately the open of bar T+1, matching the
  engine's default ``next_open`` signal-exit fill.

A signal is only actionable while bar T+1 is still forming: the window is
``SUBMIT_GRACE_SECONDS`` (30 s) plus a small feed-lag allowance of
``min(120 s, 10% of the bar)``, measured from the bar's *session-aware*
close — never a full extra bar, so a signal cannot trade an hour late.
Older bars are stale: their entries are skipped rather than traded late.
Exits follow the same freshness rule — a stale exit is skipped because the
broker-side SL/TP legs placed at entry remain the bound on the position;
with an unbounded take-profit policy that means the position is then held
until the fallback stop or the next exit signal.

Catch-up policy: only the newest closed bar is actionable after a restart or
downtime. Bars that closed while the daemon was down are stale by definition
and are never backfilled with orders.

Signal semantics: the same strategy file is loaded through
``live_runner.promotion.strategy_target`` (the file the promotion gate binds),
parameters are ``STRATEGY_META["parameters"]`` defaults merged exactly like
``resolve_strategy_parameters(path, None)``, and the call/normalization is the
native engine's own ``TradeEngine._call_strategy`` /
``_normalize_strategy_output`` / ``_resolve_direction`` / ``_extract_levels`` —
not a reimplementation.

Deployment configuration rules: ``settings["strategy_parameters"]`` and any
``signal_processor`` configuration are refused — the internal path always runs
the strategy file with its ``STRATEGY_META`` defaults and never runs a signal
processor (processors are a Discord-pipeline concept). Bars come from the
adapter's ``get_market_data`` feed (Alpaca IEX for equities, the crypto feed
for pairs). The strategy cache is keyed by deployment id and reloaded when the
resolved file's mtime changes or the process loaded other bytes of it;
helper modules the strategy imports are *not*
reloaded — restart the daemon to pick those up.

Opt-in: an internal deployment is only evaluated when
``settings["internal_runner_enabled"]`` is truthy. Existing ACTIVE internal
deployments therefore stay inert until an operator sets the flag explicitly
(maintainer decision 2026-11-22); there is no way to tell a pre-existing row
from a new one, so the flag gates every internal deployment.

Risk-policy notes (maintainer decision 2026-11-22):

* An entry with **no take-profit level** is emitted with
  ``take_profit_policy=unbounded_exit_on_opposite_signal`` — the strategy's own
  ``exits`` signal is its exit mechanism, matching the backtest.
* An entry with **no stop loss** gets a broker stop at the engine's fallback
  distance (``fallback_stop_pct`` of the entry price — the same fallback the
  engine uses for sizing). Live never runs unprotected.
* A **single take-profit with ``tp_pct``/``fraction < 1``** is refused like a
  multi-level ladder: the live bracket carries one full-size TP.
* Entries per symbol are capped by ``internal_max_open_per_symbol``
  (deployment ``settings``, falling back to a same-named ``STRATEGY_META``
  parameter): default **1 open position per deployment and symbol**. Values
  1..``TRADE_ENGINE_MAX_POSITIONS`` are accepted (#382): each entry signal is
  one position lot with its own persisted fills, its own bracket (stop/TP) at
  the broker, and its own slice of the deployment ledger. A strategy ``exits``
  signal closes **every** open lot of that deployment and symbol — the same
  all-positions close the native engine performs — by emitting one targeted
  exit intent per filled lot when more than one is open, each carrying the
  entry signal it closes (``exit_target_signal_id``). When the cap or the
  ledger cannot be read, entries are disabled for the deployment while exits
  keep flowing (a single untargeted exit intent, sized by the shared
  chokepoint). Open
  positions are counted from the deployment's own persisted ledger —
  filled residuals with named-attribution first and FIFO for the rest, plus
  unfilled entries the broker still lists as working or holds a non-zero
  position for — and the total is
  capped at ``TRADE_ENGINE_MAX_POSITIONS``. A cap above 1 is refused
  (entries disabled) on Alpaca accounts until #417 lands and on cTrader
  accounts that cannot prove they hedge positions, and a strategy
  exit first cancels the deployment's still-working entry orders for the
  symbol.
* **Session-bound symbols** (everything the venue calendar does not resolve
  to 24/7) are only *evaluated* while the venue is open, using
  ``shared.venue_calendar``. Only actionability is session-gated, never the
  indicator input: intraday bars are closed at their nominal close and the
  strategy sees every closed bar the feed serves — including extended-hours
  bars, matching the unfiltered backtest dataset. A bar *produces a signal*
  only when it overlaps a trading interval; daily-and-longer bars are allowed
  and may be held over the market close, their signals becoming actionable at
  the next session open. An intraday bar whose data runs into the session
  close is clipped to it and likewise becomes actionable at the next session
  open; a bar that ends inside the session is actionable once its close plus
  the freshness window has passed.
* Only **ACTIVE** deployments are evaluated — a PAUSED internal deployment
  gets no exits from this runner, unlike PAUSED Discord deployments which
  #311 still lets exit (documented divergence; the Discord path is the
  operator's manual-exit channel).
* A same-bar reversal (exit + new entry on one bar) emits the exit but
  skips the entry: ``open_entries`` still counts the position the exit is
  closing, so the entry waits for the next bar's evaluation — a one-bar
  delay, not a dropped signal (documented divergence).

Submission: intents are handed to the daemon's ``submit_signal`` callback,
which routes them through ``trade_signal_to_live_signal`` and
``_prepare_claim_and_submit_signal`` — the same prepare/claim/submit path as
Discord signals, so sizing, the SL/TP guard, promotion gate, submission lease
and adapter persistence all apply unchanged.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import math
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Collection, Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pandas as pd

from live_runner.account_order_lock import (
    AccountOrderLockTimeoutError,
    account_order_placement,
)
from live_runner.base_adapter import (
    UNBOUNDED_TP_POLICY,
    BaseLiveAdapter,
    adapter_implements,
)
from live_runner.exit_signals import (
    FULL_EXIT,
    SIGNAL_INTENT_EXIT,
    exit_intent_metadata,
    is_exit_order,
)
from live_runner.kill_switch import sweep_pending_entry_cancels
from live_runner.ledger.flag_grace import UnresolvedFlagGrace
from live_runner.ledger.store import (
    LivePendingEntryOrder,
    flag_live_ledger_reconciliation,
    list_live_deployment_open_entry_counts_by_symbol,
    list_live_deployment_open_position_lots,
    list_live_deployment_pending_entry_orders,
    list_live_deployment_unfilled_entry_order_refs,
    list_live_deployment_unfilled_entry_orders,
)
from live_runner.pending_entries import (
    PENDING_ENTRY_BAR_OPEN_KEY,
    PENDING_ENTRY_EXPIRY_BARS_KEY,
    PENDING_ENTRY_EXPIRY_TIME_KEY,
    PENDING_ENTRY_LEVEL_KEY,
    PENDING_ENTRY_MAX_EXPIRY_BARS,
    PENDING_ENTRY_ORDER_TYPE_KEY,
    PENDING_ENTRY_SUPERSEDES_KEY,
    PendingEntrySpec,
    is_pending_entry_signal,
    pending_cancel_targets_by_symbol,
    pending_entry_spec,
    superseded_pending_signal_ids,
)
from live_runner.promotion import (
    STRATEGY_PARAMETERS_KEY,
    deployment_signal_processor_name,
    strategy_target,
)
from live_runner.shutdown import BrokerMutationGate
from live_runner.signal_sources.execution_timing import timeframe_seconds
from live_runner.symbol_class import classify_symbol
from risk.models import TradeSignal
from runner.approval_gate import strategy_source_bytes
from runner.engine_pkg.orders import OrderType
from runner.engine_pkg.trading_engine import TRADE_ENGINE_MAX_POSITIONS, TradeEngine
from runner.engines.base import resolve_strategy_parameters
from runner.run_request import EngineRunRequest, build_backtest_config
from shared import loaded_code, venue_calendar
from shared.alpaca_symbols import crypto_pair_key
from shared.constants import normalize_symbols, normalize_timeframe
from shared.db.core import DATA_DIR
from shared.logging import get_logger
from shared.models import VALID_TIMEFRAMES, LiveDeploymentConfig
from shared.money import is_bool_value
from shared.strategy_registry import load_strategy_module

logger = get_logger("live-runner")

#: How often the loop wakes. I/O only happens when a bar boundary has passed.
INTERNAL_RUNNER_TICK_SECONDS = 15
#: Bars requested per evaluation. Bounds indicator warmup; the adapter caps
#: the request (Alpaca: 1000). A strategy needing deeper history than the feed
#: serves is a documented limitation, not silently truncated further.
INTERNAL_RUNNER_BAR_LIMIT = 1000
#: The lot/position orphan guard observes once per runner tick; an
#: observation gap beyond this bound means the guard could not observe
#: (no open lots, a stalled pass), so the grace episode restarts rather
#: than counting stale passes. The bound is deliberately generous: a
#: ``run_once`` pass can itself take tens of seconds on top of the tick
#: sleep, so a tight multiple of the tick would let slow passes starve
#: the flag entirely (#551). The bound stays within a few multiples of
#: the grace's 60 s ``min_seconds``: any wider and one episode could span
#: a stretch where the mismatch had cleared and returned.
_LOT_MAP_GRACE_MAX_GAP_SECONDS = max(4 * INTERNAL_RUNNER_TICK_SECONDS, 300)
#: Grace past the bar close during which a just-closed signal may still be
#: submitted. Covers feed publication delay and tick scheduling jitter; the
#: entry-deviation gate (#125) still bounds how far the fill may drift. The
#: actionable window is this grace *plus* a small feed-lag allowance — never a
#: full extra bar — so a signal is only live while bar T+1 is forming.
SUBMIT_GRACE_SECONDS = 30.0
SUBMIT_FEED_LAG_BAR_FRACTION = 0.1
SUBMIT_FEED_LAG_CAP_SECONDS = 120.0
#: Opt-in flag (deployment ``settings``): internal deployments are inert
#: until an operator sets it — maintainer decision 2026-11-22 rollout rule.
INTERNAL_RUNNER_ENABLED_KEY = "internal_runner_enabled"
#: Per-symbol open-entry cap (deployment ``settings``, falling back to a
#: same-named ``STRATEGY_META`` parameter). 1..TRADE_ENGINE_MAX_POSITIONS are
#: accepted (#382); anything else fails closed.
MAX_OPEN_PER_SYMBOL_KEY = "internal_max_open_per_symbol"
#: How far ahead the venue calendar is asked to find the next session open.
SESSION_LOOKAHEAD_DAYS = 14
#: Broker position quantities at or below this are treated as flat when
#: deciding whether a symbol is held (dust, not a real position).
_BROKER_POSITION_QTY_EPSILON = 1e-9
#: Sentinel for "the broker stated a quantity we cannot read": any value
#: ``>=`` this counts the position as held, so an unreadable qty can never
#: read as flat and let a duplicate entry through (#601).
_UNREADABLE_BROKER_QTY = float("inf")
#: Consecutive submission failures before a one-time ERROR escalation.
SUBMIT_FAILURE_ESCALATION = 3

#: Outcomes the daemon's submit chokepoint reports back through
#: ``SubmitSignal``. ``submitted`` reached the broker; ``ignored`` was a
#: deliberate no-op (e.g. an exit with nothing to close); ``refused`` was
#: definitively rejected - before the broker saw anything, or by the broker's
#: own correlated refusal, so nothing is in flight; ``unknown`` means the
#: broker may have the order and reconciliation is required. Anything else
#: is treated as a failure.
SUBMIT_OUTCOME_SUBMITTED = "submitted"
SUBMIT_OUTCOME_REFUSED = "refused"
SUBMIT_OUTCOME_IGNORED = "ignored"
SUBMIT_OUTCOME_UNKNOWN = "unknown"
_SUBMIT_OK_OUTCOMES = frozenset(
    {SUBMIT_OUTCOME_SUBMITTED, SUBMIT_OUTCOME_IGNORED}
)
#: Outcomes where an entry may exist at the broker, so this pass's caps must
#: count it even though no clean submission was confirmed.
_SUBMIT_MAY_HAVE_REACHED_BROKER = frozenset(
    {SUBMIT_OUTCOME_SUBMITTED, SUBMIT_OUTCOME_UNKNOWN}
)

#: A pre-submit hook the runner attaches to entry submissions (#527 review,
#: decision c — validate first, then cancel/replace). The daemon invokes it
#: inside the submission critical section, after every validation and halt
#: re-check and immediately before ``adapter.submit_order``: returning
#: ``False`` refuses the order (nothing is cancelled, the broker never sees
#: it) so a refused signal leaves the resting pending it would have
#: superseded untouched — the same order the backtest engine applies.
PreSubmitHook = Callable[[], Awaitable[bool]]

SubmitSignal = Callable[
    [BaseLiveAdapter, LiveDeploymentConfig, TradeSignal, PreSubmitHook | None],
    Awaitable[str],
]


def _signal_retires_resting_pending(
    order: LivePendingEntryOrder, *, new_is_pending: bool, new_action: str
) -> bool:
    """Whether an entry signal supersedes the resting pending ``order`` (#525 parity).

    The live runner's one copy of the supersede side rule (#582/#630; the
    backtest engine's ``_retire_superseded_pending_entries`` is the #525
    parity reference it mirrors): a new *pending* entry
    replaces every resting pending entry for the symbol (same side: replace;
    opposite side: the new direction supersedes), while a market entry
    retires only opposite-side pendings - the engine never lets a MARKET
    order replace a same-side pending. ``new_action`` is the signal's
    ``buy``/``sell`` spelling, the domain ``LivePendingEntryOrder.action``
    carries. The cap subtraction (``_superseded_counted_pendings``), the
    cancel (``_retire_superseded_pending_entries``) and the hook's refusal
    (``_counted_retirable_pendings_missing``) all read it, so a change to the
    rule cannot land in one of them alone.
    """
    if new_is_pending:
        return True
    side = str(new_action or "").strip().lower()
    return str(order.action or "").strip().lower() != side


def _deployment_is_internal_source(deployment: LiveDeploymentConfig) -> bool:
    source_type = str(deployment.signal_source_type or "internal").strip().lower()
    source = str(deployment.signal_source or "internal").strip().lower()
    return source_type == "internal" and source == "internal"


def _deployment_is_active_internal(deployment: LiveDeploymentConfig) -> bool:
    if str(deployment.status or "").strip().upper() != "ACTIVE":
        return False
    return _deployment_is_internal_source(deployment)


def _deployment_symbols(deployment: LiveDeploymentConfig) -> list[str]:
    """Concrete symbols to evaluate; ``*"``/blank entries fail closed."""
    symbols = normalize_symbols(deployment.symbols)
    concrete = [symbol for symbol in symbols if symbol != "*"]
    if len(concrete) != len(symbols):
        raise ValueError(
            f"internal deployment {deployment.id} has a wildcard symbol; "
            "a strategy needs concrete symbols to fetch bars for"
        )
    return concrete


def _adapter_serves_bars(adapter: BaseLiveAdapter, timeframe: str) -> bool:
    if not adapter_implements(adapter, BaseLiveAdapter.get_market_data):
        return False
    if not adapter.supports_market_data_timeframe(timeframe):
        return False
    return True


def _is_crypto_symbol(symbol: str) -> bool:
    try:
        return classify_symbol(symbol) == "crypto"
    except Exception:  # except-kind: money-decision
        # Unclassifiable symbols are treated as session-bound: refusing a
        # daily+ deployment is the fail-closed direction.
        return False


def _internal_runner_opted_in(deployment: LiveDeploymentConfig) -> bool:
    """Explicit per-deployment opt-in (maintainer decision 2026-11-22).

    ``settings["internal_runner_enabled"]`` must be an unmistakable truthy
    value; anything else — absent, false, a typo — leaves the deployment
    inert. There is no creation-time distinction between pre-existing and
    new ACTIVE internal rows, so the flag gates all of them.
    """
    value = (deployment.settings or {}).get(INTERNAL_RUNNER_ENABLED_KEY)
    if isinstance(value, bool):
        return value
    return str(value or "").strip().lower() in {"1", "true", "yes", "on"}


def internal_runner_untradeable_reason(
    deployment: LiveDeploymentConfig,
    *,
    load_target: Callable[[str], Any] = strategy_target,
) -> str | None:
    """Why this deployment can never trade, or ``None`` when the runner covers it.

    The daemon's untradeable-ACTIVE-row alert asks this so the log cannot
    drift from the runner: the answer is built from the runner's own
    predicates — ``_deployment_is_active_internal`` and
    ``_internal_runner_opted_in`` — and the same ``strategy_target``
    resolution the promotion gate binds (a bare strategy slug naming
    ``strategies/<name>/<name>.py``). Only the conditions that make a row
    permanently inert are reported here; what the runner might still refuse
    at evaluation time — an unserved timeframe, a missing adapter, an
    unusable open-position cap — is a per-tick report of the runner itself,
    not an untradeable deployment.
    """
    if not _deployment_is_active_internal(deployment):
        return (
            "signal source 'internal' without signal_source_type 'internal' "
            "is evaluated by no runner"
        )
    if not _internal_runner_opted_in(deployment):
        return (
            "the internal strategy runner is not enabled for this deployment; "
            f"set settings.{INTERNAL_RUNNER_ENABLED_KEY}=true to opt in"
        )
    try:
        load_target(deployment.strategy_name)
    except Exception as exc:  # except-kind: money-decision
        return (
            f"internal strategy '{deployment.strategy_name}' cannot be "
            f"resolved: {exc}"
        )
    return None


def _max_open_per_symbol(
    deployment: LiveDeploymentConfig, bundle: _StrategyBundle
) -> int:
    """Configured per-symbol open-entry cap.

    Deployment ``settings`` win; a same-named ``STRATEGY_META`` parameter is
    the per-strategy fallback. Default 1. Values 1..``TRADE_ENGINE_MAX_POSITIONS``
    are accepted (#382); anything else — including 0, negatives, non-integers
    and values above the engine maximum — fails closed (the caller disables
    entries while exits keep flowing).
    """
    settings = deployment.settings or {}
    if MAX_OPEN_PER_SYMBOL_KEY in settings:
        raw = settings[MAX_OPEN_PER_SYMBOL_KEY]
    else:
        raw = (bundle.engine.config.parameters or {}).get(MAX_OPEN_PER_SYMBOL_KEY, 1)
    try:
        if isinstance(raw, bool):
            raise ValueError("boolean is not a count")
        number = float(raw)
    except (TypeError, ValueError) as exc:
        raise ValueError(
            f"{MAX_OPEN_PER_SYMBOL_KEY}={raw!r} is not an integer"
        ) from exc
    if not number.is_integer():
        raise ValueError(
            f"{MAX_OPEN_PER_SYMBOL_KEY}={raw!r} is not an integer"
        )
    value = int(number)
    if value < 1 or value > TRADE_ENGINE_MAX_POSITIONS:
        raise ValueError(
            f"{MAX_OPEN_PER_SYMBOL_KEY}={value} is outside "
            f"1..{TRADE_ENGINE_MAX_POSITIONS}; the per-symbol open-entry cap "
            "must be a positive integer no larger than the engine maximum"
        )
    return value


async def _multi_lot_cap_refusal(
    adapter: BaseLiveAdapter, cap: int
) -> str | None:
    """Why a per-symbol cap above 1 is refused on this account, or ``None``.

    Maintainer defaults for #382: ``internal_max_open_per_symbol > 1`` is
    refused (entries disabled, exits keep flowing - the same fail-closed
    shape as an unusable cap) on Alpaca accounts until #417 lands, because a
    netted Alpaca book reserves bracket-leg quantity a second lot's exit
    cannot prove; and on cTrader accounts that cannot prove they hedge
    positions (``ProtoOAAccountType`` NETTED or unreadable), because a netted
    cTrader book merges several entries into one position whose per-lot exit
    cannot be sized safely.
    """
    if cap <= 1:
        return None
    source = _adapter_calendar_source(adapter)
    if source == "alpaca":
        return (
            f"{MAX_OPEN_PER_SYMBOL_KEY}={cap} is refused on Alpaca accounts "
            "until #417 lands: a netted book cannot prove a per-lot exit "
            "against bracket-leg quantity reservations. Set the cap to 1 "
            "or wait for #417; entries are disabled, exits still evaluated."
        )
    if source == "ctrader":
        account_type = await _adapter_account_type(adapter)
        if account_type != "hedged":
            return (
                f"{MAX_OPEN_PER_SYMBOL_KEY}={cap} is refused on cTrader "
                f"accounts that are not proven hedging (account type: "
                f"{account_type or 'unreadable'}): a netted book merges "
                "several entries into one position, so a per-lot exit "
                "cannot be sized safely. Set the cap to 1 or move the "
                "deployment to a hedging account; entries are disabled, "
                "exits still evaluated."
            )
    return None


#: Report bucket for chronic per-pass conditions: one report per window.
_CHRONIC_REPORT_BUCKET_SECONDS = 900

#: Bound on the order-placement lock wait of the optional #593 narrowing:
#: it must give way to submissions rather than queue for the full
#: ``ACCOUNT_ORDER_LOCK_TIMEOUT_SECONDS``; a timeout keeps the symbol held.
_DEAD_ENTRY_ATTRIBUTION_LOCK_TIMEOUT_SECONDS = 5.0
#: Back-off after a #593 attribution that left a candidate symbol held or
#: failed: the whole-book read holds the account lock, and what keeps a
#: symbol held (this deployment's own unbooked fill, an unattributable
#: position, a broken order-list read) does not clear within a 15 s tick.
#: Four runner ticks: a sibling's position still frees the entry within a
#: minute once it is proven foreign.
_DEAD_ENTRY_ATTRIBUTION_RETRY_SECONDS = 60.0


#: The #593 back-off clock. Patched in tests instead of ``time.monotonic``,
#: which the event loop (and the lock's bounded wait) also reads.
_monotonic = time.monotonic


def _dead_entry_candidates(
    unfilled: Iterable[Any],
    working: set[str],
    held: set[str],
) -> tuple[frozenset[str], set[str]]:
    """The #593 owned set and candidate symbols from the unfilled entries.

    Owned: EVERY non-working unfilled entry - also one with no broker order
    id (an outcome-unknown submission the broker accepted under
    ``clientOrderId = signal.id``) or a differently spelled symbol: its own
    fill must classify as owned, never as a foreign position that frees a
    candidate. Candidates: held symbols carrying a dead entry with a broker
    order id - the only entries the ledger counts through the held check
    (``list_live_deployment_open_entry_counts_by_symbol``). Symbols compare
    through ``crypto_pair_key`` (a ledger ``BTC/USD`` is the broker's
    ``BTCUSD``, as in that read); candidates keep ``held``'s spelling.
    """
    dead = [order for order in unfilled if not working.intersection(order.refs)]
    dead_keys = {
        crypto_pair_key(order.symbol)
        for order in dead
        if any(ref != order.signal_id for ref in order.refs)
    }
    candidates = {symbol for symbol in held if crypto_pair_key(symbol) in dead_keys}
    return frozenset(order.signal_id for order in dead), candidates


def _symbols_without_proven_foreign(
    held: set[str],
    candidates: set[str],
    positions: Any,
    foreign: frozenset[int],
) -> set[str] | None:
    """``held`` minus the ``candidates`` whose every row is in ``foreign`` (#593).

    ``None`` when the position read is unusable (not a list, a non-dict
    row): the caller keeps ``held``. A row whose ``position_id`` is not an
    int in ``foreign`` (missing, ``bool``, unclassified) keeps its symbol.
    Rows and ``held`` compare through ``crypto_pair_key``.
    """
    if not isinstance(positions, list):
        return None
    proven: set[str] = set()
    unproven: set[str] = set()
    for row in positions:
        if not isinstance(row, dict):
            return None
        symbol = crypto_pair_key(row.get("symbol"))
        position_id = row.get("position_id")
        if (
            isinstance(position_id, int)
            and not isinstance(position_id, bool)
            and position_id in foreign
        ):
            proven.add(symbol)
        else:
            unproven.add(symbol)
    return {
        symbol
        for symbol in held
        if symbol not in candidates
        or crypto_pair_key(symbol) not in proven
        or crypto_pair_key(symbol) in unproven
    }


async def _adapter_account_type(adapter: BaseLiveAdapter) -> str | None:
    """The adapter's proven account type, or ``None`` when it cannot say.

    ``BaseLiveAdapter.account_type`` is the fail-closed probe: the base
    default answers ``None`` and a raising override is unreadable, never
    hedging. Kept as the runner's local name for the tri-state the cap
    refusal message reports (``netted`` vs ``unreadable``).
    """
    try:
        return await adapter.account_type()
    except Exception:  # except-kind: money-decision
        return None


def _deployment_may_hold_positions(deployment: LiveDeploymentConfig) -> bool:
    """Whether the deployment can still have exposure at the broker.

    ACTIVE and PAUSED deployments hold whatever they opened; a STOPPED one
    holds only until its enforcement sweep is stamped done.
    """
    if str(deployment.status or "").strip().upper() == "STOPPED":
        return deployment.stopped_enforced_at is None
    return True


def _account_symbol_coverage(
    deployments: Iterable[LiveDeploymentConfig],
) -> dict[str, dict[str, Any]]:
    """Per account, which deployments may hold positions on each symbol.

    Returns ``{account_id: {"explicit": {SYMBOL: {deployment ids}},
    "wildcard": {deployment ids}}}`` - the sibling set the #422 hedged exit
    pinning and the extended orphan guard reason about. ``"*"`` is tracked
    separately because it covers every symbol on the account.
    """
    coverage: dict[str, dict[str, Any]] = {}
    for deployment in deployments:
        if not _deployment_may_hold_positions(deployment):
            continue
        account_id = str(deployment.account_id or "").strip()
        if not account_id:
            continue
        try:
            symbols = normalize_symbols(deployment.symbols)
        except Exception as exc:  # except-kind: money-decision
            logger.warning(
                "Deployment symbols are unreadable; it cannot be counted as "
                "a sibling for the shared-symbol guard",
                extra={
                    "data": {
                        "deployment_id": str(deployment.id),
                        "account_id": account_id,
                        "error": str(exc),
                    }
                },
            )
            continue
        entry = coverage.setdefault(
            account_id, {"explicit": {}, "wildcard": set()}
        )
        deployment_id = str(deployment.id)
        for symbol in symbols:
            if symbol == "*":
                entry["wildcard"].add(deployment_id)
            else:
                entry["explicit"].setdefault(symbol, set()).add(deployment_id)
    return coverage


def _symbol_shared_with_sibling(
    coverage: Mapping[str, Any] | None, deployment_id: str, symbol: str
) -> bool:
    """Whether another position-holding deployment covers ``symbol``."""
    if not coverage:
        return False
    covering = set(coverage["explicit"].get(str(symbol).strip().upper(), ())) | set(
        coverage["wildcard"]
    )
    covering.discard(deployment_id)
    return bool(covering)


def _adapter_calendar_source(adapter: BaseLiveAdapter) -> str:
    """Broker cache namespace for venue-calendar resolution."""
    name = type(adapter).__name__.lower()
    if "alpaca" in name:
        return "alpaca"
    if "ctrader" in name:
        return "ctrader"
    return ""


def _next_session_open(
    calendar: venue_calendar.VenueCalendar, ts: pd.Timestamp
) -> pd.Timestamp | None:
    """First trading-interval open strictly after ``ts`` (``None`` = none found)."""
    ts = pd.Timestamp(ts)
    for interval in calendar.trading_intervals(
        ts, ts + pd.Timedelta(days=SESSION_LOOKAHEAD_DAYS)
    ):
        if interval.open > ts:
            return interval.open
        if interval.close > ts:
            # ``ts`` sits inside a session; the next open is a later interval.
            continue
    return None


def _effective_bar_close(
    calendar: venue_calendar.VenueCalendar,
    bar_open: pd.Timestamp,
    bar_seconds: int,
) -> tuple[pd.Timestamp, bool] | None:
    """Session-aware ``(close, hits_session_end)`` for one bar.

    ``hits_session_end`` is True when the bar's data runs into the session
    close (or the bar is daily-or-longer, whose close is always a session
    close): its signal then becomes actionable at the *next* session open,
    matching the engine's next-bar-open fill. Returns ``None`` for a bar
    that never overlaps trading time — it produces no signal.
    """
    bar_open = pd.Timestamp(bar_open)
    nominal_close = bar_open + pd.Timedelta(seconds=bar_seconds)
    # A bar counts when it *overlaps* a trading interval, not when it opens
    # inside one: clock-aligned feeds stamp e.g. the 09:00 ET 1h bar, whose
    # 09:30-10:00 ET portion is regular-hours data even though the bar opened
    # pre-market. Requiring ``bar_open`` inside the session dropped exactly
    # those bars (and every 4h bar stamped before the open) from the
    # strategy's input — a backtest-parity bug.
    intervals = calendar.trading_intervals(
        bar_open - pd.Timedelta(days=1), nominal_close + pd.Timedelta(days=1)
    )
    overlapping = [
        interval
        for interval in intervals
        if interval.open < nominal_close and interval.close > bar_open
    ]
    if not overlapping:
        return None
    session_close = overlapping[-1].close
    if bar_seconds >= 86_400:
        # Daily+: the stamped bar spans whole sessions; its effective close
        # is the last session close overlapping the span.
        return session_close, True
    effective_close = min(nominal_close, session_close)
    return effective_close, nominal_close >= session_close


def _has_sizing_only_stop_fields(row: pd.Series) -> bool:
    """True when the signal row carries engine sizing-stop hints.

    The engine uses ``sizing_sl_price``/``sizing_stop``/``sizing_sl``/
    ``stop_distance`` for position sizing only — they must never become a live
    broker stop, and the live path cannot reproduce the engine's sizing math,
    so any entry carrying them is refused.
    """
    for key in ("sizing_sl_price", "sizing_stop", "sizing_sl", "stop_distance"):
        if key in row.index and pd.notna(row.get(key)):
            return True
    return False


def _prepare_frame(frame: pd.DataFrame) -> pd.DataFrame:
    """Mirror ``TradeEngine.run``'s frame normalization exactly."""
    prepared = frame.copy()
    prepared.columns = [str(col).lower() for col in prepared.columns]
    if "timestamp" not in prepared.columns:
        if isinstance(prepared.index, pd.DatetimeIndex):
            prepared = prepared.reset_index().rename(columns={"index": "timestamp"})
        else:
            raise ValueError("market data frame must include a timestamp column")
    prepared["timestamp"] = pd.to_datetime(
        prepared["timestamp"], utc=True, errors="coerce"
    )
    # No sort: the engine consumes bars in feed order, and the feed contract
    # is oldest-to-newest. Reordering here would silently change semantics.
    prepared = prepared.dropna(subset=["timestamp"]).reset_index(drop=True)
    return prepared


def _bar_close_time(open_time: pd.Timestamp, bar_seconds: int) -> pd.Timestamp:
    return open_time + pd.Timedelta(seconds=bar_seconds)


def _iso(moment: pd.Timestamp | datetime) -> str:
    return moment.isoformat()


def _intent_idempotency_key(
    deployment: LiveDeploymentConfig,
    symbol: str,
    timeframe: str,
    bar_close: pd.Timestamp,
    *,
    kind: str,
) -> str:
    """Producer-stable per-bar key for one emitted intent.

    Stamped explicitly (the daemon's ``_mint_signal_idempotency_key`` defers
    to a pre-set key) so an exit and an entry emitted on the same bar can
    never collide, and so the key survives a daemon restart unchanged.
    """
    material = "|".join(
        [
            str(deployment.id),
            symbol.upper(),
            timeframe,
            _iso(bar_close),
            kind,
        ]
    )
    return hashlib.sha256(material.encode("utf-8")).hexdigest()[:32]


@dataclass
class _StrategyBundle:
    """Cached strategy module + the engine helpers that interpret its output."""

    mtime_ns: int
    source_sha256: frozenset[str]
    path: str
    engine: TradeEngine
    generate_signals: Any


@contextlib.asynccontextmanager
async def _mutation_gate_or_admit(
    gate: BrokerMutationGate | None,
) -> AsyncIterator[bool]:
    """The runner's mutation gate, or an always-admitting stand-in without one.

    ``None`` means the runner was built without a shutdown ledger (standalone
    or test construction): broker mutations run ungated, exactly as before.
    With a gate, ``may_mutate`` is the gate's verdict - ``False`` once shutdown
    was requested, so no new broker mutation starts during the drain.
    """
    if gate is None:
        yield True
        return
    async with gate() as may_mutate:
        yield may_mutate


class InternalStrategyRunner:
    """Evaluates ACTIVE internal deployments on newly closed bars."""

    def __init__(
        self,
        *,
        submit_signal: SubmitSignal,
        load_target: Callable[[str], Any] = strategy_target,
        load_module: Callable[..., Any] = load_strategy_module,
        bar_limit: int = INTERNAL_RUNNER_BAR_LIMIT,
        mutation_gate: BrokerMutationGate | None = None,
    ) -> None:
        self._submit_signal = submit_signal
        self._load_target = load_target
        self._load_module = load_module
        self._bar_limit = int(bar_limit)
        self._mutation_gate = mutation_gate
        self._bundles: dict[str, _StrategyBundle] = {}
        # (deployment_id, SYMBOL) -> open time of the newest bar already acted on.
        self._last_bar: dict[tuple[str, str], pd.Timestamp] = {}
        # (deployment_id, SYMBOL) -> consecutive submission failures.
        self._submit_failures: dict[tuple[str, str], int] = {}
        # (broker source, SYMBOL) -> resolved venue calendar (None = unknown).
        self._calendars: dict[tuple[str, str], venue_calendar.VenueCalendar | None] = {}
        # Throttled one-shot logs: (key, category) already reported.
        self._reported: set[tuple[str, str]] = set()
        # #593: per deployment, the account and dead-entry set a resolution
        # ran for and the position ids it proved foreign (openers never
        # change; ids are only unique within one account).
        self._proven_foreign_positions: dict[
            str, tuple[str, frozenset[str], frozenset[int]]
        ] = {}
        self._dead_entry_attribution_retry_at: dict[str, float] = {}
        # Grace before a proven lot/position mismatch may write its durable
        # flag (#422): entries stay blocked from the first observation, the
        # flag waits out the passes-and-seconds window so a broker close
        # still in flight to the ledger cannot halt the account. Keys are
        # ``(deployment_id, SYMBOL)``. The guard runs every tick, so a gap
        # beyond a few ticks restarts the episode; an unprovable pass
        # (a broker read that raises) neither advances nor resets it.
        self._lot_map_grace: UnresolvedFlagGrace[tuple[str, str]] = (
            UnresolvedFlagGrace(
                max_gap_seconds=_LOT_MAP_GRACE_MAX_GAP_SECONDS
            )
        )
        # #605: an ACTIVE deployment's account may lack a ready adapter for a
        # moment (daemon start, reconnect). Only a gap that outlasts the grace
        # is reported. Keys are deployment ids.
        self._no_adapter_grace: UnresolvedFlagGrace[str] = UnresolvedFlagGrace(
            max_gap_seconds=_LOT_MAP_GRACE_MAX_GAP_SECONDS
        )

    # ── strategy resolution ──────────────────────────────────────────────

    def _report_once(
        self,
        key: str,
        category: str,
        message: str,
        *,
        level: str = "error",
        exc_info: Any = False,
        **extra: Any,
    ) -> None:
        marker = (key, category)
        if marker in self._reported:
            return
        self._reported.add(marker)
        getattr(logger, level)(
            message, extra={"data": extra}, exc_info=exc_info
        )

    def _report_missing_adapter(self, deployment: LiveDeploymentConfig) -> None:
        """Report an ACTIVE deployment without an adapter, once per outage (#605)."""
        deployment_id = str(deployment.id)
        if not self._no_adapter_grace.observe(deployment_id):
            return
        self._report_once(
            deployment_id,
            "active_no_adapter",
            "Internal deployment is ACTIVE but its account has no connected "
            "adapter; signals and exits are not evaluated and resting pending "
            "entries cannot be expired or cancelled and may fill unmanaged",
            deployment_id=deployment_id,
            account_id=str(deployment.account_id),
        )

    def _report_unreadable_pending_qty(
        self, deployment_id: str, orders: list[LivePendingEntryOrder]
    ) -> None:
        """Name each pending row whose quantity cannot be read, once (#605).

        ``orders`` is the deployment's whole pending listing: a row that left
        it, or became readable, ends its episode. Report only - the row stays
        listed and is swept like any other.
        """
        prefix = "pending_qty_unreadable:"
        unreadable = {
            f"{prefix}{order.signal_id}": order
            for order in orders
            if order.quantity_unreadable
        }
        self._reported -= {
            (key, category)
            for key, category in self._reported
            if key == deployment_id
            and category.startswith(prefix)
            and category not in unreadable
        }
        for category, order in unreadable.items():
            self._report_once(
                deployment_id,
                category,
                "Persisted pending entry's quantity is unreadable; it can never "
                "be shown to be filled, so it stays listed as possibly resting "
                "until the stored row is repaired",
                deployment_id=deployment_id,
                symbol=order.symbol,
                signal_id=order.signal_id,
                broker_order_id=order.broker_order_id,
            )

    def _note_submit_failure(
        self,
        state_key: tuple[str, str],
        symbol: str,
        signal: TradeSignal,
        *,
        message: str,
        level: str = "error",
        **detail: Any,
    ) -> None:
        """Count one non-submission (exception or refused/unknown outcome).

        Refusals return normally through the chokepoint, so without this they
        would never escalate: three consecutive signals that never reach the
        broker means the deployment is effectively not trading.
        """
        failures = self._submit_failures.get(state_key, 0) + 1
        self._submit_failures[state_key] = failures
        if failures == SUBMIT_FAILURE_ESCALATION:
            self._report_once(
                state_key[0],
                f"submit_failures:{state_key[1]}",
                "Internal strategy signal submission keeps failing; "
                "the deployment is effectively not trading",
                deployment_id=state_key[0],
                symbol=symbol,
                consecutive_failures=failures,
            )
        getattr(logger, level)(
            message,
            extra={
                "data": {
                    "deployment_id": state_key[0],
                    "symbol": symbol,
                    "action": signal.action,
                    **detail,
                }
            },
        )

    def _bundle(self, deployment: LiveDeploymentConfig, timeframe: str) -> _StrategyBundle | None:
        """Resolve + load the deployment's strategy, cached by file mtime."""
        key = str(deployment.id)
        try:
            target = self._load_target(deployment.strategy_name)
        except Exception as exc:  # except-kind: money-decision
            self._report_once(
                key,
                "strategy_target",
                "Internal deployment strategy cannot be resolved; skipping",
                deployment_id=key,
                strategy_name=deployment.strategy_name,
                error=str(exc),
            )
            return None
        path = Path(target.path)
        try:
            mtime_ns = path.stat().st_mtime_ns
        except OSError as exc:
            self._report_once(
                key,
                "strategy_stat",
                "Internal deployment strategy file is unreadable; skipping",
                deployment_id=key,
                strategy_path=str(path),
                error=str(exc),
            )
            return None
        cached = self._bundles.get(key)
        if (
            cached is not None
            and cached.mtime_ns == mtime_ns
            and cached.path == str(path)
            # A sibling deployment may have loaded newer bytes of this file;
            # the promotion gate judges by those (#736).
            and cached.source_sha256 == loaded_code.loaded_sha256(path)
        ):
            return cached
        try:
            module = self._load_module(path, strategies_dir=target.root)
            generate_signals = getattr(module, "generate_signals", None)
            if not callable(generate_signals):
                raise ValueError("strategy module does not define generate_signals")
            parameters = resolve_strategy_parameters(
                path, None, source_bytes=strategy_source_bytes(module)
            )
            engine_symbol = str(deployment.symbols[0] if deployment.symbols else "")
            # #556: the bundle's engine config comes from the same shared
            # request->config builder every backtest entry point uses —
            # field-identical to the previous inline BacktestConfig.
            config = build_backtest_config(
                EngineRunRequest(
                    strategy_name=deployment.strategy_name,
                    symbols=(engine_symbol,),
                    timeframe=timeframe,
                    start_date="1970-01-01",
                    end_date="2100-01-01",
                    parameters=parameters,
                )
            )
            engine = TradeEngine(
                config,
                symbol=engine_symbol,
                # #354: the slippage model refuses an undetermined asset
                # class; derive it the same way the session calendar does.
                asset_class=(
                    "crypto" if _is_crypto_symbol(engine_symbol) else "stock"
                ),
            )
        except Exception as exc:  # except-kind: money-decision
            self._report_once(
                key,
                f"strategy_load:{mtime_ns}",
                "Internal deployment strategy failed to load; skipping",
                deployment_id=key,
                strategy_path=str(path),
                error=str(exc),
            )
            return None
        bundle = _StrategyBundle(
            source_sha256=loaded_code.loaded_sha256(path),
            mtime_ns=mtime_ns,
            path=str(path),
            engine=engine,
            generate_signals=generate_signals,
        )
        self._bundles[key] = bundle
        self._reported.discard((key, "strategy_target"))
        return bundle

    async def _working_order_ids(
        self, adapter: BaseLiveAdapter, deployment: LiveDeploymentConfig
    ) -> set[str] | None:
        """The adapter's working-order ids, or ``None`` when unprovable.

        Called only when the ledger holds unfilled entries: such an entry
        counts as open only while the broker still lists its order, so a dead
        unfilled order cannot lock the symbol. ``None`` fails closed — the
        caller disables entries rather than guess which orders are dead —
        and is reported once per deployment.
        """
        deployment_id = str(deployment.id)
        try:
            return {str(order_id) for order_id in await adapter.working_order_ids()}
        except NotImplementedError:
            self._report_once(
                deployment_id,
                "working_orders",
                "Adapter cannot list working orders; unfilled entries cannot "
                "be told from dead ones, so entries are disabled (exits "
                "still evaluated)",
                deployment_id=deployment_id,
                adapter=type(adapter).__name__,
            )
            return None
        except Exception as exc:  # except-kind: money-decision
            self._report_once(
                deployment_id,
                "working_orders",
                "Broker working orders could not be read; unfilled entries "
                "cannot be told from dead ones, so entries are disabled "
                "(exits still evaluated)",
                deployment_id=deployment_id,
                error=str(exc),
            )
            return None

    async def _cancel_working_entry_orders(
        self,
        adapter: BaseLiveAdapter,
        deployment: LiveDeploymentConfig,
        symbol: str,
    ) -> set[str]:
        """Retire this deployment's still-working entry orders for ``symbol``.

        A strategy exit closes every filled lot; an entry still working at
        the broker has no position yet but would open one *after* the close
        if left resting (#382 maintainer default). Only this deployment's
        own unfilled entry refs are cancelled, by name - never another
        deployment's orders and never position protections. Best-effort:
        the refs read, the account lock or the cancel itself failing is
        reported and the exit still goes out - refusing to exit would leave
        the open lots exposed, which is worse. A cancel outcome that leaves
        refs unidentified, failed, still ``pending_cancel`` or ``unknown``
        is reported at ERROR: such an order can still fill in a cancel/fill
        race after the exit. Each report is a distinct incident, so every
        one is logged - the ops sink already dedupes identical alerts, and
        a ``_report_once`` marker would silence every later incident on the
        same deployment+symbol for the daemon's lifetime.

        Returns the refs this pass provably retired — only when the cancel
        settled with nothing outstanding, and only refs that named a listed
        working order (not ``ControlOutcome.unmatched``), the same contract
        ``_expire_pending_entries`` keeps for ``expired_cancelled``. An
        unsettled cancel (unknown, failed, pending_cancel or unidentified)
        can race a broker-side fill, so those refs are NOT reported as
        retired: the same-bar re-entry's supersede hook then still sees the
        counted pending it vanished from the working list and refuses
        (#562 pre-mortem).

        The cancel is a broker mutation, so it runs inside the shutdown
        ledger's mutation gate when the runner was given one: the drain
        waits for a cancel already at the broker and the stop flag refuses
        a new one (the exit itself is unaffected - it goes through the
        submission chokepoint, which has its own gate).
        """
        deployment_id = str(deployment.id)
        try:
            refs = await asyncio.to_thread(
                list_live_deployment_unfilled_entry_order_refs,
                deployment_id,
                symbol,
            )
        except Exception as exc:  # except-kind: money-decision
            logger.exception(
                "Internal strategy exit cannot prove which entry orders are "
                "still working; the exit goes out without cancelling them",
                extra={
                    "data": {
                        "deployment_id": deployment_id,
                        "symbol": symbol,
                        "error": str(exc),
                    }
                },
            )
            return set()
        if not refs:
            return set()
        try:
            # The account lock is outermost so the gate verdict is read after
            # the last blocking wait, immediately before the broker call: a
            # shutdown requested while queued on the lock must still refuse
            # the cancel, not slip through on a verdict taken before the wait.
            async with (
                account_order_placement(str(deployment.account_id)),
                _mutation_gate_or_admit(self._mutation_gate) as may_mutate,
            ):
                if not may_mutate:
                    # The cancel is skipped, not failed: the exit is
                    # refused by the same stop flag; the refs keep
                    # resting until the next start - say so, or a late
                    # fill opens a lot nothing records.
                    logger.warning(
                        "Internal strategy exit skipped cancelling "
                        "still-working entry orders: shutdown was "
                        "requested before the mutation gate admitted",
                        extra={
                            "data": {
                                "deployment_id": deployment_id,
                                "symbol": symbol,
                                "refs": sorted(refs, key=str),
                            }
                        },
                    )
                    return set()
                outcome = await adapter.cancel_orders(refs, symbol=symbol)
        except Exception as exc:  # except-kind: money-decision
            logger.exception(
                "Internal strategy exit could not cancel the deployment's "
                "still-working entry orders; the exit goes out without them",
                extra={
                    "data": {
                        "deployment_id": deployment_id,
                        "symbol": symbol,
                        "refs": sorted(refs, key=str),
                        "error": str(exc),
                    }
                },
            )
            return set()
        # ``ControlOutcome.complete`` deliberately tolerates
        # ``pending_cancel`` (an accepted-but-unsettled cancel can still
        # fill), so this alert keys on ``outstanding`` - every bucket a ref
        # can be left in - rather than on ``complete``.
        if outcome.outstanding:
            logger.error(
                "Internal strategy exit left working entry orders uncancelled",
                extra={
                    "data": {
                        "deployment_id": deployment_id,
                        "symbol": symbol,
                        "unidentified": list(outcome.unidentified),
                        "failed": list(outcome.failed),
                        "pending_cancel": list(outcome.pending_cancel),
                        "unknown": list(outcome.unknown),
                    }
                },
            )
        # Only a SETTLED cancel explains a vanished counted pending: when
        # the outcome leaves a ref outstanding the order may have filled
        # after the exit went out, so nothing is reported as retired and
        # the same-bar re-entry's hook still sees the missing pending.
        if outcome.outstanding:
            return set()
        # A ref that named no listed working order proves nothing either: the
        # pending may have FILLED between the pass's working read and this
        # cancel's own listing (Opus bundle 129 B2). Only refs that named an
        # order the cancel acted on count; a row is retired when any of its
        # refs did.
        # Refs whose order carried executed quantity (partially filled
        # before the cancel, or filled instead of cancelling) are not a
        # fill-less retirement either (Opus bundle 131 D1/D2).
        return (
            {str(ref) for ref in refs}
            - set(outcome.unmatched)
            - set(outcome.executed)
        )

    # ── pending (resting stop/limit) entries — #527 ──────────────────────

    async def _pending_entry_orders(
        self,
        adapter: BaseLiveAdapter,
        deployment: LiveDeploymentConfig,
        symbol: str,
        *,
        working_ids: set[str] | None = None,
        require_working_proof: bool = False,
    ) -> list[LivePendingEntryOrder] | None:
        """This deployment's pending entries that may still rest at the broker.

        Ledger rows are narrowed by ``working_order_ids`` when the broker
        list is provable — an order matches on its broker order id *or* its
        signal id (the broker's client order id), so a row whose order id was
        never persisted still matches while it works. When the working list
        cannot be proven, only rows carrying a broker order id are kept:
        those provably reached the broker, and a cancel attempt on a dead
        one is a recorded per-order failure — while a row with no broker id
        is as likely a signal that never left the gate, and cancelling it
        every pass would be pure noise.

        ``require_working_proof`` refuses that fallback: the caller must
        know the resting set EXACTLY, so an unprovable working read
        returns ``None`` — the same "cannot be proven" answer as a
        failed ledger read. A sweep that only cancels cannot afford it
        (an acked row that filled reads as resting there, and the cancel
        is a no-op), but the pre-submit supersede hook must have it: its
        fallback would let a counted pending that filled between the
        pass read and the hook read as still resting, so the
        counted-missing check could not catch the fill and the entry
        would be submitted beside the lot the caps already subtracted.
        The hook is the only such caller.

        ``working_ids`` is the pass-level snapshot ``run_once`` already
        fetched for the open-entry count: passing it keeps the cap's
        supersede subtraction and the count on ONE broker read (a second
        read could fail and fall back to dead rows the count never saw),
        and it is what the expiry sweep and cap share per pass. ``None``
        (entries disabled, or the hook's deliberately fresh read) fetches
        the working list itself.

        Returns ``None`` — distinct from an empty list — when the ledger
        read itself failed: callers that must PROVE the resting set (the
        pre-submit supersede hook) refuse on it, while the pass-level
        caller keeps its report-once-and-continue behaviour.
        """
        deployment_id = str(deployment.id)
        try:
            orders = await asyncio.to_thread(
                list_live_deployment_pending_entry_orders, deployment_id, symbol
            )
        except Exception as exc:  # except-kind: money-decision
            self._report_once(
                deployment_id,
                f"pending_ledger:{symbol}",
                "Internal deployment pending-entry ledger is unreadable; "
                "expiry and supersede cannot be proven this pass",
                deployment_id=deployment_id,
                symbol=symbol,
                error=str(exc),
            )
            return None
        if not orders:
            return []
        if working_ids is not None:
            working = working_ids
        else:
            fetched = await self._working_order_ids(adapter, deployment)
            if fetched is None:
                if require_working_proof:
                    # The resting set cannot be proven, so this caller
                    # refuses — it is not allowed to substitute rows.
                    return None
                return [order for order in orders if order.broker_order_id]
            working = fetched
        return [
            order for order in orders if self._pending_order_refs(order) & working
        ]

    async def _sweep_pending_cancels_on_ledger(
        self,
        adapter: BaseLiveAdapter,
        deployment: LiveDeploymentConfig,
        by_symbol: Mapping[str, set[str]],
        *,
        what: str,
    ) -> bool | None:
        """``sweep_pending_entry_cancels`` registered on the shutdown ledger.

        Every broker mutation from this loop must sit on the shutdown
        ledger (#624): the account order lock is taken outermost so the
        gate verdict is read after the last blocking wait, immediately
        before the broker calls — the same ordering
        ``_cancel_working_entry_orders`` uses. ``what`` names the sweep in
        the refusal WARNING.

        Returns the sweep's ``clean`` verdict, or ``None`` when the gate
        refused because shutdown was already requested: nothing was
        cancelled, the refs keep resting at the broker until the next
        start, and the caller must neither report a retirement nor log a
        retry-next-pass failure for a pass that will never come.
        """
        account_id = str(deployment.account_id)
        deployment_id = str(deployment.id)
        try:
            async with (
                account_order_placement(account_id),
                _mutation_gate_or_admit(self._mutation_gate) as may_mutate,
            ):
                if not may_mutate:
                    logger.warning(
                        "Internal strategy %s skipped cancelling resting "
                        "pending entries: shutdown was requested before "
                        "the mutation gate admitted; the refs keep "
                        "resting until the next start",
                        what,
                        extra={
                            "data": {
                                "deployment_id": deployment_id,
                                "symbols": sorted(by_symbol),
                            }
                        },
                    )
                    return None
                _attempted, clean = await sweep_pending_entry_cancels(
                    account_id,
                    adapter,
                    by_symbol,
                    deployment_id=deployment_id,
                )
                return clean
        except AccountOrderLockTimeoutError as exc:
            logger.exception(
                "Pending-entry cancel refused: the account's "
                "order-placement lock could not be acquired in time",
                extra={
                    "data": {
                        "account_id": account_id,
                        "deployment_id": deployment_id,
                        "reason": str(exc),
                    }
                },
            )
            return False

    async def _sweep_paused_pending_entries(
        self,
        adapter: BaseLiveAdapter,
        deployment: LiveDeploymentConfig,
        *,
        reason: str,
    ) -> bool:
        """Cancel a deployment's resting pending entries the runner no longer manages (#562).

        A PAUSED deployment gets no exits from this runner, so a GTC pending
        placed before the pause could fill later and open a position nothing
        manages — pausing must retire the resting intent, not just stop new
        signals. The same applies when an ACTIVE deployment stops being
        managed: opted out of the runner (decision h), left with an
        unusable config, an unloadable strategy or an adapter that cannot
        serve its bars. STOPPED deployments are left to the daemon's
        cancel-and-flatten enforcement. The sweep reuses the kill-switch
        cancel path so a partially failed cancel is retried next pass: the
        working-order narrowing makes an already-cancelled pending a no-op.
        ``reason`` names why the deployment is unmanaged and is logged per
        cancelled pending. Returns True only when the cancel provably
        completed, so callers report the retirement once — an unsettled
        sweep stays silent here and retries next pass.
        """
        deployment_id = str(deployment.id)
        try:
            orders = await asyncio.to_thread(
                list_live_deployment_pending_entry_orders, deployment_id
            )
        except Exception as exc:  # except-kind: money-decision
            self._report_once(
                deployment_id,
                "paused_pending_ledger",
                "Deployment pending-entry ledger is unreadable; "
                "resting pendings cannot be proven cancelled this pass",
                deployment_id=deployment_id,
                error=str(exc),
            )
            return False
        self._report_unreadable_pending_qty(deployment_id, orders)
        if not orders:
            return False
        working = await self._working_order_ids(adapter, deployment)
        if working is None:
            # The working list is unprovable, so the sweep is narrowed to
            # rows that provably reached the broker and the caller keeps the
            # deployment unmanaged (the sweep reports not-clean, so the
            # caller says nothing about a retirement). Name the rows the
            # narrowing dropped: an entry whose broker ack was lost still
            # rests at the broker and can fill into a position nothing
            # manages, and an operator chasing that incident needs the ids
            # without re-reading the ledger - exactly what the kill-switch
            # halt logs for the same shape.
            logger.warning(
                "Pending-entry sweep of a deployment the runner no longer "
                "manages is narrowed to broker-acknowledged rows",
                extra={
                    "data": {
                        "deployment_id": deployment_id,
                        "reason": reason,
                        "unacknowledged_pending_entries": [
                            {
                                "symbol": str(order.symbol),
                                "signal_id": str(order.signal_id),
                            }
                            for order in orders
                            if not order.broker_order_id
                        ],
                    }
                },
            )
        by_symbol = pending_cancel_targets_by_symbol(orders, working)
        if not by_symbol:
            return False
        # Warn only for rows the working-list narrowing actually targets —
        # the same rule as the orphan sweep: dead ledger rows would warn
        # every pass for orders already gone from the broker. "Targeting",
        # not "cancelling": the mutation gate can still refuse the sweep, so
        # the per-row line must not claim a cancel that never ran.
        for order in orders:
            if not (
                self._pending_order_refs(order)
                & by_symbol.get(str(order.symbol).upper(), set())
            ):
                continue
            logger.warning(
                "Targeting resting pending entry the runner no longer "
                "manages for cancel",
                extra={
                    "data": {
                        "deployment_id": deployment_id,
                        "symbol": order.symbol,
                        "signal_id": order.signal_id,
                        "broker_order_id": order.broker_order_id,
                        "reason": reason,
                    }
                },
            )
        clean = await self._sweep_pending_cancels_on_ledger(
            adapter,
            deployment,
            by_symbol,
            what="unmanaged pending-entry sweep",
        )
        if clean is None:
            # The mutation gate refused the cancel: shutdown was requested,
            # the WARNING is already logged and nothing was retired.
            return False
        if not clean:
            logger.error(
                "Unmanaged deployment pending-entry sweep left refs unsettled; "
                "retrying next pass",
                extra={
                    "data": {
                        "deployment_id": deployment_id,
                        "symbols": sorted(by_symbol),
                    }
                },
            )
        return clean

    async def _sweep_orphaned_pending_entries(
        self,
        adapter: BaseLiveAdapter,
        deployment: LiveDeploymentConfig,
        symbols: list[str],
    ) -> None:
        """Cancel resting pendings on symbols the deployment no longer lists (#562 pre-mortem).

        ``_evaluate_symbol`` only ever sees configured symbols, so a pending
        placed before a symbol was removed or renamed in the config is
        unreachable by expiry, supersede and the entry caps — it would rest
        and fill unmanaged. The pass-start sweep retires every ledger row
        whose symbol is not in the current ``_deployment_symbols`` set,
        reusing the same kill-switch cancel path as the PAUSED sweep so a
        partially failed cancel is retried next pass.
        """
        deployment_id = str(deployment.id)
        try:
            orders = await asyncio.to_thread(
                list_live_deployment_pending_entry_orders, deployment_id
            )
        except Exception as exc:  # except-kind: money-decision
            self._report_once(
                deployment_id,
                "orphaned_pending_ledger",
                "Deployment pending-entry ledger is unreadable; pendings on "
                "removed symbols cannot be proven cancelled this pass",
                deployment_id=deployment_id,
                error=str(exc),
            )
            return
        self._report_unreadable_pending_qty(deployment_id, orders)
        configured = {str(symbol).strip().upper() for symbol in symbols}
        orphans = [
            order
            for order in orders
            if str(order.symbol or "").strip().upper() not in configured
        ]
        if not orphans:
            return
        working = await self._working_order_ids(adapter, deployment)
        if working is None:
            # Same narrowing-and-naming as the paused sweep: an orphan whose
            # broker ack was lost still rests on a symbol the deployment no
            # longer configures, and nothing else names it.
            logger.warning(
                "Orphaned pending-entry sweep is narrowed to "
                "broker-acknowledged rows",
                extra={
                    "data": {
                        "deployment_id": deployment_id,
                        "unacknowledged_pending_entries": [
                            {
                                "symbol": str(order.symbol),
                                "signal_id": str(order.signal_id),
                            }
                            for order in orphans
                            if not order.broker_order_id
                        ],
                    }
                },
            )
        by_symbol = pending_cancel_targets_by_symbol(orphans, working)
        if not by_symbol:
            return
        # Warn only for rows the working-list narrowing actually targets:
        # dead ledger rows stay "unfilled" forever, so warning per orphan row
        # would log a misleading "Targeting" every pass for orders already
        # gone from the broker.
        for order in orphans:
            if not (
                self._pending_order_refs(order)
                & by_symbol.get(str(order.symbol).upper(), set())
            ):
                continue
            logger.warning(
                "Targeting resting pending entry on a symbol the deployment "
                "no longer configures for cancel",
                extra={
                    "data": {
                        "deployment_id": deployment_id,
                        "symbol": order.symbol,
                        "signal_id": order.signal_id,
                        "broker_order_id": order.broker_order_id,
                        "reason": "orphaned_symbol",
                    }
                },
            )
        clean = await self._sweep_pending_cancels_on_ledger(
            adapter,
            deployment,
            by_symbol,
            what="orphaned pending-entry sweep",
        )
        if clean is None:
            # The mutation gate refused the cancel: shutdown was requested,
            # the WARNING is already logged and nothing was retired - no
            # retry-next-pass ERROR for a pass that will never come.
            return
        if clean is False:
            logger.error(
                "Orphaned pending-entry sweep left refs unsettled; "
                "retrying next pass",
                extra={
                    "data": {
                        "deployment_id": deployment_id,
                        "symbols": sorted(by_symbol),
                    }
                },
            )

    @staticmethod
    def _pending_order_refs(order: LivePendingEntryOrder) -> set[str]:
        """The refs a pending row can be matched or cancelled by (#562 pre-mortem).

        Built from non-empty refs alone: a row with no broker id yet would
        otherwise carry ``""``, and an adapter whose working-order listing
        emits ``""`` would then match every such row, so a dead row counts
        as resting against the cap and every sweep re-cancels it forever.
        Only falsy refs are dropped; a literal ``"None"`` string is kept.
        """
        refs = {ref for ref in (order.signal_id, order.broker_order_id) if ref}
        return refs

    @staticmethod
    def _superseded_pending_count(
        resting: list[LivePendingEntryOrder],
        *,
        is_pending_entry: bool,
        action: str,
    ) -> int:
        """How many counted resting pendings this signal's supersede retires.

        Mirrors ``_retire_superseded_pending_entries``: a new pending entry
        replaces every resting pending for the symbol; a market entry retires
        only opposite-side ones. Only *unfilled* pendings are excluded — a
        partially filled one's filled part is a real open position that
        still counts, and its resting remainder was never the cap's concern.
        ``action`` is the signal's ``buy``/``sell`` spelling, the same
        domain ``LivePendingEntryOrder.action`` carries.
        """
        return len(
            InternalStrategyRunner._superseded_counted_pendings(
                resting, is_pending_entry=is_pending_entry, action=action
            )
        )

    @staticmethod
    def _superseded_counted_pendings(
        resting: list[LivePendingEntryOrder],
        *,
        is_pending_entry: bool,
        action: str,
    ) -> list[LivePendingEntryOrder]:
        """The counted resting pendings ``_superseded_pending_count`` counts.

        The same rows are stamped into the entry signal's
        ``PENDING_ENTRY_SUPERSEDES_KEY`` so the entry gate frees exactly
        their account/deployment cap slots (#562 decision (k)(a)).
        """
        return [
            order
            for order in resting
            if not order.has_booked_fills
            and _signal_retires_resting_pending(
                order, new_is_pending=is_pending_entry, new_action=action
            )
        ]

    async def _cancel_pending_refs(
        self,
        adapter: BaseLiveAdapter,
        deployment: LiveDeploymentConfig,
        symbol: str,
        refs: set[str],
        *,
        what: str,
        order_lock_held: bool = False,
    ) -> Any:
        """Cancel ``refs``; return the outcome.

        ``what`` names the caller in the failure log ("expiry" /
        "supersede"). ``order_lock_held`` is set when the caller already
        holds the account's order-placement lock — the pre-submit supersede
        hook runs inside the daemon's submission section, where re-acquiring
        the non-reentrant lock would deadlock and the submission chokepoint
        already registers the mutation on the shutdown ledger. Every other
        caller's cancel runs inside the mutation gate instead: once a stop
        was requested the gate refuses, nothing is cancelled, ``None`` is
        returned and no ref is marked retired — the refs keep resting at
        the broker until the next start.
        """
        deployment_id = str(deployment.id)

        async def _cancel() -> Any:
            return await adapter.cancel_orders(refs, symbol=symbol)

        try:
            if order_lock_held:
                return await _cancel()
            # The account lock is outermost so the gate verdict is read after
            # the last blocking wait, immediately before the broker call: a
            # shutdown requested while queued on the lock must still refuse
            # the cancel, not slip through on a verdict taken before the wait.
            async with (
                account_order_placement(str(deployment.account_id)),
                _mutation_gate_or_admit(self._mutation_gate) as may_mutate,
            ):
                if not may_mutate:
                    # Refused only once a stop was requested: nothing was
                    # cancelled and no ref is marked retired — they keep
                    # resting at the broker until the next start.
                    logger.warning(
                        "Internal strategy %s skipped cancelling pending "
                        "entry orders: shutdown was requested before the "
                        "mutation gate admitted; the refs keep resting "
                        "until the next start",
                        what,
                        extra={
                            "data": {
                                "deployment_id": deployment_id,
                                "symbol": symbol,
                                "refs": sorted(refs, key=str),
                            }
                        },
                    )
                    return None
                return await _cancel()
        except Exception as exc:  # except-kind: money-decision
            logger.exception(
                f"Internal strategy {what} could not cancel pending entry "
                "orders; they may still rest at the broker",
                extra={
                    "data": {
                        "deployment_id": deployment_id,
                        "symbol": symbol,
                        "refs": sorted(refs, key=str),
                        "error": str(exc),
                    }
                },
            )
            return None

    async def _expire_pending_entries(
        self,
        adapter: BaseLiveAdapter,
        deployment: LiveDeploymentConfig,
        symbol: str,
        *,
        moment: datetime,
        bar_seconds: int,
        orders: list[LivePendingEntryOrder],
    ) -> set[str]:
        """Cancel this deployment's resting pending entries past expiry (#527).

        Returns the refs whose cancel provably completed (nothing
        outstanding, and the ref named a listed working order), so the
        pre-submit hook does not mistake a pending this
        pass retired for one that may have filled.

        Expiry is wall-clock only: ``pending_entry_expiry_time`` is persisted
        as an absolute instant at placement — the earlier of the strategy's
        explicit expiry and the bar-count expiry converted to
        ``bar_open + (expiry_bars + 1) * bar_seconds`` — so it is checked on
        every evaluation pass, including passes with no new bar, and never
        depends on the feed's history length (#527 review). Rows persisted
        before the absolute stamp existed still carry only the bar-count
        bounds; their expiry is computed the same way from ``bar_open``.
        ``orders`` is the caller's ``_pending_entry_orders`` snapshot — the
        same list the open-entry cap subtracts superseded pendings from.
        """
        now = pd.Timestamp(moment)
        expired_refs: set[str] = set()
        for order in orders:
            try:
                spec = pending_entry_spec(order.metadata)
            except ValueError as exc:
                self._report_once(
                    str(deployment.id),
                    f"pending_expiry_malformed:{order.signal_id}",
                    "Persisted pending entry carries an unreadable expiry "
                    "contract; it cannot be expired by rule and is cancelled "
                    "outright rather than left resting unmanaged",
                    deployment_id=str(deployment.id),
                    symbol=symbol,
                    signal_id=order.signal_id,
                    error=str(exc),
                )
                expired_refs |= self._pending_order_refs(order)
                continue
            if spec is not None and self._pending_entry_expired(
                spec, now=now, bar_seconds=bar_seconds
            ):
                expired_refs |= self._pending_order_refs(order)
        if not expired_refs:
            return set()
        outcome = await self._cancel_pending_refs(
            adapter, deployment, symbol, expired_refs, what="expiry"
        )
        if outcome is not None and not outcome.outstanding:
            # Refs that named no listed working order are not proven retired:
            # the expired pending may have filled just before the cancel
            # (Opus bundle 129 B2).
            return (
                expired_refs - set(outcome.unmatched) - set(outcome.executed)
            )
        if outcome is not None and outcome.outstanding:
            logger.error(
                "Internal strategy expiry left pending entry orders uncancelled",
                extra={
                    "data": {
                        "deployment_id": str(deployment.id),
                        "symbol": symbol,
                        "unidentified": list(outcome.unidentified),
                        "failed": list(outcome.failed),
                        "pending_cancel": list(outcome.pending_cancel),
                        "unknown": list(outcome.unknown),
                    }
                },
            )
        return set()

    @staticmethod
    def _pending_entry_expired(
        spec: PendingEntrySpec,
        *,
        now: pd.Timestamp,
        bar_seconds: int,
    ) -> bool:
        """Whether a parsed pending spec is past its absolute expiry instant.

        ``expiry_time`` is authoritative. A row carrying only the bar-count
        bounds (persisted before the absolute stamp, or hand-written) gets
        the same conversion the runner applies at placement: the order may
        fill through the bar ``expiry_bars`` places after the signal bar and
        dies when that bar closes — ``bar_open + (expiry_bars + 1)`` bars.
        """
        expiry = spec.expiry_time
        if (
            expiry is None
            and spec.expiry_bars is not None
            and spec.bar_open is not None
        ):
            expiry = spec.bar_open + pd.Timedelta(
                seconds=(spec.expiry_bars + 1) * int(bar_seconds)
            )
        return expiry is not None and now >= pd.Timestamp(expiry)

    async def _retire_superseded_pending_entries(
        self,
        adapter: BaseLiveAdapter,
        deployment: LiveDeploymentConfig,
        symbol: str,
        signal: TradeSignal,
        resting: list[LivePendingEntryOrder],
        *,
        order_lock_held: bool = False,
    ) -> bool:
        """Cancel the resting pending entries ``signal`` supersedes (#525 parity).

        A new *pending* entry replaces every resting pending entry for the
        symbol (same side: replace; opposite side: the new direction
        supersedes). A market entry cancels only opposite-side pendings —
        the engine never lets a MARKET order replace a same-side pending.
        Returns ``False`` when the supersede could not be proven complete -
        an outcome with anything outstanding, or a target whose refs all came
        back ``unmatched`` (it may have filled before the cancel listed open
        orders): the caller must skip the entry rather than risk two resting
        entries, or an entry beside a fill, the engine would never have
        allowed to coexist.
        """
        metadata = signal.metadata or {}
        new_is_pending = is_pending_entry_signal(metadata)
        new_action = str(signal.action or "").strip().lower()
        targets = [
            order
            for order in resting
            if _signal_retires_resting_pending(
                order, new_is_pending=new_is_pending, new_action=new_action
            )
        ]
        if not targets:
            return True
        refs: set[str] = set()
        for order in targets:
            refs |= self._pending_order_refs(order)
        outcome = await self._cancel_pending_refs(
            adapter,
            deployment,
            symbol,
            refs,
            what="supersede",
            order_lock_held=order_lock_held,
        )
        if outcome is None or outcome.outstanding:
            return False
        # A target whose every ref came back ``unmatched`` was not found
        # working by the cancel's own listing: it may have FILLED after the
        # hook's fresh read, so its retirement is unproven and the new entry
        # would sit beside a real lot the cap already subtracted (Opus
        # bundle 130 C2). Same rule as the exit and expiry sweeps: a row is
        # retired only when one of its refs named an order the cancel acted
        # on.
        # A target whose order the cancel found EXECUTED (partially filled
        # before the cancel, or filled instead of cancelling) is unproven
        # when its slot was freed as fill-less (Opus bundle 131 D1/D2). That
        # is decided from the snapshot that freed it - the signal's
        # ``PENDING_ENTRY_SUPERSEDES_KEY`` stamp - not from this fresh row,
        # whose fill may have been booked after the cap counted it fill-less
        # (Opus bundle 132 E1). Without a stamp the fresh row decides: a
        # target already booked with fills was never subtracted.
        unmatched = set(outcome.unmatched)
        executed = set(outcome.executed)
        freed_fill_less = superseded_pending_signal_ids(metadata)
        unproven = [
            order
            for order in targets
            if self._pending_order_refs(order) <= unmatched
            or (
                bool(self._pending_order_refs(order) & executed)
                and (
                    str(order.signal_id) in freed_fill_less
                    or not order.has_booked_fills
                )
            )
        ]
        if unproven:
            logger.error(
                "Pending-entry supersede could not prove a target retired "
                "fill-less (no working order matched, or it had executed); "
                "the entry is refused",
                extra={
                    "data": {
                        "deployment_id": str(deployment.id),
                        "symbol": symbol,
                        "signal_ids": sorted(
                            str(order.signal_id) for order in unproven
                        ),
                    }
                },
            )
            return False
        resting[:] = [order for order in resting if order not in targets]
        return True

    @staticmethod
    def _counted_retirable_pendings_missing(
        counted: list[LivePendingEntryOrder],
        fresh: list[LivePendingEntryOrder],
        signal: TradeSignal,
    ) -> list[LivePendingEntryOrder]:
        """Counted fill-less pendings this signal retires that the hook's fresh read lost.

        ``counted`` is the pass-level ``resting_pendings`` snapshot the open-
        entry cap subtracted superseded pendings from; ``fresh`` is the hook's
        own working-narrowed read moments later. A counted pending absent
        from ``fresh`` either filled or was cancelled behind the runner's
        back — either way the cap's subtraction is no longer provable, so the
        caller must refuse rather than submit beside a possible real position.
        Partially filled pendings are excluded: their filled part already
        counts as an open position, so their disappearance cannot hide a
        second lot. The retire predicate mirrors
        ``_retire_superseded_pending_entries`` / ``_superseded_pending_count``.
        """
        metadata = signal.metadata or {}
        new_is_pending = is_pending_entry_signal(metadata)
        new_action = str(signal.action or "").strip().lower()
        fresh_ids = {str(order.signal_id) for order in fresh}
        return [
            order
            for order in counted
            if not order.has_booked_fills
            and _signal_retires_resting_pending(
                order, new_is_pending=new_is_pending, new_action=new_action
            )
            and str(order.signal_id) not in fresh_ids
        ]

    def _pending_supersede_hook(
        self,
        adapter: BaseLiveAdapter,
        deployment: LiveDeploymentConfig,
        symbol: str,
        signal: TradeSignal,
        *,
        counted: list[LivePendingEntryOrder] | None = None,
    ) -> PreSubmitHook:
        """Build the pre-submit supersede hook for one entry intent (#527).

        The daemon invokes the returned hook inside the account's
        order-placement lock, after every validation and halt re-check and
        immediately before ``adapter.submit_order`` — the last point where
        cancelling the superseded pendings cannot strand the deployment
        with neither the old order nor the new one. ``False`` refuses the
        submission (the daemon releases the lease and records a refusal);
        the resting pendings stay exactly as they were.

        ``counted`` is the pass-level snapshot the open-entry cap used to
        subtract superseded pendings (#562 re-check blocker): when a counted,
        fill-less pending this signal would retire is absent from the hook's
        fresh working read it may have FILLED between the two reads — the
        cap subtracted it but no cancel will retire it — so the hook refuses
        the entry (fail-closed: the signal is skipped this pass, never an
        over-cap second lot).
        """

        async def _supersede() -> bool:
            # ``require_working_proof``: the hook needs the resting set
            # exactly. Its own fresh read is what a fill between the pass
            # read and this chokepoint shows up in, so an unprovable
            # working read here must refuse rather than fall back to
            # every acked row (an acked row that filled would then read
            # as still resting and the counted-missing check below could
            # not catch it).
            resting = await self._pending_entry_orders(
                adapter, deployment, symbol, require_working_proof=True
            )
            if resting is None:
                # The resting set cannot be proven: the ledger read failed
                # or the broker's working-order list is unreadable
                # (``_working_order_ids`` reports which), so neither the
                # supersede nor the counted-missing check can run — refuse
                # like the unprovable-cancel case below.
                logger.error(
                    "Internal strategy entry refused at submit: the resting "
                    "pending entries cannot be proven, so the supersede "
                    "cannot be proven",
                    extra={
                        "data": {
                            "deployment_id": str(deployment.id),
                            "symbol": symbol,
                            "action": signal.action,
                        }
                    },
                )
                return False
            if counted is not None:
                missing = self._counted_retirable_pendings_missing(
                    counted, resting, signal
                )
                if missing:
                    logger.error(
                        "Internal strategy entry refused at submit: a "
                        "counted pending entry this signal supersedes is no "
                        "longer working — it may have filled, so the cap "
                        "subtraction cannot be proven",
                        extra={
                            "data": {
                                "deployment_id": str(deployment.id),
                                "symbol": symbol,
                                "action": signal.action,
                                "missing_signal_ids": sorted(
                                    str(order.signal_id) for order in missing
                                ),
                            }
                        },
                    )
                    return False
            proceed = await self._retire_superseded_pending_entries(
                adapter,
                deployment,
                symbol,
                signal,
                resting,
                order_lock_held=True,
            )
            if not proceed:
                logger.error(
                    "Internal strategy entry refused at submit: the pending "
                    "entries it supersedes could not be cancelled",
                    extra={
                        "data": {
                            "deployment_id": str(deployment.id),
                            "symbol": symbol,
                            "action": signal.action,
                        }
                    },
                )
            return proceed

        return _supersede

    async def _broker_held_symbols(
        self, adapter: BaseLiveAdapter, deployment: LiveDeploymentConfig
    ) -> set[str] | None:
        """Symbols where the broker reports a non-zero position (#360).

        A filled order is not working, so the working-order list cannot tell
        a filled-but-unbooked entry from a dead unfilled one; the account's
        open positions can. Called only when unfilled entries exist that the
        working list does not cover. ``None`` fails closed — the caller
        disables entries rather than guess — and is reported once per
        deployment. Over-counts when another deployment holds the symbol:
        that only blocks entries, and on a proven-hedged account
        :meth:`_drop_proven_foreign_symbols` removes the over-count (#593).
        """
        deployment_id = str(deployment.id)
        try:
            positions = await adapter.get_positions()
        except NotImplementedError:
            self._report_once(
                deployment_id,
                "broker_positions",
                "Adapter cannot list positions; filled-but-unbooked entries "
                "cannot be told from dead ones, so entries are disabled "
                "(exits still evaluated)",
                deployment_id=deployment_id,
                adapter=type(adapter).__name__,
            )
            return None
        except Exception as exc:  # except-kind: money-decision
            self._report_once(
                deployment_id,
                "broker_positions",
                "Broker positions could not be read; filled-but-unbooked "
                "entries cannot be told from dead ones, so entries are "
                "disabled (exits still evaluated)",
                deployment_id=deployment_id,
                error=str(exc),
            )
            return None
        if positions is None:
            # ``None`` is "the adapter could not prove the book", not "flat":
            # guessing flat here would read a real position as a dead order.
            self._report_once(
                deployment_id,
                "broker_positions",
                "Broker positions read returned nothing; filled-but-unbooked "
                "entries cannot be told from dead ones, so entries are "
                "disabled (exits still evaluated)",
                deployment_id=deployment_id,
                adapter=type(adapter).__name__,
            )
            return None
        held: set[str] = set()
        # One bucket per pass, computed before the loop: a clock crossing
        # the 900s boundary mid-loop must not split the report keys and
        # warn twice for one chronic row (pre-mortem on #601).
        qty_report_bucket = int(
            datetime.now(timezone.utc).timestamp() // _CHRONIC_REPORT_BUCKET_SECONDS
        )
        for position in positions:
            if not isinstance(position, dict):
                self._report_once(
                    deployment_id,
                    "broker_positions",
                    "Broker positions read returned a non-dict row; "
                    "filled-but-unbooked entries cannot be told from dead "
                    "ones, so entries are disabled (exits still evaluated)",
                    deployment_id=deployment_id,
                    adapter=type(adapter).__name__,
                )
                return None
            row = position
            symbol = str(row.get("symbol") or "").strip().upper()
            if not symbol:
                continue
            qty = row.get("qty")
            try:
                # (#601) a boolean is not a quantity — ``float(False)`` is
                # ``0.0``, which would read a malformed row as flat and let a
                # duplicate entry through. Unreadable counts as held, and
                # says so once per symbol like every other unreadable row.
                if is_bool_value(qty):
                    self._report_once(
                        deployment_id,
                        f"broker_position_qty:{symbol}:{qty_report_bucket}",
                        "Broker position qty is a boolean; counting the "
                        "position as held so no duplicate entry fires",
                        level="warning",
                        deployment_id=deployment_id,
                        symbol=symbol,
                        qty=repr(qty),
                    )
                    qty_value = _UNREADABLE_BROKER_QTY
                elif qty is not None:
                    qty_value = abs(float(qty))
                else:
                    # A position row that states no quantity is unreadable,
                    # not flat — same fail-safe as the boolean/unparseable
                    # branches (pre-mortem on #601).
                    self._report_once(
                        deployment_id,
                        f"broker_position_qty:{symbol}:{qty_report_bucket}",
                        "Broker position row states no qty; counting the "
                        "position as held so no duplicate entry fires",
                        level="warning",
                        deployment_id=deployment_id,
                        symbol=symbol,
                    )
                    qty_value = _UNREADABLE_BROKER_QTY
            except (TypeError, ValueError):
                qty_value = _UNREADABLE_BROKER_QTY
            # An unparseable or non-finite qty, or the adapter's explicit
            # unreadable flag, counts as held: guessing "flat" here would
            # read a real position as a dead order.
            if (
                row.get("qty_unparseable")
                or not qty_value < _UNREADABLE_BROKER_QTY
                or qty_value > _BROKER_POSITION_QTY_EPSILON
            ):
                held.add(symbol)
        return held

    def _cached_proven_foreign(
        self, deployment_id: str, account_id: str
    ) -> tuple[frozenset[str], frozenset[int]]:
        """The #593 cached ``(dead_ids, foreign)`` for this deployment.

        Position ids are per-account sequences: a deployment re-pointed to
        another account must not reuse the old account's proof, so an entry
        cached for a different account reads as empty.
        """
        cached = self._proven_foreign_positions.get(deployment_id)
        if cached is None or cached[0] != account_id:
            return frozenset(), frozenset()
        return cached[1], cached[2]

    async def _drop_proven_foreign_symbols(
        self,
        adapter: BaseLiveAdapter,
        deployment: LiveDeploymentConfig,
        held: set[str],
        working_ids: Collection[str],
    ) -> set[str]:
        """Drop held symbols whose every position is proven another's (#593).

        ``_broker_held_symbols`` counts per symbol, so on a hedged account a
        sibling deployment's position makes this deployment's dead unfilled
        entry look filled-but-unbooked and blocks its entries for as long as
        the sibling holds. On a proven-hedged book each entry is its own
        position, so ``resolve_owned_positions`` - the exclusive-opener rule
        the scoped STOPPED sweep and the deployment cap use - can tell the
        dead entries' own positions from foreign ones.

        Only the symbols this can change are looked at: held symbols that
        carry a dead entry with a broker order id (the only entries the
        ledger's held check counts). The owned set handed to the resolver is
        every non-working unfilled entry. A symbol is dropped only when every
        one of its position rows carries an id classified foreign. Anything
        less - not a proven-hedged account, no attribution capability, an
        unresolved position on that symbol, a row with no id, a position the
        resolution never saw, a failed ledger/lock/broker read - keeps the
        symbol held:
        the symbol-level over-count only blocks entries, the fail-closed
        side. A held symbol with no row in this read is kept too.

        Cost: ``resolve_owned_positions`` reads every open position's order
        list and rewrites the adapter's position maps, so it runs under the
        account's order-placement lock (the adapter contract; ``run_once``
        does not hold it here). This narrowing is optional, so the lock is
        taken with a short timeout and gives way to submissions. A position's
        opener never changes, so a position proven foreign for a dead set
        stays foreign for any subset of it: those ids are cached per
        deployment and a pass whose candidate rows are all cached skips the
        broker attribution - a stale dead entry next to a sibling's
        long-held position then costs one position read per tick, not a
        whole-book attribution. An attribution that leaves a candidate held
        is not retried for ``_DEAD_ENTRY_ATTRIBUTION_RETRY_SECONDS``.

        The resolution is relative to the DEAD entries only: this
        deployment's own booked positions classify as ``foreign`` here. The
        result must not be reused to count or close positions.
        """
        if not adapter_implements(adapter, BaseLiveAdapter.resolve_owned_positions):
            return held
        if (await _adapter_account_type(adapter)) != "hedged":
            return held
        deployment_id = str(deployment.id)
        account_id = str(deployment.account_id)
        working = {str(order_id) for order_id in working_ids}
        bucket = int(
            datetime.now(timezone.utc).timestamp() // _CHRONIC_REPORT_BUCKET_SECONDS
        )
        try:
            dead_ids, dead_symbols = _dead_entry_candidates(
                await asyncio.to_thread(
                    list_live_deployment_unfilled_entry_orders, deployment_id
                ),
                working,
                held,
            )
            if not dead_symbols:
                return held
            cached_ids, cached_foreign = self._cached_proven_foreign(
                deployment_id, account_id
            )
            # Every broker read here rewrites the adapter's position maps, so
            # all of them run inside the account lock (adapter contract).
            async with account_order_placement(
                account_id, timeout=_DEAD_ENTRY_ATTRIBUTION_LOCK_TIMEOUT_SECONDS
            ):
                positions = await adapter.get_positions()
                # The cache holds only for a subset of the dead set it was
                # proven for: a new dead entry may be the opener of a
                # "cached foreign" position's sibling, so it re-attributes.
                narrowed = _symbols_without_proven_foreign(
                    held,
                    dead_symbols,
                    positions,
                    cached_foreign if dead_ids <= cached_ids else frozenset(),
                )
                if narrowed is not None and not narrowed & dead_symbols:
                    return narrowed
                retry_at = self._dead_entry_attribution_retry_at.get(
                    deployment_id, 0.0
                )
                if _monotonic() < retry_at:
                    return held if narrowed is None else narrowed
                # ``owned_entry_signal_ids`` is the DEAD subset on purpose:
                # this deployment's booked positions classify as foreign.
                resolution = await adapter.resolve_owned_positions(dead_ids)
                positions = await adapter.get_positions()
        except Exception as exc:  # except-kind: money-decision
            if not isinstance(exc, AccountOrderLockTimeoutError):
                # A broken broker or ledger read does not heal within a
                # tick; do not re-run a whole-book read under the lock. A
                # busy lock is not broken: the next tick may try again.
                self._back_off_dead_entry_attribution(deployment_id)
            self._report_once(
                deployment_id,
                f"dead_entry_attribution:{bucket}",
                "Dead unfilled entries could not be attributed to broker "
                "positions on this hedged account; their held symbols keep "
                "blocking re-entry this pass",
                level="warning",
                deployment_id=deployment_id,
                error=str(exc),
            )
            return held
        # ``foreign`` is positive per-position proof: it holds whether or not
        # OTHER positions resolved. An unresolved position is never in it,
        # so its symbol stays held while an all-foreign candidate is freed.
        foreign = frozenset(resolution.foreign_position_ids)
        self._proven_foreign_positions[deployment_id] = (
            account_id,
            dead_ids,
            foreign,
        )
        narrowed = _symbols_without_proven_foreign(
            held, dead_symbols, positions, foreign
        )
        if narrowed is None or narrowed & dead_symbols:
            # Not every candidate was proven foreign: the book may hold this
            # deployment's own unbooked fill or an unattributable position.
            # Re-attributing the whole book every tick would not change that
            # sooner, so back off.
            self._back_off_dead_entry_attribution(deployment_id)
        return held if narrowed is None else narrowed

    def _back_off_dead_entry_attribution(self, deployment_id: str) -> None:
        """Skip the #593 whole-book attribution for the retry window."""
        self._dead_entry_attribution_retry_at[deployment_id] = (
            _monotonic() + _DEAD_ENTRY_ATTRIBUTION_RETRY_SECONDS
        )

    async def _lot_position_map_blocks_entries(
        self,
        adapter: BaseLiveAdapter,
        deployment: LiveDeploymentConfig,
        open_lots: Mapping[str, list[dict[str, Any]]],
        *,
        shared_symbols: Iterable[str] = (),
    ) -> bool:
        """Whether the watched symbols' lots fail to map 1:1 onto positions.

        #382 hedging orphan guard: an unattributed broker close is consumed
        from the lots' residuals oldest-first, which on a hedging N>1 book can
        credit the wrong lot - its ledger then says closed while its broker
        position stays open (or the reverse). Before entries are allowed to
        add another lot, every open lot of a watched symbol must resolve to
        its own broker position through ``resolve_exit_position_target``: a
        lot that resolves to nothing, or two lots that resolve to the same
        position, means the ledger and the book disagree.

        A symbol is watched when it has more than one open lot - where FIFO
        can misattribute - or when it is in ``shared_symbols`` (#422 NEW-3:
        on a proven-hedging book another deployment also holds the symbol, so
        even a single lot's vanished position must not go undetected). The
        caller passes ``shared_symbols`` only for a proven-hedging account;
        on every other book the single-lot skip stands.

        Returns ``True`` when entries must be disabled for this deployment
        (exits still flow). Only adapters that override the base
        ``resolve_exit_position_target`` can prove the mapping; on every
        other adapter this is a no-op. An unreadable position book or
        order list cannot prove the mapping either, so it fails closed the
        same way without raising the reconciliation alert: unproven is not
        the same as mismatched.
        """
        resolver = adapter.resolve_exit_position_target
        if not adapter_implements(
            adapter, BaseLiveAdapter.resolve_exit_position_target
        ):
            return False
        shared = {str(symbol).strip().upper() for symbol in shared_symbols}
        pending = {
            str(symbol).upper(): lots
            for symbol, lots in open_lots.items()
            if lots and (len(lots) > 1 or str(symbol).upper() in shared)
        }
        deployment_id = str(deployment.id)
        if not pending:
            # Nothing watched this pass: any mismatch episode tracked for
            # this deployment is over (its lots closed or went single).
            self._lot_map_grace.discard_where(
                lambda key: key[0] == deployment_id
            )
            return False
        try:
            # The resolver reads the position-id map ``get_positions``
            # refreshes; a stale map would report every lot unpositioned.
            await adapter.get_positions()
        except NotImplementedError:
            self._report_once(
                deployment_id,
                "lot_position_map",
                "Adapter cannot list broker positions; the open lots cannot "
                "be proven to map onto them, so entries are disabled "
                "(exits still evaluated)",
                deployment_id=deployment_id,
                adapter=type(adapter).__name__,
            )
            return True
        except Exception as exc:  # except-kind: money-decision
            self._report_once(
                deployment_id,
                "lot_position_map",
                "Broker positions could not be read; the open lots cannot "
                "be proven to map onto them, so entries are disabled "
                "(exits still evaluated)",
                deployment_id=deployment_id,
                error=str(exc),
            )
            return True
        blocked = False
        unresolved_symbols: set[str] = set()
        unprovable_symbols: set[str] = set()
        for symbol, lots in pending.items():
            resolved: dict[str, int] = {}
            unresolved: list[str] = []
            try:
                for lot in lots:
                    signal_id = str(lot.get("signal_id") or "").strip()
                    if not signal_id:
                        raise ValueError("open lot carries no signal id")
                    position_id = await resolver(symbol, signal_id)
                    if position_id is None:
                        # Proven: the ledger calls this lot open but no
                        # broker position resolves to its entry - the shape
                        # an unattributed close consumed from the wrong lot
                        # leaves behind.
                        unresolved.append(signal_id)
                    else:
                        resolved[signal_id] = int(position_id)
            except Exception as exc:  # except-kind: money-decision
                # Unreadable is unproven, not mismatched: fail closed on
                # entries without flagging a reconciliation that may be a
                # transient broker read failure.
                self._report_once(
                    deployment_id,
                    f"lot_position_map:{symbol}",
                    "Open position lots could not be proven to map onto "
                    "broker positions; entries are disabled (exits still "
                    "evaluated)",
                    deployment_id=deployment_id,
                    symbol=symbol,
                    error=str(exc),
                )
                blocked = True
                unprovable_symbols.add(symbol)
                continue
            position_owners: dict[int, str] = {}
            duplicate: str | None = None
            for signal_id, position_id in resolved.items():
                owner = position_owners.get(position_id)
                if owner is not None:
                    duplicate = (
                        f"lots {owner} and {signal_id} both resolve to "
                        f"broker position {position_id}"
                    )
                    break
                position_owners[position_id] = signal_id
            reasons: list[str] = []
            if unresolved:
                reasons.append(
                    f"lots with no open broker position: {sorted(unresolved)}"
                )
            if duplicate is not None:
                reasons.append(duplicate)
            if not reasons and len(resolved) != len(lots):
                reasons.append(
                    f"{len(lots)} open lots resolved to {len(resolved)} "
                    "broker positions"
                )
            mismatch = "; ".join(reasons) if reasons else None
            if mismatch is None:
                continue
            unresolved_symbols.add(symbol)
            blocked = True
            marker = (deployment_id, f"lot_position_map_mismatch:{symbol}")
            # #422: entries stay blocked from the first proven observation,
            # but the durable flag - which carries no deal_id and so no
            # booked close can ever supersede - waits out the grace so a
            # broker close still in flight to the ledger cannot halt the
            # account's entries on a race-window blip.
            if not self._lot_map_grace.observe((deployment_id, symbol)):
                continue
            if marker in self._reported:
                continue
            self._reported.add(marker)
            await asyncio.to_thread(
                flag_live_ledger_reconciliation,
                account_id=str(deployment.account_id),
                symbol=symbol,
                cause="lot_position_map_mismatch",
                detail={
                    "deployment_id": deployment_id,
                    "resolved_lots": sorted(resolved),
                    "unresolved_lots": sorted(unresolved),
                    "reason": mismatch,
                },
            )
            logger.error(
                "ALERT: internal deployment open lots do not map 1:1 "
                "onto the symbol's broker positions; a broker-side "
                "close was likely consumed from the wrong lot. Entries "
                "are disabled until the ledgers are reconciled",
                extra={
                    "data": {
                        "alert": "lot_position_map_mismatch",
                        "account_id": str(deployment.account_id),
                        "deployment_id": deployment_id,
                        "symbol": symbol,
                        "reason": mismatch,
                        "resolved_lots": sorted(resolved),
                        "unresolved_lots": sorted(unresolved),
                    }
                },
            )
        # Symbols that resolved this pass end their grace episode; the
        # still-mismatched ones keep counting. An unprovable pass neither
        # advances nor resets the episode - a flapping broker read must not
        # restart the grace for a mismatch already proven on earlier passes.
        self._lot_map_grace.discard_where(
            lambda key: key[0] == deployment_id
            and key[1] not in unresolved_symbols
            and key[1] not in unprovable_symbols
        )
        return blocked

    def _symbol_calendar(
        self, adapter: BaseLiveAdapter, symbol: str
    ) -> venue_calendar.VenueCalendar | None:
        """Venue calendar for session checks; ``None`` = venue unknown.

        Only successes are cached: a transient resolution failure must not
        disable the symbol until a restart — the next tick retries.
        """
        source = _adapter_calendar_source(adapter)
        key = (source, symbol.upper())
        if key in self._calendars:
            return self._calendars[key]
        asset_class = "crypto" if _is_crypto_symbol(symbol) else "stock"
        try:
            calendar = venue_calendar.resolve_venue_calendar(
                symbol=symbol,
                asset_class=asset_class,
                source=source or None,
                data_dir=str(DATA_DIR),
            )
        except Exception:  # except-kind: money-decision
            calendar = None
        if calendar is not None:
            self._calendars[key] = calendar
        return calendar

    # ── per-symbol evaluation ────────────────────────────────────────────

    async def _evaluate_symbol(
        self,
        *,
        adapter: BaseLiveAdapter,
        deployment: LiveDeploymentConfig,
        bundle: _StrategyBundle,
        symbol: str,
        timeframe: str,
        bar_seconds: int,
        moment: datetime,
        open_entries: dict[str, int],
        max_open_per_symbol: int,
        working_ids: set[str] | None = None,
        open_lots: dict[str, list[dict[str, Any]]] | None = None,
        hedged_book: bool = False,
    ) -> None:
        state_key = (str(deployment.id), symbol)
        # #527: wall-clock pending-entry expiry runs before every early
        # return below — a resting order dies at its expiry instant even on
        # a pass with no new bar, a closed venue or an unresolvable calendar.
        # This is also the startup/resume reconcile: the first pass after a
        # restart cancels every pending already past its absolute expiry
        # before any new signal is evaluated.
        # One snapshot serves expiry, the open-entry cap's supersede
        # exclusion and (via the pre-submit hook's own fresh read) the
        # cancel itself — no extra broker round-trip per pass. It is
        # narrowed by the SAME pass-level working-order read the cap count
        # used, so the supersede subtraction can only remove pendings the
        # count actually included (#562 re-check).
        resting_pendings = (
            await self._pending_entry_orders(
                adapter, deployment, symbol, working_ids=working_ids
            )
            or []
        )
        expired_cancelled = await self._expire_pending_entries(
            adapter,
            deployment,
            symbol,
            moment=moment,
            bar_seconds=bar_seconds,
            orders=resting_pendings,
        )
        calendar = self._symbol_calendar(adapter, symbol)
        if calendar is None:
            # The venue cannot be resolved: it may be session-bound, so
            # evaluating bars blindly is not safe. Fail closed per symbol.
            self._report_once(
                state_key[0],
                f"calendar:{state_key[1]}",
                "Internal strategy symbol has no resolvable venue calendar; "
                "session timing cannot be proven and evaluation fails closed",
                deployment_id=state_key[0],
                symbol=symbol,
            )
            return
        session_bound = not isinstance(calendar, venue_calendar.ContinuousCalendar)
        moment_ts = pd.Timestamp(moment)
        if session_bound:
            state = calendar.session_state(moment_ts)
            if state == "closed":
                # Nothing is actionable while the venue is shut; bars that
                # closed are re-evaluated at the next session open, when
                # their entries can actually fill.
                return
            if state != "open":
                self._report_once(
                    state_key[0],
                    f"calendar_unknown:{state_key[1]}",
                    "Internal strategy venue calendar cannot speak for now; "
                    "evaluation fails closed",
                    deployment_id=state_key[0],
                    symbol=symbol,
                    session_state=state,
                )
                return
        last_processed = self._last_bar.get(state_key)
        if last_processed is not None:
            # The newest bar that could carry an actionable signal opens at
            # last_processed + bar_seconds and closes one bar later. Until
            # then there is nothing new to evaluate, so skip the 1000-bar
            # fetch entirely rather than polling it every tick.
            nominal_next_close = last_processed + pd.Timedelta(
                seconds=2 * bar_seconds
            )
            if session_bound:
                # Bar grids are not contiguous across a session close: the
                # next close may fall in closed time, in which case the next
                # actionable moment is the following session open.
                wake = (
                    nominal_next_close
                    if calendar.is_trading_instant(nominal_next_close)
                    else _next_session_open(calendar, nominal_next_close)
                )
                if wake is not None and moment_ts < wake:
                    return
            elif moment_ts < nominal_next_close:
                return
        # ``get_market_data`` resolves the same way ``_adapter_serves_bars``
        # and the trailing-stop manager probe it: the base default raises
        # ``NotImplementedError``, which is the "cannot serve" branch.
        get_market_data = adapter.get_market_data
        if not adapter_implements(adapter, BaseLiveAdapter.get_market_data):
            self._report_once(
                state_key[0],
                f"market_data:{state_key[1]}",
                "Adapter cannot serve market data for this timeframe; "
                "internal strategy evaluation fails closed",
                deployment_id=state_key[0],
                symbol=symbol,
            )
            return
        try:
            frame = await get_market_data(
                symbol, timeframe=timeframe, limit=self._bar_limit
            )
        except Exception as exc:  # except-kind: money-decision
            self._report_once(
                state_key[0],
                f"market_data:{state_key[1]}",
                "Internal strategy market data fetch failed; skipping symbol",
                deployment_id=state_key[0],
                symbol=symbol,
                error=str(exc),
                exc_info=exc,
            )
            return
        try:
            prepared = _prepare_frame(frame)
        except Exception as exc:  # except-kind: money-decision
            self._report_once(
                state_key[0],
                f"frame:{state_key[1]}",
                "Internal strategy market data frame is unusable; skipping symbol",
                deployment_id=state_key[0],
                symbol=symbol,
                error=str(exc),
            )
            return
        if prepared.empty:
            return

        if session_bound:
            # Daily+ bars are closed once their *session-aware* close has
            # passed — the session close, well before the nominal
            # open+timeframe stamp would suggest. Intraday bars are closed at
            # their nominal close: the feed's bar is final then, and keeping
            # extended-hours bars in the frame is what the backtest dataset
            # contains (the downloader stores the same feed unfiltered). A
            # bar with no session overlap still produces no signal — only
            # actionability is session-gated, never the indicator input.
            closed_positions: list[int] = []
            for position in range(len(prepared)):
                bar_open = pd.Timestamp(prepared.iloc[position]["timestamp"])
                if bar_seconds < 86_400:
                    closed = (
                        bar_open + pd.Timedelta(seconds=bar_seconds) <= moment_ts
                    )
                else:
                    effective = _effective_bar_close(
                        calendar, bar_open, bar_seconds
                    )
                    closed = effective is not None and effective[0] <= moment_ts
                if closed:
                    closed_positions.append(position)
            if not closed_positions:
                return
            eval_frame = prepared.loc[closed_positions].reset_index(drop=True)
        else:
            closes = prepared["timestamp"] + pd.Timedelta(seconds=bar_seconds)
            closed_mask = closes <= moment_ts
            if not bool(closed_mask.any()):
                return
            # The strategy only ever sees closed bars — the same input the
            # engine gets. A still-forming bar is dropped before evaluation
            # so it cannot leak into indicators or signal rows.
            eval_frame = prepared.loc[
                closed_mask[closed_mask].index
            ].reset_index(drop=True)
        latest_open = pd.Timestamp(eval_frame.iloc[-1]["timestamp"])

        if last_processed is not None and latest_open <= last_processed:
            return
        if last_processed is None:
            # First evaluation (or restart): only the newest closed bar is
            # actionable. Older bars are stale by definition — never backfill.
            candidate_positions = [len(eval_frame) - 1]
        else:
            candidate_positions = [
                position
                for position in range(len(eval_frame))
                if eval_frame.iloc[position]["timestamp"] > last_processed
            ]
            if not candidate_positions:
                return

        # Run the strategy once over the closed-bar window — the same call
        # shape the engine makes — then read the candidate rows. The call,
        # normalization and signals-frame read run on a worker thread: over up
        # to 1000 bars per symbol they would otherwise block the daemon's
        # event loop (listeners, stream handlers, kill-switch paths) for the
        # whole evaluation. Bundles are per-deployment and evaluations are
        # sequential, so the shared engine state stays single-threaded.
        def _run_strategy_eval() -> tuple[Any, Any, pd.DataFrame | None]:
            output = bundle.engine._call_strategy(bundle.generate_signals, eval_frame)
            norm_entries, norm_exits, _indicators, _drawings = (
                bundle.engine._normalize_strategy_output(output, eval_frame)
            )
            return norm_entries, norm_exits, bundle.engine._signals_frame

        try:
            entries, exits, signals_frame = await asyncio.to_thread(
                _run_strategy_eval
            )
        except Exception as exc:  # except-kind: money-decision
            self._report_once(
                state_key[0],
                f"strategy_eval:{state_key[1]}",
                "Internal strategy evaluation failed; skipping symbol",
                deployment_id=state_key[0],
                symbol=symbol,
                error=str(exc),
            )
            return

        intents: list[tuple[int, TradeSignal]] = []
        # (#601) A bar skipped for an unusable close must NOT be consumed:
        # its entry/exit intents were never emitted, so the cursor holds at
        # the last consumed bar and the next pass re-evaluates it (bars that
        # were evaluated re-emit identical idempotency keys — the persisted
        # key dedups them). ``hold_open`` stays ``None`` only when the
        # skipped bar is the first-ever candidate, in which case the cursor
        # is left unset so the newest bar is retried next pass.
        saw_unusable_skip = False
        hold_open: pd.Timestamp | None = None
        prev_candidate_open = last_processed
        # A signal is actionable only while the next bar is still forming:
        # grace for feed/tick jitter plus a small feed-lag allowance — never
        # a full extra bar, which would let a signal trade an hour late.
        feed_lag = min(
            SUBMIT_FEED_LAG_CAP_SECONDS,
            SUBMIT_FEED_LAG_BAR_FRACTION * bar_seconds,
        )
        max_age = pd.Timedelta(seconds=SUBMIT_GRACE_SECONDS + feed_lag)
        for position in candidate_positions:
            bar_open_ts = pd.Timestamp(eval_frame.iloc[position]["timestamp"])
            candidate_prev_open = prev_candidate_open
            prev_candidate_open = bar_open_ts
            if session_bound:
                effective = _effective_bar_close(calendar, bar_open_ts, bar_seconds)
                if effective is None:
                    continue
                close_time, hits_session_end = effective
                if hits_session_end:
                    # The bar's data ends at the session close; the order can
                    # only fill at the next session open (engine parity), so
                    # the actionable window opens there.
                    next_open = _next_session_open(calendar, close_time)
                    deadline = (
                        next_open if next_open is not None else close_time
                    ) + max_age
                else:
                    deadline = close_time + max_age
                if moment_ts > deadline:
                    # Stale bar: never trade it. Still counts as processed
                    # so the runner does not reconsider it every tick.
                    continue
            else:
                close_time = _bar_close_time(bar_open_ts, bar_seconds)
                if moment_ts - close_time > max_age:
                    # Stale bar: never trade it. Still counts as processed so
                    # the runner does not reconsider it every tick.
                    continue
            row = eval_frame.iloc[position]
            signal_row = (
                signals_frame.iloc[position]
                if signals_frame is not None
                else pd.Series(dtype=object)
            )
            merged_row = row.combine_first(signal_row)
            raw_close = merged_row["close"]
            try:
                close_price = float(raw_close)
                usable_close = (
                    not is_bool_value(raw_close)
                    and pd.notna(close_price)
                    and math.isfinite(close_price)
                    and close_price > 0
                )
            except (TypeError, ValueError, ArithmeticError):
                # ArithmeticError covers OverflowError: ``float(10**400)``
                # and unparsable Decimals raise it, not ValueError — same
                # tuple as ``daemon._broker_position_qty`` (pre-mortem on
                # #601).
                usable_close = False
            if not usable_close:
                # (#601) ``float(True)`` is ``1.0`` and ``inf`` passed the
                # ``<= 0`` check — a malformed broker bar must never size an
                # order. The whole bar is skipped (entry AND exit): an exit's
                # TradeSignal still needs a positive finite ``entry_price``,
                # so neither intent can be emitted honestly — the same skip
                # NaN/unparseable closes always had, now reported once per
                # bar instead of silently (pre-mortem finding). The position's
                # broker-side protective stop still guards it.
                self._report_once(
                    state_key[0],
                    f"unusable_close:{state_key[1]}:{int(close_time.timestamp() // 900)}",
                    "Internal strategy bar has an unusable close; the bar's "
                    "entry and exit signals are skipped",
                    deployment_id=state_key[0],
                    symbol=symbol,
                    bar_open=_iso(bar_open_ts),
                    close_raw=repr(raw_close),
                    level="warning",
                )
                saw_unusable_skip = True
                if hold_open is None:
                    hold_open = candidate_prev_open
                continue
            open_time = pd.Timestamp(eval_frame.iloc[position]["timestamp"])
            common_metadata: dict[str, Any] = {
                "source": "internal",
                "signal_timestamp": _iso(close_time),
                "internal_bar_open": _iso(open_time),
                "internal_bar_close": _iso(close_time),
                "internal_strategy": deployment.strategy_name,
            }
            if bool(exits.iloc[position]):
                lots = list((open_lots or {}).get(symbol.upper(), ()))
                if len(lots) > 1 or (hedged_book and lots):
                    # #382/#422: the strategy's exits signal closes every open
                    # position of this deployment and symbol — the same
                    # all-positions close the native engine performs. Emit one
                    # targeted exit per filled lot so each order names the
                    # entry it closes (stable idempotency per lot) and a
                    # hedging broker can address the right position - on a
                    # proven-hedging book that is EVERY filled lot, a single
                    # one included, because an untargeted exit there can never
                    # prove which position is its own. On every other book a
                    # single lot keeps the untargeted shape. Lots that are
                    # still unfilled working orders have no position to close
                    # and are not listed here.
                    for lot in lots:
                        target_signal_id = str(lot.get("signal_id") or "")
                        if not target_signal_id:
                            continue
                        exit_metadata = dict(common_metadata)
                        exit_metadata.update(exit_intent_metadata(FULL_EXIT))
                        exit_metadata["exit_target_signal_id"] = target_signal_id
                        exit_metadata["idempotency_key"] = _intent_idempotency_key(
                            deployment,
                            symbol,
                            timeframe,
                            close_time,
                            kind=f"exit:{target_signal_id}",
                        )
                        intents.append(
                            (
                                position,
                                TradeSignal(
                                    action="sell",
                                    symbol=symbol,
                                    entry_price=close_price,
                                    stop_loss=None,
                                    take_profit=None,
                                    timeframe=timeframe,
                                    metadata=exit_metadata,
                                ),
                            )
                        )
                else:
                    exit_metadata = dict(common_metadata)
                    exit_metadata.update(exit_intent_metadata(FULL_EXIT))
                    exit_metadata["idempotency_key"] = _intent_idempotency_key(
                        deployment, symbol, timeframe, close_time, kind="exit"
                    )
                    intents.append(
                        (
                            position,
                            TradeSignal(
                                action="sell",
                                symbol=symbol,
                                entry_price=close_price,
                                stop_loss=None,
                                take_profit=None,
                                timeframe=timeframe,
                                metadata=exit_metadata,
                            ),
                        )
                    )
            # ``max_open_per_symbol == 0`` means entries are disabled for this
            # deployment (cap or ledger unreadable): exits still flow, entries
            # do not — the fail-closed direction for new exposure.
            if max_open_per_symbol > 0 and bool(entries.iloc[position]):
                # #527: the engine's pending-entry contract (#525) is honoured
                # live — a non-MARKET spec emits a resting-order signal the
                # adapter translates, never a degraded market entry. A broker
                # that cannot carry protection on a resting entry is refused
                # loudly here (and again at the gate and the adapter).
                try:
                    # Only the order type, level and expiry bounds (indices
                    # 0-3) are consumed below. ``expires_index`` is a
                    # relative eval-frame index, NOT the engine's absolute
                    # bar index — ``expires_index - position`` is the
                    # strategy's ``entry_expiry_bars``.
                    pending_spec = bundle.engine._entry_order_spec(
                        merged_row, position
                    )
                except Exception as exc:  # except-kind: money-decision
                    # Deliberately broad: any spec failure skips ONLY this
                    # entry. A narrower catch would let an unexpected
                    # exception escape the per-position loop and discard
                    # the symbol's already-queued exit intents for the
                    # tick. ``exc_type`` keeps a programming error
                    # distinguishable from malformed signal keys.
                    self._report_once(
                        state_key[0],
                        f"pending_entry_invalid:{_iso(open_time)}",
                        "Internal strategy entry carries unreadable "
                        "pending-entry keys; the signal is skipped",
                        deployment_id=state_key[0],
                        symbol=symbol,
                        bar_open=_iso(open_time),
                        error=str(exc),
                        exc_type=type(exc).__name__,
                        level="warning",
                    )
                    continue
                pending_order_type = pending_spec[0]
                is_pending_entry = pending_order_type is not OrderType.MARKET
                pending_metadata: dict[str, Any] = {}
                entry_reference = close_price
                if is_pending_entry:
                    if pending_order_type.value not in (
                        adapter.pending_entry_order_types
                    ):
                        self._report_once(
                            state_key[0],
                            f"pending_unsupported:{state_key[1]}",
                            "Internal strategy entry asks for a resting "
                            f"{pending_order_type.value} order at "
                            f"{pending_spec[1]!r}; the adapter cannot carry "
                            "protective SL/TP on that order type, so the "
                            "signal is skipped instead of entering at market",
                            deployment_id=state_key[0],
                            symbol=symbol,
                            bar_open=_iso(open_time),
                            entry_order_type=pending_order_type.value,
                            entry_level=pending_spec[1],
                            adapter=type(adapter).__name__,
                            level="warning",
                        )
                        continue
                    pending_level = pending_spec[1]
                    if pending_level is None:
                        # Engine contract: a non-MARKET spec always carries
                        # its level; anything else is unreadable signal data.
                        self._report_once(
                            state_key[0],
                            f"pending_entry_no_level:{state_key[1]}",
                            "Internal strategy pending entry carries no "
                            "level; the signal is skipped",
                            deployment_id=state_key[0],
                            symbol=symbol,
                            bar_open=_iso(open_time),
                            entry_order_type=pending_order_type.value,
                            level="warning",
                        )
                        continue
                    level = float(pending_level)
                    # Sizing and level resolution run against the resting
                    # level, the same reference the engine records on the
                    # pending order — never the signal bar's close.
                    entry_reference = level
                    pending_metadata = {
                        PENDING_ENTRY_ORDER_TYPE_KEY: pending_order_type.value,
                        PENDING_ENTRY_LEVEL_KEY: level,
                    }
                    expires_index = pending_spec[2]
                    bar_count_expiry: pd.Timestamp | None = None
                    if expires_index is not None and expires_index <= position:
                        # expiry_bars would be < 1 — a contract the gate's
                        # parser refuses. Skip the entry cleanly instead of
                        # emitting a signal that can only fail at submission.
                        self._report_once(
                            state_key[0],
                            f"pending_expiry_before_signal:{_iso(open_time)}",
                            "Internal strategy pending entry expires on or "
                            "before its signal bar; the signal is skipped",
                            deployment_id=state_key[0],
                            symbol=symbol,
                            bar_open=_iso(open_time),
                            expires_index=expires_index,
                            position=position,
                            level="warning",
                        )
                        continue
                    if (
                        expires_index is not None
                        and int(expires_index - position)
                        > PENDING_ENTRY_MAX_EXPIRY_BARS
                    ):
                        # A bar count above the gate's cap would overflow the
                        # absolute expiry below (``pd.Timedelta``) and escape
                        # this loop, discarding the symbol's already-queued
                        # exits with it. Skip only this entry (Opus bundle
                        # 129 B1); the engine accepts such counts, live does
                        # not (documented divergence).
                        self._report_once(
                            state_key[0],
                            f"pending_expiry_above_cap:{_iso(open_time)}",
                            "Internal strategy pending entry's bar-count "
                            "expiry exceeds the live cap; the signal is "
                            "skipped",
                            deployment_id=state_key[0],
                            symbol=symbol,
                            bar_open=_iso(open_time),
                            expiry_bars=int(expires_index - position),
                            max_expiry_bars=PENDING_ENTRY_MAX_EXPIRY_BARS,
                            level="warning",
                        )
                        continue
                    if expires_index is not None:
                        expiry_bars = int(expires_index - position)
                        pending_metadata[PENDING_ENTRY_EXPIRY_BARS_KEY] = (
                            expiry_bars
                        )
                        pending_metadata[PENDING_ENTRY_BAR_OPEN_KEY] = _iso(
                            open_time
                        )
                        # #527 review: bar-count expiry is converted to an
                        # absolute instant AT PLACEMENT so the sweep never
                        # depends on the feed's history length. The engine
                        # lets the order fill through the bar ``expiry_bars``
                        # places after the signal bar and retires it once
                        # that bar closes — ``bar_open + (expiry_bars + 1)``
                        # bars on the nominal bar grid (session-bound
                        # symbols approximate session gaps; documented).
                        bar_count_expiry = open_time + pd.Timedelta(
                            seconds=(expiry_bars + 1) * bar_seconds
                        )
                        if session_bound:
                            # Documented divergence (#527): the bar-count
                            # expiry runs on the nominal bar grid, so
                            # session gaps are approximated, not counted —
                            # surface it once per symbol instead of letting
                            # live/backtest expiry parity silently differ.
                            self._report_once(
                                state_key[0],
                                # Keyed per deployment: two deployments may
                                # trade the same session-bound symbol, and a
                                # symbol-only key would silence the second
                                # one's warning for the process lifetime.
                                f"pending_bar_expiry_session:{state_key[0]}:{symbol}",
                                "Internal strategy pending entry uses a "
                                "bar-count expiry on a session-bound "
                                "symbol; the absolute expiry approximates "
                                "session gaps on the nominal bar grid",
                                level="warning",
                                deployment_id=state_key[0],
                                symbol=symbol,
                                bar_open=_iso(open_time),
                                expiry_bars=expiry_bars,
                            )
                    expires_time = pending_spec[3]
                    explicit_expiry = (
                        pd.Timestamp(expires_time)
                        if expires_time is not None
                        else None
                    )
                    effective_expiries = [
                        expiry
                        for expiry in (bar_count_expiry, explicit_expiry)
                        if expiry is not None
                    ]
                    if effective_expiries:
                        # The engine expires at the EARLIEST bound: the
                        # persisted absolute instant is the minimum of the
                        # bar-count conversion and the explicit expiry.
                        pending_metadata[PENDING_ENTRY_EXPIRY_TIME_KEY] = _iso(
                            min(effective_expiries)
                        )
                try:
                    direction = bundle.engine._resolve_direction(merged_row)
                except Exception as exc:  # except-kind: money-decision
                    logger.warning(
                        "Internal strategy entry has an unresolvable direction; skipping",
                        extra={
                            "data": {
                                "alert": "internal_entry_direction_unresolvable",
                                "deployment_id": state_key[0],
                                "symbol": symbol,
                                "bar_open": _iso(open_time),
                                "error": str(exc),
                            }
                        },
                    )
                    continue
                try:
                    stop_loss, tp_levels = bundle.engine._extract_levels(merged_row)
                except Exception as exc:  # except-kind: money-decision
                    logger.warning(
                        "Internal strategy entry levels are unreadable; skipping",
                        extra={
                            "data": {
                                "alert": "internal_entry_levels_unreadable",
                                "deployment_id": state_key[0],
                                "symbol": symbol,
                                "bar_open": _iso(open_time),
                                "error": str(exc),
                            }
                        },
                    )
                    continue
                if _has_sizing_only_stop_fields(merged_row):
                    # Engine sizing hints cannot become a live stop and the
                    # live path cannot reproduce the engine's sizing math.
                    self._report_once(
                        state_key[0],
                        f"sizing_stop:{state_key[1]}",
                        "Internal strategy entry carries sizing-only stop fields "
                        "(sizing_sl_price/sizing_stop/sizing_sl/stop_distance); "
                        "the live path cannot honor them and the signal is skipped",
                        deployment_id=state_key[0],
                        symbol=symbol,
                    )
                    continue
                if len(tp_levels) > 1 or (
                    tp_levels and float(tp_levels[0].get("fraction", 1.0)) < 1.0
                ):
                    # The live bracket carries a single full-size take profit.
                    # Emitting only the first level would silently drop the
                    # native engine's partial-exit ladder, so this entry fails
                    # closed.
                    self._report_once(
                        state_key[0],
                        f"multi_tp:{state_key[1]}",
                        "Internal strategy entry has multiple or partial "
                        "take-profit levels; the live path supports one full-size "
                        "level and the signal is skipped",
                        deployment_id=state_key[0],
                        symbol=symbol,
                        tp_levels=[level.get("name") for level in tp_levels],
                    )
                    continue
                fallback_stop = False
                if stop_loss is None:
                    # Maintainer decision (a): a strategy without a stop gets
                    # a broker stop at the engine's fallback distance —
                    # fallback_stop_pct of the entry price, the same fallback
                    # the engine uses for sizing (one implementation, G03).
                    # Live never runs unprotected.
                    stop_loss = bundle.engine._risk_engine.fallback_stop(
                        action=direction, entry_price=entry_reference
                    )
                    fallback_stop = True
                symbol_key = symbol.upper()
                raw_open_count = int(open_entries.get(symbol_key, 0))
                # #562 review: pendings count toward the cap like any
                # unfilled entry (#360 rules included), EXCEPT the working
                # ones this signal's pre-submit supersede retires — counting
                # those would refuse the cancel/replace the engine allows.
                # ``resting_pendings`` is narrowed by the same pass-level
                # working read the count used, so every row subtracted here
                # was counted; a filled-but-unbooked pending is not working
                # and keeps counting. The subtraction is clamped to this
                # symbol's own count so it can never go negative — and the
                # engine-wide total below subtracts exactly what the
                # per-symbol clamp removed, never more.
                superseded_pendings = min(
                    self._superseded_pending_count(
                        resting_pendings,
                        is_pending_entry=is_pending_entry,
                        action="buy" if direction == "LONG" else "sell",
                    ),
                    raw_open_count,
                )
                open_count = raw_open_count - superseded_pendings
                if open_count >= max_open_per_symbol:
                    # The deployment already holds the configured number of
                    # open entries on this symbol; the runner does not
                    # pyramid beyond the cap. Exits on the same bar still go
                    # out.
                    self._report_once(
                        state_key[0],
                        f"already_open:{state_key[1]}",
                        "Internal strategy entry skipped: the deployment "
                        f"already holds {open_count} open entries on this "
                        f"symbol (cap {max_open_per_symbol})",
                        deployment_id=state_key[0],
                        symbol=symbol,
                        open_entries=open_count,
                        max_open_per_symbol=max_open_per_symbol,
                        level="warning",
                    )
                    continue
                total_open = (
                    sum(open_entries.values()) - (raw_open_count - open_count)
                )
                if total_open >= TRADE_ENGINE_MAX_POSITIONS:
                    self._report_once(
                        state_key[0],
                        f"max_positions:{state_key[1]}",
                        "Internal strategy entry skipped: the deployment "
                        f"already holds {total_open} open entries "
                        f"(engine limit {TRADE_ENGINE_MAX_POSITIONS})",
                        deployment_id=state_key[0],
                        symbol=symbol,
                        open_entries_by_symbol=dict(open_entries),
                        level="warning",
                    )
                    continue
                take_profit = (
                    float(tp_levels[0]["price"]) if tp_levels else None
                )
                entry_metadata = dict(common_metadata)
                entry_metadata["internal_direction"] = direction
                entry_metadata.update(pending_metadata)
                # #562 decision (k)(a): name the counted pendings this signal
                # supersedes so the entry gate frees exactly their account
                # and deployment cap slots. Only when the per-symbol clamp
                # subtracted something; the pre-submit hook still refuses
                # unless their cancel is proven.
                if superseded_pendings:
                    entry_metadata[PENDING_ENTRY_SUPERSEDES_KEY] = sorted(
                        str(order.signal_id)
                        for order in self._superseded_counted_pendings(
                            resting_pendings,
                            is_pending_entry=is_pending_entry,
                            action="buy" if direction == "LONG" else "sell",
                        )
                    )
                if fallback_stop:
                    entry_metadata["internal_stop_source"] = "fallback_pct"
                if take_profit is None:
                    # No TP level: the strategy's own exits signal is its exit
                    # mechanism — the same unbounded-TP policy the promotion
                    # path stamps for Discord signals without a target.
                    entry_metadata["take_profit_policy"] = UNBOUNDED_TP_POLICY
                entry_metadata["idempotency_key"] = _intent_idempotency_key(
                    deployment, symbol, timeframe, close_time, kind=f"entry:{direction}"
                )
                intents.append(
                    (
                        position,
                        TradeSignal(
                            action="buy" if direction == "LONG" else "sell",
                            symbol=symbol,
                            entry_price=entry_reference,
                            stop_loss=stop_loss,
                            take_profit=take_profit,
                            timeframe=timeframe,
                            metadata=entry_metadata,
                        ),
                    )
                )

        # Advance the cursor before submitting: a crash mid-submit must not
        # re-emit this bar's intents on restart (the persisted idempotency key
        # is the second layer for the intents that did reach the broker). A
        # bar skipped for an unusable close holds the cursor at the last
        # consumed bar instead, so its signals are re-evaluated while they
        # are still fresh rather than lost for good (pre-mortem on #601).
        if saw_unusable_skip:
            if hold_open is not None:
                self._last_bar[state_key] = hold_open
        else:
            self._last_bar[state_key] = latest_open

        has_exit_intent = any(
            str((signal.metadata or {}).get("signal_intent") or "")
            == SIGNAL_INTENT_EXIT
            for _position, signal in intents
        )
        # #562 pre-mortem: every ref THIS pass's own sweeps retire is
        # accumulated, so the same-bar re-entry's supersede hook can tell its
        # pass's cancellation from a vanishing working list (a phantom fill).
        # The expiry sweep's refs arrive as ``expired_cancelled``; the #382
        # exit sweep's arrive here.
        pass_retired_refs: set[str] = set()
        if has_exit_intent:
            # #382 maintainer default: a strategy exit retires this
            # deployment's still-working entry orders for the symbol first,
            # so a late fill cannot open a lot the exit already closed past.
            pass_retired_refs |= await self._cancel_working_entry_orders(
                adapter, deployment, symbol
            )

        exit_cancel_bars: set[str] = set()
        # Set once a pending entry is submitted (or may have reached the
        # broker) earlier in THIS pass: only then can an exit bar still find
        # a resting pending the pre-loop ledger sweep could not see. Without
        # it the in-loop sweep would re-cancel the same persisted refs the
        # pre-loop sweep already retired.
        pending_submitted_this_pass = False
        for _position, signal in intents:
            signal_metadata = signal.metadata or {}
            pre_submit: PreSubmitHook | None = None
            if is_exit_order(signal.action, signal_metadata):
                # #527 engine parity: an exits signal retires every resting
                # pending entry created on an EARLIER bar — including one
                # submitted earlier in THIS pass, which the pre-loop sweep
                # could not see (it was not persisted yet). Once per exit
                # bar; the sweep is a no-op when nothing unfilled remains.
                # Same-bar entries are appended after the exit, so they are
                # never caught by this cancel.
                exit_bar = str(
                    signal_metadata.get("internal_bar_close")
                    or signal_metadata.get("internal_bar_open")
                    or ""
                )
                if (
                    pending_submitted_this_pass
                    and exit_bar
                    and exit_bar not in exit_cancel_bars
                ):
                    exit_cancel_bars.add(exit_bar)
                    pass_retired_refs |= await self._cancel_working_entry_orders(
                        adapter, deployment, symbol
                    )
            else:
                # #527 + review decision (c): validate first, then
                # cancel/replace. The supersede runs inside the daemon's
                # submission section via ``pre_submit`` — after sizing, the
                # entry gate, every halt re-check and the pre-submit caps —
                # so a signal refused anywhere upstream leaves the resting
                # pending it would have superseded untouched, exactly like
                # the backtest engine. A pending entry replaces every
                # resting pending for the symbol; a market entry cancels
                # opposite-side pendings only. When the cancel cannot be
                # proven complete the hook refuses the entry rather than
                # risking a coexistence the engine never allows.
                pre_submit = self._pending_supersede_hook(
                    adapter,
                    deployment,
                    symbol,
                    signal,
                    counted=[
                        order
                        for order in resting_pendings
                        if not (
                            self._pending_order_refs(order)
                            & (expired_cancelled | pass_retired_refs)
                        )
                    ],
                )
            try:
                outcome = await self._submit_signal(
                    adapter, deployment, signal, pre_submit
                )
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # except-kind: money-decision
                self._note_submit_failure(
                    state_key,
                    symbol,
                    signal,
                    message="Internal strategy signal submission failed",
                    error=str(exc),
                )
                continue
            if outcome in _SUBMIT_OK_OUTCOMES:
                self._submit_failures.pop(state_key, None)
            else:
                # A refusal is not an exception, but it is still a signal that
                # never reached the broker — it counts toward the same
                # escalation so a permanently refused deployment surfaces.
                self._note_submit_failure(
                    state_key,
                    symbol,
                    signal,
                    message="Internal strategy signal was not submitted",
                    level="warning",
                    outcome=str(outcome),
                )
            if (
                is_pending_entry_signal(signal_metadata)
                and outcome in _SUBMIT_MAY_HAVE_REACHED_BROKER
            ):
                pending_submitted_this_pass = True
            if (
                (signal.metadata or {}).get("internal_direction")
                and outcome in _SUBMIT_MAY_HAVE_REACHED_BROKER
            ):
                # Count the submitted entry against this pass's caps so a
                # second entry on the same symbol later in the same pass
                # cannot slip past the per-symbol or engine limits. The
                # persisted ledger recounts it on the next pass.
                open_entries[symbol.upper()] = (
                    open_entries.get(symbol.upper(), 0) + 1
                )

    async def run_once(
        self,
        deployments: Iterable[LiveDeploymentConfig],
        adapters: Mapping[str, BaseLiveAdapter],
        *,
        now: datetime | None = None,
    ) -> None:
        """One evaluation pass over every eligible ACTIVE internal deployment."""
        deployments = list(deployments)
        # #422: which (account, symbol) pairs more than one position-holding
        # deployment covers - the shared hedged symbols whose exits must be
        # pinned and whose single lots the orphan guard must prove.
        symbol_coverage = _account_symbol_coverage(deployments)
        for deployment in deployments:
            if (
                adapters.get(str(deployment.account_id)) is not None
                or not _deployment_is_active_internal(deployment)
                or not _internal_runner_opted_in(deployment)
            ):
                # The outage episode is over (#605): the adapter is back or the
                # runner no longer manages the deployment. The next one starts
                # with a full grace and is reported again.
                self._no_adapter_grace.discard(str(deployment.id))
                self._reported.discard((str(deployment.id), "active_no_adapter"))
            if not _deployment_is_active_internal(deployment):
                # #562 decision (e): a non-ACTIVE internal deployment's
                # resting pendings are still live exposure — a PAUSED
                # deployment gets no exits from this runner, so a GTC
                # pending placed before the pause could fill later and
                # open a position nothing manages. STOPPED deployments are
                # covered by the daemon's cancel-and-flatten enforcement;
                # every other non-ACTIVE internal status is swept here.
                if (
                    _deployment_is_internal_source(deployment)
                    and str(deployment.status or "").strip().upper() != "STOPPED"
                ):
                    paused_adapter = adapters.get(str(deployment.account_id))
                    if paused_adapter is not None:
                        if await self._sweep_paused_pending_entries(
                            paused_adapter, deployment, reason="paused"
                        ):
                            self._report_once(
                                str(deployment.id),
                                "unmanaged_pending_sweep:paused",
                                "Internal deployment is paused; its resting "
                                "pending entries were cancelled because "
                                "nothing manages them",
                                deployment_id=str(deployment.id),
                            )
                    else:
                        # No adapter can serve the sweep, but a GTC pending
                        # placed before the pause may still rest at the
                        # broker — name the gap once instead of skipping
                        # silently (#562 pre-mortem).
                        self._report_once(
                            str(deployment.id),
                            "paused_pending_no_adapter",
                            "Internal deployment is paused but its account "
                            "has no connected adapter; resting pending "
                            "entries cannot be cancelled and may fill "
                            "unmanaged",
                            deployment_id=str(deployment.id),
                        )
                continue
            if not _internal_runner_opted_in(deployment):
                # Maintainer decision (e): existing ACTIVE internal
                # deployments stay inert until an operator opts in per
                # deployment. One report per deployment, then silence.
                self._report_once(
                    str(deployment.id),
                    "opt_in",
                    "Internal deployment is ACTIVE but has not opted into the "
                    "internal strategy runner; set settings."
                    f"{INTERNAL_RUNNER_ENABLED_KEY}=true to enable it",
                    deployment_id=str(deployment.id),
                    level="warning",
                )
                # #562 decision (h): opting out stops the runner managing
                # this deployment, so a resting pending it placed earlier
                # would fill into a position nothing manages — same
                # rationale as the PAUSED sweep. No adapter means nothing
                # can be cancelled; the deployment is reported and skipped.
                opted_out_adapter = adapters.get(str(deployment.account_id))
                if opted_out_adapter is not None and (
                    await self._sweep_paused_pending_entries(
                        opted_out_adapter, deployment, reason="opted_out"
                    )
                ):
                    self._report_once(
                        str(deployment.id),
                        "unmanaged_pending_sweep:opted_out",
                        "Internal deployment is not opted into the strategy "
                        "runner; its resting pending entries were cancelled "
                        "because nothing manages them",
                        deployment_id=str(deployment.id),
                    )
                continue
            adapter = adapters.get(str(deployment.account_id))
            if adapter is None:
                self._report_missing_adapter(deployment)
                continue
            deployment_id = str(deployment.id)
            try:
                if STRATEGY_PARAMETERS_KEY in (deployment.settings or {}):
                    # Nothing applies this override on the internal path; the
                    # strategy always runs its STRATEGY_META defaults.
                    raise ValueError(
                        f"settings.{STRATEGY_PARAMETERS_KEY} is not applied by "
                        "the internal strategy runner; promote the parameters "
                        "by writing them into STRATEGY_META"
                    )
                if deployment_signal_processor_name(deployment):
                    raise ValueError(
                        "signal_processor configuration is not applied by the "
                        "internal strategy runner; remove it from signal_config"
                    )
                timeframe = normalize_timeframe(deployment.timeframe)
                if timeframe not in VALID_TIMEFRAMES:
                    raise ValueError(f"unsupported timeframe {deployment.timeframe!r}")
                bar_seconds = timeframe_seconds(timeframe)
                if not bar_seconds:
                    raise ValueError(f"timeframe {timeframe!r} has no bar length")
                symbols = _deployment_symbols(deployment)
            except Exception as exc:  # except-kind: money-decision
                self._report_once(
                    deployment_id,
                    "deployment_config",
                    "Internal deployment configuration is unusable; skipping",
                    deployment_id=str(deployment.id),
                    error=str(exc),
                )
                # #562 decision (h): an unusable config skips evaluation
                # entirely, so resting pendings placed earlier are unmanaged
                # — cancel them through the same sweep path.
                if await self._sweep_paused_pending_entries(
                    adapter, deployment, reason="unusable_config"
                ):
                    self._report_once(
                        deployment_id,
                        "unmanaged_pending_sweep:unusable_config",
                        "Internal deployment configuration is unusable; its "
                        "resting pending entries were cancelled because "
                        "nothing manages them",
                        deployment_id=deployment_id,
                        error=str(exc),
                    )
                continue
            # #562 pre-mortem: a pending resting on a symbol the deployment
            # no longer lists is unreachable by ``_evaluate_symbol`` — sweep
            # it before evaluation, whether or not the adapter can serve
            # bars and whether or not the configured set is empty (an empty
            # set orphans every resting pending).
            await self._sweep_orphaned_pending_entries(adapter, deployment, symbols)
            if not _adapter_serves_bars(adapter, timeframe):
                self._report_once(
                    deployment_id,
                    f"adapter_bars:{timeframe}",
                    "Adapter cannot serve market data for this timeframe; "
                    "internal strategy evaluation fails closed",
                    deployment_id=deployment_id,
                    account_id=str(deployment.account_id),
                    adapter=type(adapter).__name__,
                    timeframe=timeframe,
                )
                # #562 decision (h): no bars means no expiry sweep and no
                # supersede — resting pendings are unmanaged; cancel them
                # through the same sweep path.
                if await self._sweep_paused_pending_entries(
                    adapter, deployment, reason="adapter_cannot_serve_bars"
                ):
                    self._report_once(
                        deployment_id,
                        "unmanaged_pending_sweep:adapter_cannot_serve_bars",
                        "Adapter cannot serve market data for this "
                        "deployment's timeframe; its resting pending "
                        "entries were cancelled because nothing manages "
                        "them",
                        deployment_id=deployment_id,
                    )
                continue
            if not symbols:
                continue
            bundle = self._bundle(deployment, timeframe)
            if bundle is None:
                # #562 decision (h): a strategy that cannot be resolved,
                # read or loaded skips evaluation entirely — no expiry
                # sweep, no supersede — so resting pendings are unmanaged;
                # cancel them through the same sweep path.
                if await self._sweep_paused_pending_entries(
                    adapter, deployment, reason="strategy_load_failure"
                ):
                    self._report_once(
                        deployment_id,
                        "unmanaged_pending_sweep:strategy_load_failure",
                        "Internal deployment strategy cannot be loaded; its "
                        "resting pending entries were cancelled because "
                        "nothing manages them",
                        deployment_id=deployment_id,
                    )
                continue
            # Entry caps need the configured per-symbol limit AND a readable
            # ledger. When either is unusable the deployment's *entries* are
            # disabled — but exits must keep flowing: skipping the whole
            # deployment would leave open positions bounded only by the
            # broker stop. ``max_open_per_symbol = 0`` is the
            # entries-disabled marker ``_evaluate_symbol`` checks.
            try:
                max_open_per_symbol = _max_open_per_symbol(deployment, bundle)
            except Exception as exc:  # except-kind: money-decision
                self._report_once(
                    deployment_id,
                    "open_position_cap",
                    "Internal deployment open-position cap is unusable; "
                    "entries are disabled and exits still evaluated",
                    deployment_id=deployment_id,
                    error=str(exc),
                )
                max_open_per_symbol = 0
            if max_open_per_symbol > 1:
                refusal = await _multi_lot_cap_refusal(adapter, max_open_per_symbol)
                if refusal is not None:
                    self._report_once(
                        deployment_id,
                        "open_position_cap",
                        refusal,
                        deployment_id=deployment_id,
                        account_id=str(deployment.account_id),
                        adapter=type(adapter).__name__,
                        max_open_per_symbol=max_open_per_symbol,
                        level="warning",
                    )
                    max_open_per_symbol = 0
            open_entries: dict[str, int] = {}
            open_lots: dict[str, list[dict[str, Any]]] | None = None
            # The pass-level broker working-order snapshot the open-entry
            # count is built from. ``None`` means it was never fetched (no
            # unfilled refs, entries disabled, or the read failed), so the
            # per-symbol pending read falls back to its own probe — the cap
            # can only subtract pendings this same snapshot counted.
            broker_working_ids: set[str] | None = None
            if max_open_per_symbol > 0:
                try:
                    unfilled_refs = await asyncio.to_thread(
                        list_live_deployment_unfilled_entry_order_refs, deployment_id
                    )
                except Exception as exc:  # except-kind: money-decision
                    # Same fail-closed shape as the counts read below: an
                    # unguarded raise here would leave run_once and skip exit
                    # evaluation for this deployment AND every deployment
                    # after it in the snapshot.
                    self._report_once(
                        deployment_id,
                        "ledger",
                        "Internal deployment unfilled-entry ledger is "
                        "unreadable; entry caps cannot be enforced so entries "
                        "are disabled (exits still evaluated)",
                        deployment_id=deployment_id,
                        error=str(exc),
                    )
                    max_open_per_symbol = 0
                    unfilled_refs = set()
                working_ids: set[str] = set()
                held_symbols: set[str] | None = None
                if max_open_per_symbol > 0 and unfilled_refs:
                    # An entry with no fills counts as open only while the
                    # broker still lists its order — a dead unfilled order
                    # must not lock the symbol forever. The broker read
                    # happens only when such rows exist.
                    fetched = await self._working_order_ids(adapter, deployment)
                    if fetched is None:
                        max_open_per_symbol = 0
                    else:
                        working_ids = fetched
                        broker_working_ids = fetched
                        if unfilled_refs - working_ids:
                            # Some unfilled entry is no longer working: it is
                            # either dead or filled-but-unbooked, and only
                            # the account's positions can tell them apart.
                            held = await self._broker_held_symbols(
                                adapter, deployment
                            )
                            if held is None:
                                max_open_per_symbol = 0
                            elif held:
                                held_symbols = await self._drop_proven_foreign_symbols(
                                    adapter, deployment, held, working_ids
                                )
                            else:
                                held_symbols = held
                if max_open_per_symbol > 0:
                    try:
                        open_entries = await asyncio.to_thread(
                            list_live_deployment_open_entry_counts_by_symbol,
                            deployment_id,
                            working_ids,
                            held_symbols,
                        )
                    except Exception as exc:  # except-kind: money-decision
                        # Without the ledger the entry caps cannot be
                        # enforced; entries are disabled rather than traded
                        # uncapped, and exits still flow.
                        self._report_once(
                            deployment_id,
                            "ledger",
                            "Internal deployment ledger is unreadable; entry "
                            "caps cannot be enforced so entries are disabled "
                            "(exits still evaluated)",
                            deployment_id=deployment_id,
                            error=str(exc),
                        )
                        max_open_per_symbol = 0
            # #422: on a proven-hedging book every exit is pinned to the
            # position its entry opened, so the lots are needed for exits
            # even at cap 1 - the untargeted fallback cannot prove a position
            # there. Unreadable or non-hedging accounts keep the #382 shape.
            hedged_book = (await _adapter_account_type(adapter)) == "hedged"
            # #382: when more than one position lot may be open for a symbol -
            # or when entries are disabled so the counts were never read - a
            # strategy exit must close every lot: one targeted exit per filled
            # entry so each order names its target. When the cap is usable the
            # lots are only needed for symbols the count already reports as
            # multi-position; if the lots read fails the exit falls back to
            # the single untargeted intent (the hedging adapter then fails
            # closed rather than guess, and the netting adapter still closes
            # the aggregate).
            need_lots = (
                hedged_book
                or max_open_per_symbol == 0
                or any(count > 1 for count in open_entries.values())
            )
            if need_lots:
                open_lots = {}
                for symbol in symbols:
                    try:
                        open_lots[str(symbol).upper()] = await asyncio.to_thread(
                            list_live_deployment_open_position_lots,
                            deployment_id,
                            symbol,
                        )
                    except Exception as exc:  # except-kind: money-decision
                        self._report_once(
                            deployment_id,
                            "position_lots",
                            "Internal deployment position-lot ledger is "
                            "unreadable; exits fall back to untargeted close "
                            "intents (hedging brokers fail closed on "
                            "ambiguity)",
                            deployment_id=deployment_id,
                            symbol=str(symbol),
                            error=str(exc),
                        )
                        open_lots = None
                        break
            shared_symbols = (
                {
                    symbol
                    for symbol in symbols
                    if _symbol_shared_with_sibling(
                        symbol_coverage.get(str(deployment.account_id)),
                        deployment_id,
                        symbol,
                    )
                }
                if hedged_book
                else ()
            )
            if open_lots and await self._lot_position_map_blocks_entries(
                adapter, deployment, open_lots, shared_symbols=shared_symbols
            ):
                # #382 orphan guard: the lots and the broker positions
                # disagree, so a new lot could entrench the misattribution.
                # Entries fail closed; exits still flow.
                max_open_per_symbol = 0
            for symbol in symbols:
                # Fresh wall-clock per symbol: a pass over many symbols must
                # not judge the last ones by the pass's start time.
                symbol_moment = now if now is not None else datetime.now(timezone.utc)
                try:
                    await self._evaluate_symbol(
                        adapter=adapter,
                        deployment=deployment,
                        bundle=bundle,
                        symbol=symbol,
                        timeframe=timeframe,
                        bar_seconds=bar_seconds,
                        moment=symbol_moment,
                        open_entries=open_entries,
                        max_open_per_symbol=max_open_per_symbol,
                        working_ids=broker_working_ids,
                        open_lots=open_lots,
                        hedged_book=hedged_book,
                    )
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # except-kind: money-decision
                    logger.error(
                        "Internal strategy evaluation failed for symbol",
                        extra={
                            "data": {
                                "deployment_id": str(deployment.id),
                                "symbol": symbol,
                                "error": str(exc),
                            }
                        },
                    )


async def run_internal_strategy_loop(
    *,
    current_deployments: Callable[[], Iterable[LiveDeploymentConfig]],
    eligible_adapters: Callable[[], Mapping[str, BaseLiveAdapter]],
    submit_signal: SubmitSignal,
    interval_seconds: float = INTERNAL_RUNNER_TICK_SECONDS,
    runner: InternalStrategyRunner | None = None,
    mutation_gate: BrokerMutationGate | None = None,
) -> None:
    """Drive ``runner`` forever. One failed tick never ends the loop.

    ``mutation_gate`` is the daemon's shutdown-ledger gate: the runner's
    pre-exit cancel of still-working entry orders is a broker mutation the
    drain must wait for (order submissions register themselves on the same
    ledger inside the submission chokepoint).
    """
    runner = runner or InternalStrategyRunner(
        submit_signal=submit_signal, mutation_gate=mutation_gate
    )
    while True:
        try:
            await runner.run_once(
                current_deployments(), eligible_adapters()
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # except-kind: loop-survival
            logger.error(
                "Internal strategy runner tick failed",
                extra={"data": {"error": str(exc)}},
            )
        await asyncio.sleep(interval_seconds)
