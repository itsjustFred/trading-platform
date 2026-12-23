"""Shared cross-engine backtest contract primitives.

Documented contract: ``docs/cross-engine-backtest-contract.md``.

This module holds the small, engine-neutral pieces of the cross-engine
execution contract so that every adapter conforms by construction instead of
re-implementing (and eventually diverging from) the same rules inline:

- :func:`parse_date_bound` / :func:`apply_date_filter` — the date-filter
  convention (F9). A date-only end bound is inclusive of the whole last day.
- :func:`resolve_same_bar_exit` — the same-bar stop/take-profit priority (F8).
  Stop-first whenever intrabar data cannot order the events, the chronological
  intrabar event when it can.
- :func:`flag_missing_intrabar` — the intrabar fallback flag required by the
  Decision Record.
- :class:`EngineStatsKeys` — the ``result.stats`` key set every engine must be
  able to expose (F5: stats keys per engine).

Scope note: this module implements the *facets* the engines already agree on
and the Decision-Record facets that were previously implemented three times
with different semantics. It does not unify the three execution-timing models
(F10); those remain documented, per-engine, in the contract document.
"""

from __future__ import annotations

import math
from typing import Any, Mapping

import pandas as pd

from shared.constants import normalize_timeframe
from shared.models import VALID_TIMEFRAMES
from shared.money import is_bool_value
from shared.ohlcv_store import (
    apply_date_filter,
    normalize_ohlcv_frame,
    parse_date_bound,
)

__all__ = [
    "apply_date_filter",
    "flag_missing_intrabar",
    "normalize_ohlcv_frame",
    "parse_date_bound",
    "resolve_protective_exit",
    "resolve_same_bar_exit",
    "normalize_intrabar_resolution",
    "resolve_intrabar_timeframe",
    "is_plain_bar_modeling_resolution",
    "normalize_exit_order_type",
    "exit_order_type_is_present",
    "usable_exit_price",
    "exit_level_disposition",
    "EXIT_LEVEL_IN_RANGE",
    "EXIT_LEVEL_GAPPED",
    "EXIT_LEVEL_UNREACHABLE",
    "EXIT_ORDER_TYPE_MARKET",
    "EXIT_ORDER_TYPE_LEVEL",
    "EngineStatsKeys",
    "TIMEFRAME_ORDER",
    "ONE_LOWER_SPELLINGS",
    "LOSS_BREAKER_EXPAND_MULTI_SYMBOL_MESSAGE",
    "LOSS_BREAKER_SINGLE_SYMBOL_MESSAGE",
]


# ─── Intrabar resolution convention (F8) ────────────────────────────────────

# The engine-wide granularity order (coarse "tick" … fine "1w"). Derived from
# the shared timeframe list so the two can never disagree.
TIMEFRAME_ORDER: list[str] = list(VALID_TIMEFRAMES)

# Spellings that request the intrabar frame ONE granularity below the main
# timeframe. This table is the single source of truth: every engine adapter
# must normalize spellings through :func:`normalize_intrabar_resolution`
# instead of keeping a private copy (a private copy is how the "m1" alias
# ended up honored in one engine and dropped in another).
ONE_LOWER_SPELLINGS = frozenset({"1-lower", "1 timeframe lower", "one-lower"})

# Spellings that request NO intrabar walk (open/close modeling on the main
# timeframe).
OPEN_CLOSE_SPELLINGS = frozenset(
    {"", "open_close", "open-close", "open/close only", "open_close_only"}
)


def normalize_intrabar_resolution(value: str | None) -> str:
    """Normalize a ``modeling_resolution``/intrabar spelling (F8 convention).

    The single spelling table for every engine:

    - ``""``/``open_close`` and its aliases → ``"open_close"`` (no intrabar
      walk);
    - ``"1-lower"`` and aliases → ``"1-lower"`` (one granularity below the
      main timeframe);
    - ``"m1"`` → ``"1m"`` (alias honored identically everywhere);
    - a named main-timeframe granularity → itself (a request for that
      intrabar resolution, not a silent downgrade);
    - anything else → ``"open_close"`` (the conservative default; unknown
      spellings never invent a window).
    """
    lowered = str(value or "open_close").strip().lower()
    if lowered in OPEN_CLOSE_SPELLINGS:
        return "open_close"
    if lowered in ONE_LOWER_SPELLINGS:
        return "1-lower"
    if lowered == "m1":
        return "1m"
    if lowered in TIMEFRAME_ORDER:
        return lowered
    return "open_close"


def resolve_intrabar_timeframe(base_timeframe: str, intrabar_resolution: str | None) -> str | None:
    """Resolve an intrabar spelling against a main timeframe (F8 convention).

    Returns the intrabar timeframe to load, or ``None`` when no intrabar frame
    applies (open/close modeling, an unresolvable spelling, or a resolution
    not strictly finer than the main timeframe). Every engine resolves its
    ``modeling_resolution`` through this function so the same configuration
    loads the same intrabar frame everywhere.
    """
    normalized = normalize_intrabar_resolution(intrabar_resolution)
    if normalized == "open_close":
        return None

    try:
        base_index = TIMEFRAME_ORDER.index(str(base_timeframe).lower())
    except ValueError:
        return None

    if normalized == "1-lower":
        if base_index <= 0:
            return None
        return TIMEFRAME_ORDER[base_index - 1]

    try:
        target_index = TIMEFRAME_ORDER.index(normalized)
    except ValueError:
        return None

    if target_index >= base_index:
        return None
    return normalized


def is_plain_bar_modeling_resolution(resolution: Any, timeframe: str) -> bool:
    """True only for modeling resolutions that cannot request a different data frame.

    ``open_close``/``main_timeframe`` and an explicit resolution equal to the
    run's own timeframe all leave the engine on the main bar frame. Every
    other spelling — ``1-lower`` or any explicit finer/coarser timeframe —
    leaves it. This is the predicate callers that must pin the bar frame
    (the viewer's job-spec gate, #556) share with the engine contract, so a
    future change to the resolution vocabulary updates one place. Unknown
    spellings normalize to ``open_close`` but are NOT plain-bar here: they
    decline rather than silently inheriting the conservative default.
    """
    text = str(resolution or "open_close").strip()
    if text in {"", "open_close", "main_timeframe"}:
        return True
    normalized = normalize_intrabar_resolution(text)
    if normalized == "open_close":
        return False
    return normalized == normalize_timeframe(timeframe)


# ─── Explicit exit order type ───────────────────────────────────────────────

#: ``exit_order_type`` spellings for signal exits. ``"market"`` fills at the
#: signal-exit convention price (see ``signal_exit_fill``); ``"level"`` fills
#: at the strategy's ``exit_price``.
EXIT_ORDER_TYPE_MARKET = "market"
EXIT_ORDER_TYPE_LEVEL = "level"


def normalize_exit_order_type(value: Any) -> str | None:
    """Canonical ``exit_order_type`` for one exit signal, or ``None``.

    Only the exact spellings ``market``/``level`` (case-insensitive, stripped)
    are recognized. A missing/NA cell AND an unrecognized spelling both yield
    ``None`` — callers distinguish them with :func:`exit_order_type_is_present`
    to warn on typos while still applying the documented legacy fallback.
    """
    if value is None:
        return None
    try:
        if bool(pd.isna(value)):
            return None
    except (TypeError, ValueError):
        pass
    text = str(value).strip().lower()
    if text in {EXIT_ORDER_TYPE_MARKET, EXIT_ORDER_TYPE_LEVEL}:
        return text
    return None


def exit_order_type_is_present(value: Any) -> bool:
    """True when the raw cell carries a non-empty value (recognized or not)."""
    if value is None:
        return False
    try:
        if bool(pd.isna(value)):
            return False
    except (TypeError, ValueError):
        return True
    return str(value).strip() != ""


def usable_exit_price(value: Any) -> float | None:
    """A positive finite ``exit_price``, or ``None`` when unusable.

    A boolean is the one unusable reading that refuses instead of degrading
    to the market fill: ``float(True)`` is ``1.0``, a level the row never
    asked for — the same refusal ``risk.signal_levels`` applies to SL/TP
    levels (#601). Every other unusable reading keeps the documented
    market-fill fallback.
    """
    if value is None:
        return None
    if is_bool_value(value):
        raise ValueError(f"exit_price must be a price, got boolean {value!r}")
    try:
        if bool(pd.isna(value)):
            return None
    except (TypeError, ValueError):
        return None
    try:
        price = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(price) or price <= 0:
        return None
    return price


#: ``exit_level_disposition`` outcomes for a level exit against the exit
#: bar's traded range (see :func:`exit_level_disposition`).
EXIT_LEVEL_IN_RANGE = "in_range"
EXIT_LEVEL_GAPPED = "gapped"
EXIT_LEVEL_UNREACHABLE = "unreachable"


def exit_level_disposition(
    *,
    direction: str,
    level: float,
    high: Any,
    low: Any,
) -> str:
    """Classify a ``level`` exit against the exit bar's traded range.

    A ``level`` exit is a resting limit order priced at ``level``. Against
    the bar's traded ``[low, high]`` range (the ASK range for a SHORT exit
    when ask-side data is enabled — callers supply the relevant extremes):

    - :data:`EXIT_LEVEL_IN_RANGE` — ``low <= level <= high``: the bar traded
      through the level, so the resting order fills AT the level.
    - :data:`EXIT_LEVEL_GAPPED` — the level sits beyond the bar on the
      *marketable* side (below ``low`` for a LONG exit, above ``high`` for a
      SHORT exit): the order was immediately marketable, so under the
      gap-through-level convention it fills at the bar's OPEN — never at a
      price worse than the open for the strategy, and flagged
      ``meta["exit_level_gapped"]``.
    - :data:`EXIT_LEVEL_UNREACHABLE` — the level sits beyond the bar on the
      *untraded* side (above ``high`` for a LONG exit, below ``low`` for a
      SHORT exit): the order could never have filled. Callers fall back to
      the market fill, warn once and flag the trade
      ``meta["exit_level_unreachable"]`` — filling at the level anyway
      would book a fantasy price.

    Missing, non-finite or inverted (``low > high``) bar extremes fail
    closed (``unreachable``).

    ``level`` has limit-order semantics: an untraded-side level is
    "unreachable" and callers fall back to the market fill. A strategy
    whose ``exit_price`` is really a *stop* (e.g. a sell stop above the
    whole bar after a gap down) should use the ``stop_loss`` legs
    instead. Protective stop/TP legs fill AT their level whenever the
    bar trades through them — including a gap-through bar, which still
    fills at the level today (gap → open for protective exits is the
    still-open #208 work, not current behaviour). That per-bar
    trigger/fill-at-level behaviour is what a ``level`` exit — which
    only exists on its signal bar and deliberately does not reproduce
    it — cannot express.
    ``direction`` must be exactly ``"LONG"`` or ``"SHORT"`` — an unknown
    direction would invert the classification, so it raises ``ValueError``
    like :func:`resolve_same_bar_exit`.
    """
    if direction not in ("LONG", "SHORT"):
        raise ValueError(f"direction must be 'LONG' or 'SHORT', got {direction!r}")
    try:
        hi = float(high)
        lo = float(low)
    except (TypeError, ValueError, OverflowError):
        return EXIT_LEVEL_UNREACHABLE
    if not (math.isfinite(hi) and math.isfinite(lo)):
        return EXIT_LEVEL_UNREACHABLE
    if lo > hi:
        # An inverted range is not a traded range at all: fail closed.
        return EXIT_LEVEL_UNREACHABLE
    if lo <= level <= hi:
        return EXIT_LEVEL_IN_RANGE
    marketable = (direction == "LONG" and level < lo) or (
        direction == "SHORT" and level > hi
    )
    return EXIT_LEVEL_GAPPED if marketable else EXIT_LEVEL_UNREACHABLE


# ─── Same-bar stop / take-profit priority (F8) ──────────────────────────────


def resolve_same_bar_exit(
    *,
    direction: str,
    high: float,
    low: float,
    stop_price: float | None,
    take_profit_price: float | None,
) -> str | None:
    """Classify one bar (or one intrabar step) into ``stop``/``tp``/``None``.

    Decision Record (Cleanup 16-A, 2026-08-31):

    - Same-bar SL/TP priority is **stop-first everywhere when intrabar data is
      unavailable**;
    - with intrabar data enabled and available, the **actual chronological
      event** wins;
    - if intrabar data is missing, fall back to stop-first **and flag the
      result** (see :func:`flag_missing_intrabar`).

    This helper implements the classification for ONE bar/step. When both
    levels are hit by the same bar it returns ``"stop"`` — the correct answer
    whenever no finer-grained data can order the two events, and conservative
    for sizing decisions. Callers that DO have intrabar data must walk it
    chronologically and call this helper per intrabar step, so the first
    chronological event wins rather than the stop-first tie-break.

    ``direction`` must be exactly ``"LONG"`` or ``"SHORT"`` (the engine-wide
    convention). Anything else raises ``ValueError``: an unknown direction
    silently evaluated as SHORT would invert stop and TP logic and produce
    plausible-looking, wrong exits.
    """
    if direction not in ("LONG", "SHORT"):
        raise ValueError(f"direction must be 'LONG' or 'SHORT', got {direction!r}")
    if direction == "LONG":
        stop_hit = stop_price is not None and low <= stop_price
        tp_hit = take_profit_price is not None and high >= take_profit_price
    else:
        stop_hit = stop_price is not None and high >= stop_price
        tp_hit = take_profit_price is not None and low <= take_profit_price

    if stop_hit:
        return "stop"
    if tp_hit:
        return "tp"
    return None


#: Accepted ``BacktestConfig.signal_exit_fill`` spellings.
#:
#: ``next_open`` (default, owner decision 2026-11-13): a signal exit produced on
#: bar *N* fills at bar *N+1*'s open — exactly like market entries.
#: ``close`` is an explicit legacy opt-in that fills on the SIGNAL bar itself
#: (its close).
#:
#: ``open`` (fill at the OPEN of the signal bar) was REMOVED (issue #153): a
#: signal exit computed from bar *N* (its close, high/low, an indicator) cannot
#: be filled at bar *N*'s open - that price predates the information, a silent
#: lookahead. Its only legitimate use (MT5 clock exits) is served by raising the
#: signal one bar early under the default ``next_open``.
SIGNAL_EXIT_FILL_NEXT_OPEN = "next_open"
SIGNAL_EXIT_FILL_VALUES = frozenset({SIGNAL_EXIT_FILL_NEXT_OPEN, "close"})
REMOVED_SIGNAL_EXIT_FILL_OPEN = "open"


def normalize_signal_exit_fill(value: Any) -> str:
    """Return the canonical ``signal_exit_fill`` or raise ``ValueError`` loudly.

    The single gate for every engine (native, pynecore) and for
    ``BacktestConfig``: unknown spellings and the removed ``open`` mode fail the
    run instead of silently falling through to another fill convention.
    """
    normalized = str(value or "").strip().lower()
    if normalized == REMOVED_SIGNAL_EXIT_FILL_OPEN:
        raise ValueError(
            "signal_exit_fill='open' was removed (issue #153): it fills a signal exit "
            "at the OPEN of the bar the exit was computed from, a lookahead for any "
            "exit derived from that bar. Use the default 'next_open'; for a "
            "clock-scheduled exit (MT5 time exit) raise the signal one bar early so "
            "the next bar's open is the intended exit minute (see "
            "docs/cross-engine-backtest-contract.md)."
        )
    if normalized not in SIGNAL_EXIT_FILL_VALUES:
        raise ValueError(
            f"Invalid signal_exit_fill {value!r}, must be 'next_open' or 'close'"
        )
    return normalized

#: Engines that do not simulate the platform's ``next_open`` signal-exit
#: convention and REFUSE a ``next_open`` config (fail loud, not warn-and-run),
#: so entry points that select one of these engines must declare the legacy
#: ``close`` fill explicitly — the fill the engine actually simulates is then
#: what the persisted meta records. ``lean`` covers the LEAN *run* path only:
#: its fills come from LEAN itself, and the imported result records
#: ``signal_exit_fill`` as unset ("not modelled by this platform") — see
#: ``runner.converters.lean_converter``.
FROZEN_SIGNAL_EXIT_ENGINES = frozenset({"pynecore", "lean"})


def default_signal_exit_fill_for_engine(engine_name: str) -> str:
    """The ``signal_exit_fill`` to declare when the caller did not choose one.

    ``next_open`` on native (and any engine without a frozen guard); the
    legacy ``close`` signal-bar fill on the frozen bar engines and on the
    LEAN run path, matching the semantics they have always simulated. For
    LEAN this is only the declared config value — the persisted result meta
    records ``signal_exit_fill`` as unset because LEAN's own fill model is
    not a platform convention.
    """
    if str(engine_name or "").strip().lower() in FROZEN_SIGNAL_EXIT_ENGINES:
        return "close"
    return SIGNAL_EXIT_FILL_NEXT_OPEN


def level_gapped_at_open(
    *,
    direction: str,
    kind: str,
    level: float,
    bar_open: float,
) -> bool:
    """True when a bar OPENS already beyond a protective level.

    Owner decision 2026-11-13 (realism / MT5 + live-broker parity): a gap
    through a stop-loss or take-profit fills at the bar's **open** — the
    price actually available — never at the level the market skipped.

    ``kind`` is ``"stop"`` or ``"tp"``. LONG stop: ``open <= level``; LONG
    take-profit: ``open >= level``; SHORT mirrored. An open exactly AT the
    level counts as a gap (the fill price is the same either way).
    """
    if direction not in ("LONG", "SHORT"):
        raise ValueError(f"direction must be 'LONG' or 'SHORT', got {direction!r}")
    if kind not in ("stop", "tp"):
        raise ValueError(f"kind must be 'stop' or 'tp', got {kind!r}")
    adverse_side_is_below = (direction == "LONG") == (kind == "stop")
    if adverse_side_is_below:
        return bar_open <= level
    return bar_open >= level


def level_fill_price(
    *,
    direction: str,
    kind: str,
    level: float,
    bar_open: float,
) -> float:
    """Fill price of a protective level on a bar: the open on a gap, else the level.

    Intrabar touches (the bar opens on the safe side and trades through the
    level later) keep filling at the level; a bar that opens beyond the level
    fills at its open. See :func:`level_gapped_at_open`.
    """
    if level_gapped_at_open(direction=direction, kind=kind, level=level, bar_open=bar_open):
        return float(bar_open)
    return float(level)


def resolve_protective_exit(
    *,
    direction: str,
    bar_open: float | None,
    high: float,
    low: float,
    stop_price: float | None,
    take_profit_price: float | None,
    allow_gap: bool = True,
) -> tuple[str | None, bool]:
    """Classify one bar/step into ``(kind, gapped)`` with the gap checked FIRST.

    Owner decision 2026-11-13: the open is the first event of a bar, so a bar
    that opens beyond a protective level exits on that level at the open and
    beats any later same-bar touch of the other level (a favourable gap
    through the target is a target exit even when the bar later trades
    through the stop). Order — the order #208 ports to native
    ``TradeEngine._check_stops`` (which has no gap check on main yet): gap
    through the stop, gap through the target, then the range-based
    :func:`resolve_same_bar_exit` (stop-first tie-break).

    ``bar_open`` is the open on the side the exits trigger on (the ask open
    for an ask-triggered SHORT). ``allow_gap`` is False on the bar/step the
    position was opened at: it cannot have been gapped through. Returns
    ``(None, False)`` when neither level is hit.
    """
    if allow_gap and bar_open is not None and not pd.isna(bar_open):
        if stop_price is not None and level_gapped_at_open(
            direction=direction, kind="stop", level=float(stop_price), bar_open=float(bar_open)
        ):
            return "stop", True
        if take_profit_price is not None and level_gapped_at_open(
            direction=direction,
            kind="tp",
            level=float(take_profit_price),
            bar_open=float(bar_open),
        ):
            return "tp", True
    kind = resolve_same_bar_exit(
        direction=direction,
        high=high,
        low=low,
        stop_price=stop_price,
        take_profit_price=take_profit_price,
    )
    return kind, False


def flag_missing_intrabar(
    *,
    intrabar_resolution: str | None,
    intrabar_coverage: bool,
    reason: str,
) -> dict[str, Any] | None:
    """Build the same-bar-ambiguity flag required by the Decision Record.

    Returns ``None`` when no flag is needed — either no intrabar resolution was
    requested (the stop-first fallback is the documented default, nothing to
    disclose) or the walk actually resolved the chronology from sub-bars (the
    caller then does not reach the fallback at all and must not call this
    helper).

    Returns a flag payload when an intrabar resolution WAS requested but the
    walk could not resolve the chronology: the result then silently fell back
    to the stop-first tie-break and that fact must be visible on the
    trade/meta. ``reason`` is REQUIRED and distinguishes why the walk failed —
    ``"intrabar_data_missing"`` (no sub-bars for the bar) vs.
    ``"intrabar_unresolved"`` (sub-bars exist but neither level was touched).

    The default-reason shortcut of the earlier revision was removed: a
    defaulted ``reason`` made ``intrabar_coverage=True`` without an explicit
    reason silently suppress the flag (``coverage=True`` + default reason read
    as "resolved, nothing to disclose"), i.e. exactly the unflagged fallback
    the Decision Record requires to be visible. Every caller must now state
    which failure mode it hit.
    """
    if intrabar_resolution is None:
        return None
    if reason not in ("intrabar_data_missing", "intrabar_unresolved"):
        raise ValueError(
            f"reason must be 'intrabar_data_missing' or 'intrabar_unresolved', got {reason!r}"
        )
    return {
        "same_bar_priority": "stop_first_fallback",
        "intrabar_resolution": intrabar_resolution,
        "intrabar_available": intrabar_coverage,
        "reason": reason,
    }


# ─── Pending-entry stats keys (#525/#528) ───────────────────────────────────
#
# ``TradeEngine`` produces these on ``result.stats`` and ``NativeAdapter``
# re-publishes them summed across symbols; the names live here once so a
# rename on either side cannot silently zero the counts.
PENDING_ENTRY_ORDERS_KEY = "pending_entry_orders"
PENDING_ENTRY_FILL_BAR_FALLBACK_KEY = "pending_entry_fill_bar_fallback"
PENDING_ENTRY_STAT_KEYS = ("filled", "expired", "cancelled", "skipped")

#: Entry signals on warm-up bars (before the trading start, #748) that
#: ``TradeEngine`` did not trade; ``NativeAdapter`` sums it across symbols.
#: Present only when greater than 0.
WARMUP_ENTRIES_DROPPED_KEY = "warmup_entries_dropped"

#: ``TradeEngine`` publishes the entries it refused because the sizing stop
#: equals the entry price (#801) on ``result.stats`` as
#: ``{"count": n, "entries": [{"time", "symbol", "reason"}, ...]}``;
#: ``count`` is the full number of refusals, ``entries`` keeps at most the
#: first :data:`REJECTED_SIGNALS_MAX_ENTRIES`; ``NativeAdapter`` merges the
#: entries across symbols (same cap) and sums ``count``. Present only when
#: at least one refusal happened, so runs without one keep byte-identical
#: stats.
REJECTED_SIGNALS_KEY = "rejected_signals"
REJECTED_SIGNAL_REASON_STOP_EQUALS_ENTRY = "stop_equals_entry"
REJECTED_SIGNALS_MAX_ENTRIES = 1000

#: ``TradeEngine`` publishes the number of entries the ``broker_volume``
#: rule refused (#431, ``rules.broker_volume.mode == "refuse"``) on
#: ``result.stats``; ``NativeAdapter`` sums it across symbols like the
#: pending-entry counters. Present only when a ``broker_volume`` rule is
#: configured, so rule-free runs keep byte-identical stats.
BROKER_VOLUME_REFUSALS_KEY = "broker_volume_refusals"

#: ``replay_shared_equity`` drops a proportional ruled trade whose
#: re-scaled volume lands below the broker minimum (``refuse`` mode) or
#: is non-positive; ``NativeAdapter`` publishes the count on
#: ``result.stats`` for multi-symbol ruled runs so a truncated run is
#: visible in ``stats.json``, not only in ``meta.data["shared_equity"]``.
#: Single-symbol ruled runs do NOT publish it (the replay only runs for
#: ``len(symbols) > 1``) — consumers must ``.get()`` it.
BROKER_VOLUME_DROPPED_KEY = "broker_volume_dropped"

#: The same count for the strategy's own ``lot_step`` grid (#746): trades the
#: shared-equity replay left with less than one step. Present only on
#: multi-symbol runs where at least one trade carries a ``lot_step`` stamp in
#: its meta, whichever sizing path set it.
LOT_STEP_DROPPED_KEY = "lot_step_dropped"

#: ``TradeEngine`` publishes the number of NEW breaker latches and the
#: number of entry signals the ``rules.loss_breaker`` breaker refused
#: (#431) on ``result.stats``; ``NativeAdapter`` sums both across symbols
#: like the broker-volume counters. Present only when a ``loss_breaker``
#: rule is configured, so rule-free runs keep byte-identical stats.
#:
#: ``LOSS_BREAKER_TRIPS_KEY`` counts LATCH KINDS, not episodes: one
#: observation that breaches both the daily and the drawdown limit raises
#: it by 2 (``test_both_breakers_can_trip_on_one_observation`` pins the
#: arithmetic), so a sweep comparing it across runs reads latch events.
LOSS_BREAKER_TRIPS_KEY = "loss_breaker_trips"
LOSS_BREAKER_REFUSED_ENTRIES_KEY = "loss_breaker_refused_entries"

#: The refusal a BARE multi-symbol ``TradeEngine`` raises when handed
#: ``rules.loss_breaker`` (#431, account scope #603). One ``TradeEngine``
#: measures the breaker on its own equity curve against the full
#: ``initial_capital`` — correct only when the engine IS the account
#: (``NativeAdapter`` hands it one symbol per engine and evaluates the
#: account scope itself on the shared-equity replay). The message lives
#: here so the engine's wording cannot drift from the docs that quote it.
LOSS_BREAKER_SINGLE_SYMBOL_MESSAGE = (
    "rules.loss_breaker requires a single-symbol TradeEngine: the engine "
    "measures the breaker on its own equity curve against the full "
    "initial_capital, which under-trips on a portfolio — run through "
    "NativeAdapter, which evaluates the account scope on the "
    "shared-equity replay (#603)"
)


#: ``rules.loss_breaker`` on an expand-mode (``symbols_mode`` unset or
#: ``expand``) ``JobSpec`` with more than one symbol. Expansion splits the
#: spec into one-symbol jobs, each measuring the breaker on its standalone
#: curve against the full ``initial_capital``; a portfolio built from those
#: jobs (``runner/portfolio_optimizer.py::optimize_portfolio_job_specs``)
#: then never sees an account-level trip — the #603 under-trip. A
#: ``together`` job is one multi-symbol run whose account scope
#: ``NativeAdapter`` evaluates on the shared-equity replay.
LOSS_BREAKER_EXPAND_MULTI_SYMBOL_MESSAGE = (
    "rules.loss_breaker on a multi-symbol spec needs symbols_mode: "
    "together: expand mode splits the spec into one-symbol jobs whose "
    "per-symbol breakers each measure against the full initial_capital, "
    "which under-trips once the jobs are combined into a portfolio — a "
    "together job runs the account scope on the shared-equity replay "
    "(#603)"
)


#: Stats keys each configured rule MUST publish (``NativeAdapter`` refuses
#: a run whose engine result lacks them, so a rule that publishes nothing
#: cannot pass the declared-support gate silently). A rule added to
#: ``supported_rule_names`` must be listed here — the check is
#: table-driven, not per-rule ``if`` blocks.
RULE_STAT_KEYS: dict[str, tuple[str, ...]] = {
    "broker_volume": (BROKER_VOLUME_REFUSALS_KEY,),
    "loss_breaker": (LOSS_BREAKER_TRIPS_KEY, LOSS_BREAKER_REFUSED_ENTRIES_KEY),
}


# ─── Stats key set (F5) ─────────────────────────────────────────────────────


class EngineStatsKeys:
    """The ``result.stats`` key set every engine must be able to expose.

    ``runner.stats.compute_stats`` derives these from ``trades`` plus the
    ``equity_curve``, so any adapter that returns real trades and a real equity
    curve can satisfy the full set by routing through that helper instead of
    emitting a bespoke, shorter key set.
    """

    REQUIRED = frozenset(
        {
            "total_trades",
            "winners",
            "losers",
            "win_rate",
            "profit_factor",
            "total_pnl",
            "avg_winner",
            "avg_loser",
            "max_consecutive_wins",
            "max_consecutive_losses",
            "max_drawdown_pct",
            "sharpe_ratio",
            "sortino_ratio",
            "calmar_ratio",
            "total_return",
            "p_value",
        }
    )

    # Statistically meaningful extras ``runner.stats.compute_stats`` can emit
    # on top of REQUIRED. They are pinned to ``BacktestStats``'s optional
    # fields (shared/models.py: ``avg_holding_bars``, ``psr``,
    # ``max_drawdown_duration``); both sets are asserted equal by
    # ``test_optional_key_set_matches_backteststats_optional_fields`` so the
    # two lists cannot silently drift apart. NOT an extension point: a new
    # optional stat goes into ``BacktestStats`` (and hence here) explicitly.
    OPTIONAL = frozenset({"avg_holding_bars", "psr", "max_drawdown_duration"})

    @classmethod
    def missing_from(cls, stats: Mapping[str, Any] | None) -> frozenset[str]:
        """Return the required keys absent from ``stats`` (empty = conforms)."""
        if not stats:
            return cls.REQUIRED
        return frozenset(cls.REQUIRED - set(stats.keys()))

    @classmethod
    def merge_over_canonical(
        cls,
        canonical: Mapping[str, Any] | None,
        engine_specific: Mapping[str, Any] | None,
    ) -> dict[str, Any]:
        """Merge engine-specific stats ON TOP of the canonical ones (contract §6).

        Engine-specific stats may ADD keys but must never REMOVE or overwrite a
        canonical one: a same-named engine key would silently replace the
        canonical value that every consumer (viewer, walk-forward, live
        scoring) reads uniformly. Canonical keys therefore always win a
        collision; the engine value under a canonical name is dropped.
        """
        merged: dict[str, Any] = dict(engine_specific or {})
        # `dict.update` is the same operation as the per-item loop it replaces, and
        # it keeps the precedence the docstring promises: canonical wins on a
        # collision, the engine value under a canonical name is dropped.
        merged.update(canonical or {})
        return merged
