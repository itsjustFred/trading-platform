"""Loss circuit breaker for live trading (#301).

Two breakers, measured on an equity series per scope:

* **Account scope** (``account:<account_id>``) - the broker account's equity,
  exactly as the adapter reports it (for cTrader that includes unrealized
  P&L).
* **Deployment scope** (``deployment:<deployment_id>``) - the deployment's
  OWN trading P&L, not the whole account's. Broker positions on a netted
  account cannot be attributed to a deployment, so the scope observes a
  synthetic equity anchored at first observation: ``V = equity_anchor +
  own P&L``, where ``own P&L`` is realized+unrealized P&L reconstructed from
  the persisted fill ledger and marked to market (see
  :func:`account_deployment_trading_pnls`) and ``equity_anchor`` is the
  residual ``account_equity - sum(all deployments' P&L)`` persisted on the
  breaker row. Everything else that moves account equity - P&L no
  deployment owns (a broker-side close of a foreign position, a manual
  trade, swap/fees), deposits and withdrawals - moves the residual but NOT
  the anchor, so it cannot move a deployment scope; only that deployment's
  own trading P&L does. ``V`` stays on the account-equity scale, so the
  same fractions apply: a deployment that loses 6 % of account equity while
  the rest of the account gains 3 % still trips its own 5 % daily breaker.

* **Daily loss** — equity is down ``daily_loss_fraction`` (default 5 %) of the
  start-of-day equity. "Start of day" is the last equity observed before the
  UTC day boundary (the closest available estimate of start-of-day equity -
  it also captures an overnight gap a fresh baseline would hide); the first
  observation of the new day re-bases to it and clears the daily latch.
* **Overall drawdown** — equity is down ``max_drawdown_fraction`` (default
  20 %) from the peak equity ever observed. The peak rises with every
  observation and is re-based to the equity at reset time only by the
  explicit operator reset
  (``scripts.live_loss_breaker reset-drawdown``) - keeping the old peak
  would re-trip on the next observation.

Both run per account (``account:<account_id>`` scope, every deployment on the
account) and per deployment (``deployment:<deployment_id>`` scope, that
deployment's own P&L as described above). On breach the breaker blocks NEW
entries only - exits are never blocked, the same PAUSED semantics a manual
pause has. A breach latches and alerts once per episode through the
``data.alert`` log path (#331 turns that into a webhook sink); an unreadable
state, unreadable equity or unmeasurable deployment P&L fails closed and
refuses entries.

Configuration, most specific first:

* deployment ``settings`` keys ``loss_breaker_enabled``,
  ``loss_breaker_daily_loss_fraction``, ``loss_breaker_max_drawdown_fraction``
* per-account env ``LOSS_BREAKER_<ACCOUNT>_ENABLED`` /
  ``LOSS_BREAKER_<ACCOUNT>_DAILY_LOSS_FRACTION`` /
  ``LOSS_BREAKER_<ACCOUNT>_MAX_DRAWDOWN_FRACTION``
  (``<ACCOUNT>`` is the account id canonicalised like ``DISCORD_BOT_<NAME>``)
* global env ``LOSS_BREAKER_ENABLED`` / ``LOSS_BREAKER_DAILY_LOSS_FRACTION`` /
  ``LOSS_BREAKER_MAX_DRAWDOWN_FRACTION``
* defaults: enabled, 0.05 daily, 0.20 drawdown

Env values resolve file-first through ``.accounts.env`` (same overlay the
credential path uses) and are re-read when the file changes.
"""

from __future__ import annotations

import asyncio
import math
import re
import time
from collections.abc import Callable, Iterable, Mapping
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, NamedTuple

from live_runner.accounts_env import DEFAULT_ACCOUNTS_ENV as _ACCOUNTS_ENV
from live_runner.accounts_env import load as load_accounts_env_values
from live_runner.base_adapter import validate_live_quote_prices
from live_runner.control_state import (
    get_live_loss_breaker_state,
    latch_live_loss_breaker_breach,
    list_live_loss_breaker_states,
    observe_live_loss_breaker,
    observe_live_loss_breaker_series,
    reanchor_live_loss_breaker_deployment,
    record_live_control_audit,
    reset_live_loss_breaker_drawdown,
)
from live_runner.deployments_store import get_live_deployment
from live_runner.ledger.store import (
    get_account_deployment_trading_flows,
    list_unresolved_ledger_reconciliation_flags,
    list_untrusted_fill_references,
)
from shared.logging import get_logger
from shared.loss_breaker import (
    DEFAULT_DAILY_LOSS_FRACTION,
    DEFAULT_MAX_DRAWDOWN_FRACTION,
    LossBreakerLimits,
    LossBreakerSeries,
    loss_breaker_breached_kinds,
    strict_bool,
    strict_fraction,
)
from shared.models import LiveDeploymentConfig, LiveLossBreakerRecord

logger = get_logger("live-runner")

#: A breaker equity observation older than this is too stale to anchor or
#: re-base on (the ``re-anchor`` CLI's freshness bound; also the bound on
#: each deployment row's last observation when re-anchoring).
STALE_SNAPSHOT_SECONDS = 600.0

_ENV_PREFIX = "LOSS_BREAKER_"
_ENV_ENABLED = f"{_ENV_PREFIX}ENABLED"
_ENV_DAILY = f"{_ENV_PREFIX}DAILY_LOSS_FRACTION"
_ENV_DRAWDOWN = f"{_ENV_PREFIX}MAX_DRAWDOWN_FRACTION"

_SETTINGS_ENABLED = "loss_breaker_enabled"
_SETTINGS_DAILY = "loss_breaker_daily_loss_fraction"
_SETTINGS_DRAWDOWN = "loss_breaker_max_drawdown_fraction"

#: Optional override for ``_ACCOUNTS_ENV``: ``run_daemon`` points it at the
#: ``--accounts-env`` file it was started with, so per-account
#: ``LOSS_BREAKER_<ACCOUNT>_*`` values in a non-default accounts file are
#: honoured instead of silently replaced by the defaults.
_ACCOUNTS_ENV_OVERRIDE: Path | None = None


def set_accounts_env_file(path: Path | str | None) -> None:
    """Point ``LOSS_BREAKER_*`` env resolution at ``path`` (``None`` = default).

    Called by ``run_daemon`` with its configured ``accounts_env``. Env values
    are still re-read on every resolution, so an operator editing the file
    sees the change without a restart.
    """
    global _ACCOUNTS_ENV_OVERRIDE
    _ACCOUNTS_ENV_OVERRIDE = Path(path) if path is not None else None


def _accounts_env_path() -> Path:
    return _ACCOUNTS_ENV_OVERRIDE if _ACCOUNTS_ENV_OVERRIDE is not None else _ACCOUNTS_ENV


def account_loss_breaker_scope(account_id: str) -> str:
    """The breaker scope covering every deployment on ``account_id``."""
    return f"account:{account_id}"


def deployment_loss_breaker_scope(deployment_id: str) -> str:
    """The breaker scope covering one deployment alone."""
    return f"deployment:{deployment_id}"


class LossBreakerBreachError(RuntimeError):
    """A new entry was refused because a loss breaker tripped (or cannot be read).

    Carries the scope/kind so a caller can report the breaker rather than a
    generic refusal, and ``state_unreadable`` so an operator can tell "the
    breaker fired" from "the breaker state could not be read" - both refuse
    entries, but only one is a trading-loss event.
    """

    def __init__(
        self,
        message: str,
        *,
        scope: str,
        kind: str | None = None,
        account_id: str | None = None,
        deployment_id: str | None = None,
        state_unreadable: bool = False,
    ) -> None:
        super().__init__(message)
        self.scope = scope
        self.kind = kind
        self.account_id = account_id
        self.deployment_id = deployment_id
        self.state_unreadable = state_unreadable


# ─── Configuration ────────────────────────────────────────────────────────────


# ``LossBreakerLimits``, ``DEFAULT_*`` and the ``strict_bool`` /
# ``strict_fraction`` parsers are imported from ``shared.loss_breaker`` —
# the one source of truth the backtest ``rules.loss_breaker`` rule shares
# (#431).


def _env_lookup(env_values: Mapping[str, str], key: str) -> str | None:
    """The configured value of ``key``, or None when unset (present-empty stays empty)."""
    if key in env_values:
        return env_values[key]
    return None


# ─── Env resolution (.accounts.env file-first, read fresh each call) ──────────

def _accounts_env_values() -> dict[str, str]:
    """``.accounts.env`` overlaid with the process env, read fresh each call.

    No cache: the overlay is one small file read, callers are a once-a-minute
    poll and rare entry checks, and a stale cache would pin thresholds an
    operator just changed.
    """
    return load_accounts_env_values(_accounts_env_path())


def _env_key(account_id: str | None, suffix: str) -> str | None:
    """Per-account env key, or None when the account id cannot form one."""
    if account_id is None:
        return f"{_ENV_PREFIX}{suffix}"
    canonical = re.sub(r"[^A-Za-z0-9_]+", "_", str(account_id).strip().upper()).strip("_")
    if not canonical:
        return None
    return f"{_ENV_PREFIX}{canonical}_{suffix}"


def _env_bool(
    env_values: Mapping[str, str], account_id: str | None, suffix: str, *, default: bool
) -> bool:
    for key in (
        _env_key(account_id, suffix),
        _env_key(None, suffix),
    ):
        if key is None:
            continue
        raw = _env_lookup(env_values, key)
        if raw is None:
            continue
        token = raw.strip().lower()
        if token in {"1", "true", "yes", "y", "on"}:
            return True
        if token in {"0", "false", "no", "n", "off"}:
            return False
        raise ValueError(
            f"Invalid boolean value for {key}: {raw!r}. Valid values are: "
            "0, 1, true, false, yes, no, on, off."
        )
    return default


def _env_fraction(
    env_values: Mapping[str, str], account_id: str | None, suffix: str, *, default: float
) -> float:
    for key in (
        _env_key(account_id, suffix),
        _env_key(None, suffix),
    ):
        if key is None:
            continue
        raw = _env_lookup(env_values, key)
        if raw is None:
            continue
        return strict_fraction(raw, field_name=key)
    return default


def account_loss_breaker_limits(
    account_id: str,
    *,
    env_values: Mapping[str, str] | None = None,
) -> LossBreakerLimits:
    """The account scope's limits: per-account env, then global env, then defaults."""
    env = env_values if env_values is not None else _accounts_env_values()
    return LossBreakerLimits(
        enabled=_env_bool(env, account_id, "ENABLED", default=True),
        daily_loss_fraction=_env_fraction(
            env, account_id, "DAILY_LOSS_FRACTION", default=DEFAULT_DAILY_LOSS_FRACTION
        ),
        max_drawdown_fraction=_env_fraction(
            env, account_id, "MAX_DRAWDOWN_FRACTION", default=DEFAULT_MAX_DRAWDOWN_FRACTION
        ),
    )


def deployment_loss_breaker_limits(
    deployment: LiveDeploymentConfig,
    *,
    env_values: Mapping[str, str] | None = None,
    account_id: str | None = None,
) -> LossBreakerLimits:
    """The deployment scope's limits: its ``settings`` override the account's.

    Only keys actually present in ``settings`` override; an absent key inherits
    the account-level value, so a deployment can tighten one breaker without
    restating the other.

    ``account_id`` overrides which account's env limits apply. Validation of a
    re-point passes the *target* account: the deployment still carries its old
    ``account_id`` until the write lands, but the limits that will govern it
    afterwards are the target's.
    """
    account_limits = account_loss_breaker_limits(
        account_id if account_id is not None else deployment.account_id,
        env_values=env_values,
    )
    settings = deployment.settings or {}
    enabled = account_limits.enabled
    if _SETTINGS_ENABLED in settings:
        enabled = strict_bool(settings[_SETTINGS_ENABLED], field_name=_SETTINGS_ENABLED)
    daily = account_limits.daily_loss_fraction
    if _SETTINGS_DAILY in settings:
        daily = strict_fraction(settings[_SETTINGS_DAILY], field_name=_SETTINGS_DAILY)
    drawdown = account_limits.max_drawdown_fraction
    if _SETTINGS_DRAWDOWN in settings:
        drawdown = strict_fraction(
            settings[_SETTINGS_DRAWDOWN], field_name=_SETTINGS_DRAWDOWN
        )
    return LossBreakerLimits(
        enabled=enabled,
        daily_loss_fraction=daily,
        max_drawdown_fraction=drawdown,
    )


# ─── Observation, evaluation, alerting ────────────────────────────────────────


def _breach_detail(
    *,
    kind: str,
    scope: str,
    account_id: str,
    equity: float,
    day_start_equity: float,
    peak_equity: float,
    threshold: float,
    now: datetime,
) -> dict[str, Any]:
    return {
        "kind": kind,
        "scope": scope,
        "account_id": account_id,
        "equity": equity,
        "day_start_equity": day_start_equity,
        "peak_equity": peak_equity,
        "threshold_fraction": threshold,
        "daily_loss_fraction": (
            (day_start_equity - equity) / day_start_equity
            if day_start_equity > 0
            else None
        ),
        "drawdown_fraction": (
            (peak_equity - equity) / peak_equity if peak_equity > 0 else None
        ),
        "observed_at": now.isoformat(),
    }


def _latch_and_alert(
    *,
    scope: str,
    kind: str,
    account_id: str,
    record: LiveLossBreakerRecord,
    limits: LossBreakerLimits,
    now: datetime,
    deployment_id: str | None = None,
) -> None:
    """Latch ``kind`` on ``scope`` and alert once per episode on transition."""
    equity = float(record.last_equity or 0.0)
    threshold = (
        limits.daily_loss_fraction if kind == "daily" else limits.max_drawdown_fraction
    )
    detail = _breach_detail(
        kind=kind,
        scope=scope,
        account_id=account_id,
        equity=equity,
        day_start_equity=record.day_start_equity,
        peak_equity=record.peak_equity,
        threshold=threshold,
        now=now,
    )
    try:
        transitioned = latch_live_loss_breaker_breach(scope, kind, detail, now)
    except Exception:  # except-kind: money-decision
        # The latch write failed; the in-memory evaluation below still refuses
        # this entry, and the next observation retries the latch.
        logger.exception(
            "Could not persist loss breaker breach latch",
            extra={"data": {"scope": scope, "kind": kind}},
        )
        transitioned = True
    if transitioned:
        logger.error(
            "Loss circuit breaker tripped: %s scope %s (%s) - new entries are "
            "blocked, exits stay allowed; reset with "
            "`python -m scripts.live_loss_breaker reset-drawdown` for the "
            "drawdown breaker (the daily breaker resets at the UTC day boundary)",
            kind,
            scope,
            account_id,
            extra={
                "data": {
                    "alert": "loss_breaker_breach",
                    "scope": scope,
                    "kind": kind,
                    "account_id": account_id,
                    "deployment_id": deployment_id,
                    "equity": equity,
                    "day_start_equity": record.day_start_equity,
                    "peak_equity": record.peak_equity,
                    "threshold_fraction": threshold,
                    "daily_loss_fraction": detail["daily_loss_fraction"],
                    "drawdown_fraction": detail["drawdown_fraction"],
                }
            },
        )


def _deployment_scope_series(
    record: LiveLossBreakerRecord | None,
    *,
    account_equity: float,
    own_pnl: float,
    deployment_pnls: Mapping[str, float],
) -> tuple[float, float | None]:
    """``(scope_equity, anchor_to_persist)`` from ONE breaker ``record``.

    The pure half of :func:`_deployment_scope_equity`: ``record`` is the
    scope's stored state (``None`` when it has no row yet). Callers that
    observe pass the row read INSIDE the write transaction
    (:func:`observe_live_loss_breaker_series`), so the anchor they compute
    from is the anchor that is actually stored.
    """
    if not math.isfinite(account_equity):
        raise ValueError(
            f"account equity must be finite, got {account_equity!r}"
        )
    if not math.isfinite(own_pnl):
        raise ValueError(f"deployment own P&L must be finite, got {own_pnl!r}")
    for dep_id, pnl in deployment_pnls.items():
        if not math.isfinite(float(pnl)):
            raise ValueError(
                f"deployment P&L for {dep_id!r} must be finite, got {pnl!r}"
            )
    total_pnl = sum(float(pnl) for pnl in deployment_pnls.values())
    residual = account_equity - total_pnl
    if record is not None and record.equity_anchor is not None:
        return float(record.equity_anchor) + own_pnl, None
    if record is not None and record.last_equity is not None:
        last_equity = float(record.last_equity)
        if math.isfinite(last_equity):
            return last_equity, last_equity - own_pnl
    return residual + own_pnl, residual


def _deployment_scope_equity(
    *,
    scope: str,
    account_equity: float,
    own_pnl: float,
    deployment_pnls: Mapping[str, float],
) -> tuple[float, float | None]:
    """The deployment scope's equity and the anchor to persist, ONE formula.

    Both the balance poll and the entry gate measure a deployment scope the
    same way: ``equity = equity_anchor + own_pnl``. ``equity_anchor`` is the
    residual ``account_equity - sum(all deployments' P&L)`` captured when the
    scope anchored; while the row carries one, the residual's later drift -
    unattributed broker-side P&L, manual trades, swap/fees, deposits and
    withdrawals - cannot move the scope. Only ``own_pnl`` (this deployment's
    cumulative trading P&L) does.

    Returns ``(scope_equity, anchor_to_persist)``:

    * anchored row -> the stored anchor, ``None`` to persist (it is fixed);
    * row without an anchor (legacy/pre-migration) -> the scope continues
      from its ``last_equity`` so the anchoring observation itself cannot
      trip the breaker, and that continuity base ``last_equity - own_pnl``
      is persisted;
    * no row -> the residual anchors the scope's first observation.

    This reads the stored row in its own session; observations must go
    through :func:`_observe_deployment_scope`, which computes the same
    formula inside the write transaction.
    """
    record = get_live_loss_breaker_state(scope)
    return _deployment_scope_series(
        record,
        account_equity=account_equity,
        own_pnl=own_pnl,
        deployment_pnls=deployment_pnls,
    )


def _observe_deployment_scope(
    *,
    scope: str,
    account_id: str,
    account_equity: float,
    own_pnl: float,
    deployment_pnls: Mapping[str, float],
    now: datetime,
) -> LiveLossBreakerRecord:
    """One deployment-scope observation, anchor read and write atomic.

    The scope's equity is ``equity_anchor + own_pnl`` (or the residual on
    first/legacy anchoring); computing it from a separately-read anchor
    would let a concurrent ``re-anchor`` commit between the read and the
    write and leave the series on the stale anchor. The resolver runs
    inside the observe transaction instead.
    """
    return observe_live_loss_breaker_series(
        scope,
        account_id,
        now,
        lambda record: _deployment_scope_series(
            record,
            account_equity=account_equity,
            own_pnl=own_pnl,
            deployment_pnls=deployment_pnls,
        ),
    )


def _observe_scope(
    *,
    scope: str,
    account_id: str,
    equity: float,
    now: datetime,
    equity_anchor: float | None = None,
) -> LiveLossBreakerRecord:
    """One equity observation for ``scope``.

    A scope's first observation seeds its own baseline from the equity it
    observes - never from another scope's record. A deployment scope observes
    a synthetic equity on a different basis than the account scope, so an
    account-seeded baseline would trip a brand-new deployment instantly (or
    hide its first-day losses when other deployments run at a loss).
    """
    return observe_live_loss_breaker(
        scope, account_id, equity, now, equity_anchor=equity_anchor
    )


def _evaluate_kinds(
    *,
    scope: str,
    record: LiveLossBreakerRecord,
    account_id: str,
    limits: LossBreakerLimits,
    now: datetime,
    deployment_id: str | None = None,
) -> list[str]:
    """The breached kinds on ``record``, latching and alerting each.

    Each kind latches independently: an equity can be both 5 % under the
    day-start baseline AND 20 % under the peak, and latching only one would
    silently clear the other at the UTC rollover. A latched flag refuses even
    when the current equity recovered: the daily latch holds until the UTC
    rollover, the drawdown latch until the operator reset - that is what
    "reset rules are explicit" means.
    """
    if record.day_start_equity <= 0 or record.peak_equity <= 0:
        # A non-positive baseline cannot be a real equity; treating it as a
        # breach would be wrong, treating it as readable would be worse.
        raise LossBreakerBreachError(
            f"Loss breaker state for {scope} holds a non-positive equity "
            f"baseline (day_start={record.day_start_equity}, "
            f"peak={record.peak_equity}); refusing entries until it is reset.",
            scope=scope,
            account_id=account_id,
            deployment_id=deployment_id,
            state_unreadable=True,
        )
    # The breach test itself lives in ``shared.loss_breaker`` — the same
    # state machine the backtest ``rules.loss_breaker`` rule runs (#431).
    series = LossBreakerSeries(
        utc_day=record.utc_day,
        day_start_equity=record.day_start_equity,
        peak_equity=record.peak_equity,
        daily_breached=record.daily_breached,
        drawdown_breached=record.drawdown_breached,
        last_equity=record.last_equity,
    )
    kinds = loss_breaker_breached_kinds(series, limits)
    for kind in kinds:
        _latch_and_alert(
            scope=scope,
            kind=kind,
            account_id=account_id,
            record=record,
            limits=limits,
            now=now,
            deployment_id=deployment_id,
        )
    return kinds


def _gate_scope(
    *,
    scope: str,
    account_id: str,
    equity: float | None,
    now: datetime,
    limits: LossBreakerLimits,
    deployment_id: str | None = None,
    symbol: str | None = None,
    equity_anchor: float | None = None,
    resolve_series: Callable[
        [LiveLossBreakerRecord | None], tuple[float, float | None]
    ]
    | None = None,
) -> LiveLossBreakerRecord:
    """Observe ``scope`` and refuse the entry when its breaker is breached.

    Observes (the equity series must advance for a scope that is checked, or a
    later re-enable would start blind); evaluates only when ``limits`` enables
    the breaker. The caller decides which scopes reach this function - both
    disabled scopes return before any observation. Returns the observed record.

    ``resolve_series`` observes through
    :func:`observe_live_loss_breaker_series` - the equity is computed from
    the stored row INSIDE the write transaction (deployment scopes), so a
    concurrent ``re-anchor`` cannot land a stale anchor between the read and
    the write. Without it the static ``equity``/``equity_anchor`` are
    observed as given (account scopes).
    """
    try:
        if resolve_series is not None:
            record = observe_live_loss_breaker_series(
                scope, account_id, now, resolve_series
            )
        else:
            if equity is None:
                raise ValueError("equity is required without resolve_series")
            record = _observe_scope(
                scope=scope,
                account_id=account_id,
                equity=equity,
                now=now,
                equity_anchor=equity_anchor,
            )
        kinds = (
            _evaluate_kinds(
                scope=scope,
                record=record,
                account_id=account_id,
                limits=limits,
                now=now,
                deployment_id=deployment_id,
            )
            if limits.enabled
            else []
        )
    except LossBreakerBreachError:
        raise
    except Exception as exc:  # except-kind: money-decision
        # Fail closed: a breaker state that cannot be read is never "all
        # clear". The cheap failure is refusing entries; exits never reach
        # this function.
        logger.error(
            "Loss breaker state is unreadable; refusing entries until it can be read",
            extra={
                "data": {
                    "alert": "loss_breaker_state_unreadable",
                    "scope": scope,
                    "account_id": account_id,
                    "deployment_id": deployment_id,
                    "error": repr(exc),
                }
            },
        )
        raise LossBreakerBreachError(
            f"Refusing a live entry: the loss breaker state for {scope} could "
            f"not be read ({exc!r}); an unreadable state is never 'all clear'.",
            scope=scope,
            account_id=account_id,
            deployment_id=deployment_id,
            state_unreadable=True,
        ) from exc
    if kinds:
        current_equity = (
            float(record.last_equity)
            if record.last_equity is not None
            else float(equity or 0.0)
        )
        raise LossBreakerBreachError(
            f"Refusing a live entry: the {'+'.join(kinds)} loss breaker tripped on "
            f"{scope} "
            f"(account '{account_id}'"
            + (f", deployment {deployment_id}, symbol {symbol}" if deployment_id else "")
            + f"): equity {current_equity} vs day-start "
            f"{record.day_start_equity} / peak {record.peak_equity}.",
            scope=scope,
            kind="+".join(kinds),
            account_id=account_id,
            deployment_id=deployment_id,
        )
    return record


#: ``(account_id, reason)`` pairs already alerted for an unmeasurable
#: deployment P&L. Fail-closed refusal on every poll and entry would
#: otherwise repeat the same ERROR forever; one alert per episode - cleared
#: when the P&L becomes measurable again - is the surface an operator needs.
_PNL_UNMEASURABLE_ALERTED: set[tuple[str, str]] = set()

#: Grace before a POLL-side graced ``loss_breaker_pnl_unmeasurable`` episode
#: pages (#663, #744). A cTrader quote request that times out at a busy bar
#: boundary (the US cash open), or a pip-value lookup that times out or finds
#: the adapter not yet connected right after a restart, recovers on the next
#: poll; paging each one trains operators to ignore this alert. The
#: measurement still returns ``None`` at once; only the ERROR of the daemon's
#: balance poll (``page_grace=True``) waits until the per-account gap has
#: lasted this long, i.e. survived the next poll - so it must stay below
#: ``live_runner.daemon.BALANCE_POLL_INTERVAL_SECONDS``. A measurement on the
#: entry path refuses an entry and pages at once.
PNL_UNMEASURABLE_PAGE_GRACE_SECONDS = 45.0

#: The ``reason`` of a quote-gap episode (#663).
UNUSABLE_QUOTE_REASON = "unusable_quote"

#: The ``reason`` of a pip-value episode whose lookup never answered - a
#: timeout or the adapter not yet connected (#744). Graced exactly like
#: ``unusable_quote``: entries stay refused during the grace, only the
#: poll-side page waits.
PIP_VALUE_TRANSIENT_REASON = "pip_value_transient"

#: The ``reason`` of a pip-value episode whose lookup ANSWERED but the value
#: is unusable (non-finite, non-positive) or failed permanently (#744): it
#: pages on the first miss, grace or not.
MISSING_PIP_VALUE_REASON = "missing_pip_value"

#: ``(account_id, reason)`` -> (monotonic time the gap began, the symbol that
#: opened it) for each live graced episode. Keyed by reason so alternating
#: causes each keep their own clock; one entry per ``(account, reason)`` with
#: a live gap, bounded by the account count and cleared on every measured
#: P&L.
_PNL_UNMEASURABLE_PAGE_GAP: dict[tuple[str, str], tuple[float, str]] = {}

#: The grace's clock. Patched in tests instead of ``time.monotonic`` itself,
#: which the event loop also reads.
_monotonic = time.monotonic

#: Pip values cached per ``(account_id, symbol, UTC day)``: the poll resolves
#: the pip value of EVERY symbol the account ever traded, once a minute. The
#: account id is part of the key because a pip value is in the ACCOUNT's
#: currency - cTrader converts through the account's deposit asset, and two
#: brokers can quote the same symbol name in different contracts, so one
#: account's value must never stand in for another's. The day bucket means a
#: long-closed, unresolvable symbol is NOT skipped forever: the cache only
#: avoids re-fetching within the same UTC day, and the next day the lookup
#: fails again (now with an alert). The entry path's deployment-P&L lookup
#: shares this cache; only sizing resolves pip values truly fresh.
_PIP_VALUE_CACHE: dict[tuple[str, str, str], float] = {}


def _alert_pnl_unmeasurable(
    account_id: str, reason: str, detail: Mapping[str, Any]
) -> None:
    """One ERROR ``data.alert`` per unmeasurable-P&L episode.

    The deployment breaker is enabled by default, so an unmeasurable P&L
    refuses every deployment-scoped entry on the account - a silent,
    indefinite stop without this alert. ``reason`` distinguishes the cause
    (``ledger_reconciliation``, ``unpriced_fills``, ``corrupt_commission``,
    ``missing_pip_value``, ``pip_value_transient``, ``unusable_quote``,
    ``flows_unreadable``).
    """
    account_key = str(account_id)
    # Another cause took over: a later gap of a different reason is a new
    # gap, so its ``account_gap_seconds`` must not include this episode
    # (#663, #744).
    for gap_key in [
        key
        for key in _PNL_UNMEASURABLE_PAGE_GAP
        if key[0] == account_key and key[1] != reason
    ]:
        _PNL_UNMEASURABLE_PAGE_GAP.pop(gap_key, None)
    key = (str(account_id), reason)
    if key in _PNL_UNMEASURABLE_ALERTED:
        return
    _PNL_UNMEASURABLE_ALERTED.add(key)
    logger.error(
        "Deployment trading P&L is unmeasurable; deployment-scoped loss "
        "breaker entries on this account are refused until it can be "
        "measured again (see docs/live-deploy-runbook.md, Loss Circuit "
        "Breaker, for the repair path)",
        extra={
            "data": {
                "alert": "loss_breaker_pnl_unmeasurable",
                "account_id": str(account_id),
                "reason": reason,
                **dict(detail),
            }
        },
    )


def forget_pnl_unmeasurable_page_gaps(account_id: str) -> None:
    """Drop ``account_id``'s graced-gap starts (its credentials were refused).

    A gap must not age through an auth block, which raises its own alert: the
    first failure after it would page at once with an inflated
    ``account_gap_seconds`` (#663, #744). An ordinary reconnect keeps the gap,
    or a session that drops between polls would never page.
    """
    account_key = str(account_id)
    for gap_key in [
        key for key in _PNL_UNMEASURABLE_PAGE_GAP if key[0] == account_key
    ]:
        _PNL_UNMEASURABLE_PAGE_GAP.pop(gap_key, None)


def _clear_pnl_unmeasurable(account_id: str) -> None:
    """End every unmeasurable-P&L episode on ``account_id`` (P&L measured)."""
    account_key = str(account_id)
    for gap_key in [
        key for key in _PNL_UNMEASURABLE_PAGE_GAP if key[0] == account_key
    ]:
        _PNL_UNMEASURABLE_PAGE_GAP.pop(gap_key, None)
    _PNL_UNMEASURABLE_ALERTED.difference_update(
        {
            key
            for key in _PNL_UNMEASURABLE_ALERTED
            if key[0] == str(account_id)
        }
    )


async def _untrusted_fill_refs(account_id: str) -> list[dict[str, Any]]:
    """The untrusted fills behind an ``unpriced_fills`` failure, for the alert."""
    try:
        return await asyncio.to_thread(list_untrusted_fill_references, account_id)
    except Exception:  # except-kind: loop-survival
        logger.exception(
            "Could not list untrusted fill references for the P&L alert",
            extra={"data": {"account_id": account_id}},
        )
        return []


class _PipValueLookup(NamedTuple):
    """Outcome of one pip-value lookup for the deployment-P&L measurement.

    ``value`` is set on success. On failure ``reason`` is
    :data:`PIP_VALUE_TRANSIENT_REASON` when the lookup never answered (a
    timeout, or the adapter not yet connected - the next poll retries) or
    :data:`MISSING_PIP_VALUE_REASON` when it answered unusable or failed
    permanently; ``error`` then carries ``"<ExcType>: <exc>"`` for the alert.
    """

    value: float | None
    reason: str | None = None
    error: str | None = None


def _pip_value_lookup_transient(exc: BaseException, adapter: Any) -> bool:
    """Did the pip-value lookup fail transiently, i.e. never produce an answer?

    Typed, not message-matched: builtin ``OSError`` covers ``TimeoutError``
    (``asyncio.TimeoutError`` is the same class on 3.11+) and
    ``ConnectionError`` (incl. ``CTraderConnectionLostError``); cTrader's
    Twisted deferred-response timeout is its own class, recognised through
    the adapter's classifier. Failing that, an adapter that reports itself
    not connected/authenticated could not even attempt the lookup - the next
    poll retries. Everything else (``ValueError`` contract refusals, broker
    API errors, auth-terminal errors, unexpected exceptions) is permanent:
    the lookup answered or will never answer usefully, so it pages at once.
    """
    if isinstance(exc, ValueError) or _is_ctrader_terminal_auth_error(exc):
        # Checked before the connection state: a terminal auth failure itself
        # sets ``_authenticated`` False, and a contract refusal stays a refusal
        # whatever the session does.
        return False
    if isinstance(exc, OSError):
        return True
    return _is_ctrader_deferred_timeout(exc) or (
        getattr(adapter, "_connected", None) is False
        or getattr(adapter, "_authenticated", None) is False
    )


def _is_ctrader_terminal_auth_error(exc: BaseException) -> bool:
    """A broker verdict on the credentials (lazy import, cTrader is optional)."""
    try:
        from live_runner.ctrader_adapter import CTraderAuthTerminalError
    except Exception:  # except-kind: loop-survival - cTrader optional here
        return False
    return isinstance(exc, CTraderAuthTerminalError)


def _is_ctrader_deferred_timeout(exc: BaseException) -> bool:
    """cTrader's Twisted deferred-response timeout, via the adapter's classifier.

    Twisted's ``TimeoutError`` is not the builtin, so ``isinstance(exc,
    OSError)`` cannot see it; the classifier is imported lazily because the
    cTrader stack is optional on this path.
    """
    try:
        from live_runner.ctrader_adapter import _classify_deferred_response_timeout
    except Exception:  # except-kind: loop-survival - cTrader optional here
        return False
    timed_out, _ = _classify_deferred_response_timeout(exc, str(exc))
    return timed_out


async def _pip_value_for_symbol(
    adapter: Any, account_id: str, symbol: str, *, day_key: str
) -> _PipValueLookup:
    """The symbol's pip value for ``account_id``, cached per UTC day."""
    key = (str(account_id), symbol, day_key)
    cached = _PIP_VALUE_CACHE.get(key)
    if cached is not None:
        return _PipValueLookup(value=cached)
    try:
        pip_value = await adapter.get_pip_value(symbol)
        value = float(pip_value.value)
    except Exception as exc:  # except-kind: money-decision
        logger.warning(
            "Deployment P&L is unmeasurable: no pip value for %s (%r)",
            symbol,
            exc,
            extra={"data": {"symbol": symbol}},
        )
        transient = _pip_value_lookup_transient(exc, adapter)
        return _PipValueLookup(
            value=None,
            reason=PIP_VALUE_TRANSIENT_REASON if transient else MISSING_PIP_VALUE_REASON,
            error=f"{type(exc).__name__}: {exc}",
        )
    if not math.isfinite(value) or value <= 0:
        logger.warning(
            "Deployment P&L is unmeasurable: pip value for %s is %r",
            symbol,
            value,
            extra={"data": {"symbol": symbol}},
        )
        return _PipValueLookup(value=None, reason=MISSING_PIP_VALUE_REASON)
    if len(_PIP_VALUE_CACHE) > 2000:
        _PIP_VALUE_CACHE.clear()
    _PIP_VALUE_CACHE[key] = value
    return _PipValueLookup(value=value)


def _graced_pnl_unmeasurable_alert(
    account_id: str,
    reason: str,
    symbol: str,
    *,
    page_grace: bool,
    detail: Mapping[str, Any] | None = None,
) -> None:
    """Alert a graced ``loss_breaker_pnl_unmeasurable`` reason (#663, #744).

    The measurement already failed closed, so only the ERROR waits: with
    ``page_grace`` (the daemon's balance poll, where no entry is refused) the
    page fires once the account's gap for ``reason`` has lasted
    :data:`PNL_UNMEASURABLE_PAGE_GRACE_SECONDS`; every other caller - the
    entry path, whose ``None`` refuses an entry - pages at once. The gap is
    per ``(account, reason)``; a different unmeasurable reason restarts it
    (see :func:`_alert_pnl_unmeasurable`).
    """
    now = _monotonic()
    since, first_symbol = _PNL_UNMEASURABLE_PAGE_GAP.setdefault(
        (str(account_id), reason), (now, symbol)
    )
    if not page_grace or now - since >= PNL_UNMEASURABLE_PAGE_GRACE_SECONDS:
        _alert_pnl_unmeasurable(
            account_id,
            reason,
            {
                "symbol": symbol,
                "first_failed_symbol": first_symbol,
                "account_gap_seconds": round(now - since, 1),
                **dict(detail or {}),
            },
        )


async def account_deployment_trading_pnls(
    adapter: Any,
    account_id: str,
    *,
    page_grace: bool = False,
) -> dict[str, float] | None:
    """Trading P&L per deployment on ``account_id``, in account currency.

    Realized plus unrealized P&L reconstructed from the persisted fill ledger
    (:func:`live_runner.ledger.store.get_account_deployment_trading_flows`) and marked
    to market with the adapter's current quotes and pip values. For each
    deployment and symbol::

        pnl = pip_value * (cash + net_qty * mark_price) - commission

    where ``cash`` is net cash paid (negative) or received (positive) over all
    fills, ``net_qty`` the signed open quantity and ``mark_price`` the
    conservative side of the book (bid for a long, ask for a short). Deployments
    without fills are absent - their P&L is 0.

    Returns ``None`` when ANY deployment's P&L cannot be measured exactly - an
    untrusted fill price, a missing or unusable quote or pip value, an
    unresolved ``ledger_reconciliation_required`` flag on the account (the
    ledger may be missing fills, #277/#330), or an unreadable ledger. Callers
    treat ``None`` as "deployment scopes cannot be evaluated" and fail
    closed: an unmeasurable P&L is never "no loss". Every ``None`` also raises
    one ERROR ``loss_breaker_pnl_unmeasurable`` alert per episode. With
    ``page_grace`` (the daemon's balance poll only, where no entry is
    refused) an ``unusable_quote`` or ``pip_value_transient`` ERROR waits
    until the account's gap outlasts
    :data:`PNL_UNMEASURABLE_PAGE_GRACE_SECONDS` (#663, #744); every other
    caller - the entry path, whose ``None`` refuses an entry - pages at once.
    """
    try:
        unresolved_flags = await asyncio.to_thread(
            list_unresolved_ledger_reconciliation_flags, account_id
        )
        if unresolved_flags:
            _alert_pnl_unmeasurable(
                account_id,
                "ledger_reconciliation",
                {
                    "unresolved_flags": unresolved_flags,
                    "detail": (
                        "an unresolved ledger_reconciliation_required audit "
                        "row exists for this account; the fill ledger may be "
                        "missing broker-side closes (#277/#330). Resolve with "
                        "`python -m scripts.live_loss_breaker resolve-ledger-flag`"
                    ),
                },
            )
            return None
        flows = await asyncio.to_thread(get_account_deployment_trading_flows, account_id)
    except Exception:  # except-kind: money-decision
        logger.exception(
            "Deployment trading flows are unreadable; deployment loss breaker "
            "scopes cannot be measured",
            extra={"data": {"account_id": account_id}},
        )
        _alert_pnl_unmeasurable(
            account_id, "flows_unreadable", {"detail": "ledger read raised"}
        )
        return None
    if not flows:
        _clear_pnl_unmeasurable(account_id)
        return {}
    symbols = sorted({symbol for dep in flows.values() for symbol in dep})
    pip_values: dict[str, float] = {}
    marks: dict[str, tuple[float, float]] = {}
    day_key = datetime.now(timezone.utc).date().isoformat()
    for symbol in symbols:
        lookup = await _pip_value_for_symbol(
            adapter, account_id, symbol, day_key=day_key
        )
        if lookup.value is None:
            if lookup.reason == PIP_VALUE_TRANSIENT_REASON:
                _graced_pnl_unmeasurable_alert(
                    account_id,
                    PIP_VALUE_TRANSIENT_REASON,
                    symbol,
                    page_grace=page_grace,
                    detail={"lookup_error": lookup.error},
                )
            else:
                detail: dict[str, Any] = {"symbol": symbol}
                if lookup.error:
                    detail["lookup_error"] = lookup.error
                _alert_pnl_unmeasurable(
                    account_id, MISSING_PIP_VALUE_REASON, detail
                )
            return None
        pip_values[symbol] = lookup.value
    # Every pip value answered: that gap is over even if a quote fails next.
    _PNL_UNMEASURABLE_PAGE_GAP.pop((str(account_id), PIP_VALUE_TRANSIENT_REASON), None)
    open_symbols = {
        symbol
        for dep in flows.values()
        for symbol, flow in dep.items()
        if flow["net_qty"]
    }
    for symbol in symbols:
        if symbol not in open_symbols:
            continue
        try:
            quote = await adapter.get_quote(symbol)
            bid, ask = validate_live_quote_prices(
                quote, symbol=symbol, label="Loss breaker deployment P&L mark"
            )
        except Exception as exc:  # except-kind: money-decision
            logger.warning(
                "Deployment P&L is unmeasurable: no usable quote for %s (%r)",
                symbol,
                exc,
                extra={"data": {"account_id": account_id, "symbol": symbol}},
            )
            _graced_pnl_unmeasurable_alert(
                account_id,
                UNUSABLE_QUOTE_REASON,
                symbol,
                page_grace=page_grace,
            )
            return None
        marks[symbol] = (bid, ask)
    pnls: dict[str, float] = {}
    for deployment_id, dep_flows in flows.items():
        total = 0.0
        for symbol, flow in dep_flows.items():
            if flow.get("corrupt_commissions"):
                # A stored fee the write guard would refuse (#676): summing
                # it would judge the deployment on a wrong number.
                _alert_pnl_unmeasurable(
                    account_id,
                    "corrupt_commission",
                    {
                        "symbol": symbol,
                        "deployment_id": deployment_id,
                        "corrupt_commission_count": int(flow["corrupt_commissions"]),
                    },
                )
                return None
            if flow["unpriced_fills"]:
                # The untrusted-fill query runs only when this episode has not
                # alerted yet: the poll reaches this branch every minute, and
                # the dedupe inside _alert_pnl_unmeasurable makes a repeat
                # call a no-op anyway.
                if (str(account_id), "unpriced_fills") not in _PNL_UNMEASURABLE_ALERTED:
                    fills = await _untrusted_fill_refs(account_id)
                    _alert_pnl_unmeasurable(
                        account_id,
                        "unpriced_fills",
                        {
                            "symbol": symbol,
                            "deployment_id": deployment_id,
                            "unpriced_fill_count": int(flow["unpriced_fills"]),
                            "untrusted_fills": fills,
                        },
                    )
                return None
            mark = 0.0
            if flow["net_qty"]:
                bid, ask = marks[symbol]
                mark = bid if flow["net_qty"] > 0 else ask
            total += (
                pip_values[symbol]
                * (flow["cash"] + flow["net_qty"] * mark)
                - flow["commission"]
            )
        pnls[deployment_id] = total
    _clear_pnl_unmeasurable(account_id)
    return pnls


def _entry_breaker_limits(
    deployment: LiveDeploymentConfig, env_values: Mapping[str, str] | None = None
) -> tuple[LossBreakerLimits, LossBreakerLimits]:
    """The ``(account, deployment)`` limits an entry is judged by, or a refusal."""
    try:
        account_limits = account_loss_breaker_limits(
            deployment.account_id, env_values=env_values
        )
        deployment_limits = deployment_loss_breaker_limits(
            deployment, env_values=env_values
        )
    except ValueError as exc:
        # A malformed LOSS_BREAKER_* value or deployment setting is a
        # configuration error, not a breach - but it must still refuse
        # distinctly ("loss breaker configuration invalid"), never fall into
        # the generic refusal handler where it reads as an unrelated failure.
        raise LossBreakerBreachError(
            f"Refusing a live entry: the loss breaker configuration for "
            f"'{deployment.account_id}' is invalid ({exc}); fix the "
            "LOSS_BREAKER_* settings or the deployment's loss_breaker_* "
            "settings - an unverifiable configuration is never 'all clear'.",
            scope=account_loss_breaker_scope(deployment.account_id),
            kind="config_invalid",
            account_id=deployment.account_id,
            deployment_id=str(deployment.id),
            state_unreadable=True,
        ) from exc
    return account_limits, deployment_limits


def refuse_entry_if_loss_breaker_tripped(
    deployment: LiveDeploymentConfig,
    *,
    equity: float,
    deployment_pnls: Mapping[str, float] | None = None,
    now: datetime | None = None,
    env_values: Mapping[str, str] | None = None,
    symbol: str | None = None,
) -> None:
    """The entry gate: refuse when the account or deployment breaker is tripped.

    Called from ``prepare_order_with_risk`` after the exit branch, so exits are
    never blocked. ``equity`` is the BROKER account equity the caller resolved
    for the breaker - never a caller-supplied sizing balance, which would
    poison the persisted equity series. ``deployment_pnls`` maps deployment id
    to its trading P&L on the account
    (:func:`account_deployment_trading_pnls`); the deployment scope's equity
    is computed from it by :func:`_deployment_scope_equity` - the same anchored
    formula the balance poll uses. ``None`` means the P&L could not be
    measured, which fails closed when the deployment breaker is enabled and
    skips the scope when it is disabled.
    """
    observed_at = now or datetime.now(timezone.utc)
    equity_value = float(equity)
    account_limits, deployment_limits = _entry_breaker_limits(
        deployment, env_values
    )
    if not (account_limits.enabled or deployment_limits.enabled):
        # Both scopes disabled: the breaker measures nothing, so it must not
        # demand an equity read it would never use - the caller skips the
        # (possibly expensive, e.g. cTrader unrealized-P&L) equity fetch.
        return
    if not math.isfinite(equity_value) or equity_value <= 0:
        # Unreadable equity fails closed: there is no balance to measure a
        # loss against, so the breaker cannot prove it is safe to add risk.
        raise LossBreakerBreachError(
            f"Refusing a live entry: account equity {equity!r} for "
            f"'{deployment.account_id}' is not a usable positive finite number; "
            "the loss breaker cannot measure a loss without it.",
            scope=account_loss_breaker_scope(deployment.account_id),
            account_id=deployment.account_id,
            deployment_id=str(deployment.id),
            state_unreadable=True,
        )
    account_id = deployment.account_id
    account_scope = account_loss_breaker_scope(account_id)
    deployment_scope = deployment_loss_breaker_scope(str(deployment.id))
    # The account scope is observed first even when its own breaker is
    # disabled: its record keeps the equity series warm for a later re-enable.
    _gate_scope(
        scope=account_scope,
        account_id=account_id,
        equity=equity_value,
        now=observed_at,
        limits=account_limits,
        deployment_id=str(deployment.id),
        symbol=symbol,
    )
    if deployment_pnls is None:
        if deployment_limits.enabled:
            # The deployment scope measures the deployment's own P&L; without
            # it there is nothing to measure against, and "cannot measure" is
            # never "no loss".
            raise LossBreakerBreachError(
                f"Refusing a live entry: the deployment loss breaker for "
                f"{deployment_scope} cannot measure the deployment's own "
                "trading P&L (unreadable ledger, quote or pip value); an "
                "unmeasurable deployment scope is never 'all clear'.",
                scope=deployment_scope,
                account_id=account_id,
                deployment_id=str(deployment.id),
                state_unreadable=True,
            )
        return
    own_pnl = float(deployment_pnls.get(str(deployment.id), 0.0))
    _gate_scope(
        scope=deployment_scope,
        account_id=account_id,
        equity=None,
        now=observed_at,
        limits=deployment_limits,
        deployment_id=str(deployment.id),
        symbol=symbol,
        resolve_series=lambda record: _deployment_scope_series(
            record,
            account_equity=equity_value,
            own_pnl=own_pnl,
            deployment_pnls=deployment_pnls,
        ),
    )


def refuse_entry_if_loss_breaker_latched(deployment: LiveDeploymentConfig) -> None:
    """Refuse an entry whose breaker latched after its gate ran (#605).

    :func:`refuse_entry_if_loss_breaker_tripped` runs before sizing; the
    balance poll trips the breaker on its own task, without the account order
    lock, so a trip can land while the entry still awaits the broker. The
    poll's cancel sweep retires only orders it can already list, so the entry
    must not go out. Reads the persisted latches only - no broker call, no
    observation - and judges each scope by its own switch like the gate. A
    failed read refuses; a scope without a row was never observed, so nothing
    can have latched it.
    """
    account_id = deployment.account_id
    deployment_id = str(deployment.id)
    account_limits, deployment_limits = _entry_breaker_limits(deployment)
    for scope, limits in (
        (account_loss_breaker_scope(account_id), account_limits),
        (deployment_loss_breaker_scope(deployment_id), deployment_limits),
    ):
        if not limits.enabled:
            continue
        try:
            record = get_live_loss_breaker_state(scope)
        except Exception as exc:  # except-kind: money-decision
            logger.exception(
                "Loss breaker latch is unreadable at submission; refusing the entry",
                extra={
                    "data": {
                        "alert": "loss_breaker_state_unreadable",
                        "scope": scope,
                        "account_id": account_id,
                        "deployment_id": deployment_id,
                        "error": repr(exc),
                    }
                },
            )
            raise LossBreakerBreachError(
                f"Refusing a live entry: the loss breaker latch for {scope} could "
                f"not be read at submission ({exc!r}); an unreadable state is "
                "never 'all clear'.",
                scope=scope,
                account_id=account_id,
                deployment_id=deployment_id,
                state_unreadable=True,
            ) from exc
        if record is None:
            continue
        kinds = [
            kind
            for kind, latched in (
                ("daily", record.daily_breached),
                ("drawdown", record.drawdown_breached),
            )
            if latched
        ]
        if kinds:
            raise LossBreakerBreachError(
                f"Refusing a live entry: the {'+'.join(kinds)} loss breaker on "
                f"{scope} tripped while the entry was being prepared.",
                scope=scope,
                kind="+".join(kinds),
                account_id=account_id,
                deployment_id=deployment_id,
            )


def observe_account_loss_breaker_equity(
    account_id: str,
    equity: float,
    *,
    now: datetime | None = None,
    deployments: Iterable[LiveDeploymentConfig] = (),
    deployment_pnls: Mapping[str, float] | None = None,
    env_values: Mapping[str, str] | None = None,
) -> None:
    """Balance-poll hook: advance every breaker scope on ``account_id``.

    Called once per balance snapshot with the equity just read from the broker.
    Observing (not just checking) is what makes the breakers trip between
    entries: the latch and the alert fire on the poll, and the next entry is
    refused. A failure here is logged, never raised - the entry gate re-checks
    everything itself, so a missed observation cannot fail open.

    ``deployment_pnls`` maps deployment id to its trading P&L
    (:func:`account_deployment_trading_pnls`); each deployment scope observes
    the anchored equity :func:`_deployment_scope_equity` computes - the
    persisted ``equity_anchor`` plus its own P&L - so the scope moves only
    with its own deployment's P&L and is immune to unattributed equity
    changes, deposits and other deployments' P&L. ``None`` means the P&L
    could not be measured: deployment scopes are skipped this round (the
    entry gate still refuses entries it cannot measure) while the account
    scope is always observed.
    """
    observed_at = now or datetime.now(timezone.utc)
    deployment_list = list(deployments)
    try:
        equity_value = float(equity)
    except (TypeError, ValueError, OverflowError):
        equity_value = math.nan
    if not math.isfinite(equity_value) or equity_value <= 0:
        logger.error(
            "Loss breaker observation skipped: account equity is not a usable "
            "positive finite number",
            extra={
                "data": {
                    "alert": "loss_breaker_equity_unreadable",
                    "account_id": account_id,
                    "equity": repr(equity),
                }
            },
        )
        return
    account_scope = account_loss_breaker_scope(account_id)
    try:
        account_limits = account_loss_breaker_limits(
            account_id, env_values=env_values
        )
        # The account scope is always observed: deployment scopes need the
        # account equity series even when the account breaker itself is
        # disabled. A breach latches and alerts inside _evaluate_kinds; the
        # poll itself never refuses anything - the entry gate does that.
        account_record = _observe_scope(
            scope=account_scope,
            account_id=account_id,
            equity=equity_value,
            now=observed_at,
        )
        scopes: list[tuple[str, LiveLossBreakerRecord, LossBreakerLimits, str | None]] = [
            (account_scope, account_record, account_limits, None)
        ]
        total_pnl = (
            sum(float(pnl) for pnl in deployment_pnls.values())
            if deployment_pnls is not None
            else None
        )
        if total_pnl is None and any(
            str(d.account_id) == str(account_id) for d in deployment_list
        ):
            logger.warning(
                "Deployment loss breaker scopes skipped this poll: deployment "
                "P&L is unmeasurable; the entry gate still fails closed",
                extra={"data": {"account_id": account_id}},
            )
        for deployment in deployment_list:
            if str(deployment.account_id) != str(account_id):
                continue
            if total_pnl is None:
                # Deployment P&L is unmeasurable this round: skip the scope
                # rather than observe it on account equity it does not own.
                # The entry gate refuses entries it cannot measure.
                continue
            own_pnl = float(deployment_pnls.get(str(deployment.id), 0.0))  # type: ignore[union-attr]
            dep_scope = deployment_loss_breaker_scope(str(deployment.id))
            limits = deployment_loss_breaker_limits(deployment, env_values=env_values)
            dep_record = _observe_deployment_scope(
                scope=dep_scope,
                account_id=account_id,
                account_equity=equity_value,
                own_pnl=own_pnl,
                deployment_pnls=deployment_pnls,  # type: ignore[arg-type]
                now=observed_at,
            )
            scopes.append(
                (
                    deployment_loss_breaker_scope(str(deployment.id)),
                    dep_record,
                    limits,
                    str(deployment.id),
                )
            )
        for scope, record, limits, deployment_id in scopes:
            if not limits.enabled:
                continue
            try:
                _evaluate_kinds(
                    scope=scope,
                    record=record,
                    account_id=account_id,
                    limits=limits,
                    now=observed_at,
                    deployment_id=deployment_id,
                )
            except LossBreakerBreachError as exc:
                # A non-positive stored baseline: the entry gate refuses on it;
                # the poll reports and moves on to the next scope.
                logger.error(
                    "Loss breaker state holds a non-positive equity baseline",
                    extra={
                        "data": {
                            "account_id": account_id,
                            "scope": scope,
                            "error": str(exc),
                        }
                    },
                )
    except Exception:  # except-kind: loop-survival
        logger.exception(
            "Loss breaker observation failed; entries still fail closed at the gate",
            extra={"data": {"account_id": account_id, "scope": account_scope}},
        )


def reset_drawdown_breaker(
    scope: str,
    *,
    equity: float,
    now: datetime | None = None,
) -> LiveLossBreakerRecord | None:
    """Operator reset of the drawdown breaker for ``scope`` (CLI-facing).

    Thin wrapper over ``live_runner.control_state.reset_live_loss_breaker_drawdown`` so
    the CLI and tests share one entry point. Returns the new state, or None
    when the scope has no row yet.
    """
    return reset_live_loss_breaker_drawdown(
        scope, equity, now or datetime.now(timezone.utc)
    )


def _breaker_row_age_seconds(
    row: LiveLossBreakerRecord, reference: datetime
) -> float | None:
    """``reference - row.last_observed_at`` in seconds, or None if unrecorded."""
    observed = row.last_observed_at
    if observed is None:
        return None
    if observed.tzinfo is None:
        observed = observed.replace(tzinfo=timezone.utc)
    if reference.tzinfo is None:
        reference = reference.replace(tzinfo=timezone.utc)
    return (reference - observed).total_seconds()


def reanchor_deployment_loss_breaker_scope(
    scope: str,
    *,
    account_equity: float,
    actor: str = "operator",
    now: datetime | None = None,
    equity_observed_at: datetime | None = None,
) -> LiveLossBreakerRecord:
    """Operator re-anchor of one deployment scope (``re-anchor`` CLI).

    Re-bases ``equity_anchor`` to the CURRENT residual - ``account_equity``
    minus the sum of all deployment P&L on the account - and shifts the
    scope's whole equity series (``last_equity``, ``day_start_equity``,
    ``peak_equity``) by the same delta, so no breaker fraction jumps.
    Existing latches are kept: re-anchoring fixes the measurement basis
    after e.g. a large deposit/withdrawal or an account repoint; it does
    not clear a trip.

    The account is the deployment's CURRENT ``account_id`` resolved from
    the live deployment row - never the breaker row's stored ``account_id``,
    which a re-point leaves stale until the next observation. The re-anchor
    refuses when the deployment row is missing, when the account carries an
    unresolved ``ledger_reconciliation_required`` flag or an untrusted fill
    (the same conditions that make the live P&L unmeasurable), or when a
    deployment row that has fills was last observed more than
    ``STALE_SNAPSHOT_SECONDS`` before ``equity_observed_at`` (default: the
    re-anchor time) - a stale row P&L would silently skew the residual.

    Deployment P&L is reconstructed from the persisted breaker rows
    (``last_equity - equity_anchor`` per anchored deployment scope) - the
    same measure the scopes themselves observe, as of each row's last
    observation. The command refuses when the total cannot be known: a
    deployment scope that has not anchored yet while the fill ledger shows
    it has fills, or a deployment with fills but no anchored scope row at
    all. Deployments without fills contribute exactly 0.
    """
    normalized_scope = str(scope or "").strip()
    kind, _, deployment_id = normalized_scope.partition(":")
    if kind != "deployment" or not deployment_id:
        raise ValueError(
            "re-anchor applies to deployment scopes only "
            f"(deployment:<id>), got {scope!r}"
        )
    equity_value = float(account_equity)
    if not math.isfinite(equity_value) or equity_value <= 0:
        raise ValueError(
            f"account equity must be a positive finite number, got {account_equity!r}"
        )
    record = get_live_loss_breaker_state(normalized_scope)
    if record is None:
        raise ValueError(f"no loss breaker state for scope {normalized_scope!r}")
    deployment = get_live_deployment(deployment_id)
    if deployment is None:
        raise ValueError(
            f"no live deployment {deployment_id!r}; the re-anchor resolves "
            "the deployment's CURRENT account from the deployment row"
        )
    account_id = str(deployment.account_id)
    observed_at = now or datetime.now(timezone.utc)
    equity_time = equity_observed_at or observed_at

    unresolved_flags = list_unresolved_ledger_reconciliation_flags(account_id)
    if unresolved_flags:
        raise ValueError(
            "deployment P&L cannot be fully measured: unresolved "
            f"ledger_reconciliation_required flags on {account_id!r} "
            f"({', '.join(unresolved_flags)}); resolve them with "
            "`python -m scripts.live_loss_breaker resolve-ledger-flag` first"
        )
    untrusted_fills = list_untrusted_fill_references(account_id)
    if untrusted_fills:
        raise ValueError(
            "deployment P&L cannot be fully measured: "
            f"{len(untrusted_fills)} fill(s) on {account_id!r} have no "
            "trusted price; repair the fill ledger before re-anchoring"
        )

    states = list_live_loss_breaker_states(account_id)
    dep_rows = [
        row for row in states if row.scope.startswith("deployment:")
    ]
    flows = get_account_deployment_trading_flows(account_id)

    anchored_pnls: dict[str, float] = {}
    unanchored: list[str] = []
    for row in dep_rows:
        dep = row.scope.split(":", 1)[1]
        if row.equity_anchor is not None and row.last_equity is not None:
            anchored_pnls[dep] = float(row.last_equity) - float(row.equity_anchor)
        else:
            unanchored.append(dep)

    problems: list[str] = [
        f"deployment {dep} has fills but its breaker scope has not "
        "anchored yet; wait for the next breaker observation"
        for dep in unanchored
        if dep in flows
    ]
    problems.extend(
        f"deployment {dep} has fills but no anchored breaker scope "
        "row on this account"
        for dep in flows
        if dep not in anchored_pnls and dep not in unanchored
    )
    for row in dep_rows:
        dep = row.scope.split(":", 1)[1]
        if dep not in flows:
            continue
        age = _breaker_row_age_seconds(row, equity_time)
        if age is None:
            problems.append(
                f"deployment {dep} has fills but its breaker row has no "
                "recorded observation time"
            )
        elif age > STALE_SNAPSHOT_SECONDS:
            problems.append(
                f"deployment {dep} was last observed {age:.0f}s before the "
                f"equity observation (limit {STALE_SNAPSHOT_SECONDS:.0f}s); "
                "wait for a fresh breaker observation"
            )
        elif age < -60:
            problems.append(
                f"deployment {dep} was last observed {-age:.0f}s AFTER the "
                "equity observation; check the observation timestamps"
            )
    if problems:
        raise ValueError(
            "deployment P&L cannot be fully measured, so the residual is "
            "unknown: " + "; ".join(sorted(problems))
        )

    own_pnl = anchored_pnls.get(deployment_id, 0.0)
    total_pnl = sum(anchored_pnls.values())
    residual = equity_value - total_pnl

    updated = reanchor_live_loss_breaker_deployment(
        normalized_scope,
        equity_anchor=residual,
        reanchored_at=observed_at,
        account_id=account_id,
    )
    if updated is None:
        raise ValueError(
            f"loss breaker state for scope {normalized_scope!r} disappeared "
            "mid-re-anchor"
        )
    record_live_control_audit(
        action="loss_breaker.reanchor",
        target_type="live_loss_breaker_state",
        target_id=normalized_scope,
        actor=actor,
        succeeded=True,
        detail={
            "account_id": account_id,
            "account_equity": equity_value,
            "total_deployment_pnl": total_pnl,
            "own_pnl": own_pnl,
            "equity_anchor_before": record.equity_anchor,
            "equity_anchor_after": residual,
            "last_equity_before": record.last_equity,
            "last_equity_after": updated.last_equity,
            "day_start_equity_before": record.day_start_equity,
            "day_start_equity_after": updated.day_start_equity,
            "peak_equity_before": record.peak_equity,
            "peak_equity_after": updated.peak_equity,
            "daily_breached": updated.daily_breached,
            "drawdown_breached": updated.drawdown_breached,
        },
    )
    logger.warning(
        "Loss breaker deployment scope re-anchored by the operator",
        extra={
            "data": {
                "scope": normalized_scope,
                "account_id": account_id,
                "actor": actor,
                "account_equity": equity_value,
                "equity_anchor_before": record.equity_anchor,
                "equity_anchor_after": residual,
            }
        },
    )
    return updated
