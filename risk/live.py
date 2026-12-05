"""Live trade levels and entry-gate rules shared by the live path.

This module holds no sizing function. Live sizing has exactly one entry point,
``live_runner.daemon.size_live_signal_for_submission`` (reached through
``prepare_order_with_risk``), which sizes with the deployment's ``RiskConfig``
through ``RiskEngine`` (#125 removed the unused second entry point
``size_live_signal``).

Trust boundary: signal metadata is UNTRUSTED publisher payload. It may supply
market descriptors of the trade itself (entry price, stop, take profit, ATR,
timeframe) but never policy or instrument facts: risk limits, position counts,
exposure state, a precomputed quantity and the pip value all come from
deployment/runtime configuration, the broker and the risk engine, never from
the signal (#125: a payload pip value scaled the size directly).

:func:`resolve_live_levels` is the single source of the live entry/SL/TP
precedence. The daemon's submission path (``live_runner.daemon``) sizes and
submits from it, so the size and the broker levels cannot disagree.
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, NamedTuple

from risk.config import RiskConfig, coerce_setting_int
from risk.signal_levels import (
    SL_METADATA_KEYS,
    TP_METADATA_KEYS,
    resolve_signal_level,
)
from shared.logging import get_logger
from shared.models import LiveSignal
from shared.money import is_bool_value, parse_money, parse_optional

logger = get_logger("risk")


def resolve_live_levels(signal: LiveSignal) -> tuple[float, float | None, float | None]:
    """Resolve (entry, stop, take) for a live signal under one precedence.

    Entry: metadata entry_price, else theoretical_price. SL/TP: metadata
    aliases only, first present alias wins. The alias allowlist itself lives in
    :mod:`risk.signal_levels`; one function so every sizing path
    geometry-matches (#125 maintainer decision).

    A missing stop or take profit resolves to ``None``; what a caller does with
    that is its policy (the risk engine may resolve a fallback stop, the daemon
    applies its bracket guard). A present but malformed level (non-numeric,
    boolean, non-finite or ``<= 0``) raises ``ValueError`` naming the key.
    """
    metadata = signal.metadata or {}
    try:
        entry = parse_optional(
            metadata["entry_price"] if "entry_price" in metadata else signal.theoretical_price
        )
        if entry is None:
            entry = parse_money(signal.theoretical_price)
    except ValueError as exc:
        raise ValueError(f"entry_price: {exc}") from exc
    if entry <= 0:
        raise ValueError("entry_price must be > 0")
    # Money parsing is LOAD-BEARING here and must stay strict: the risk
    # engine divides the risk budget by |entry - stop|, so a boolean, a
    # non-finite or a non-numeric stop must be a refusal, never a level the
    # sizing arithmetic walks past. The alias allowlist and its strictness
    # live in risk.signal_levels (G19; the lenient mode was removed by the
    # maintainer decision of 2026-11-29 — a boolean is never a price).
    stop = resolve_signal_level(metadata, SL_METADATA_KEYS).price
    take = resolve_signal_level(metadata, TP_METADATA_KEYS).price
    if stop is not None and stop <= 0:
        raise ValueError("stop_loss must be > 0")
    if take is not None and take <= 0:
        raise ValueError("take_profit must be > 0")
    return entry, stop, take


#: Defaults for the per-deployment entry-deviation gate settings (#125).
DEFAULT_MAX_ENTRY_DEVIATION_SL_FRACTION = 0.25
DEFAULT_MAX_ENTRY_QUOTE_AGE_SECONDS = 10.0


@dataclass(frozen=True)
class EntryGateSettings:
    """Validated entry-deviation gate settings of one deployment."""

    max_deviation_sl_fraction: float
    max_quote_age_seconds: float


def _gate_setting(settings: Mapping[str, Any], key: str, default: float) -> float:
    if key not in settings:
        return default
    raw = settings[key]
    if raw is None or is_bool_value(raw):
        raise ValueError(f"{key} must be a number, got {raw!r}")
    try:
        value = float(raw)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError(f"{key} must be a number, got {raw!r}") from exc
    if not math.isfinite(value):
        raise ValueError(f"{key} must be finite, got {raw!r}")
    return value


def entry_gate_settings(settings: Mapping[str, Any] | None) -> EntryGateSettings:
    """Validate a deployment's entry-deviation gate settings (#125).

    ``settings`` is the deployment's ``settings`` mapping (trusted config),
    never signal metadata. Used at deployment creation and again at dispatch,
    so a bad value is refused up front and can never silently disable the gate:

    * ``max_entry_deviation_sl_fraction``: within ``[0, 1]`` (default 0.25). A
      fraction of the SL distance, so ``25`` meant as 25 % is an error.
    * ``max_entry_quote_age_seconds``: finite and ``> 0`` (default 10).

    Raises ``ValueError`` naming the key.
    """
    values = settings or {}
    fraction = _gate_setting(
        values, "max_entry_deviation_sl_fraction", DEFAULT_MAX_ENTRY_DEVIATION_SL_FRACTION
    )
    if not 0.0 <= fraction <= 1.0:
        raise ValueError(
            "max_entry_deviation_sl_fraction must be within [0, 1] (a fraction of "
            f"the SL distance, 0.25 = 25 %), got {fraction!r}"
        )
    max_age = _gate_setting(
        values, "max_entry_quote_age_seconds", DEFAULT_MAX_ENTRY_QUOTE_AGE_SECONDS
    )
    if max_age <= 0:
        raise ValueError(f"max_entry_quote_age_seconds must be > 0, got {max_age!r}")
    return EntryGateSettings(
        max_deviation_sl_fraction=fraction, max_quote_age_seconds=max_age
    )


def entry_deviation_sl_fraction(
    action: str,
    *,
    entry_price: float,
    stop_loss: float,
    quote_price: float,
) -> float:
    """How far the live quote has moved from the signal entry toward the stop.

    Expressed as a fraction of the SL distance ``|entry - stop|`` so one
    threshold works across instruments (#125). Positive means the quote moved
    TOWARD the stop (down for a buy, up for a sell); negative means it moved
    away from the stop (in the trade's favour). ``0.25`` means a quarter of the
    stop distance has been used up before the order is sent.

    ``quote_price`` is the side the order would fill against: the ask for a
    buy, the bid for a sell. The caller picks it.
    """
    if action not in {"buy", "sell"}:
        raise ValueError(f"Unsupported action for entry deviation: {action!r}")
    entry = parse_money(entry_price)
    stop = parse_money(stop_loss)
    quote = parse_money(quote_price)
    if entry <= 0 or stop <= 0 or quote <= 0:
        raise ValueError("entry, stop and quote prices must be > 0")
    distance = entry - stop
    if distance == 0:
        raise ValueError("stop distance must be non-zero")
    if (action == "buy") != (distance > 0):
        raise ValueError(
            f"stop_loss {stop!r} is on the wrong side of entry {entry!r} for a {action}"
        )
    # (entry - quote) / (entry - stop) has the right sign for both sides: for
    # a buy both terms are positive when the quote fell toward the stop, for a
    # sell both are negative when the quote rose toward it.
    return (entry - quote) / distance


class DeploymentPositionLimits(NamedTuple):
    """The two open-position caps a live entry is checked against (#422).

    ``account`` is the account-wide cap (``max_positions``): it counts every
    open broker position on the account, whoever opened it - manual trades
    and sibling deployments included. ``deployment`` is the per-deployment
    cap (``max_deployment_positions``): it counts this deployment's positions -
    on a shared hedged book the attributed count plus every position
    attribution cannot classify (fail closed, #422), everywhere else the
    account count. An unset deployment cap resolves to the account cap,
    so a deployment that never sets it keeps the pre-#422 behaviour
    bit-for-bit: the deployment cap can never bind before the account cap.
    """

    account: int
    deployment: int


def deployment_position_limits(
    settings: Mapping[str, Any] | None,
) -> DeploymentPositionLimits:
    """Resolve the account and deployment open-position caps (#422).

    ``settings`` is the deployment's ``settings`` mapping (trusted config),
    never signal metadata. ``max_positions`` keeps its long-standing meaning
    - the ACCOUNT-wide cap - and stays in the deployment risk settings
    because that is the only place live risk settings resolve
    (``RiskConfig.from_settings``); there is no per-account settings store.
    The account cap a deployment enforces is therefore the one its own
    settings declare, exactly as before. It is read through
    ``RiskConfig.from_settings`` rather than by re-reading the key here, so an
    alias, clamp or env override added there cannot leave this check and the
    engine backstop on different values.

    ``max_deployment_positions`` is optional: unset (or ``None``) resolves
    to the account cap. Both values are positive integers; a malformed one
    raises ``ValueError`` naming the key, at deployment validation and again
    at dispatch.
    """
    values = settings or {}
    # The single settings -> RiskConfig mapping: the engine backstop enforces
    # this same value, so a divergence between the two is impossible by
    # construction rather than by convention.
    account = RiskConfig.from_settings(values).max_positions
    raw_deployment = values.get("max_deployment_positions")
    deployment = (
        account
        if raw_deployment is None
        else coerce_setting_int(
            raw_deployment,
            field_name="max_deployment_positions",
            minimum=1,
        )
    )
    # A deployment cap at or above the account cap resolves to the account
    # cap, which is what the docstring promises and what every existing
    # deployment (which never sets the key) gets. Clamping here rather than
    # leaving the raw value in place makes the "can never bind first"
    # invariant true by construction for every reader, instead of resting on
    # the caller checking the account cap first.
    return DeploymentPositionLimits(account=account, deployment=min(deployment, account))


def warn_when_deployment_cap_resolves_to_the_account_cap(
    settings: Mapping[str, Any] | None,
) -> None:
    """Name the resolution when a configured deployment cap cannot bind (#422).

    ``max_deployment_positions`` at or above ``max_positions`` resolves to the
    account cap, which is what every existing deployment gets by never setting
    the key. An operator who sets ``max_deployment_positions: 10`` beside
    ``max_positions: 5`` has written a cap that cannot bind, and the resolver
    cannot say so - it runs per entry, where a warning would be noise. The
    deployment-write validators call this instead, so the operator learns at
    configuration time that they have one cap, not two.
    """
    limits = deployment_position_limits(settings)
    # The COERCED value, not the raw setting: ``coerce_setting_int`` accepts the
    # string "3", and comparing a str against the account cap here would raise a
    # TypeError that the daemon load path reports as an internal validation
    # error - pointing an operator at a code bug instead of their own setting.
    # A malformed value never reaches this comparison; the resolver's ValueError
    # naming the key fires first.
    configured = (settings or {}).get("max_deployment_positions")
    if configured is not None and limits.deployment >= limits.account:
        logger.warning(
            "max_deployment_positions=%s is at or above max_positions=%d, so "
            "the per-deployment position cap resolves to the account cap %d "
            "and cannot bind before it",
            configured,
            limits.account,
            limits.deployment,
            extra={
                "data": {
                    "max_positions": limits.account,
                    "max_deployment_positions": limits.deployment,
                    "configured_max_deployment_positions": str(configured),
                }
            },
        )
