"""The keys a live deployment's ``settings`` may hold (#755).

``settings`` is a free-form mapping and every reader ignores keys it does not
know, so a mistyped limit was stored without a word and the deployment traded
without it. Two checks close that:

* :func:`refuse_unknown_deployment_settings` where a caller hands settings in;
* :func:`refuse_unknown_stored_deployment_settings` in
  ``live_runner.deployment_validation.validate_deployment``, which also judges
  every stored row and the YAML (#862). It lets the notes in
  :data:`STORED_NOTE_SETTINGS_KEYS` pass, which no caller may set.
"""

from __future__ import annotations

import dataclasses
import difflib
from collections.abc import Mapping
from typing import Any

from live_runner.deployments_store import ENTRIES_HALT_SETTINGS_KEY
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


#: Keys stored rows carry that limit nothing, so an operator loses nothing when
#: no reader looks at them. Never add a key here that someone could take for a
#: limit.
STORED_NOTE_SETTINGS_KEYS: frozenset[str] = frozenset(
    {
        # Marks the paper-soak rows; written by hand.
        "paper_soak",
        # The daemon's own halt marker, set and read in live_runner/control_state.py.
        ENTRIES_HALT_SETTINGS_KEY,
        # live_runner/ctrader_deployment.py::build_ctrader_deployment_plan
        "auto_selected_for",
        "source_backtest_id",
        "selection_metrics",
    }
)


def refuse_unknown_deployment_settings(settings: Mapping[str, Any] | None) -> None:
    """Raise ``ValueError`` naming every settings key no live reader knows."""
    _refuse_keys_outside(settings, KNOWN_DEPLOYMENT_SETTINGS_KEYS)


def refuse_unknown_stored_deployment_settings(settings: Mapping[str, Any] | None) -> None:
    """The same for a stored or declared deployment, whose notes are allowed."""
    _refuse_keys_outside(
        settings, KNOWN_DEPLOYMENT_SETTINGS_KEYS | STORED_NOTE_SETTINGS_KEYS
    )


def _refuse_keys_outside(
    settings: Mapping[str, Any] | None, allowed: frozenset[str]
) -> None:
    unknown = sorted(str(key) for key in (settings or {}) if key not in allowed)
    if not unknown:
        return
    described = []
    for key in unknown:
        close = difflib.get_close_matches(key, KNOWN_DEPLOYMENT_SETTINGS_KEYS, n=1)
        described.append(f"'{key}' (did you mean '{close[0]}'?)" if close else f"'{key}'")
    raise ValueError(
        f"Unknown deployment settings: {', '.join(described)}. "
        "The deployment would trade without them, so it is refused."
    )
