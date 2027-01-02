"""
Backtest Runner CLI — unified interface to run backtests on any engine.

Usage:
    python -m runner.cli run --strategy strategies/example_sma/example_sma.py \\
        --symbols AAPL MSFT --timeframe 1h --start 2023-01-01 --end 2025-01-01

    python -m runner.cli engines    # list available engines
"""

from __future__ import annotations

# ruff: noqa: E402 - the collector has to pause before the imports below.
from shared.startup_gc import pause_collection, resume_without_loaded_objects

if __name__ == "__main__":
    pause_collection()

import argparse
import json
import sys
import warnings
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

from pydantic import ValidationError

from data_tools.auto_download import ensure_backtest_data
from runner.approval_gate import require_generated_strategy_approval
from runner.backtest_grid import (
    DEFAULT_OUTPUT_DIR,
    parse_csv_list,
    parse_params,
    run_backtest_grid,
    wants_processes,
)
from runner.backtest_matrix import MATRIX_OUTPUT_DIR, run_backtest_matrix
from runner.daily_equity import (
    EQUITY_RESOLUTIONS,
    apply_equity_resolution,
    attach_daily_equity,
    check_equity_resolution,
)
from runner.engines.base import (
    native_strategy_parameter_errors,
    resolve_strategy_parameters,
)
from runner.engines.registry import get_engine
from runner.engines.rules import RULES_ARG_HELP, parse_rules_arg
from runner.job import emit_progress_stdout
from runner.promotion_cli import add_promote_parser
from runner.run_request import EngineRunRequest, build_backtest_config
from runner.slippage import assert_slippage_supported, engine_supports_slippage
from runner.stats import merge_canonical_stats
from runner.universe_provenance import (
    DEFAULT_UNIVERSE_PROVIDER,
    MEMBERSHIP_CURRENT,
    MEMBERSHIP_POINT_IN_TIME,
    MEMBERSHIP_UNDECLARED,
    UNIVERSE_PROVENANCE_KEY,
    universe_provenance,
)
from runner.walkforward import run_walkforward
from runner.window_workers import MAX_WORKERS_ARG_HELP, workers_arg
from shared import backtest_store, ohlcv_store
from shared.backtest_store import BACKTESTS_DIR
from shared.constants import DATA_DIR, normalize_timeframe
from shared.logging import ensure_log_dir, get_logger
from shared.models import StrategyType
from shared.sentry import initialize_sentry
from shared.strategy_registry import detect_strategy_type

logger = get_logger("runner")

HELP_INITIAL_CAPITAL = "Initial capital"
HELP_OVERRIDE_DATA_DIR = "Override data directory"
HELP_COMMA_SEPARATED_SYMBOLS = "Comma-separated symbols"
HELP_RISK_PER_TRADE = "Risk per trade"


def _emit_progress(
    callback: Callable[[float, str], None] | None,
    percent: float,
    message: str,
) -> None:
    if callback is None:
        return
    bounded = max(0.0, min(100.0, float(percent)))
    callback(round(bounded, 2), str(message))


def _resolve_strategy_type(strategy_path: str) -> StrategyType:
    resolved = Path(strategy_path).resolve()
    if not resolved.exists():
        return StrategyType.MARKET_DATA
    # The run already trusts this explicit path (cmd_run would import it via
    # load_strategy_module); contain the metadata read to the file's own
    # directory so user-selected paths outside the strategy tree still work.
    return detect_strategy_type(resolved, resolved.parent)


def _detect_date_range(symbols: list[str], timeframe: str, data_dir: str = "") -> tuple[str, str]:
    """Auto-detect date range from available OHLCV data files.

    For multiple symbols, returns the intersection (common period).
    Raises ValueError when no data is found or the symbols' covered periods
    are disjoint — fabricated ranges must never flow into backtests.

    Single-symbol callers with a plain ``data_dir`` may use the cheaper
    per-symbol facet in ``runner.backtest_grid._detect_date_range``; both share
    the same loud-failure contract (F19) over the same parquet layout.

    Detection ranks datasets like ``find_dataset`` does, so with no
    ``--data-source`` the detected window describes the dataset the engines
    load. A ``--data-source`` filter is NOT applied here (it was not applied
    before either), so the two can still disagree when the flag selects a
    different source than the ranking.
    """
    data_root = Path(data_dir) if data_dir else DATA_DIR
    ohlcv_root = ohlcv_store.store_root(data_root)
    normalized_timeframe = normalize_timeframe(timeframe)
    starts, ends = [], []

    if not symbols:
        raise ValueError(
            "No symbols requested; refusing to fabricate a backtest date range"
        )

    for symbol in symbols:
        entry = ohlcv_store.find_dataset(data_root, symbol, normalized_timeframe)
        if entry is None:
            # Same fallback as the old scan: the best-ranked dataset at any
            # timeframe still contributes a covered period.
            candidates = ohlcv_store.find_datasets(data_root, symbol)
            entry = candidates[0] if candidates else None
        if entry is None:
            raise ValueError(
                f"No OHLCV data found for {symbol}/{normalized_timeframe} under "
                f"{ohlcv_root}; refusing to fabricate a backtest date range"
            )
        bounds = ohlcv_store.dataset_bounds(entry)
        if bounds is None:
            logger.warning(
                "No timestamp bounds in %s; symbol %s cannot contribute a "
                "date range",
                entry.path, symbol,
            )
            continue
        starts.append(bounds[0].strftime("%Y-%m-%d"))
        ends.append(bounds[1].strftime("%Y-%m-%d"))

    # A symbol whose file could not be read must not silently shrink the
    # intersection — every requested symbol has to contribute a range.
    if len(starts) != len(symbols) or len(ends) != len(symbols):
        raise ValueError(
            f"OHLCV data for {symbols} under {ohlcv_root} has no readable "
            "timestamps for every symbol; refusing to fabricate a backtest "
            "date range"
        )

    # Intersection: latest start, earliest end
    detected_start, detected_end = max(starts), min(ends)
    if detected_start > detected_end:
        raise ValueError(
            f"Symbols {symbols} have disjoint data coverage "
            f"({detected_start} > {detected_end}); refusing to backtest an "
            "empty intersection"
        )
    return detected_start, detected_end


def _declared_membership_basis(args) -> str:
    """The membership basis the operator declared for this run's symbol list.

    The default is deliberately ``undeclared``: a symbol list resolved at run
    time says nothing about when its membership was determined, and recording
    that as ``point_in_time`` (or as ``current``) would assert a fact nobody
    made. Declaring either basis is an operator statement, and the flags make
    it explicit.
    """
    declared = str(getattr(args, "universe_membership", "") or "").strip().lower()
    if declared:
        return declared
    return MEMBERSHIP_UNDECLARED


def cmd_run(args):
    """Run a backtest."""
    check_equity_resolution(getattr(args, "equity_resolution", "daily"))
    strategy_type = _resolve_strategy_type(args.strategy)
    if strategy_type == StrategyType.SIGNAL_PROCESSOR:
        raise ValueError(
            "Detected signal_processor strategy. "
            "runner.cli run currently supports market_data strategies only."
        )

    require_generated_strategy_approval(args.strategy)
    engine = get_engine(args.engine)
    logger.info("Detected strategy type: %s", strategy_type.value)
    progress_callback: Callable[[float, str], None] | None = None
    if bool(getattr(args, "progress_stdout", False)):
        def _stdout_progress(percent: float, message: str) -> None:
            emit_progress_stdout(percent, message)

        progress_callback = _stdout_progress

    parameter_overrides = json.loads(args.params) if args.params else {}
    if not isinstance(parameter_overrides, dict):
        raise ValueError("--params must decode to a JSON object")
    resolved_parameters = resolve_strategy_parameters(args.strategy, parameter_overrides)
    # #431: parsed up front so a malformed/unknown rule fails before any data
    # download; the shared builder below refuses an engine that cannot apply it.
    rules = parse_rules_arg(getattr(args, "rules", ""))
    # #84: explicit fee declaration rides into engine params (hard error
    # downstream when absent). #130: slippage model params ride the same way.
    resolved_parameters = {
        **resolved_parameters,
        **_fee_params_from_args(args),
        **_slippage_params_from_args(args),
    }
    # #130: an engine outside the slippage scope must refuse a declared
    # model rather than run gross while the user believes it applied.
    assert_slippage_supported(engine, resolved_parameters)
    if engine.name == "native":
        parameter_errors = native_strategy_parameter_errors(args.strategy, resolved_parameters)
        if parameter_errors:
            raise ValueError("; ".join(parameter_errors))

    normalized_timeframe = normalize_timeframe(args.timeframe)

    # Auto-detect date range if not provided
    start = args.start
    end = args.end
    if not start or not end:
        detected_start, detected_end = _detect_date_range(
            args.symbols, normalized_timeframe, args.data_dir or ""
        )
        if not start:
            start = detected_start
        if not end:
            end = detected_end
        logger.info("Auto-detected date range: %s to %s", start, end)

    downloaded = ensure_backtest_data(
        symbols=args.symbols,
        timeframe=normalized_timeframe,
        start=start,
        end=end,
        data_dir=args.data_dir or "",
        modeling_resolution=getattr(args, "intrabar_resolution", "open_close") or "open_close",
        progress_callback=progress_callback,
        log_callback=logger.info,
    )
    if downloaded:
        logger.info("Auto-downloaded %d missing OHLCV dataset(s)", len(downloaded))

    try:
        # One shared request->config builder (#556): the same mapping
        # run_job uses, so the CLI and the job-spec path cannot drift.
        # ``signal_exit_fill`` stays None when the operator did not pick one
        # and the builder declares the engine's default — next_open on
        # native (an explicit --signal-exit-fill still passes through).
        config = build_backtest_config(
            EngineRunRequest(
                engine_name=args.engine,
                strategy_name=args.name or Path(args.strategy).stem,
                symbols=tuple(args.symbols),
                timeframe=normalized_timeframe,
                start_date=start,
                end_date=end,
                initial_capital=args.capital,
                risk_per_trade_pct=getattr(args, "risk_pct", None),
                max_position_exposure_pct=getattr(
                    args, "max_position_exposure_pct", None
                ),
                max_leverage=getattr(args, "max_leverage", None),
                modeling_resolution=getattr(
                    args, "intrabar_resolution", "open_close"
                )
                or "open_close",
                # argparse uses "" for "flag not given"; the builder treats
                # only None as unset and fails loudly on a blank string.
                signal_exit_fill=(
                    getattr(args, "signal_exit_fill", None) or None
                ),
                data_dir=args.data_dir or "",
                parameters=resolved_parameters,
                rules=rules,
                keep_indicators=getattr(args, "keep_indicators", False),
            ),
            engine=engine,
        )
    except ValidationError as exc:
        for err in exc.errors():
            logger.error("Config error: %s — %s", err["loc"], err["msg"])
        sys.exit(1)

    errors = engine.validate_config(config)
    if errors:
        for e in errors:
            logger.error("Config error: %s", e)
        sys.exit(1)

    # Universe provenance (#70): who decided the symbol list, and when. The
    # artifact records the membership fact even when nobody declared one, so a
    # reader can tell "current list" from "point-in-time list" from "unknown"
    # instead of having to assume the best case. The disclosure is logged too —
    # a run that cannot rule out survivorship bias should say so out loud.
    #
    # Resolved here, next to the other fail-fast validation, rather than after
    # the run. Every value it needs is known before a bar is processed, and it
    # rejects contradictory input — an unknown membership basis, an unreadable
    # date, or point-in-time without an as-of. Paying for a full backtest to
    # learn that the flags were contradictory is the worst version of this bug:
    # hours of compute, then an error, and a saved run whose provenance is
    # unrecorded.
    provenance = universe_provenance(
        symbols=list(config.symbols),
        provider=str(getattr(args, "universe_source", "") or "").strip()
        or DEFAULT_UNIVERSE_PROVIDER,
        as_of=str(getattr(args, "universe_as_of", "") or "").strip() or None,
        membership=_declared_membership_basis(args),
        point_in_time_source=str(getattr(args, "universe_source_name", "") or "").strip(),
        resolved_at=datetime.now(timezone.utc),
        window_start=start,
        window_end=end,
    )
    logger.info("Universe provenance: %s", provenance["disclosure"])

    logger.info(
        "Running backtest: engine=%s, strategy=%s, symbols=%s",
        engine.name,
        config.strategy_name,
        config.symbols,
    )

    if progress_callback is None:
        result = engine.run(config, args.strategy)
    else:
        result = engine.run(config, args.strategy, progress_callback=progress_callback)
    result_id = str(getattr(args, "result_id", "") or "").strip()
    if result_id:
        result.meta.id = result_id
    # Persist the run's own money-path semantics next to the numbers, so a
    # reader never has to guess whether `pnl` is gross or net (#84), and so
    # the optimizer can reproduce this exact run (execution_context).
    result.meta.data["pnl_basis"] = {
        "pnl": "gross",
        "net_pnl": "net_after_fees",
        # #130: on slippage-capable engines the fill-price model is
        # embedded in entry/exit prices, so `pnl` is gross of fees but
        # NET of slippage; out-of-scope engines stay fully gross.
        # The engine's capability, not what was applied: see meta.data["slippage"].
        "slippage_embedded": engine_supports_slippage(engine),
    }
    # #130: every run records the slippage model used. The native adapter
    # records its per-symbol models itself; engines outside the #130 scope
    # get an explicit "not modeled" record, never silence.
    result.meta.data.setdefault(
        "slippage",
        {
            "models": {},
            "note": (
                f"engine '{engine.name}' does not apply a slippage model "
                "(#130 scope: native)"
            ),
        },
    )
    result.meta.data["risk_config"] = {
        "risk_per_trade_pct": config.risk_per_trade_pct,
        "max_position_exposure_pct": config.max_position_exposure_pct,
        "max_leverage": config.max_leverage,
        "modeling_resolution": config.modeling_resolution,
        "signal_exit_fill": config.signal_exit_fill,
        "warmup_start": config.warmup_start,
        # Per-position notional ceiling on every engine — see
        # docs/sizing-semantics.md. (The native engine's earlier
        # "aggregate_open_risk" label was stale from before the #355/#387
        # leverage rework; corrected in #541.)
        "max_position_exposure_semantics": "per_position_notional",
    }
    result.meta.data["execution_context"] = {
        "engine": engine.name,
        "data_dir": str(Path(config.data_dir) if config.data_dir else DATA_DIR),
        "data_source": config.data_source,
        "symbols": list(config.symbols),
        "timeframe": config.timeframe,
        "initial_capital": float(config.initial_capital),
        "risk_config": dict(result.meta.data["risk_config"]),
    }
    result.meta.data[UNIVERSE_PROVENANCE_KEY] = provenance
    attach_daily_equity(result, start=start, end=end)
    merge_canonical_stats(result)

    _emit_progress(progress_callback, 95.0, "Saving results...")
    if args.output:
        output_path = args.output
    else:
        ts = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
        output_path = str(BACKTESTS_DIR / f"{config.strategy_name}_{ts}.trades.json")

    if not getattr(args, "keep_indicators", False):
        # Default is indicator-stripped output (F3): strip BEFORE saving so the
        # serialized JSON omits indicators. ``--keep-indicators`` opts in.
        result.indicators = []
    # After the stats, so the choice cannot change them.
    apply_equity_resolution(result, getattr(args, "equity_resolution", "daily"))
    try:
        backtest_store.save(
            result,
            path=output_path,
            sqlite=not getattr(args, "skip_sqlite", False),
        )
    except backtest_store.BacktestSqlitePersistError as exc:
        logger.warning("Could not persist backtest to SQLite: %s", exc, exc_info=True)
        # The artifact is on disk; the row is not, so a standalone CLI user
        # must not read the success line as a fully persisted run (the corpus
        # scripts treat this same error as a failure). The caveat goes on its
        # own line, deliberately NOT prefixed with ``Saved to:``: that prefix
        # is a machine-read contract — the viewer's run task parses it for
        # the artifact path — and a decorated path parses as prose, losing
        # the run's result link, which is exactly the harm this branch fixes.
        logger.warning(
            "The JSON artifact only: %s — the SQLite row is missing. "
            "Run `migrate_json_to_sqlite` to back-fill it.",
            output_path,
        )
    logger.info(
        "Result: %d trades, total PnL: $%.2f", len(result.trades), sum(t.pnl for t in result.trades)
    )
    logger.info("Saved to: %s", output_path)
    _emit_progress(progress_callback, 100.0, f"Completed - {len(result.trades)} trades found")


def cmd_engines(args):
    """List available engines."""
    engines = [
        ("native", "Event-based bar-by-bar simulation engine (default)"),
    ]
    print("\nAvailable engines:\n")
    for name, desc in engines:
        print(f"  {name:12s}  {desc}")
    print()


def cmd_walkforward(args):
    """Run walk-forward validation for a strategy."""
    symbols = parse_csv_list(args.symbols)
    params = parse_params(args.params)
    params = {
        **params,
        **_fee_params_from_args(args),
        **_slippage_params_from_args(args),
    }
    result = run_walkforward(
        strategy=args.strategy,
        engine=get_engine(args.engine),
        engine_name=args.engine,
        symbols=symbols,
        timeframe=normalize_timeframe(args.timeframe),
        start=args.start,
        end=args.end,
        capital=args.capital,
        train_months=args.train_months,
        test_months=args.test_months,
        step_months=args.step_months,
        risk_pct=args.risk_pct,
        max_position_exposure_pct=args.max_position_exposure_pct,
        max_leverage=args.max_leverage,
        modeling_resolution=args.intrabar_resolution,
        params=params,
        data_dir=args.data_dir or "",
        output_dir=args.output_dir,
        purge_days=getattr(args, "purge_days", 0),
        embargo_days=getattr(args, "embargo_days", 0),
        rules=parse_rules_arg(getattr(args, "rules", "")),
        max_workers=getattr(args, "max_workers", 1),
    )
    print(json.dumps(result, indent=2, ensure_ascii=False))


def cmd_grid(args):
    """Run a strategy over a symbol/timeframe grid."""
    result = run_backtest_grid(
        strategy=args.strategy,
        symbols=parse_csv_list(args.symbols),
        timeframes=parse_csv_list(args.timeframes),
        start=args.start,
        end=args.end,
        engine=args.engine,
        capital=args.capital,
        risk_pct=args.risk_pct,
        max_position_exposure_pct=args.max_position_exposure_pct,
        max_leverage=args.max_leverage,
        intrabar_resolution=args.intrabar_resolution,
        params={
            **parse_params(args.params),
            **_fee_params_from_args(args),
            **_slippage_params_from_args(args),
        },
        output_dir=args.output_dir,
        data_dir=args.data_dir or "",
        max_workers=args.max_workers,
        timeout_seconds=args.timeout_seconds,
        skip_existing=args.resume,
        use_subprocess=args.subprocess,
        use_processes=wants_processes(args),
        save_sqlite=not args.skip_sqlite,
        keep_indicators=args.keep_indicators,
        equity_resolution=getattr(args, "equity_resolution", "daily"),
        rules=parse_rules_arg(getattr(args, "rules", "")),
    )
    print(json.dumps(result, indent=2, ensure_ascii=False))
    if result["failed"]:
        raise SystemExit(1)


def cmd_matrix(args):
    """Run every strategy over the symbol/timeframe grid."""
    result = run_backtest_matrix(
        strategy_identifiers=args.strategy,
        symbols=parse_csv_list(args.symbols),
        timeframes=parse_csv_list(args.timeframes),
        start=args.start,
        end=args.end,
        engine=args.engine or "",
        capital=args.capital,
        risk_pct=args.risk_pct,
        max_position_exposure_pct=args.max_position_exposure_pct,
        max_leverage=args.max_leverage,
        intrabar_resolution=args.intrabar_resolution,
        params={
            **parse_params(args.params),
            **_fee_params_from_args(args),
            **_slippage_params_from_args(args),
        },
        output_dir=args.output_dir,
        data_dir=args.data_dir or "",
        max_workers=args.max_workers,
        timeout_seconds=args.timeout_seconds,
        skip_existing=args.resume,
        use_subprocess=args.subprocess,
        use_processes=wants_processes(args),
        save_sqlite=not args.skip_sqlite,
        strategies_dir=args.strategies_dir,
        keep_indicators=args.keep_indicators,
        equity_resolution=getattr(args, "equity_resolution", "daily"),
        rules=parse_rules_arg(getattr(args, "rules", "")),
    )
    print(json.dumps(result, indent=2, ensure_ascii=False))
    if result["failed_cells"]:
        raise SystemExit(1)


def _add_sizing_flags(parser: argparse.ArgumentParser, *, risk_default: float | None) -> None:
    """Add the sizing flags shared by all subcommands (Cleanup 16-E semantics).

    - ``--risk-pct`` is the maximum loss per trade (fraction of equity).
    - ``--max-position-exposure-pct`` caps the notional of ONE position as a
      fraction of equity (position-size semantics). On the native engine this
      value is applied as the risk engine's aggregate
      ``RiskConfig.max_total_exposure`` (documented divergence — F7, see
      ``docs/sizing-semantics.md``).
    ``--max-position-pct`` is a deprecated alias of
    ``--max-position-exposure-pct`` kept so old invocations keep working.
    """
    parser.add_argument(
        "--risk-pct",
        type=float,
        default=risk_default,
        help="Max loss per trade as a fraction of equity (decimal, e.g. 0.01 for 1%%)",
    )
    parser.add_argument(
        "--max-position-exposure-pct",
        action=_SizingAliasAction,
        dest="max_position_exposure_pct",
        type=float,
        default=None,
        help=(
            "Per-position notional cap as a fraction of equity (e.g. 1.0 = 100%%). "
            "Caps ONE position's exposure — not a leverage grant; "
            "--max-leverage controls leverage separately."
        ),
    )
    parser.add_argument(
        "--max-position-pct",
        action=_SizingAliasAction,
        dest="max_position_exposure_pct",
        type=float,
        default=None,
        help="Deprecated alias of --max-position-exposure-pct",
    )
    parser.add_argument(
        "--max-leverage",
        type=float,
        default=None,
        help="Max notional / equity allowed with leverage",
    )


def _add_fee_flags(parser: argparse.ArgumentParser) -> None:
    """Explicit fee/slippage declaration flags (#84: no silent gross)."""
    parser.add_argument(
        "--fee-rate",
        type=float,
        default=None,
        help="Fee as fraction of notional per side, e.g. 0.0005",
    )
    parser.add_argument(
        "--fee-flat-per-trade",
        type=float,
        default=None,
        help="Flat fee surcharge per closed trade",
    )
    parser.add_argument(
        "--fees-zero",
        action="store_true",
        help="Explicitly declare a no-cost run (conscious opt-in, not an omission)",
    )


def _fee_params_from_args(args) -> dict:
    """Merge CLI fee flags into engine params, failing closed (#84)."""
    raw: dict = {}
    if getattr(args, "fee_rate", None) is not None:
        raw["fee_rate"] = args.fee_rate
    if getattr(args, "fee_flat_per_trade", None) is not None:
        raw["fee_flat_per_trade"] = args.fee_flat_per_trade
    if getattr(args, "fees_zero", False):
        if raw:
            raise ValueError("--fees-zero conflicts with --fee-rate/--fee-flat-per-trade")
        return {"fees": "zero"}
    if not raw:
        return {}
    # Fail at the CLI boundary instead of letting invalid values reach a run.
    from runner.fees import resolve_fee_model

    resolve_fee_model(raw)
    return {key: float(value) for key, value in raw.items()}


def _add_slippage_flags(parser: argparse.ArgumentParser) -> None:
    """Slippage declaration flags (#130: fill-price model, always recorded)."""
    parser.add_argument(
        "--slippage",
        choices=["none", "zero", "spread", "bps", "auto"],
        default=None,
        help=(
            "Slippage model applied to fill prices: 'none'/'zero' is the "
            "explicit parity opt-out, 'spread' uses bar bid/ask data with a "
            "bps fallback, 'bps' is a fixed-bps model (needs "
            "--slippage-bps), 'auto' picks per asset class and REFUSES "
            "when the class cannot be mapped (fail closed like fees). "
            "Default: auto."
        ),
    )
    parser.add_argument(
        "--slippage-bps",
        type=float,
        default=None,
        help="Fixed slippage in basis points per fill side (e.g. 5 = 0.05%%)",
    )
    parser.add_argument(
        "--slippage-default-bps",
        type=float,
        default=None,
        help="Fallback bps for the spread model when a bar has no bid/ask data",
    )


def _slippage_params_from_args(args) -> dict:
    """Merge CLI slippage flags into engine params (#130)."""
    params: dict = {}
    slippage = getattr(args, "slippage", None)
    if slippage is not None:
        params["slippage"] = str(slippage)
    if getattr(args, "slippage_bps", None) is not None:
        params["slippage_bps"] = float(args.slippage_bps)
    if getattr(args, "slippage_default_bps", None) is not None:
        params["slippage_default_bps"] = float(args.slippage_default_bps)
    if params.get("slippage") in {"none", "zero"} and "slippage_bps" in params:
        raise ValueError("--slippage none/zero conflicts with --slippage-bps")
    if params.get("slippage") == "auto" and "slippage_bps" in params:
        raise ValueError(
            "--slippage auto conflicts with --slippage-bps: auto picks the "
            "per-class model; use --slippage bps to force fixed bps"
        )
    return params


class _SizingAliasAction(argparse.Action):
    """Store the sizing value; warn when the deprecated spelling was used.

    Both ``--max-position-exposure-pct`` and its deprecated alias
    ``--max-position-pct`` store the same destination, so a conflict between
    the two spellings is rejected outright.
    """

    def __call__(self, parser, namespace, values, option_string=None):
        previous = getattr(namespace, self.dest, None)
        if previous is not None and values is not None and previous != values:
            parser.error(
                f"{option_string} conflicts with an already-provided sizing flag"
            )
        if option_string == "--max-position-pct":
            warnings.warn(
                "--max-position-pct is deprecated; use --max-position-exposure-pct "
                "(same per-position notional/equity semantics). The alias will be "
                "removed in a future release.",
                DeprecationWarning,
                stacklevel=2,
            )
        setattr(namespace, self.dest, values)


def main():
    parser = build_parser()
    args = parser.parse_args()
    # Runtime init after parse_args so ``--help`` stays side-effect free;
    # same order as the daemon's ``initialize_runtime``.
    ensure_log_dir()
    initialize_sentry("runner")
    if not args.command:
        parser.print_help()
        sys.exit(1)
    args.func(args)


def add_equity_resolution_arg(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--equity-resolution",
        choices=EQUITY_RESOLUTIONS,
        default="daily",
        help=(
            "Equity curve points to save: one per UTC day (default) or every "
            "bar. Does not change the stats. A run whose curve became daily "
            "before the stats (see docs/backtest_grid.md) stays daily"
        ),
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Backtest Runner")
    subparsers = parser.add_subparsers(dest="command")

    run_p = subparsers.add_parser("run", help="Run a backtest")
    run_p.add_argument(
        "--engine",
        "-e",
        default="native",
        help="Engine: native (default)",
    )
    run_p.add_argument("--strategy", "-s", required=True, help="Path to strategy file")
    run_p.add_argument("--symbols", nargs="+", default=[], help="Symbols to trade")
    run_p.add_argument("--timeframe", "-tf", default="1h", help="Data timeframe")
    run_p.add_argument("--start", default="", help="Start date (empty = auto from data)")
    run_p.add_argument("--end", default="", help="End date (empty = auto from data)")
    run_p.add_argument("--capital", type=float, default=100000, help="Initial capital")
    _add_sizing_flags(run_p, risk_default=None)
    _add_fee_flags(run_p)
    _add_slippage_flags(run_p)
    run_p.add_argument(
        "--intrabar-resolution",
        default="open_close",
        help="Intrabar exit modeling: main_timeframe, open_close, or explicit finer timeframe",
    )
    run_p.add_argument("--name", "-n", help="Strategy name (default: filename)")
    run_p.add_argument(
        "--signal-exit-fill",
        default="",
        choices=["", "next_open", "close"],
        help=(
            "Signal-exit fill convention. Default: 'next_open' on native "
            "(a signal with no next bar is forced out at the data end and "
            "flagged deferred); 'close' keeps the legacy signal-bar close fill."
        ),
    )
    run_p.add_argument("--output", "-o", help="Output file path")
    run_p.add_argument("--result-id", help="Persisted BacktestMeta.id override")
    run_p.add_argument(
        "--skip-sqlite", action="store_true", help="Do not persist this run to SQLite"
    )
    run_p.add_argument("--params", help="Parameters JSON, e.g. '{\"fast\": 10, \"slow\": 30}'")
    run_p.add_argument("--rules", default="", help=RULES_ARG_HELP)
    run_p.add_argument("--data-dir", help=HELP_OVERRIDE_DATA_DIR)
    # Universe provenance (#70). Nothing here changes what is traded; the flags
    # exist so the artifact can state HOW the symbol list was determined and
    # WHEN its membership was fixed, which is what a survivorship-bias claim
    # rests on.
    run_p.add_argument(
        "--universe-source",
        default="",
        help=(
            "Where the symbol list came from (e.g. 'sp500-constituents-2026-09'). "
            "Recorded on the artifact as universe provenance; defaults to the "
            f"run's own --symbols argument ({DEFAULT_UNIVERSE_PROVIDER!r})"
        ),
    )
    run_p.add_argument(
        "--universe-as-of",
        default="",
        help="Date the symbol list's membership was determined (YYYY-MM-DD)",
    )
    run_p.add_argument(
        "--universe-membership",
        default="",
        choices=["", MEMBERSHIP_UNDECLARED, MEMBERSHIP_CURRENT, MEMBERSHIP_POINT_IN_TIME],
        help=(
            "Declare whether the symbol list is a current membership snapshot or "
            "a point-in-time one. Undeclared is recorded as unknown, not as "
            "point-in-time"
        ),
    )
    run_p.add_argument(
        "--universe-source-name",
        default="",
        help=(
            "Name of the point-in-time membership source behind --symbols "
            "(required to claim --universe-membership point_in_time)"
        ),
    )
    add_equity_resolution_arg(run_p)
    run_p.add_argument(
        "--keep-indicators",
        action="store_true",
        help=(
            "Keep indicator arrays in the output JSON (grids pass this when "
            "--keep-indicators is set)"
        ),
    )
    run_p.add_argument(
        "--progress-stdout",
        action="store_true",
        help="Emit progress updates on stdout as PROGRESS:<percent>:<message>",
    )
    run_p.set_defaults(func=cmd_run)

    eng_p = subparsers.add_parser("engines", help="List available engines")
    eng_p.set_defaults(func=cmd_engines)

    # Walk-forward validation command
    wf_p = subparsers.add_parser("walkforward", help="Run walk-forward validation")
    wf_p.add_argument("--strategy", "-s", required=True, help="Strategy name or path")
    wf_p.add_argument("--engine", default="native", help="Backtest engine")
    wf_p.add_argument("--symbols", required=True, help=HELP_COMMA_SEPARATED_SYMBOLS)
    wf_p.add_argument("--timeframe", "-tf", default="1d", help="Data timeframe")
    wf_p.add_argument("--start", required=True, help="Walk-forward start date")
    wf_p.add_argument("--end", required=True, help="Walk-forward end date")
    wf_p.add_argument("--capital", type=float, default=100000, help=HELP_INITIAL_CAPITAL)
    wf_p.add_argument("--train-months", type=int, default=12, help="Training window in months")
    wf_p.add_argument(
        "--test-months", type=int, default=3, help="Out-of-sample test window in months"
    )
    wf_p.add_argument(
        "--step-months",
        type=int,
        default=None,
        help="Rolling step in months; defaults to the test window",
    )
    wf_p.add_argument(
        "--purge-days", type=int, default=0, help="Days purged before each test fold"
    )
    wf_p.add_argument(
        "--embargo-days", type=int, default=0, help="Days embargoed between train and test"
    )
    wf_p.add_argument("--output-dir", default="", help="Override output directory")
    _add_sizing_flags(wf_p, risk_default=None)
    _add_fee_flags(wf_p)
    _add_slippage_flags(wf_p)
    wf_p.add_argument("--intrabar-resolution", default="open_close")
    wf_p.add_argument("--params", default="", help="Strategy params JSON")
    wf_p.add_argument("--rules", default="", help=RULES_ARG_HELP)
    wf_p.add_argument("--data-dir", default="", help=HELP_OVERRIDE_DATA_DIR)
    wf_p.add_argument("--max-workers", type=workers_arg, default=1, help=MAX_WORKERS_ARG_HELP)
    wf_p.set_defaults(func=cmd_walkforward)

    grid_p = subparsers.add_parser("grid", help="Run one strategy across a symbol/timeframe grid")
    grid_p.add_argument("--strategy", "-s", required=True, help="Path to strategy file")
    grid_p.add_argument(
        "--symbols",
        default="XAUUSD,SP500,NAS100,EURUSD,USDJPY,OIL",
        help=HELP_COMMA_SEPARATED_SYMBOLS,
    )
    grid_p.add_argument(
        "--timeframes",
        default="1m,5m,15m,1h,4h,1d",
        help="Comma-separated timeframes",
    )
    grid_p.add_argument("--start", default="2020-01-01", help="Start date")
    grid_p.add_argument("--end", default="", help="End date, empty = auto-detect")
    grid_p.add_argument("--engine", default="native", help="Backtest engine")
    grid_p.add_argument("--capital", type=float, default=100000, help="Initial capital")
    _add_sizing_flags(grid_p, risk_default=0.01)
    _add_fee_flags(grid_p)
    _add_slippage_flags(grid_p)
    grid_p.add_argument("--intrabar-resolution", default="open_close")
    grid_p.add_argument("--params", default="", help='Strategy params JSON')
    grid_p.add_argument("--rules", default="", help=RULES_ARG_HELP)
    grid_p.add_argument("--output-dir", type=Path, default=DEFAULT_OUTPUT_DIR)
    grid_p.add_argument("--data-dir", default="", help=HELP_OVERRIDE_DATA_DIR)
    grid_p.add_argument("--max-workers", type=workers_arg, default=1, help=MAX_WORKERS_ARG_HELP)
    grid_p.add_argument("--timeout-seconds", type=int, default=1800, help="Timeout per grid cell")
    grid_p.add_argument(
        "--resume", action="store_true", help="Skip cells with existing output JSON"
    )
    grid_p.add_argument(
        "--subprocess",
        action="store_true",
        help="Run each grid cell via runner.cli subprocess",
    )
    grid_p.add_argument(
        "--skip-sqlite", action="store_true", help="Do not persist grid cells to SQLite"
    )
    add_equity_resolution_arg(grid_p)
    grid_p.add_argument(
        "--keep-indicators",
        action="store_true",
        help="Keep indicator arrays in grid output JSONs",
    )
    grid_p.set_defaults(func=cmd_grid)

    matrix_p = subparsers.add_parser(
        "matrix", help="Run all strategies across a symbol/timeframe grid"
    )
    matrix_p.add_argument(
        "--strategy",
        "-s",
        action="append",
        default=[],
        help="Strategy slug/name/path to include; repeatable. Default: all.",
    )
    matrix_p.add_argument("--strategies-dir", type=Path, default=Path("strategies"))
    matrix_p.add_argument(
        "--symbols",
        default="XAUUSD,SP500,NAS100,EURUSD,USDJPY,OIL",
        help=HELP_COMMA_SEPARATED_SYMBOLS,
    )
    matrix_p.add_argument(
        "--timeframes",
        default="1m,5m,15m,1h,4h,1d",
        help="Comma-separated timeframes",
    )
    matrix_p.add_argument("--start", default="2020-01-01", help="Start date")
    matrix_p.add_argument("--end", default="", help="End date, empty = auto-detect")
    matrix_p.add_argument(
        "--engine",
        default="",
        help="Override engine. Empty uses each strategy's detected engine.",
    )
    matrix_p.add_argument("--capital", type=float, default=100000, help="Initial capital")
    _add_sizing_flags(matrix_p, risk_default=0.01)
    _add_fee_flags(matrix_p)
    _add_slippage_flags(matrix_p)
    matrix_p.add_argument("--intrabar-resolution", default="open_close")
    matrix_p.add_argument("--params", default="", help='Strategy params JSON')
    matrix_p.add_argument("--rules", default="", help=RULES_ARG_HELP)
    matrix_p.add_argument("--output-dir", type=Path, default=MATRIX_OUTPUT_DIR)
    matrix_p.add_argument("--data-dir", default="", help=HELP_OVERRIDE_DATA_DIR)
    matrix_p.add_argument("--max-workers", type=workers_arg, default=1, help=MAX_WORKERS_ARG_HELP)
    matrix_p.add_argument(
        "--timeout-seconds", type=int, default=1800, help="Timeout per grid cell"
    )
    matrix_p.add_argument(
        "--resume",
        action="store_true",
        help="Skip/rehydrate cells with existing output JSON",
    )
    matrix_p.add_argument(
        "--subprocess",
        action="store_true",
        help="Run each grid cell via runner.cli subprocess",
    )
    matrix_p.add_argument(
        "--skip-sqlite", action="store_true", help="Do not persist grid cells to SQLite"
    )
    add_equity_resolution_arg(matrix_p)
    matrix_p.add_argument(
        "--keep-indicators",
        action="store_true",
        help="Keep indicator arrays in grid output JSONs",
    )
    matrix_p.set_defaults(func=cmd_matrix)

    # promote (#165): record a promotion to production for real-money accounts.
    add_promote_parser(subparsers)

    return parser


if __name__ == "__main__":
    resume_without_loaded_objects()
    main()
