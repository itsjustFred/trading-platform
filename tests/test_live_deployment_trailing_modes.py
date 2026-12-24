"""#150: a live deployment is refused when the trailing mode its own signal
processor emits cannot be executed on the deployment's broker.

The trailing mode is a setting of the *bot* (``signal_bots/<bot>/config.yaml``),
which is where the issue's defect came from: the processor emits the mode with
every signal, so a bot whose default asks for something the live path cannot
execute used to be invisible until the first signal was refused at runtime.
Deployment validation (create, account re-point, YAML parse) now reads that mode
from the processor the deployment actually runs, and the daemon says so loudly
at load for rows that were written before the check existed.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from live_runner import daemon
from live_runner.deployment_validation import validate_live_deployment_trailing_mode
from shared.db.live_models import LiveDeploymentModel
from shared.models import LiveAccountConfig, LiveDeploymentConfig
from shared.trailing import ANY_BROKER

#: The complete ``supertrend_flip`` parameter set the RamJet processor emits.
_FLIP_OVERRIDES = {
    "trailing_mode": "supertrend_flip",
    "supertrend_period": 10,
    "supertrend_multiplier": 3.0,
}


def _bot_defaulting_to(monkeypatch, **overrides: object) -> None:
    """As if ``signal_bots/ramjet/config.yaml`` carried these settings.

    The registry builds a processor by calling ``SIGNAL_PROCESSORS[id](config)``,
    where ``config`` is the deployment's overrides merged into the bot config
    file. Patching the factory entry is the seam the health-check tests use; the
    factory here stands in for the bot's own ``config.yaml`` carrying another
    default, which is what a following change to that file (e.g. #168 flipping
    the RamJet default) would do.
    """
    from signal_bots.ramjet.processor import RamJetSignalProcessor
    from signal_bots.registry import SIGNAL_PROCESSORS

    def factory(config: dict) -> RamJetSignalProcessor:
        return RamJetSignalProcessor({**config, **overrides})

    monkeypatch.setitem(SIGNAL_PROCESSORS, "ramjet", factory)


def _deployment(
    signal_config: dict | None = None,
    *,
    timeframe: str = "5m",
) -> LiveDeploymentConfig:
    # Discord ingestion is retired: the source only exists on stored rows, so
    # these fixtures load through the stored-row path the DB read uses.
    from shared.models import STORED_ROW_CONTEXT

    return LiveDeploymentConfig.model_validate(
        {
            "strategy_name": "ramjet-live",
            "account_id": "acct-1",
            "symbols": ["AAPL"],
            "timeframe": timeframe,
            "signal_source_type": "discord",
            "signal_source": "discord",
            "signal_config": signal_config or {},
        },
        context={STORED_ROW_CONTEXT: True},
    )


def _check(deployment: LiveDeploymentConfig, *, broker: str = "alpaca") -> None:
    """Run the deployment-validation gate the way the stages that know the
    broker do: with the deployment's resolved signal timeframe."""
    validate_live_deployment_trailing_mode(
        deployment,
        context="test",
        broker=broker,
        timeframe=deployment.signal_timeframe,
    )


# ── the bot's own default trailing mode ──────────────────────────────────────


def test_a_bot_default_no_live_broker_executes_is_refused(monkeypatch) -> None:
    _bot_defaulting_to(monkeypatch, **_FLIP_OVERRIDES)
    deployment = _deployment({"signal_processor": "ramjet"})

    with pytest.raises(ValueError, match="supertrend_flip"):
        _check(deployment)
    with pytest.raises(ValueError, match="supertrend_flip"):
        _check(deployment, broker="ctrader")
    # An unknown broker trails nothing but "none": fail closed, not open.
    with pytest.raises(ValueError, match="supertrend_flip"):
        _check(deployment, broker="mystery-broker")


def test_the_shipped_bot_default_is_accepted(monkeypatch) -> None:
    """Nothing is patched here: the shipped ``config.yaml`` default is ``none``."""
    _check(_deployment({"signal_processor": "ramjet"}))
    _check(_deployment({"signal_processor": "ramjet"}), broker="ctrader")


def test_a_percent_bot_default_is_broker_aware(monkeypatch) -> None:
    _bot_defaulting_to(monkeypatch, trailing_mode="percent", trailing_percent=0.02)
    deployment = _deployment({"signal_processor": "ramjet"})

    _check(deployment, broker="alpaca")
    with pytest.raises(ValueError, match="not supported"):
        _check(deployment, broker="ctrader")


def test_a_percent_bot_default_needs_a_trailable_timeframe(monkeypatch) -> None:
    """#150: an unservable trail is refused at deployment validation, not later."""
    _bot_defaulting_to(monkeypatch, trailing_mode="percent", trailing_percent=0.02)
    deployment = _deployment({"signal_processor": "ramjet"}, timeframe="1d")

    with pytest.raises(ValueError, match="cannot be executed live on timeframe"):
        _check(deployment, broker="alpaca")
    _check(_deployment({"signal_processor": "ramjet"}), broker="alpaca")


def test_creating_a_percent_default_on_an_untrailable_timeframe_is_refused(
    isolated_db, monkeypatch
) -> None:
    """The create stage must apply the timeframe rule to the bot default too:
    a row that every signal would be refused for must not exist at all."""
    database, _engine, _data_dir = isolated_db
    _ramjet_account(database)
    _bot_defaulting_to(monkeypatch, trailing_mode="percent", trailing_percent=0.02)
    deployment = _deployment({"signal_processor": "ramjet"}, timeframe="1d")
    deployment.account_id = "acct-alpaca"

    with pytest.raises(ValueError, match="cannot be executed live on timeframe"):
        database.create_live_deployment(deployment)
    assert database.get_live_deployment(str(deployment.id)) is None


def test_a_stored_row_with_a_percent_default_on_an_untrailable_timeframe_is_reported(
    monkeypatch,
) -> None:
    """Loudness gap, not a trading one: the row is quarantined for entries
    and the reason is alerted once - but it stays managed like on main."""
    _bot_defaulting_to(monkeypatch, trailing_mode="percent", trailing_percent=0.02)
    deployment = _stored_row(
        {"signal_processor": "ramjet"}, timeframe="1d"
    ).to_live_deployment()

    loaded_ids, errors, quarantine = _load_stored_row(monkeypatch, deployment)

    assert loaded_ids == [str(deployment.id)]
    assert "cannot be executed live on timeframe" in quarantine.get(
        str(deployment.id), ""
    )
    assert len(errors) == 1
    _msg, args, _kwargs = errors[0]
    assert "cannot be executed live on timeframe" in str(args)


def test_every_stage_resolves_a_blank_timeframe_override_the_same_way() -> None:
    """A whitespace-only ``signal_config.timeframe`` used to resolve to "" at
    deployment validation and to the deployment timeframe in the daemon, so the
    same config was refused by one stage and accepted by another."""
    deployment = _deployment(
        {"signal_processor": "ramjet", "timeframe": "   "},
        timeframe="5m",
    )
    from live_runner import daemon as daemon_module
    from live_runner import trailing_stops as trailing_stops_module

    resolvers = (
        deployment.signal_timeframe,
        daemon_module._deployment_signal_timeframe(deployment),
        trailing_stops_module._signal_timeframe(deployment),
    )
    assert resolvers == ("5m", "5m", "5m")


def test_a_signal_config_timeframe_override_wins_over_the_deployment_timeframe(
    monkeypatch,
) -> None:
    """The resolver must read the deployment's own signal timeframe, not the
    strategy's: a ``1d`` override on a ``5m`` deployment is unservable."""
    _bot_defaulting_to(monkeypatch, trailing_mode="percent", trailing_percent=0.02)
    deployment = _deployment(
        {"signal_processor": "ramjet", "timeframe": "1d"}, timeframe="5m"
    )

    assert deployment.signal_timeframe == "1d"
    with pytest.raises(ValueError, match="cannot be executed live on timeframe"):
        _check(deployment, broker="alpaca")


def test_signal_config_processor_wins_over_a_settings_processor(monkeypatch) -> None:
    """The deployment's own ``signal_config`` names the processor that runs; a
    stale ``settings`` copy must not decide which bot config is checked."""
    _bot_defaulting_to(monkeypatch, **_FLIP_OVERRIDES)
    deployment = _deployment({"signal_processor": "ramjet"})
    # RocketFuel declares no trailing mode, so answering with it would pass.
    deployment.settings = {"signal_processor": "rocketfuel_longsonly"}

    assert deployment.signal_processor_name == "ramjet"
    with pytest.raises(ValueError, match="supertrend_flip"):
        _check(deployment, broker="alpaca")


def test_the_deployments_overrides_reach_the_processor_that_is_built() -> None:
    """The bot config and the deployment's overrides are what the daemon merges,
    so a nonsense override pair must refuse the deployment here too."""
    with pytest.raises(ValueError, match="could not be built"):
        _check(
            _deployment(
                {
                    "signal_processor": "ramjet",
                    # No ``trailing_mode``: the override check has nothing to
                    # say, and the processor refuses the pair on its own.
                    "signal_processor_config": {"trailing_percent": 0.02},
                }
            )
        )


def test_an_explicit_override_is_left_to_the_override_check(monkeypatch) -> None:
    """The override check already gates an explicit mode; this one must not
    rebuild the processor for it (and must not double-report it)."""
    from signal_bots.registry import SIGNAL_PROCESSORS

    def exploding_factory(config: dict) -> object:
        raise AssertionError("an explicit override must not build the processor")

    monkeypatch.setitem(SIGNAL_PROCESSORS, "ramjet", exploding_factory)
    deployment = _deployment(
        {
            "signal_processor": "ramjet",
            "signal_processor_config": {"trailing_mode": "percent", "trailing_percent": 0.02},
        }
    )

    _check(deployment, broker="alpaca")


def test_a_deployment_without_a_processor_is_unaffected(monkeypatch) -> None:
    _bot_defaulting_to(monkeypatch, **_FLIP_OVERRIDES)
    # A raw-channel deployment trades the Discord signal itself: no processor,
    # so no processor default to check.
    _check(_deployment({"channel_id": "123"}))


def test_a_processor_that_declares_no_trailing_mode_is_unaffected(monkeypatch) -> None:
    """RocketFuel has no trailing model at all; nothing to check."""
    _bot_defaulting_to(monkeypatch, **_FLIP_OVERRIDES)
    _check(_deployment({"signal_processor": "rocketfuel_longsonly"}))


def test_an_unregistered_processor_is_a_deployment_config_error() -> None:
    with pytest.raises(ValueError, match="Unknown signal processor"):
        _check(_deployment({"signal_processor": "mystery"}))


def test_an_unbuildable_processor_is_a_client_error_not_a_crash(monkeypatch) -> None:
    """A bot config that no longer loads must refuse the deployment as a config
    error (the API answers 400 with the detail), not surface as a 500."""
    from signal_bots.registry import SIGNAL_PROCESSORS

    def broken_factory(config: dict) -> object:
        raise RuntimeError("bot config no longer loads")

    monkeypatch.setitem(SIGNAL_PROCESSORS, "ramjet", broken_factory)

    with pytest.raises(ValueError, match="could not be built"):
        _check(_deployment({"signal_processor": "ramjet"}))


# ── the deployment-validation stages ─────────────────────────────────────────


def _ramjet_account(database) -> None:
    """The Alpaca account the RamJet StockKit route points at."""
    from live_runner.stockkit_routing import STOCKKIT_ACCOUNT_ROUTES

    database.ensure_live_account(
        "acct-alpaca", "alpaca", broker_login=STOCKKIT_ACCOUNT_ROUTES["ramjet"]
    )


def test_creating_a_deployment_whose_bot_default_live_cannot_run_is_refused(
    isolated_db, monkeypatch
) -> None:
    database, _engine, _data_dir = isolated_db
    _ramjet_account(database)
    _bot_defaulting_to(monkeypatch, **_FLIP_OVERRIDES)
    deployment = _deployment({"signal_processor": "ramjet"})
    deployment.account_id = "acct-alpaca"

    with pytest.raises(ValueError, match="supertrend_flip"):
        database.create_live_deployment(deployment)
    assert database.get_live_deployment(str(deployment.id)) is None


def test_re_pointing_to_a_broker_that_cannot_run_the_bot_default_is_refused(
    isolated_db, monkeypatch
) -> None:
    database, _engine, _data_dir = isolated_db
    _ramjet_account(database)
    database.ensure_live_account("acct-ctrader", "ctrader", ctid="123")
    _bot_defaulting_to(monkeypatch, trailing_mode="percent", trailing_percent=0.02)
    deployment = _deployment({"signal_processor": "ramjet"})
    deployment.account_id = "acct-alpaca"
    database.create_live_deployment(deployment)

    # G05: re-point runs the same rule set create does, in the same order, so
    # the StockKit route check - which create would also hit first - refuses
    # before the trailing check gets a say.
    with pytest.raises(ValueError, match="must route to Alpaca account"):
        database.update_live_deployment_account(str(deployment.id), "acct-ctrader")


# ── stored rows: never break the list, always say so ────────────────────────


def _stored_row(signal_config: dict, timeframe: str = "5m") -> LiveDeploymentModel:
    return LiveDeploymentModel(
        id="6f1f0c52-2f0e-4e0e-9a55-3f6f2c3a1b7d",
        strategy_name="ramjet-live",
        account_id="acct-1",
        symbols_json=["AAPL"],
        timeframe=timeframe,
        status="ACTIVE",
        signal_config_json=signal_config,
    )


def _load_stored_row(
    monkeypatch, deployment: LiveDeploymentConfig
) -> tuple[list[str], list[tuple], dict[str, str]]:
    """Run the daemon's load path over one stored deployment.

    Returns ``(loaded_ids, errors, quarantine)``. G05 quarantine: an invalid
    stored row is NEVER dropped - it stays in ``loaded_ids`` and managed, and
    ``quarantine`` maps its id to the validation reason the entry gate refuses
    entries with, alerted once per row per reason.
    """
    errors: list[tuple] = []
    monkeypatch.setattr(
        daemon,
        "logger",
        SimpleNamespace(error=lambda msg, *args, **kwargs: errors.append((msg, args, kwargs))),
    )
    monkeypatch.setattr(
        daemon,
        "list_live_accounts",
        lambda: [LiveAccountConfig(id="acct-1", broker="alpaca")],
    )
    monkeypatch.setattr(daemon, "list_live_deployments", lambda: [deployment])

    _accounts, loaded = asyncio.run(daemon._load_db_accounts_and_deployments())
    from live_runner.runtime import current_runtime

    return (
        [str(item.id) for item in loaded],
        errors,
        dict(current_runtime().deployment_entry_quarantine),
    )


def test_stored_row_with_a_flip_bot_default_is_quarantined_and_logged(
    monkeypatch,
) -> None:
    """A row written before this check existed must not make the list raise -
    G05 quarantines it: still loaded and managed, entries refused with the
    validation reason alerted once."""
    _bot_defaulting_to(monkeypatch, **_FLIP_OVERRIDES)
    deployment = _stored_row({"signal_processor": "ramjet"}).to_live_deployment()

    loaded_ids, errors, quarantine = _load_stored_row(monkeypatch, deployment)

    assert loaded_ids == [str(deployment.id)]
    assert "supertrend_flip" in quarantine.get(str(deployment.id), "")
    assert len(errors) == 1
    msg, args, _kwargs = errors[0]
    assert "quarantined" in msg
    assert "supertrend_flip" in str(args)


def test_stored_row_with_a_working_bot_default_loads_quietly(monkeypatch) -> None:
    deployment = _stored_row({"signal_processor": "ramjet"}).to_live_deployment()

    loaded_ids, errors, quarantine = _load_stored_row(monkeypatch, deployment)
    assert loaded_ids == [str(deployment.id)]
    assert errors == []
    assert quarantine == {}


def test_a_stored_row_on_an_unknown_account_is_quarantined(
    monkeypatch,
) -> None:
    """G05: the load path refuses what create refuses - an account the list
    cannot resolve is itself invalid. Quarantine keeps the row managed (it
    has no adapter to trade on anyway) and refuses only its entries."""
    _bot_defaulting_to(monkeypatch, trailing_mode="percent", trailing_percent=0.02)
    deployment = _stored_row({"signal_processor": "ramjet"}).to_live_deployment()
    errors: list[tuple] = []
    monkeypatch.setattr(
        daemon,
        "logger",
        SimpleNamespace(error=lambda msg, *args, **kwargs: errors.append((msg, args, kwargs))),
    )
    monkeypatch.setattr(daemon, "list_live_accounts", lambda: [])
    monkeypatch.setattr(daemon, "list_live_deployments", lambda: [deployment])

    _accounts, loaded = asyncio.run(daemon._load_db_accounts_and_deployments())
    from live_runner.runtime import current_runtime

    assert [str(item.id) for item in loaded] == [str(deployment.id)]
    assert "Unknown live account" in current_runtime().deployment_entry_quarantine.get(
        str(deployment.id), ""
    )
    assert len(errors) == 1
    _msg, args, _kwargs = errors[0]
    assert "Unknown live account" in str(args)


def test_the_any_broker_stage_still_refuses_a_mode_no_broker_runs(monkeypatch) -> None:
    _bot_defaulting_to(monkeypatch, **_FLIP_OVERRIDES)
    deployment = _deployment({"signal_processor": "ramjet"})

    with pytest.raises(ValueError, match="supertrend_flip"):
        validate_live_deployment_trailing_mode(
            deployment, context="test", broker=ANY_BROKER, timeframe="5m"
        )
