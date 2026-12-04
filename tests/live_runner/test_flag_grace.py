"""Unit tests for ``live_runner.ledger.flag_grace.UnresolvedFlagGrace`` (#551)."""

import logging
from typing import Any

import pytest

from live_runner.ledger.flag_grace import UnresolvedFlagGrace


def _grace(now: list[float], **kwargs: Any) -> UnresolvedFlagGrace[str]:
    return UnresolvedFlagGrace[str](clock=lambda: now[0], **kwargs)


def test_gap_exactly_at_the_bound_does_not_reset() -> None:
    """The bound is strict: a gap equal to ``max_gap_seconds`` is still the
    same episode, so the flag lands on the second observation."""
    now = [0.0]
    grace = _grace(
        now, min_passes=2, min_seconds=10.0, max_gap_seconds=100.0
    )

    assert grace.observe("k") is False

    now[0] = 100.0
    assert grace.observe("k") is True


def test_gap_beyond_the_bound_restarts_the_episode(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A gap beyond ``max_gap_seconds`` restarts the episode and logs a
    warning so a starved flag is observable."""
    now = [0.0]
    grace = _grace(
        now, min_passes=2, min_seconds=10.0, max_gap_seconds=100.0
    )

    assert grace.observe("k") is False

    now[0] = 101.0
    with caplog.at_level(logging.WARNING):
        assert grace.observe("k") is False

    assert "grace episode restarted" in caplog.text

    # The restarted episode earns the flag after its own window.
    now[0] += 10.0
    assert grace.observe("k") is True


def test_default_never_resets_on_a_gap() -> None:
    """``max_gap_seconds=None`` (the default) counts observations however
    far apart - for callers whose cadence exceeds ``min_seconds`` by
    design."""
    now = [0.0]
    grace = _grace(now, min_passes=2, min_seconds=10.0)

    assert grace.observe("k") is False

    now[0] = 100_000.0
    assert grace.observe("k") is True


def test_per_observation_bound_overrides_the_instance_default() -> None:
    """A per-call ``max_gap_seconds`` replaces the instance bound for that
    observation's gap check - for callers whose cadence varies per key."""
    now = [0.0]
    grace = _grace(now, min_passes=2, min_seconds=10.0)

    assert grace.observe("k", max_gap_seconds=100.0) is False

    # A 200 s gap exceeds the per-call bound even though the instance
    # default would never reset.
    now[0] = 200.0
    assert grace.observe("k", max_gap_seconds=100.0) is False

    now[0] += 10.0
    assert grace.observe("k", max_gap_seconds=100.0) is True
