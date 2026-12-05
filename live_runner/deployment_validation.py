"""G05: the single deployment-validity entry point.

Whether a deployment is valid used to be checked by the pydantic model, by
the deployment/ledger stores, by the viewer and by the daemon — each enforcing a
different subset, so a deployment create refused could still be re-pointed,
loaded from YAML or picked up by the daemon (e.g. the StockKit route check ran
on create but not on account re-point).

:func:`validate_deployment` is the one composition of the account- and
env-dependent rules. The four entry points call only it:

* create — ``viewer.main``'s deployment endpoints (the DB write path repeats
  the same rule functions inside the store modules because ``shared`` must
  not import ``live_runner``);
* account re-point — the viewer endpoint and ``update_live_deployment_account``;
* YAML/config load — ``live_runner.config_parser.parse_live_deployments_config``;
* daemon load — ``live_runner.daemon._load_db_accounts_and_deployments``.

It raises ``ValueError`` on the first broken rule, with the same refusal texts
the individual validators already produced.
"""

from __future__ import annotations

from collections.abc import Mapping

from shared.constants import normalize_symbols
from shared.models import LiveAccountConfig, LiveDeploymentConfig


class DeploymentValidationError(ValueError):
    """A stored deployment row failed :func:`validate_deployment`.

    Raised by the entry gate's ``deployment_quarantine`` step when the daemon
    quarantined the row at load (G05): the row stays managed - snapshot,
    STOP/PAUSE enforcement, exits, adapters - and only its entries are refused,
    with the validation reason carried in the message.
    """


def validate_deployment(
    deployment: LiveDeploymentConfig,
    account: LiveAccountConfig | None,
    *,
    accounts_env_values: Mapping[str, str] | None = None,
    context: str | None = None,
) -> None:
    """Refuse an invalid deployment; ``None`` means valid.

    ``account`` is the account the deployment would run on — ``None`` when the
    caller cannot resolve one, which is itself a refusal (every entry point
    requires the account to exist). ``accounts_env_values`` is the accounts-env
    mapping the StockKit route resolution reads; ``None`` means no values (the
    static route table still applies). ``context`` overrides the label the
    trailing-mode check reports under (the re-point path keeps its own).

    Rule order mirrors the store write-path helpers
    (``_validate_deployment_settings_rules`` then ``_validate_deployment_write_rules``)
    so the same invalid deployment is refused for the same reason everywhere.
    """
    from live_runner.broker_reconciliation import validate_broker_reconciliation_settings
    from live_runner.loss_breaker import deployment_loss_breaker_limits
    from live_runner.pre_submit_caps import validate_pre_submit_cap_settings
    from live_runner.stockkit_routing import validate_stockkit_deployment_route
    from risk.live import (
        deployment_position_limits,
        entry_gate_settings,
        warn_when_deployment_cap_resolves_to_the_account_cap,
    )
    from shared.trailing import validate_live_deployment_trailing_mode

    # Entry-gate settings (#125), broker-reconciliation settings (#303),
    # pre-submit caps (#302), position caps (#422) and loss-breaker settings
    # (#301): refused here, not first at dispatch. These run before the
    # account check, matching the DB write path, which has always validated
    # settings before the lookup.
    entry_gate_settings(deployment.settings)
    # This resolves the FULL RiskConfig, not just the two cap keys: a stored
    # row whose risk settings RiskConfig rejects is refused here at load
    # rather than first at dispatch. That is safe because a load failure
    # QUARANTINES the row (G05) - it stays managed, so STOP/PAUSE
    # enforcement, exits, trailing amendments, breaker scopes and
    # reconciliation keep working; only its entries are refused, with this
    # reason. ``test_quarantined_active_deployment_exit_still_submits`` pins
    # the exits half of that contract.
    deployment_position_limits(deployment.settings)
    warn_when_deployment_cap_resolves_to_the_account_cap(deployment.settings)
    validate_broker_reconciliation_settings(deployment.settings)
    validate_pre_submit_cap_settings(deployment.settings)
    # The account-scope breaker limits resolve against the same env view the
    # caller already loaded - re-reading the accounts env here would double
    # the file read (and its warning) on the preflight path. ``account.id``
    # is passed explicitly because on a re-point ``deployment.account_id`` is
    # still the *source* account: the limits that will govern the deployment
    # afterwards are the target's.
    deployment_loss_breaker_limits(
        deployment,
        env_values=accounts_env_values,
        account_id=account.id if account is not None else None,
    )
    if account is None:
        raise ValueError(f"Unknown live account '{deployment.account_id}'")
    # StockKit route: fails closed on a marked route, a Discord channel that
    # could never fire, and a route whose account number does not match the
    # broker-reported one.
    validate_stockkit_deployment_route(
        deployment,
        account_broker_login=account.broker_login or account.ctid or "",
        accounts_env_values=accounts_env_values,
    )
    # #150/#167: live trailing support is per broker.
    validate_live_deployment_trailing_mode(
        deployment,
        context=context or f"live deployment '{deployment.strategy_name}'",
        broker=account.broker,
        timeframe=deployment.signal_timeframe,
    )
    # No status check here: ``LiveDeploymentConfig.status`` is a ``Literal``
    # the model enforces on construction for every path that builds one
    # (YAML parse, API payloads), so a bad status fails at model rehydration
    # - ``LiveDeploymentModel.to_live_deployment()`` for stored rows - before
    # it can reach this function. The write boundary,
    # ``live_runner.deployments_store._validate_deployment_write_rules``, keeps one
    # defensive copy for rows assembled without the model.
    if not normalize_symbols(deployment.symbols):
        raise ValueError(
            f"Live deployment '{deployment.strategy_name}' has no symbols configured"
        )
    if not str(deployment.timeframe or "").strip():
        raise ValueError(
            f"Live deployment '{deployment.strategy_name}' has no timeframe configured"
        )
