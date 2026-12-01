from __future__ import annotations

import asyncio
import re
from datetime import datetime, timedelta, timezone

from risk.models import TradeSignal
from shared.constants import normalize_timeframe
from shared.logging import get_logger
from shared.models import VALID_TIMEFRAMES

logger = get_logger("live-runner")

# Variable-duration store timeframes have bars but no fixed length, so
# ``None`` from ``timeframe_seconds`` would read as "no limit" on the
# wait/staleness paths - they are refused outright. ``mn1`` is already
# outside ``VALID_TIMEFRAMES`` (and so already refused by
# ``_require_recognised_timeframe``); the named set exists so the refusal
# survives the day the store vocabulary and the execution vocabulary are
# split and a variable-duration token could otherwise be admitted
# silently (#488). When ``shared.models`` grows a public
# ``VARIABLE_DURATION_TIMEFRAMES`` this should import it instead.
_VARIABLE_DURATION_TIMEFRAMES = frozenset({"mn1"})

_TIMEFRAME_RE = re.compile(r"^(?P<count>\d+)(?P<unit>[smhdw])$")


def _parse_signal_timestamp(value: object) -> datetime | None:
    if isinstance(value, datetime):
        return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=timezone.utc)


def _require_recognised_timeframe(timeframe: str, caller: str) -> None:
    """Refuse a timeframe label the repo does not define.

    Separated from the budget lookup because "no budget" and "no such timeframe"
    are different answers to different questions, and collapsing them is what let
    a broker-style label (`M15`, `H1`, `D`) disable both the staleness gate and the
    candle-close wait without a word. `tick` resolves to no budget and is fine;
    `M15` resolves to nothing at all and is a configuration error.
    """
    normalized = normalize_timeframe(timeframe)
    if normalized in VALID_TIMEFRAMES:
        return
    raise ValueError(
        f"{caller}: unrecognised live timeframe {timeframe!r} "
        f"(normalised {normalized!r}); expected one of "
        f"{', '.join(VALID_TIMEFRAMES)}. An unknown label cannot be given a "
        f"staleness budget or a candle close, so treating it as 'no limit' would "
        f"silently trade on old information and skip the requested wait."
    )


def timeframe_seconds(timeframe: str) -> int | None:
    """Length of one bar of ``timeframe`` in seconds.

    ``None`` for ``""``/``tick`` only - the recognised labels with no bar
    length. Variable-duration store timeframes (``mn1`` and anything in
    ``_VARIABLE_DURATION_TIMEFRAMES``) are refused with
    ``ValueError``: they DO have bars, just no fixed length, so ``None``
    would read as "no limit" on the wait/staleness paths. Every other
    label must be in ``VALID_TIMEFRAMES`` - a grammar-parseable but
    unlisted label (`2h`, `999999w`) is a configuration error, not a bar
    length, and the ``<n><unit>`` grammar would otherwise size a wait or
    budget from a fabricated count (#488).
    """
    normalized = normalize_timeframe(timeframe)
    if normalized in {"", "tick"}:
        return None
    if normalized in _VARIABLE_DURATION_TIMEFRAMES:
        raise ValueError(
            f"timeframe_seconds: timeframe {timeframe!r} has no fixed bar "
            "length (variable-duration store timeframe); refuse it before "
            "asking for seconds"
        )
    _require_recognised_timeframe(timeframe, "timeframe_seconds")
    if normalized == "s1":
        return 1
    matched = _TIMEFRAME_RE.match(normalized)
    if matched is None:
        return None
    count = int(matched.group("count"))
    unit = matched.group("unit")
    if count <= 0:
        return None
    if unit == "s":
        return count
    if unit == "m":
        return count * 60
    if unit == "h":
        return count * 3600
    if unit == "d":
        return count * 86400
    if unit == "w":
        return count * 7 * 86400
    return None


def _next_candle_close(
    reference: datetime, timeframe_seconds: int, *, timeframe: str = ""
) -> datetime:
    # B2: weekly candles anchor on Monday 00:00 UTC, not the Unix epoch
    # (which anchors weeks on Thursday). All other granularities divide
    # days evenly from midnight UTC already.
    if timeframe.strip().lower().endswith("w"):
        weeks = max(timeframe_seconds // (7 * 86400), 1)
        monday = (reference - timedelta(days=reference.weekday())).replace(
            hour=0, minute=0, second=0, microsecond=0
        )
        candidate = monday
        while candidate <= reference:
            candidate += timedelta(days=7 * weeks)
        return candidate
    epoch_seconds = int(reference.timestamp())
    next_epoch = ((epoch_seconds // timeframe_seconds) + 1) * timeframe_seconds
    return datetime.fromtimestamp(next_epoch, tz=timezone.utc)


def timeframe_age_budget_seconds(timeframe: str) -> float:
    """Bar-length budget behind the daemon's ``max(300.0, 2 * budget)`` age gate.

    Through `normalize_timeframe`, not a bare `.lower()`: `M1`/`m1` must size
    the same budget, and every other consumer of this signal path routes
    through the same normaliser. Membership in ``VALID_TIMEFRAMES`` is
    required BEFORE ``timeframe_seconds`` is consulted: a grammar-parseable
    but unlisted label (`2h`, `999999w`) is a configuration error, not a bar
    length - without this check an unbounded ``<n><unit>`` count became an
    unbounded staleness budget and an ancient signal passed the age gate
    (#488). ``tick``/empty are recognised labels with genuinely no bar
    length and keep the historical 300s floor the caller wraps in
    ``max(300.0, 2 * budget)``.
    """
    normalized = normalize_timeframe(timeframe)
    if normalized in {"", "tick"}:
        return 300.0
    _require_recognised_timeframe(timeframe, "timeframe_age_budget_seconds")
    seconds = timeframe_seconds(normalized)
    if seconds is None:
        # Recognised but unbudgeted can only be a variable-duration
        # timeframe that bypassed the ``shared.models`` classification;
        # fail closed rather than invent a staleness budget.
        raise ValueError(
            f"timeframe_age_budget_seconds: timeframe {timeframe!r} has no "
            "fixed bar length, so no staleness budget can be computed"
        )
    return float(seconds)


def max_signal_age_seconds(timeframe: str) -> int | None:
    """Maximum live-signal age: one candle of the deployment timeframe (B2).

    A 1h signal older than 60 minutes is discarded instead of trading
    immediately on stale information.
    """
    return timeframe_seconds(timeframe)


def signal_is_fresh(
    signal: TradeSignal, timeframe: str, *, now: datetime | None = None
) -> bool:
    """Whether a live signal is young enough to trade (B2).

    Fail-closed: signals without a parseable `received_at` are treated as
    STALE. Age cannot be judged, and an unstamped signal must never trade
    on possibly ancient information. The Discord dispatch path always
    stamps `received_at` at receipt, so this only rejects signals that
    bypassed stamping.

    Raises ``ValueError`` for a timeframe label outside ``VALID_TIMEFRAMES``
    (and for a variable-duration timeframe that leaked into the vocabulary):
    "no budget" is not "no limit" (#488). ``tick``/empty resolve to the
    effective floor instead of raising.
    """
    normalized = normalize_timeframe(timeframe)
    if normalized in {"", "tick"}:
        # ``tick``/empty have no bar to be stale against, but a stamped
        # signal still gets the daemon's effective floor
        # ``max(300.0, 2 * timeframe_age_budget_seconds("tick"))`` = 600s -
        # derived, not duplicated, so the two gates cannot drift (#488). A
        # tick signal older than that is stale information, not a fresh
        # tick. An absent or unparseable stamp defers to
        # `_validate_signal_age_before_wait`, the primary gate that raises
        # on it.
        received_at = _parse_signal_timestamp(signal.metadata.get("received_at"))
        if received_at is None:
            return True
        current = now or datetime.now(timezone.utc)
        tick_max_age = max(300.0, 2.0 * timeframe_age_budget_seconds(normalized))
        return (current - received_at).total_seconds() <= tick_max_age
    # One vocabulary, one answer: a label outside ``VALID_TIMEFRAMES`` is
    # refused here exactly as `wait_for_candle_close` refuses it, and a
    # variable-duration timeframe that leaked into the vocabulary is stale
    # rather than fresh - "no budget" must never read as "no limit".
    _require_recognised_timeframe(timeframe, "signal_is_fresh")
    max_age = max_signal_age_seconds(timeframe)
    if max_age is None:
        return False
    received_at = _parse_signal_timestamp(signal.metadata.get("received_at"))
    if received_at is None:
        return False
    current = now or datetime.now(timezone.utc)
    return (current - received_at).total_seconds() <= max_age


async def wait_for_candle_close(signal: TradeSignal, timeframe: str) -> None:
    """Wait until the next candle close for the given timeframe."""
    # ``tick``/empty genuinely have no candle close; every other label must
    # be in ``VALID_TIMEFRAMES`` - a grammar-parseable but unlisted label
    # (`2h`, `999999w`) is a configuration error, not a bar length, and an
    # unbounded ``<n><unit>`` count must never size a wait (#488).
    if normalize_timeframe(timeframe) in {"", "tick"}:
        return
    _require_recognised_timeframe(timeframe, "wait_for_candle_close")
    bar_seconds = timeframe_seconds(timeframe)
    if bar_seconds is None:
        # Recognised but no fixed bar length: only a variable-duration
        # timeframe that leaked into ``VALID_TIMEFRAMES`` can land here -
        # there is no close to compute, and a silent return is the same
        # wrong trade as an unrecognised label.
        raise ValueError(
            f"wait_for_candle_close: timeframe {timeframe!r} has no fixed "
            "bar length, so no candle close can be computed"
        )

    received_at = _parse_signal_timestamp(signal.metadata.get("received_at"))
    reference = received_at or datetime.now(timezone.utc)
    close_at = _next_candle_close(reference, bar_seconds, timeframe=timeframe)
    now = datetime.now(timezone.utc)
    delay = (close_at - now).total_seconds()
    if delay <= 0:
        return

    logger.info(
        "Signal received, waiting for candle close",
        extra={
            "data": {
                "symbol": signal.symbol,
                "action": signal.action,
                "timeframe": timeframe,
                "candle_close_at": close_at.strftime("%H:%M:%S"),
                "wait_seconds": round(delay, 3),
            }
        },
    )
    await asyncio.sleep(delay)
