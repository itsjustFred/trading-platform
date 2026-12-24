"""G05: the single deployment-validity entry point.

Whether a deployment is valid used to be checked by the pydantic model, by
the deployment/ledger stores, by the viewer and by the daemon — each enforcing a
different subset, so a deployment create refused could still be re-pointed,
loaded from YAML or picked up by the daemon (e.g. the StockKit route check ran
on create but not on account re-point).

:func:`validate_deployment` is the one composition of the account- and
env-dependent rules. Creating, re-pointing and declaring a deployment go through
:func:`validate_deployment_write`, which adds the one rule a stored row is not
held to (#800):

* create — ``viewer.main``'s deployment endpoints and the DB write itself,
  ``live_runner.deployments_store.create_live_deployment``;
* account re-point — the viewer endpoint and ``update_live_deployment_account``;
* YAML/config load — ``live_runner.config_parser.parse_live_deployments_config``.

A row that is already stored is judged by :func:`validate_deployment` alone:

* daemon load — ``live_runner.daemon._load_db_accounts_and_deployments``;
* resume — the viewer's status endpoint.

It raises ``ValueError`` on the first broken rule, with the same refusal texts
the individual validators already produced.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Protocol

from shared.constants import normalize_symbols
from shared.models import LiveDeploymentConfig
from shared.trailing import (
    ANY_BROKER,
    normalize_trailing_mode,
    validate_live_deployment_trailing_override,
    validate_live_trailing_mode,
    validate_no_removed_flip_opt_in,
)
from signal_bots.registry import get_signal_processor


class AccountIdentity(Protocol):
    """The account fields deployment validation reads.

    Satisfied by a ``LiveAccountConfig`` and by a stored ``LiveAccountModel`` row,
    so the store's write paths validate the row they just loaded.
    """

    @property
    def id(self) -> str: ...

    @property
    def broker(self) -> str: ...

    @property
    def broker_login(self) -> str | None: ...

    @property
    def ctid(self) -> str | None: ...


class DeploymentValidationError(ValueError):
    """A stored deployment row failed :func:`validate_deployment`.

    Raised by the entry gate's ``deployment_quarantine`` step when the daemon
    quarantined the row at load (G05): the row stays managed - snapshot,
    STOP/PAUSE enforcement, exits, adapters - and only its entries are refused,
    with the validation reason carried in the message.
    """


def validate_deployment(
    deployment: LiveDeploymentConfig,
    account: AccountIdentity | None,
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

    The rules on known settings run before the account check, so a malformed settings
    value is refused before an unknown account is even reported, on every entry point
    alike. The check for unknown settings runs last: a rule with a reason of its own for
    refusing a key reports that reason.
    """
    from live_runner.broker_reconciliation import validate_broker_reconciliation_settings
    from live_runner.deployment_settings import refuse_unknown_stored_deployment_settings
    from live_runner.loss_breaker import deployment_loss_breaker_limits
    from live_runner.pre_submit_caps import validate_pre_submit_cap_settings
    from live_runner.stockkit_routing import validate_stockkit_deployment_route
    from risk.live import (
        deployment_position_limits,
        entry_gate_settings,
        warn_when_deployment_cap_resolves_to_the_account_cap,
    )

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
    # ``live_runner.deployments_store._validated_write_status``, keeps one
    # defensive copy for rows assembled without the model.
    if not normalize_symbols(deployment.symbols):
        raise ValueError(
            f"Live deployment '{deployment.strategy_name}' has no symbols configured"
        )
    if not str(deployment.timeframe or "").strip():
        raise ValueError(
            f"Live deployment '{deployment.strategy_name}' has no timeframe configured"
        )
    # #862: a mistyped limit limits nothing. Last, so a rule that refuses a key
    # for its own reason reports that reason.
    refuse_unknown_stored_deployment_settings(deployment.settings)


def validate_deployment_write(
    deployment: LiveDeploymentConfig,
    account: AccountIdentity | None,
    *,
    accounts_env_values: Mapping[str, str] | None = None,
    context: str | None = None,
) -> None:
    """:func:`validate_deployment` for a deployment being created or re-pointed.

    Adds :func:`validate_signal_processor_config` (#800). That rule belongs to
    the write only: no live order code reads the refused setting, so the
    daemon load and a resume, which judge a row that is already stored,
    keep to :func:`validate_deployment`.
    """
    validate_deployment(
        deployment,
        account,
        accounts_env_values=accounts_env_values,
        context=context,
    )
    validate_signal_processor_config(
        deployment,
        context=context or f"live deployment '{deployment.strategy_name}'",
    )


def validate_signal_processor_config(
    deployment: LiveDeploymentConfig, *, context: str
) -> None:
    """Refuse a ``signal_processor_config`` the deployment's own processor refuses.

    :func:`validate_live_deployment_trailing_mode` does not build the processor
    when the override names a ``trailing_mode`` itself, so without this check
    ``{"trailing_mode": "none", "trailing_percent": 0.02}`` passes (#800).
    Raises only ``ValueError``.
    """
    processor_name = deployment.signal_processor_name
    processor_config = deployment.signal_config.get("signal_processor_config")
    if not processor_name or processor_config is None:
        return
    if not isinstance(processor_config, Mapping):
        raise ValueError(f"{context}: signal_processor_config must be a mapping")
    try:
        get_signal_processor(processor_name, dict(processor_config))
    except Exception as exc:  # except-kind: propagate - re-raised as the ValueError below
        raise ValueError(
            f"{context}: its signal processor '{processor_name}' refuses "
            f"signal_processor_config: {exc}"
        ) from exc


def validate_live_deployment_trailing_mode(
    deployment: LiveDeploymentConfig,
    *,
    context: str,
    broker: Any = ANY_BROKER,
    timeframe: Any = None,
) -> None:
    """Validate the trailing mode a live deployment would run, fail closed.

    #150, the deployment-validation stage: a mode that is unknown, removed, or
    that the live path cannot execute on this broker and timeframe, is
    rejected with a ``ValueError`` before the deployment exists — it is never
    created and then refused signal by signal. Callers that only validate a
    stored deployment (the daemon's load path) catch the error and log it.

    The mode reaches a deployment through one of two places and both are
    checked here:

    - an explicit ``signal_processor_config.trailing_mode`` override
      (:func:`validate_live_deployment_trailing_override`), and
    - the signal processor's own default, read from the processor the
      deployment actually runs — the bot config merged with the deployment's
      overrides, exactly as the daemon builds it. The mode is a setting of the
      *bot* (``signal_bots/<bot>/config.yaml``) and the processor emits it with
      every signal, which is where the issue's defect came from: a bot default
      that live cannot execute used to be invisible until the first signal was
      refused at runtime.

    A deployment without a signal processor, and a processor that declares no
    trailing mode at all (e.g. RocketFuel), pass untouched.

    A deployment still carrying the removed ``live_supertrend_flip`` settings
    opt-in is refused here too: the flag asked for a workflow that no longer
    exists, so leaving it would be a silently-dropped request.
    """
    validate_no_removed_flip_opt_in(
        getattr(deployment, "settings", None), context=context
    )
    validate_live_deployment_trailing_override(
        deployment.signal_config,
        context=context,
        broker=broker,
        timeframe=timeframe,
    )
    processor_name = deployment.signal_processor_name
    if not processor_name:
        return
    processor_config = deployment.signal_config.get("signal_processor_config")
    if isinstance(processor_config, Mapping) and "trailing_mode" in processor_config:
        # The override check above already owns this deployment's mode. Whether
        # the processor accepts the rest of the override is checked on writes
        # only (``validate_signal_processor_config``): this function also judges
        # stored rows, which must not be quarantined for it (#800).
        return
    if not isinstance(processor_config, Mapping):
        processor_config = {}
    try:
        processor = get_signal_processor(processor_name, dict(processor_config))
    except Exception as exc:  # except-kind: propagate - re-raised as the ValueError below
        # An unregistered id or a bot config that no longer loads is a client
        # error (the API answers 400 with this detail), not a 500; at the
        # daemon's load path it is a configuration error that must not cost the
        # whole deployment list its sync tick.
        raise ValueError(
            f"{context}: its signal processor '{processor_name}' could not be "
            f"built to check the trailing mode it would emit: {exc}"
        ) from exc
    mode = getattr(processor, "trailing_mode", None)
    if mode is None:
        return
    validate_live_trailing_mode(
        mode,
        broker=broker,
        timeframe=timeframe,
        context=(
            f"{context}: its signal processor '{processor_name}' requests "
            f"trailing mode {normalize_trailing_mode(mode)!r}"
        ),
    )
