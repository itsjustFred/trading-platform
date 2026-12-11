"""In-memory grace before a durable ledger-reconciliation flag is written.

The ``lot_position_map_mismatch`` and ``lot_position_unresolved`` flags carry
no ``deal_id``, so the booked-close resolver can never supersede them: one
transient observation - a broker-side SL/TP close whose position already left
``get_positions`` while its close deal is still in flight to the ledger -
would halt entries account-wide until an operator resolves it by hand (#422
review). Callers therefore keep *blocking* on every observation (entries
disabled, the exit refused) but write the durable flag only after the
condition has been observed on at least ``min_passes`` consecutive
observations spanning at least ``min_seconds``. A condition that clears
inside the grace writes nothing.

Whether an observation gap restarts the episode is the caller's choice
(``max_gap_seconds``, or a per-observation override on ``observe``). The
daemon observes a refused exit once per bar, so its bound is derived from
the deployment's bar spacing - per-bar spacing must not starve the flag,
but a refusal gone stale by far more than a bar must not count toward a
fresh episode. The orphan guard observes every runner tick and bounds the
gap to a few minutes, so passes separated by an unobserved stretch (no
open lots, a stalled pass) cannot count toward a stale episode.

State is per process and in memory only - no table, no extra broker reads.
A restart re-observes from scratch, which is the safe direction: the flag is
delayed, never skipped permanently, because a condition that truly persists
re-flags within one grace window.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Generic, TypeVar

from shared.logging import get_logger

logger = get_logger("live-runner")

KT = TypeVar("KT")


@dataclass
class _UnresolvedObservation:
    first_seen: float
    last_seen: float
    passes: int


class UnresolvedFlagGrace(Generic[KT]):
    """Decides when a repeatedly-observed unresolved condition may flag.

    ``observe(key)`` records one observation of ``key`` still being
    unresolved and answers whether the durable flag may now be written:
    ``False`` until the key has been observed on at least ``min_passes``
    consecutive observations spanning at least ``min_seconds`` of wall time,
    ``True`` from then on while the observations continue. ``discard`` and
    ``discard_where`` clear keys whose condition resolved (or can no longer
    be proven), restarting the grace for the next episode.

    ``max_gap_seconds`` restarts the episode when the gap since the
    previous observation exceeds it - for callers that observe on a fixed
    cadence and must not count stale passes. ``None`` (the default) never
    resets on a gap, for callers whose observations are inherently spaced
    further apart than ``min_seconds``. ``observe`` accepts a per-call
    ``max_gap_seconds`` override for callers whose observation cadence
    varies per key (e.g. by the deployment's bar timeframe); the override
    applies to that call's gap check only.
    """

    def __init__(
        self,
        *,
        min_passes: int = 2,
        min_seconds: float = 60.0,
        max_gap_seconds: float | None = None,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self._min_passes = int(min_passes)
        self._min_seconds = float(min_seconds)
        self._max_gap_seconds = max_gap_seconds
        self._clock = clock if clock is not None else time.monotonic
        self._observations: dict[KT, _UnresolvedObservation] = {}

    def observe(
        self, key: KT, *, max_gap_seconds: float | None = None
    ) -> bool:
        """Record ``key`` unresolved once; True once the grace has elapsed.

        ``max_gap_seconds`` overrides the instance bound for this call's
        gap check; ``None`` falls back to the constructor's bound.
        """
        bound = (
            self._max_gap_seconds
            if max_gap_seconds is None
            else max_gap_seconds
        )
        now = float(self._clock())
        observation = self._observations.get(key)
        if (
            observation is not None
            and bound is not None
            and now - observation.last_seen > bound
        ):
            logger.warning(
                "Unresolved-flag grace episode restarted: observation gap "
                "exceeded the bound",
                extra={
                    "data": {
                        "key": str(key),
                        "gap_seconds": now - observation.last_seen,
                        "max_gap_seconds": bound,
                    }
                },
            )
            observation = None
        if observation is None:
            self._observations[key] = _UnresolvedObservation(now, now, 1)
            return False
        observation.last_seen = now
        observation.passes += 1
        return (
            observation.passes >= self._min_passes
            and now - observation.first_seen >= self._min_seconds
        )

    def discard(self, key: KT) -> None:
        """Forget ``key``: its condition resolved or is no longer observable."""
        self._observations.pop(key, None)

    def discard_where(self, predicate: Callable[[KT], bool]) -> None:
        """Forget every tracked key matching ``predicate``."""
        for key in [key for key in self._observations if predicate(key)]:
            del self._observations[key]
