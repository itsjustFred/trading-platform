"""Realized figures and last signal per live deployment (#754).

There is no second PnL calculation here: the account's own round-trip walk
(``viewer/live_stats.py::calculate_realized_live_pnl``) runs once over all fills of the
account, and each closing fill's result goes to the deployment whose round trip it was.
A close of a position several deployments traded belongs to none of them, so it makes
their figures unknown instead of being split.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any

from live_runner.deployments_store import list_live_deployments_for_account
from live_runner.ledger.store import (
    LedgerRows,
    latest_live_signal_times,
    list_live_signal_executions_for_deployments,
)
from viewer import live_stats
from viewer.live_position_books import BookKey, assign_position_books
from viewer.utils import serialize_live_timestamp

_REALIZED_KEYS = (
    "total_pnl",
    "total_trades",
    "winning_trades",
    "losing_trades",
    "win_rate",
)


@dataclass
class _DeploymentFigures:
    """What the account walk realized for one deployment, and what makes it unknown."""

    total_pnl: float = 0.0
    wins: int = 0
    losses: int = 0
    #: Closes booked here, the breakeven ones included.
    closes: int = 0
    pip_value_missing: int = 0
    shared_closes: int = 0
    unpriced: set[int] = field(default_factory=set)
    unmatched: set[int] = field(default_factory=set)
    unmatched_position: bool = False

    def doubt_position(self, fills: set[int]) -> None:
        self.unmatched_position = True
        self.unmatched |= fills

    def book(self, realized: live_stats.FillRealizedPnl) -> None:
        self.closes += 1
        self.wins += realized.outcome == "win"
        self.losses += realized.outcome == "loss"
        if realized.realized_pnl is None:
            self.pip_value_missing += 1
        else:
            self.total_pnl += realized.realized_pnl


@dataclass
class _Attribution:
    figures: dict[str, _DeploymentFigures] = field(default_factory=dict)
    shared_closes: int = 0

    def of(self, deployment_id: str) -> _DeploymentFigures:
        return self.figures.setdefault(deployment_id, _DeploymentFigures())


def _attribute(
    ordered_rows: list[dict[str, Any]],
    realized: live_stats.RealizedLivePnl,
    *,
    per_deployment: bool,
) -> _Attribution:
    """Give each closing fill's result to the one deployment its position belonged to.

    ``holders`` are the deployments with a part in the position a fill meets. After a
    fill the walk could not read, the position's size is unknown, so nobody leaves it.
    """
    result = _Attribution()
    books = assign_position_books(ordered_rows, per_deployment=per_deployment)
    holders: dict[BookKey, frozenset[str]] = {}
    unpriced: dict[BookKey, set[int]] = {}
    unmatched: dict[BookKey, set[int]] = {}
    traders: dict[BookKey, set[str]] = {}
    for index, (row, book) in enumerate(zip(ordered_rows, books.keys, strict=True)):
        deployment_id = str(row.get("deployment_id") or "")
        involved = holders.get(book, frozenset()) | {deployment_id}
        traders.setdefault(book, set()).add(deployment_id)
        fill = realized.fill_realized.get(id(row))
        reason = None if fill is None else fill.missing_reason
        if reason == "price":
            if live_stats.is_unpriced_fill(row):
                unpriced.setdefault(book, set()).add(index)
            for holder in involved:
                result.of(holder).unpriced |= unpriced[book]
            holders[book] = involved
            continue
        if reason == "position":
            unmatched.setdefault(book, set()).add(index)
            for holder in involved:
                result.of(holder).doubt_position(unmatched[book])
            holders[book] = involved
            continue
        if fill is not None and len(involved) == 1:
            result.of(deployment_id).book(fill)
        elif fill is not None:
            result.shared_closes += 1
            for holder in involved:
                result.of(holder).shared_closes += 1
        holders[book] = realized.position_holders.get(id(row), holders.get(book, frozenset()))
    for book in books.uncertain_books:
        for deployment_id in traders.get(book, ()):
            result.of(deployment_id).doubt_position(unmatched.get(book, set()))
    return result


def _missing_reasons(figures: _DeploymentFigures) -> dict[str, str]:
    """The account's own reasons, plus the one only a deployment can have."""
    known = not (figures.unpriced or figures.unmatched_position)
    reasons = live_stats.live_missing_reasons(
        pnl_complete=known,
        price_unknown_count=len(figures.unpriced),
        # A doubt that arose after the deployment's last fill still has one fill behind it.
        unmatched_count=(
            max(1, len(figures.unmatched)) if figures.unmatched_position else 0
        ),
        # Fees are not part of these figures, so there is nothing to explain about them.
        net_pnl=0.0,
        total_commission=0.0,
        commission_unknown_count=0,
        total_trades=figures.wins + figures.losses,
        pip_value_complete=figures.pip_value_missing == 0,
        pip_value_missing_count=figures.pip_value_missing,
    )
    if figures.shared_closes:
        shared = (
            f"{figures.shared_closes} close(s) hit a position shared with another "
            "deployment, so their P&L belongs to no single one"
        )
        for key in _REALIZED_KEYS:
            cause = None if known and key == "win_rate" else reasons.get(key)
            reasons[key] = f"{cause}; {shared}" if cause else shared
    return {key: reasons[key] for key in _REALIZED_KEYS if key in reasons}


def _deployment_payload(
    deployment_id: str,
    figures: _DeploymentFigures,
    last_signal: tuple[Any, bool] | None,
) -> dict[str, Any]:
    complete = not (
        figures.unpriced or figures.unmatched_position or figures.shared_closes
    )
    money_known = complete and figures.pip_value_missing == 0
    missing_reasons = _missing_reasons(figures)
    if last_signal is None:
        missing_reasons["last_signal_at"] = "no signal recorded yet"
    return {
        "deployment_id": deployment_id,
        **live_stats.win_loss_fields(figures.wins, figures.losses, complete=complete),
        # Gross, like the account's `total_pnl`: fees are not attributed.
        "total_pnl": round(figures.total_pnl, 2) if money_known else None,
        "last_signal_at": (
            None if last_signal is None else serialize_live_timestamp(last_signal[0])[0]
        ),
        "last_signal_refused": None if last_signal is None else last_signal[1],
        "missing_reasons": missing_reasons,
    }


def _unlisted_closes(attribution: _Attribution, listed: Iterable[str]) -> int:
    return sum(
        figures.closes
        for deployment_id, figures in attribution.figures.items()
        if deployment_id not in set(listed)
    )


def live_deployment_stats_payload(account_id: str) -> dict[str, Any]:
    """Figures of every deployment now on ``account_id``, from one read of its fills."""
    deployments = list_live_deployments_for_account(account_id)
    ids = [str(deployment.id) for deployment in deployments]
    names = [str(deployment.strategy_name or "") for deployment in deployments]
    # The same fills the account stats read, so both walks see the same positions. The
    # account id itself is read without any deployment, too: old rows can carry it.
    stored = list_live_signal_executions_for_deployments([account_id, *ids, *names])
    rows = live_stats.remembered(
        stored, "in execution order", lambda: LedgerRows(live_stats.in_execution_order(stored))
    )
    broker = live_stats.get_live_account_broker(account_id) if rows else None
    per_deployment = live_stats.deployment_books_for_broker(broker)
    realized = live_stats.calculate_realized_live_pnl(
        rows,
        pip_value_required=live_stats.pip_value_required_for_broker(broker),
        per_deployment=per_deployment,
    )
    attribution = live_stats.remembered(
        rows,
        ("attribution", broker),
        lambda: _attribute(rows, realized, per_deployment=per_deployment),
    )
    last_signals = latest_live_signal_times(ids)
    return {
        "account_id": account_id,
        "deployments": [
            _deployment_payload(
                deployment_id,
                # Not `of`: the attribution is shared and must stay as it is.
                attribution.figures.get(deployment_id, _DeploymentFigures()),
                last_signals.get(deployment_id),
            )
            for deployment_id in ids
        ],
        # Part of the account's figures, but of no deployment's.
        "unattributed": {
            "shared_position_closes": attribution.shared_closes,
            "unlisted_deployment_closes": _unlisted_closes(attribution, ids),
        },
    }
