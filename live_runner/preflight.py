from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import traceback
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

import yaml
from pydantic import ValidationError

from live_runner import accounts_env
from live_runner.account_routing import ctrader_account_identifier
from live_runner.accounts_env import (
    DEFAULT_ACCOUNTS_ENV,
    parse_bool_env,
    resolve_path,
)
from live_runner.accounts_env import (
    LookupRecorder as _LookupRecorder,
)
from live_runner.accounts_env import (
    redaction_values as _redaction_values,
)
from live_runner.alpaca_adapter import AlpacaLiveAdapter, resolve_alpaca_credentials
from live_runner.brokers.ctrader import (
    ACCESS_TOKEN_ENV,
    APP_ID_ENV,
    APP_SECRET_ENV,
    DEMO_ENV,
    REFRESH_TOKEN_ENV,
)
from live_runner.config_parser import parse_live_deployments_config
from live_runner.ctrader_adapter import CTraderLiveAdapter
from live_runner.deployment_policy import (
    DEFAULT_SIGNAL_SOURCE,
    normalize_deployment_status,
    normalize_signal_source,
    untradeable_signal_source_reason,
)
from live_runner.internal_strategy_runner import internal_runner_untradeable_reason
from live_runner.promotion import enforce_promotion_gate, is_real_money
from live_runner.shutdown import release_twisted_reactor_threads
from runner.promotion_gate import StrategyNotPromotedError
from shared.broker_facts import find_broker_facts
from shared.logging import ensure_log_dir, get_logger, route_console_logs_to_stderr
from shared.models import LiveAccountConfig, LiveDeploymentConfig

logger = get_logger("live-runner")


@dataclass(frozen=True)
class LivePreflightAccountResult:
    account_id: str
    broker: str
    ok: bool
    paper: bool | None = None
    demo: bool | None = None
    connected: bool | None = None
    balance: float | None = None
    equity: float | None = None
    positions_count: int | None = None
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class LivePreflightResult:
    ok: bool
    config_path: str
    accounts_env_path: str
    accounts: list[LivePreflightAccountResult]
    deployment_errors: list[str] = field(default_factory=list)
    deployment_warnings: list[str] = field(default_factory=list)
    #: Read-only check of the ACTIVE DB deployments the daemon trades (None when not requested).
    db_deployments: dict[str, Any] | None = None


def _accounts_env_views(path: Path) -> tuple[dict[str, str], dict[str, str]]:
    """The accounts env file read once, as two views of the same values.

    The first is the credentials view: file values only, so a key the file does
    not define is "not configured" and must stay a failed preflight rather than
    silently borrowing the process environment. A present-but-empty value stays
    defined by the file, so a key an operator blanked on purpose is never
    shadowed by a stale process-env value. The second is the ``${VAR}``
    expansion view: the same file, with the process environment filling only
    the keys the file does not define. Both use the shared resolver's rules
    (``live_runner.accounts_env``), and an unreadable file warns and continues.
    """
    file_values = accounts_env.read_file(path)
    return file_values, accounts_env.overlay(file_values)


def _resolve_ctrader_credentials(
    env_values: Mapping[str, str],
) -> tuple[str, str, str, str, bool] | None:
    app_id = str(env_values.get(APP_ID_ENV, "")).strip()
    app_secret = str(env_values.get(APP_SECRET_ENV, "")).strip()
    access_token = str(env_values.get(ACCESS_TOKEN_ENV, "")).strip()
    refresh_token = str(env_values.get(REFRESH_TOKEN_ENV, "")).strip()
    if not app_id or not app_secret or not access_token:
        return None
    demo = parse_bool_env(DEMO_ENV, env_values.get(DEMO_ENV), default=True)
    return app_id, app_secret, access_token, refresh_token, demo


def _release_twisted_reactor_threads() -> None:
    """Release the reactor pool, warning through the preflight logger.

    The shared helper lives in ``live_runner.shutdown`` (the daemon uses it
    too), but its warning is a preflight warning: passing this module's logger
    keeps it in the ``live-runner`` log where an operator looks for it.
    """
    release_twisted_reactor_threads(log=logger)


@contextlib.contextmanager
def _connectivity_event_loop(enabled: bool) -> Iterator[asyncio.AbstractEventLoop | None]:
    """One event loop for every account's connectivity check.

    The Twisted reactor binds to the first asyncio loop it is installed on.
    With one ``asyncio.run`` per account, every cTrader account after the
    first talked to a closed loop and timed out, so a config with two cTrader
    accounts always failed preflight for the second one.
    """
    if not enabled:
        yield None
        return
    loop = asyncio.new_event_loop()
    try:
        yield loop
    finally:
        try:
            _release_twisted_reactor_threads()
        except Exception:  # except-kind: loop-survival
            logger.warning(
                "Releasing Twisted reactor threads failed; the process may hang at exit",
                exc_info=True,
            )
        with contextlib.suppress(Exception):  # except-kind: loop-survival - teardown
            loop.run_until_complete(loop.shutdown_asyncgens())
        loop.close()


def _run_broker_connectivity_check(
    adapter: AlpacaLiveAdapter | CTraderLiveAdapter,
    *,
    broker_label: str,
    errors: list[str],
    env_values: Mapping[str, str],
    loop: asyncio.AbstractEventLoop | None = None,
) -> tuple[bool, float | None, float | None, int | None]:
    connected = False
    balance: float | None = None
    equity: float | None = None
    positions_count: int | None = None

    async def _check() -> tuple[float | None, float | None, int]:
        nonlocal connected
        try:
            await adapter.connect()
            fetched_balance, fetched_equity = await adapter.get_balance()
            positions = await adapter.get_positions()
            connected = True
            return fetched_balance, fetched_equity, len(positions)
        finally:
            with contextlib.suppress(Exception):  # except-kind: loop-survival - teardown
                await adapter.disconnect()

    try:
        if loop is None:
            balance, equity, positions_count = asyncio.run(_check())
        else:
            balance, equity, positions_count = loop.run_until_complete(_check())
    except Exception as exc:  # except-kind: money-decision
        # Broker error text can quote credential values; redact like every other path.
        errors.append(
            accounts_env.redact(
                f"{broker_label} connectivity check failed: {type(exc).__name__}: {exc}",
                env_values,
            )
        )
    return connected, balance, equity, positions_count


def _preflight_alpaca_account(
    account: LiveAccountConfig,
    *,
    env_values: Mapping[str, str],
    check_connectivity: bool,
    errors: list[str],
    warnings: list[str],
    loop: asyncio.AbstractEventLoop | None = None,
) -> tuple[bool | None, bool | None, float | None, float | None, int | None]:
    credentials = resolve_alpaca_credentials(
        account_id=account.id,
        broker_login=account.broker_login,
        env=env_values,
    )
    paper: bool | None = None
    connected: bool | None = None
    balance: float | None = None
    equity: float | None = None
    positions_count: int | None = None
    if credentials is None:
        errors.append(
            "Missing Alpaca credentials for account. Configure default "
            "ALPACA_API_KEY/ALPACA_SECRET_KEY or a matching ACC{N} block."
        )
    else:
        api_key, secret_key, paper = credentials
        if not paper:
            warnings.append("Alpaca account resolves to live mode, not paper mode.")
        if check_connectivity:
            adapter = AlpacaLiveAdapter(
                api_key=api_key,
                secret_key=secret_key,
                paper=paper,
                account_id=account.id,
            )
            connected, balance, equity, positions_count = _run_broker_connectivity_check(
                adapter,
                broker_label="Alpaca",
                errors=errors,
                env_values=env_values,
                loop=loop,
            )
    return paper, connected, balance, equity, positions_count


def _ctrader_preflight_credentials(
    env_values: Mapping[str, str],
    errors: list[str],
) -> tuple[str, str, str, str, bool] | None:
    try:
        return _resolve_ctrader_credentials(env_values)
    except ValueError as exc:
        # The boolean error quotes the demo-flag value it rejected, which may be a
        # mistyped secret. ``env_values`` is the credentials view, so it is the
        # redaction set for every file/explicit-env value.
        errors.append(accounts_env.redact(str(exc), env_values))
        return None


def _validate_ctrader_account_identifier(account: LiveAccountConfig, errors: list[str]) -> str:
    account_identifier = ctrader_account_identifier(account)
    try:
        if int(account_identifier) <= 0:
            errors.append(
                "cTrader account id must be a positive numeric cTID trader account id."
            )
    except ValueError:
        errors.append("cTrader account id must be numeric via ctid, broker_login, or id.")
    return account_identifier


def _preflight_ctrader_account(
    account: LiveAccountConfig,
    *,
    env_values: Mapping[str, str],
    check_connectivity: bool,
    accounts_env_path: Path,
    errors: list[str],
    warnings: list[str],
    loop: asyncio.AbstractEventLoop | None = None,
) -> tuple[bool | None, bool | None, float | None, float | None, int | None]:
    credentials = _ctrader_preflight_credentials(env_values, errors)
    demo: bool | None = None
    connected: bool | None = None
    balance: float | None = None
    equity: float | None = None
    positions_count: int | None = None
    if credentials is None:
        if not errors:
            errors.append(
                f"Missing cTrader credentials. Configure {APP_ID_ENV}, "
                f"{APP_SECRET_ENV}, and {ACCESS_TOKEN_ENV}."
            )
    else:
        _, _, _, refresh_token, demo = credentials
        if not demo:
            warnings.append("cTrader account resolves to live mode, not demo mode.")
        if not refresh_token:
            warnings.append(f"{REFRESH_TOKEN_ENV} is missing; token refresh cannot be verified.")
    account_identifier = _validate_ctrader_account_identifier(account, errors)
    if check_connectivity and credentials is not None and not errors:
        app_id, app_secret, access_token, refresh_token, demo = credentials
        logger.info(
            "cTrader preflight using accounts file for credential read/refresh",
            extra={
                "data": {
                    "account_id": account.id,
                    "accounts_env_path": str(accounts_env_path),
                    "refresh_target_path": str(accounts_env_path),
                }
            },
        )
        adapter = CTraderLiveAdapter(
            app_id=app_id,
            app_secret=app_secret,
            access_token=access_token,
            refresh_token=refresh_token,
            account_id=account_identifier,
            demo=demo,
            account_config_id=account.id,
            accounts_env_path=accounts_env_path,
        )
        connected, balance, equity, positions_count = _run_broker_connectivity_check(
            adapter,
            broker_label="cTrader",
            errors=errors,
            env_values=env_values,
            loop=loop,
        )
    return demo, connected, balance, equity, positions_count


def _preflight_account(
    account: LiveAccountConfig,
    *,
    env_values: Mapping[str, str],
    check_connectivity: bool,
    accounts_env_path: Path,
    loop: asyncio.AbstractEventLoop | None = None,
) -> LivePreflightAccountResult:
    errors: list[str] = []
    warnings: list[str] = []
    paper: bool | None = None
    demo: bool | None = None
    connected: bool | None = None
    balance: float | None = None
    equity: float | None = None
    positions_count: int | None = None

    if account.broker == "alpaca":
        (
            paper,
            connected,
            balance,
            equity,
            positions_count,
        ) = _preflight_alpaca_account(
            account,
            env_values=env_values,
            check_connectivity=check_connectivity,
            errors=errors,
            warnings=warnings,
            loop=loop,
        )

    elif account.broker == "ctrader":
        (
            demo,
            connected,
            balance,
            equity,
            positions_count,
        ) = _preflight_ctrader_account(
            account,
            env_values=env_values,
            check_connectivity=check_connectivity,
            accounts_env_path=accounts_env_path,
            errors=errors,
            warnings=warnings,
            loop=loop,
        )

    return LivePreflightAccountResult(
        account_id=account.id,
        broker=account.broker,
        ok=not errors,
        paper=paper,
        demo=demo,
        connected=connected,
        balance=balance,
        equity=equity,
        positions_count=positions_count,
        errors=errors,
        warnings=warnings,
    )


def _account_result_is_real_money(result: LivePreflightAccountResult) -> bool:
    """Real money unless preflight resolved the account to paper/demo mode.

    Uses the mode preflight itself resolved from the credentials (Alpaca
    ``paper``, cTrader ``demo`` - the broker registry names which result
    field each broker fills). An account whose mode could not be resolved
    (missing credentials) is real money.
    """
    facts = find_broker_facts(result.broker)
    demo_field = facts.preflight_demo_field if facts is not None else "demo"
    return is_real_money(getattr(result, demo_field))


def _active_deployment_warning(
    deployment: LiveDeploymentConfig,
    label: str,
) -> str | None:
    if normalize_deployment_status(deployment.status) != "ACTIVE":
        return None
    # #242: an ACTIVE row on a signal source the daemon cannot run is a
    # deployment that will never place an order.
    # The reason and the source test are the daemon's own definitions, so
    # this preflight cannot call a row clean that the daemon then ignores.
    reason = untradeable_signal_source_reason(deployment.signal_source)
    if reason is not None and (
        normalize_signal_source(deployment.signal_source)
        == DEFAULT_SIGNAL_SOURCE
    ):
        # #429: this preflight sees the deployment's settings, so the
        # runner's own answer replaces the source-level one - an
        # opted-in internal deployment is tradeable and must not be
        # warned as never-traded.
        reason = internal_runner_untradeable_reason(deployment)
    if reason is None:
        return None
    return (
        f"{label}: ACTIVE deployment has {reason}; the live daemon will "
        "never trade it. Stop it or fix what the reason names."
    )


def _validate_deployments(
    accounts: Sequence[LiveAccountConfig],
    deployments: Sequence[LiveDeploymentConfig],
) -> tuple[list[str], list[str]]:
    errors: list[str] = []
    warnings: list[str] = []
    account_ids = {account.id for account in accounts}

    for deployment in deployments:
        label = f"{deployment.strategy_name} ({deployment.account_id})"
        if deployment.account_id not in account_ids:
            errors.append(f"{label}: references unknown account_id.")
        if not deployment.symbols:
            errors.append(f"{label}: has no symbols configured.")
        if not str(deployment.timeframe).strip():
            errors.append(f"{label}: has no timeframe configured.")
        warning = _active_deployment_warning(deployment, label)
        if warning is not None:
            warnings.append(warning)

    return errors, warnings


def _promotion_gate_errors(
    deployments: Sequence[LiveDeploymentConfig],
    account_results: Sequence[LivePreflightAccountResult],
    *,
    strategies_dir: Path | None = None,
) -> list[str]:
    """Promotion gate (#165) for every deployment of the config.

    A deployment on an account that preflight did not resolve to paper/demo
    mode must be promoted to production. A deployment that references an
    account the config does not define is skipped here: `_validate_deployments`
    already fails the preflight for it, and there is no account to judge.
    """
    results_by_account = {result.account_id: result for result in account_results}
    errors: list[str] = []
    for deployment in deployments:
        account_result = results_by_account.get(deployment.account_id)
        if account_result is None:
            continue
        try:
            enforce_promotion_gate(
                deployment,
                real_money=_account_result_is_real_money(account_result),
                strategies_dir=strategies_dir,
                # Preflight judges the files; it does not run them (#736).
                check_loaded_code=False,
            )
        except StrategyNotPromotedError as exc:
            errors.append(f"{deployment.strategy_name} ({deployment.account_id}): {exc}")
    return errors


def _yaml_error_summary(exc: yaml.YAMLError) -> str:
    """The problem and position of a YAML syntax error, never its source snippet.

    PyYAML's ``str()`` appends the raw line the operator wrote, and that line can
    hold a literal secret, so only the problem and its 1-based position are kept.
    """
    name = type(exc).__name__
    problem = getattr(exc, "problem", None)
    mark = getattr(exc, "problem_mark", None)
    if not isinstance(problem, str) or mark is None:
        return name
    return f"{name}: {problem} (line {mark.line + 1}, column {mark.column + 1})"


def _config_error_message(exc: Exception, *, redact: Mapping[str, str]) -> str:
    """Value-free text for a deployment-config parse failure.

    ``${VAR}`` references expand before validation, so ``str(exc)`` can quote a
    value that only lives in the accounts env file or the process environment,
    or an explicit ``env`` mapping: pydantic echoes the offending input, and the
    cTrader routing check names the resolved identifier. That text is printed as
    JSON by ``main()`` and written to the warning log below, so a config error
    would leak a credential into operator output. Report the message type and
    the field instead, and rewrite any raw value that still slipped through back
    to the ``${KEY}`` reference - the same name-only reporting
    ``assert_no_unexpanded_env`` uses, so the operator learns which reference
    to fix rather than being shown the secret. ``redact`` maps each key to the
    value that must not be printed (see ``_redaction_values``).

    Not every parse failure is a ``ValueError``: a YAML syntax error, or a
    ``TypeError``/``KeyError`` from a route check, reaches here too. Those are
    typed by name and redacted the same way.
    """
    if isinstance(exc, ValidationError):
        details: list[str] = []
        for error in exc.errors():
            location = ".".join(str(part) for part in error.get("loc") or ())
            detail = str(error.get("msg") or error.get("type") or "invalid")
            details.append(f"{location}: {detail}" if location else detail)
        count = len(details)
        plural = "" if count == 1 else "s"
        # ``title`` is pydantic's model name; fall back to the exception type so a
        # pydantic release without it cannot turn a config error into a crash.
        title = getattr(exc, "title", None) or type(exc).__name__
        message = f"{title} ({count} validation error{plural}): " + "; ".join(details)
    elif isinstance(exc, yaml.YAMLError):
        message = _yaml_error_summary(exc)
    elif isinstance(exc, ValueError):
        message = str(exc)
    else:
        message = f"{type(exc).__name__}: {exc}"
    return accounts_env.redact(message, redact)


def run_live_preflight(
    config_path: str | Path,
    *,
    accounts_env_path: str | Path | None = None,
    env: Mapping[str, str] | None = None,
    check_connectivity: bool = False,
    check_db: bool = False,
    db_path: str | Path | None = None,
) -> LivePreflightResult:
    config = Path(config_path)
    accounts_env_file = resolve_path(accounts_env_path, default=DEFAULT_ACCOUNTS_ENV)
    # ${VAR} references in the YAML resolve exactly like credentials: the accounts
    # env file first, the process environment only for keys the file does not
    # define. An explicit ``env`` mapping is used as-is (hermetic callers). The
    # file is read once; both views come from that single read.
    if env is not None:
        env_values = dict(env)
        expansion_env: Mapping[str, str] = env_values
    else:
        env_values, expansion_env = _accounts_env_views(accounts_env_file)
    # The lookup recorder hands the parse the same values, and afterwards holds
    # the exact set of keys the config referenced: the redaction set.
    lookups = _LookupRecorder(expansion_env)
    try:
        accounts, deployments = parse_live_deployments_config(config, env_values=lookups)
    except OSError:
        # A missing or unreadable config names only its path, and the message is
        # not a config-text one; it reaches main()'s crash document with a
        # traceback on stderr, as before.
        raise
    except Exception as exc:  # except-kind: money-decision
        # B3: invalid account definitions (e.g. non-routable ctrader ids)
        # report as a failed preflight, never as an unhandled crash. The text is
        # value-free: expanded values can be credentials (#199), and so can a
        # literal line a YAML syntax error would echo.
        message = _config_error_message(
            exc,
            redact=_redaction_values(
                env_values=env_values,
                expansion_env=expansion_env,
                referenced=lookups.looked_up,
            ),
        )
        logger.warning(
            "Live deployment config invalid",
            extra={"data": {"config_path": str(config), "error": message}},
        )
        db_report: dict[str, Any] | None = None
        if check_db:
            # The YAML is unparseable, so there is nothing to diff the ACTIVE rows against.
            # Report the miss rather than leaving db_deployments None, which has to keep
            # meaning "not requested": an inspection that never ran is not a clean one.
            from live_runner.preflight_db import db_check_skipped_report

            db_report = asdict(
                db_check_skipped_report(
                    "The deployment config is invalid, so the ACTIVE DB deployments were "
                    "not checked.",
                    db_path=db_path,
                )
            )
        return LivePreflightResult(
            ok=False,
            config_path=str(config),
            accounts_env_path=str(accounts_env_file),
            accounts=[],
            deployment_errors=[message],
            db_deployments=db_report,
        )
    logger.info(
        "Running live preflight",
        extra={
            "data": {
                "config_path": str(config),
                "accounts_env_path": str(accounts_env_file),
                "check_connectivity": check_connectivity,
            }
        },
    )

    with _connectivity_event_loop(check_connectivity) as loop:
        account_results = [
            _preflight_account(
                account,
                env_values=env_values,
                check_connectivity=check_connectivity,
                accounts_env_path=accounts_env_file,
                loop=loop,
            )
            for account in accounts
        ]
    deployment_errors, deployment_warnings = _validate_deployments(accounts, deployments)
    deployment_errors.extend(_promotion_gate_errors(deployments, account_results))

    # Annotated once, on the config-error path above: this is the other branch
    # of the same ``db_report``, so annotating it again would shadow the type.
    db_report = None
    if check_db:
        from live_runner.preflight_db import run_db_preflight

        db_report = asdict(run_db_preflight(deployments, db_path=db_path))

    ok = (
        all(result.ok for result in account_results)
        and not deployment_errors
        and not (db_report and db_report["errors"])
    )
    return LivePreflightResult(
        ok=ok,
        config_path=str(config),
        accounts_env_path=str(accounts_env_file),
        accounts=account_results,
        deployment_errors=deployment_errors,
        deployment_warnings=deployment_warnings,
        db_deployments=db_report,
    )


def _result_to_jsonable(result: LivePreflightResult) -> dict[str, Any]:
    return asdict(result)


def _crash_redaction(accounts_env_file: Path) -> dict[str, str] | None:
    """The values an unhandled failure must not print, or ``None`` if unknowable.

    The config is not read again here, so its references are unknown and every
    expansion value counts as referenced. ``None`` means the accounts env file
    could not be resolved at all, so no redaction set exists.
    """
    try:
        env_values, expansion_env = _accounts_env_views(accounts_env_file)
    except Exception:  # except-kind: money-decision
        return None
    return _redaction_values(env_values=env_values, expansion_env=expansion_env, referenced=None)


def _crash_message(exc: Exception, *, redact: Mapping[str, str] | None) -> str:
    """``Type: message`` for an unhandled failure, with expanded values redacted.

    Without a redaction set the message keeps only the exception type.
    """
    if redact is None:
        return type(exc).__name__
    return accounts_env.redact(f"{type(exc).__name__}: {exc}", redact)


def _crash_traceback(exc: Exception, *, redact: Mapping[str, str] | None) -> str | None:
    """The full traceback of an unhandled failure, redacted like ``_crash_message``.

    Operators need the traceback, but its exception text can quote an expanded
    value, so the whole formatted text goes through the same redaction. Without a
    redaction set there is no safe text, so there is no traceback at all.
    """
    if redact is None:
        return None
    return accounts_env.redact("".join(traceback.format_exception(exc)), redact)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run non-ordering live trading preflight checks.")
    parser.add_argument(
        "--config",
        default="live_deployments.yaml",
        help="Path to live deployments YAML.",
    )
    parser.add_argument(
        "--accounts-env",
        default=None,
        help=(
            "Path to .accounts.env-style credential file "
            "(default: the project file)."
        ),
    )
    parser.add_argument(
        "--check-connectivity",
        action="store_true",
        help="Connect to brokers and read balance/positions without placing orders.",
    )
    parser.add_argument(
        "--check-db",
        action="store_true",
        help=(
            "Also validate the ACTIVE deployments in the daemon's database (read-only) and "
            "report how they differ from the YAML."
        ),
    )
    parser.add_argument(
        "--db-path",
        default=None,
        help=(
            "SQLite file to check (default: DATABASE_URL or DATA_DIR/backtests.db). Giving it "
            "implies --check-db."
        ),
    )
    args = parser.parse_args(argv)
    if args.db_path is not None:
        # A named database is a request to validate it; ignoring the flag would print the same
        # green document as a run that never looked at the DB.
        args.check_db = True
    # Resolve once here so the preflight, the crash redaction and the result document all name the
    # same file: --accounts-env applies only when given, else the module default.
    accounts_env_file = resolve_path(args.accounts_env, default=DEFAULT_ACCOUNTS_ENV)

    # stdout carries exactly one JSON result document; log lines go to stderr.
    route_console_logs_to_stderr()
    # ``get_logger`` creates the file lazily now (G28); this CLI's ``main`` is
    # its process boundary, so fail fast on a bad ``LOG_DIR`` here rather than
    # at the first emitted record. After ``parse_args`` so ``--help`` stays clean.
    ensure_log_dir()
    try:
        result = run_live_preflight(
            args.config,
            accounts_env_path=accounts_env_file,
            check_connectivity=args.check_connectivity,
            check_db=args.check_db,
            db_path=args.db_path,
        )
    except Exception as exc:  # except-kind: money-decision
        # An unhandled failure (e.g. missing or malformed config) must still honour
        # the stdout contract: a failed result document, traceback on stderr. Both
        # the traceback and the document are redacted, so an expanded value that
        # reached the exception text is printed nowhere.
        redact = _crash_redaction(accounts_env_file)
        crash_traceback = _crash_traceback(exc, redact=redact)
        crash_log = "Live preflight crashed"
        if crash_traceback is not None:
            crash_log = f"{crash_log}\n{crash_traceback}"
        logger.error(
            crash_log,
            extra={"data": {"config_path": str(args.config)}},
        )
        db_report: dict[str, Any] | None = None
        if args.check_db:
            # The crash came before the DB was read: a requested check that never ran must say
            # so, not leave db_deployments null (which means "not requested").
            from live_runner.preflight_db import db_check_skipped_report

            db_report = asdict(
                db_check_skipped_report(
                    "Live preflight crashed before the ACTIVE DB deployments were checked.",
                    db_path=args.db_path,
                )
            )
        result = LivePreflightResult(
            ok=False,
            config_path=str(args.config),
            accounts_env_path=str(accounts_env_file),
            accounts=[],
            deployment_errors=[_crash_message(exc, redact=redact)],
            db_deployments=db_report,
        )
    print(json.dumps(_result_to_jsonable(result), indent=2, sort_keys=True))
    return 0 if result.ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
