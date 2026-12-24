"""Pure loss-breaker semantics shared by live and backtest (#301/#431).

One source of truth for the pieces both sides must agree on:

- ``LossBreakerLimits`` — the validated threshold triple (enabled, daily
  loss fraction, max drawdown fraction), fractions of equity in (0, 1].
- ``strict_bool`` / ``strict_fraction`` — the config-value parsers live
  deployment settings and env vars go through.
- ``utc_day_key`` — the UTC calendar day an observation falls on.
- ``LossBreakerSeries`` + ``observe_loss_breaker_series`` — the equity
  series state machine: first observation seeds ``day_start_equity`` and
  ``peak_equity``; the first observation of a new UTC day re-bases
  ``day_start_equity`` to the last equity seen before the boundary and
  clears the daily latch; ``peak_equity`` only ever rises.
- ``loss_breaker_breached_kinds`` — the breach test: a latched kind stays
  breached until its reset (daily: UTC rollover; drawdown: explicit
  operator reset — which a backtest run never performs), and a kind also
  breaches when the current equity is far enough under its baseline.
- ``run_used_loss_breaker`` — whether a stored backtest ran with the rule
  switched on, read from its ``meta.data``.

Live persists this state on ``live_loss_breaker_state`` rows
(``live_runner.control_state``) and evaluates it in ``live_runner/loss_breaker.py``;
the native backtest engine keeps the same state machine in memory
(``runner/engine_pkg/trading_engine.py``). The DB row and the in-memory
series deliberately share field names so the two cannot drift.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime, timezone

DEFAULT_DAILY_LOSS_FRACTION = 0.05
DEFAULT_MAX_DRAWDOWN_FRACTION = 0.20


@dataclass(frozen=True)
class LossBreakerLimits:
    """Breaker thresholds of one scope; fractions of equity in (0, 1].

    The values are validated where configuration enters — deployment
    settings and env vars go through :func:`strict_bool` /
    :func:`strict_fraction`, the backtest rule through its pydantic
    field bounds — so the type itself stays a plain carrier and a
    validated triple can be built by any of those boundaries.
    """

    enabled: bool
    daily_loss_fraction: float
    max_drawdown_fraction: float


def strict_bool(value: object, *, field_name: str) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, int) and value in {0, 1}:
        return bool(value)
    if isinstance(value, str) and value.strip().lower() in {"true", "false"}:
        return value.strip().lower() == "true"
    raise ValueError(f"{field_name} must be boolean, got {value!r}")


def strict_fraction(value: object, *, field_name: str) -> float:
    if value is None or isinstance(value, bool):
        raise ValueError(f"{field_name} must be a number in (0, 1], got {value!r}")
    try:
        # `value` is untyped config input: a TypeError/ValueError here is the refusal below.
        parsed = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError(f"{field_name} must be a number in (0, 1], got {value!r}") from exc
    if not math.isfinite(parsed) or not 0.0 < parsed <= 1.0:
        raise ValueError(f"{field_name} must be in (0, 1], got {value!r}")
    return parsed


def utc_day_key(observed_at: datetime) -> str:
    """The UTC calendar day ``observed_at`` falls on, as ``YYYY-MM-DD``.

    A NAIVE timestamp is read as UTC — callers must not hand this local
    wall time: SQLite stores naive UTC, and a caller with an aware
    timestamp gets its own offset converted. Nothing else is assumed.
    """
    if observed_at.tzinfo is None:
        aware = observed_at.replace(tzinfo=timezone.utc)
    else:
        aware = observed_at
    return aware.astimezone(timezone.utc).date().isoformat()


@dataclass
class LossBreakerSeries:
    """The breaker equity-series state, DB-free.

    Field names mirror ``LiveLossBreakerRecord``/``LiveLossBreakerStateModel``
    so the persisted row and the in-memory backtest series are the same
    shape: ``utc_day`` is the UTC day ``day_start_equity`` belongs to;
    ``daily_breached`` clears on the UTC rollover, ``drawdown_breached``
    only on an explicit reset (which a backtest never performs — the
    latch holds for the rest of the run).
    """

    utc_day: str
    day_start_equity: float
    peak_equity: float
    daily_breached: bool = False
    drawdown_breached: bool = False
    last_equity: float | None = None


def observe_loss_breaker_series(
    state: LossBreakerSeries | None,
    equity: float,
    observed_at: datetime,
) -> LossBreakerSeries:
    """Apply one equity observation to ``state`` and return the new state.

    ``state=None`` is a scope's first-ever observation: it seeds
    ``day_start_equity`` and ``peak_equity`` from THAT observation — never
    from another scope's baseline (a deployment scope observes a synthetic
    equity on a different basis than the account scope).

    UTC day boundary: the daily breaker resets automatically. The new day's
    baseline is the equity last seen before the boundary, not this
    observation — a gap across midnight is a loss of the new day, not its
    starting capital. ``peak_equity`` only ever rises here.

    ``equity`` must be finite AND positive: the caller's precondition.
    Both sides filter before they get here — live's balance poll skips a
    non-positive or non-finite read (it logs and writes nothing, so a
    zero-equity poll creates no baseline) and the backtest engine skips
    the observation and fails its entry gate closed — so this function
    never stores a non-positive baseline and does not re-check.

    ``state`` is MUTATED IN PLACE and returned (the DB row path builds a
    private ``LossBreakerSeries`` from the row's columns first, so a
    caller must not hand this an object it shares with anyone else).
    """
    equity_value = float(equity)
    if not math.isfinite(equity_value):
        raise ValueError(f"loss breaker equity must be finite, got {equity!r}")
    utc_day = utc_day_key(observed_at)
    if state is None:
        return LossBreakerSeries(
            utc_day=utc_day,
            day_start_equity=equity_value,
            peak_equity=equity_value,
            last_equity=equity_value,
        )
    if state.utc_day != utc_day:
        state.utc_day = utc_day
        state.day_start_equity = (
            float(state.last_equity)
            if state.last_equity is not None
            else equity_value
        )
        state.daily_breached = False
    state.peak_equity = max(float(state.peak_equity), equity_value)
    state.last_equity = equity_value
    return state


def loss_breaker_baseline_usable(state: LossBreakerSeries) -> bool:
    """Whether the stored baselines can measure a loss at all.

    Live treats a non-positive ``day_start_equity``/``peak_equity`` as an
    unreadable state and refuses entries — never "all clear".
    """
    return state.day_start_equity > 0 and state.peak_equity > 0


def loss_breaker_breached_kinds(
    state: LossBreakerSeries,
    limits: LossBreakerLimits,
) -> list[str]:
    """The breached kinds on ``state``: ``["daily"]``, ``["drawdown"]`` or both.

    A latched flag stays breached even when the current equity recovered —
    the daily latch holds until the UTC rollover, the drawdown latch until
    the explicit operator reset. A kind also breaches when the current
    equity is ``>=`` its fraction under the baseline (live's ``>=``: a
    breach AT the threshold counts).

    An unreadable ``last_equity`` (``None``, or a non-finite value) fails
    CLOSED: both kinds breach. It must never read as "all clear" — a NaN
    in particular, because ``NaN >= limit`` is ``False`` and the naive
    comparison would silently allow every entry through a breaker whose
    equity could not be read.

    Caller preconditions, enforced at every call site today:
    ``loss_breaker_baseline_usable(state)`` (a non-positive baseline is
    unreadable, never "all clear") and ``limits.enabled`` (a disabled
    breaker observes but never breaches). The engine's entry gate and its
    poll-side observation, and live's ``_evaluate_kinds`` (which raises
    ``LossBreakerBreachError`` on an unusable stored row and is only
    reached with ``limits.enabled``), each check them first.
    """
    current_equity = state.last_equity
    if current_equity is None or not math.isfinite(current_equity):
        return ["daily", "drawdown"]
    current_equity = float(current_equity)
    daily_loss = (
        (state.day_start_equity - current_equity) / state.day_start_equity
    )
    drawdown = (state.peak_equity - current_equity) / state.peak_equity
    kinds: list[str] = []
    if state.daily_breached or daily_loss >= limits.daily_loss_fraction:
        kinds.append("daily")
    if state.drawdown_breached or drawdown >= limits.max_drawdown_fraction:
        kinds.append("drawdown")
    return kinds


def run_used_loss_breaker(meta_data: object) -> bool:
    """Whether a stored run was gated by ``rules.loss_breaker``.

    ``meta_data`` is the run's ``meta.data``. The engines publish the rule as
    resolved per scope (``rules``) and as configured (``rules_config``); a run
    collected from GitHub Actions carries only the second. One enabled entry in
    either is enough. A block without ``enabled`` ran with the rule's default,
    which is on, so ``rules_config: {"loss_breaker": {}}`` counts. An entry with
    ``enabled: false`` was only observed and does not.

    Raises ``ValueError`` when no entry is enabled but one cannot be read: the
    caller must not take that for "no breaker".
    """
    if not isinstance(meta_data, dict):
        raise ValueError(f"meta.data must be an object, got {type(meta_data).__name__}")
    entries: dict[str, object] = {}
    problems: list[str] = []
    for key in ("rules", "rules_config"):
        section = meta_data.get(key)
        block = section.get("loss_breaker") if isinstance(section, dict) else section
        if block is None:
            continue
        if not isinstance(section, dict) or not isinstance(block, dict):
            name = f"{key}.loss_breaker" if isinstance(section, dict) else key
            problems.append(f"{name} must be an object, got {type(block).__name__}")
        elif key == "rules":
            entries.update({f"rules.loss_breaker.{scope}": e for scope, e in block.items()})
        else:
            entries["rules_config.loss_breaker"] = block

    used = False
    for name, entry in entries.items():
        if not isinstance(entry, dict):
            problems.append(f"{name} must be an object, got {type(entry).__name__}")
            continue
        try:
            used |= strict_bool(entry.get("enabled", True), field_name=f"{name}.enabled")
        except ValueError as exc:
            problems.append(str(exc))
    if not used and problems:
        raise ValueError("; ".join(problems))
    return used
