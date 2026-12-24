"""The keys a live deployment's ``settings`` may hold (#755).

``settings`` is a free-form mapping and every reader ignores keys it does not
know, so a mistyped limit was stored without a word and the deployment traded
without it. :func:`refuse_unknown_deployment_settings` closes that at creation.

It is called where a caller hands settings in, not from
``live_runner.deployment_validation.validate_deployment``: the daemon runs that
on every stored row, and a row carrying a note of its own (``paper_soak``) or
the daemon's halt marker would lose its entries on the next restart.
"""

from __future__ import annotations

import dataclasses
import difflib
from collections.abc import Mapping
from typing import Any

from live_runner.internal_strategy_runner import (
    INTERNAL_RUNNER_ENABLED_KEY,
    MAX_OPEN_PER_SYMBOL_KEY,
)
from live_runner.loss_breaker import (
    _SETTINGS_DAILY,
    _SETTINGS_DRAWDOWN,
    _SETTINGS_ENABLED,
)
from live_runner.pre_submit_caps import _CAP_KEYS, _SYMBOL_CAPS_KEY
from risk.config import RiskConfig
from runner.promotion_enforcement import STRATEGY_PARAMETERS_KEY
from shared.trailing import REMOVED_SUPERTREND_FLIP_OPT_IN_KEY

#: Every settings key a live reader looks at.
#: ``tests/live_runner/test_deployment_settings_keys.py`` runs those readers and
#: fails when one of them reads a key missing here.
KNOWN_DEPLOYMENT_SETTINGS_KEYS: frozenset[str] = frozenset(
    {
        # risk/config.py::RiskConfig.from_settings, with its documented alias.
        *(field.name for field in dataclasses.fields(RiskConfig)),
        "risk_per_trade_pct",
        # risk/live.py
        "max_deployment_positions",
        "max_entry_deviation_sl_fraction",
        "max_entry_quote_age_seconds",
        # live_runner/broker_reconciliation.py
        "broker_reconciliation_enabled",
        "broker_reconciliation_interval_seconds",
        "broker_reconciliation_qty_tolerance",
        "broker_reconciliation_consecutive_mismatches",
        # live_runner/pre_submit_caps.py
        *_CAP_KEYS,
        _SYMBOL_CAPS_KEY,
        # live_runner/loss_breaker.py
        _SETTINGS_ENABLED,
        _SETTINGS_DAILY,
        _SETTINGS_DRAWDOWN,
        # live_runner/internal_strategy_runner.py
        INTERNAL_RUNNER_ENABLED_KEY,
        MAX_OPEN_PER_SYMBOL_KEY,
        # live_runner/daemon.py and shared/models.py, as signal_config fallbacks.
        "allow_short",
        "signal_processor",
        # Read only to be refused, with a reason of their own that must win.
        STRATEGY_PARAMETERS_KEY,
        REMOVED_SUPERTREND_FLIP_OPT_IN_KEY,
    }
)


def refuse_unknown_deployment_settings(settings: Mapping[str, Any] | None) -> None:
    """Raise ``ValueError`` naming every settings key no live reader knows."""
    unknown = sorted(
        str(key) for key in (settings or {}) if key not in KNOWN_DEPLOYMENT_SETTINGS_KEYS
    )
    if not unknown:
        return
    described = []
    for key in unknown:
        close = difflib.get_close_matches(key, KNOWN_DEPLOYMENT_SETTINGS_KEYS, n=1)
        described.append(f"'{key}' (did you mean '{close[0]}'?)" if close else f"'{key}'")
    raise ValueError(
        f"Unknown deployment settings: {', '.join(described)}. "
        "The deployment would trade without them, so it was not created."
    )
