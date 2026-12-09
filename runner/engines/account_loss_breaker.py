"""Account-level ``rules.loss_breaker`` on the shared-equity replay (#603).

#595 made ``rules.loss_breaker`` a per-run backtest rule but refused it on
multi-symbol runs: each symbol's ``TradeEngine`` measured the breaker on
its OWN equity curve against the FULL ``initial_capital`` — a
per-deployment approximation of a per-ACCOUNT limit that under-trips on a
portfolio (three symbols each down 2 % is a 6 % account loss with no
trip).

This module is the account scope live already runs
(``live_runner/loss_breaker.py``'s ``account:<id>`` scope): the portfolio
mark-to-market equity — the same basis the multi-symbol reporting curve
uses — replayed through the SAME ``shared.loss_breaker`` state machine,
producing a :class:`AccountLossBreakerSchedule` the per-symbol engines
consult bar-by-bar. A multi-symbol backtest is ONE deployment (one strategy
across all its symbols) on one account, so live's deployment scope and
account scope both measure this portfolio curve; the per-symbol engines'
own series only observe and never gate (#634 B1) — one symbol's loss that
another offsets trips neither live scope.

Gate timing mirrors the per-symbol rule: the schedule is precomputed from
the run's own trades (the account curve only exists once every symbol
engine has run), so ``NativeAdapter`` iterates — probe pass ungated,
rebuild the schedule from that pass's shared-equity curve, re-run with the
gate injected, and stop when a pass's own breaker view reproduces the
gate that produced it (a fixed point). A run that never reaches the fixed
point is refused rather than reported: its last pass's trades were gated
by a different schedule than the one the run's own curve yields. The
FIRST latch is always exact: every pass trades identically up to it, so
its timing cannot move.
"""

from __future__ import annotations

import math
from bisect import bisect_right
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Any

import pandas as pd

from runner.engines.mtm_equity import build_mark_to_market_curve
from shared.loss_breaker import (
    LossBreakerLimits,
    LossBreakerSeries,
    loss_breaker_baseline_usable,
    loss_breaker_breached_kinds,
    observe_loss_breaker_series,
)
from shared.models import EquityPoint, Trade

#: Per-symbol rows of ``(bar time, refused, newly-latched kinds)``.
GatingSignature = dict[str, tuple[tuple[pd.Timestamp, bool, tuple[str, ...]], ...]]


def _utc(ts: pd.Timestamp) -> pd.Timestamp:
    if ts.tzinfo is None:
        return ts.tz_localize("UTC")
    return ts.tz_convert("UTC")


def _already_latched(state: LossBreakerSeries, kind: str) -> bool:
    return state.daily_breached if kind == "daily" else state.drawdown_breached


def _newly_latched(
    state: LossBreakerSeries, kinds: Sequence[str]
) -> tuple[str, ...]:
    """The kinds in ``kinds`` that ``state`` has not already latched."""
    return tuple(kind for kind in kinds if not _already_latched(state, kind))


def _mark_latched(state: LossBreakerSeries, kinds: Sequence[str]) -> None:
    for kind in kinds:
        if kind == "daily":
            state.daily_breached = True
        else:
            state.drawdown_breached = True


@dataclass(frozen=True)
class AccountBreakerLatch:
    """One observation at which NEW breaker kinds latched account-wide.

    ``kinds`` holds only the kinds that were not already latched at that
    observation (``("daily",)``, ``("drawdown",)`` or both) — the same
    "newly latched" set the per-symbol engine counts on
    ``loss_breaker_trips`` and acts on (cancel resting pending entries,
    ``flatten_on_trip``).
    """

    observation_index: int
    observed_at: pd.Timestamp
    kinds: tuple[str, ...]


class AccountLossBreakerSchedule:
    """The account scope's breaker state over one run's equity observations.

    Constructed by replaying ``shared.loss_breaker``'s series machine over
    the portfolio mark-to-market equity observations (see
    :func:`build_account_loss_breaker_schedule`). Per observation it
    records whether the entry gate would refuse (the fail-closed reads
    live and the per-symbol rule share: unusable equity, unusable
    baseline, or any breached kind) and which kinds newly latched.

    Engines query it bar-by-bar: ``observation_index_at`` maps a bar
    timestamp to the freshest account observation at or before it —
    live's gate reads the latest equity, never a future one —
    ``refused_at`` answers the gate, and ``latch_kinds_between`` reports
    the latches a symbol's engine has not processed yet so it can cancel
    resting pending entries (and flatten when configured) exactly once
    per latch, on its own bar timeline.
    """

    def __init__(
        self,
        observations: Sequence[EquityPoint],
        limits: LossBreakerLimits,
        flatten: bool,
    ) -> None:
        self.limits = limits
        self.flatten = flatten
        self.trips = 0
        self._times: list[pd.Timestamp] = []
        self._refused: list[bool] = []
        self._latches: list[AccountBreakerLatch] = []
        # Sorted (observations are appended in order) so the per-bar range
        # query in ``latch_kinds_between`` is a bisect, not a scan of every
        # latch — a multi-year run latches hundreds of times.
        self._latch_indices: list[int] = []
        state = None
        for point in observations:
            ts = _utc(pd.Timestamp(point.time))
            index = len(self._times)
            self._times.append(ts)
            equity = float(point.equity)
            usable = math.isfinite(equity) and equity > 0
            if usable:
                state = observe_loss_breaker_series(
                    state, equity, ts.to_pydatetime()
                )
            refused, newly = self._classify_observation(state, usable)
            if newly:
                _mark_latched(state, newly)
                self._latches.append(
                    AccountBreakerLatch(
                        observation_index=index,
                        observed_at=ts,
                        kinds=newly,
                    )
                )
                self._latch_indices.append(index)
                self.trips += len(newly)
            self._refused.append(refused)

    def _classify_observation(
        self, state: LossBreakerSeries | None, usable: bool
    ) -> tuple[bool, tuple[str, ...]]:
        """The gate's answer at one observation and any NEW latch kinds.

        ``refused`` is fail-closed exactly like the per-symbol rule: a
        disabled scope never refuses, an unusable mark or baseline does,
        and otherwise any breached kind does.
        """
        if not self.limits.enabled:
            # A disabled scope still observes (live always observes its
            # account scope) but never evaluates — the per-symbol rule's
            # gate returns False before reading equity, so an unusable
            # mark cannot fail a disabled scope closed.
            return False, ()
        if not usable or state is None:
            # Live skips the observation on unusable equity; the gate
            # fails CLOSED while the latest mark is unusable — the same
            # contract the per-symbol rule keeps.
            return True, ()
        if not loss_breaker_baseline_usable(state):
            return True, ()
        kinds = loss_breaker_breached_kinds(state, self.limits)
        return bool(kinds), _newly_latched(state, kinds)

    @property
    def enabled(self) -> bool:
        return self.limits.enabled

    @property
    def latch_events(self) -> tuple[AccountBreakerLatch, ...]:
        return tuple(self._latches)

    def observation_index_at(self, when: Any) -> int | None:
        """Index of the freshest observation at or before ``when``.

        ``None`` before the first observation — there is no account state
        to gate on yet (live's first-ever observation only seeds the
        baseline and cannot breach).
        """
        ts = _utc(pd.Timestamp(when))
        index = bisect_right(self._times, ts) - 1
        return index if index >= 0 else None

    def refused_at(self, observation_index: int) -> bool:
        """Whether the entry gate refuses after ``observation_index``."""
        return self._refused[observation_index]

    def latch_kinds_between(
        self, after_index: int, up_to_index: int
    ) -> tuple[str, ...]:
        """Newly-latched kinds on observations in ``(after, up_to]``.

        This is the range query a per-symbol engine runs once per bar:
        ``after_index`` is the cursor of the last observation it already
        processed, so each latch's cancel/flatten side effects fire
        exactly once no matter how many bars map to the same observation.
        """
        if up_to_index <= after_index:
            return ()
        lo = bisect_right(self._latch_indices, after_index)
        hi = bisect_right(self._latch_indices, up_to_index)
        kinds: list[str] = []
        for latch in self._latches[lo:hi]:
            kinds.extend(latch.kinds)
        return tuple(dict.fromkeys(kinds))

    @property
    def gates_nothing(self) -> bool:
        """True when the schedule never refuses and never latches.

        Such a schedule is indistinguishable from no gate at all, so the
        ungated pass that produced it is already its own fixed point.
        """
        return not self._latches and not any(self._refused)

    def gating_signature(
        self, bar_times: Mapping[str, Sequence[Any]]
    ) -> GatingSignature:
        """The gate's decisions on each symbol's own bar timeline.

        Two schedules are interchangeable as run gates exactly when this
        signature matches: for every symbol, every bar timestamp maps to
        the same refuse decision and the same newly-latched kinds (the
        cancel/flatten trigger). ``NativeAdapter`` compares consecutive
        passes' signatures to detect the fixed point — observation times
        themselves may differ between passes (entry/exit leg stamps move
        with the trades), so the signature is taken on the bar timeline,
        which is data-determined and identical across passes.
        """
        signature: GatingSignature = {}
        for symbol in sorted(bar_times):
            rows: list[tuple[pd.Timestamp, bool, tuple[str, ...]]] = []
            cursor = -1
            for raw in bar_times[symbol]:
                ts = _utc(pd.Timestamp(raw))
                index = self.observation_index_at(ts)
                if index is None:
                    rows.append((ts, False, ()))
                    continue
                kinds = self.latch_kinds_between(cursor, index)
                cursor = index
                rows.append((ts, self._refused[index], kinds))
            signature[symbol] = tuple(rows)
        return signature


def first_gating_divergence(
    previous: GatingSignature, current: GatingSignature
) -> pd.Timestamp | None:
    """Earliest bar time at which two passes' gates decide differently.

    ``None`` when the signatures match (the fixed point). The account
    iteration is causal — engines, the shared-equity replay and the
    mark-to-market curve depend only on the past — so two passes gated
    identically before bar ``T`` trade identically before ``T``, and the
    divergence point of consecutive passes must move strictly later each
    pass. Nothing a gate decision at ``T`` causes is observed at ``T``: an
    entry it allows fills at ``T+1`` at the earliest, and a
    ``flatten_on_trip`` close runs at the END of ``T`` — after the bar's
    own exits, so it never replaces one — with its costs observed just
    after ``T`` (``_post_flatten_exit_legs``). ``NativeAdapter`` uses
    that as its progress measure: a pass whose divergence does not move
    later is genuine non-convergence (a gate that flips itself at the
    same bar), not a slow run.
    """
    earliest: pd.Timestamp | None = None
    for symbol in sorted(set(previous) | set(current)):
        before = previous.get(symbol, ())
        after = current.get(symbol, ())
        if len(before) != len(after):
            raise ValueError(
                f"gating signatures cover different bar timelines for {symbol}"
            )
        for old, new in zip(before, after, strict=True):
            if old != new:
                if earliest is None or old[0] < earliest:
                    earliest = old[0]
                break
    return earliest


#: How far after its bar a post-observation exit leg is observed. Any
#: positive offset works: it only has to sort after the bar's own mark and
#: before the next bar (``observation_index_at`` maps the next bar to the
#: freshest observation at or before it, which is then this one).
_POST_BAR_OFFSET = pd.Timedelta(microseconds=1)

#: Exit reasons an engine books AFTER its end-of-bar breaker observation:
#: the ``flatten_on_trip`` close an account latch fires at the end of the
#: bar, and the forced close after the last bar.
_POST_OBSERVATION_EXIT_REASONS = frozenset({"loss_breaker", "end_of_data"})


def _post_flatten_exit_legs(trades: Sequence[Trade]) -> list[Trade]:
    """Observe exits booked after a bar's breaker check just AFTER that bar.

    A latch at bar T flattens every symbol at the end of T, stamping those
    exit legs T. Observed at T, their exit costs would land in the very
    observation that latched — a second latch kind could appear at T in
    the next pass, the passes' divergence could stay at T, and a run with
    a fixed point would fail as non-convergent (#634 NB1). The
    single-symbol rule judges its latch on the pre-flatten mark and books
    the flatten afterwards; this keeps the account scope on the same
    order: the mark at T decides the latch, the flatten's costs are a later
    observation. The end-of-data close is booked after the last bar's
    observation the same way. The trades themselves (and the reporting
    curve) are untouched.
    """
    shifted: list[Trade] = []
    for trade in trades:
        if not any(
            leg.reason in _POST_OBSERVATION_EXIT_REASONS for leg in trade.exits
        ):
            shifted.append(trade)
            continue
        exits = [
            replace(
                leg,
                time=(_utc(pd.Timestamp(leg.time)) + _POST_BAR_OFFSET).isoformat(),
            )
            if leg.reason in _POST_OBSERVATION_EXIT_REASONS
            else leg
            for leg in trade.exits
        ]
        shifted.append(replace(trade, exits=exits))
    return shifted


def build_account_loss_breaker_schedule(
    trades: Sequence[Trade],
    closes: Mapping[str, pd.Series],
    initial_capital: float,
    start_time: str,
    limits: LossBreakerLimits,
    flatten: bool,
) -> AccountLossBreakerSchedule:
    """Build the account-scope schedule from a pass's trades + bar closes.

    The observations are the UNTHINNED portfolio mark-to-market curve —
    ``build_mark_to_market_curve`` with thinning off. Thinning drops
    flat-at-peak interior points for reporting size; the breaker cannot
    afford that: live polls every balance snapshot, and a whole UTC day
    of flat-at-peak bars still carries the day-boundary observation the
    daily re-base needs. The equity basis is otherwise identical to the
    multi-symbol reporting curve (post-``replay_shared_equity``
    quantities, realized + unrealized at each bar's close mark).
    """
    curve, _unmarked = build_mark_to_market_curve(
        _post_flatten_exit_legs(trades),
        closes,
        initial_capital,
        start_time=start_time,
        thin=False,
    )
    return AccountLossBreakerSchedule(curve, limits, flatten)
