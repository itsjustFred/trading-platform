from __future__ import annotations

import importlib.util
import inspect
import logging
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pandas as pd

from runner.approval_gate import require_generated_strategy_approval
from runner.engine import TradeEngine
from runner.engines import contract
from runner.engines._drawings import _normalize_drawings
from runner.engines._shared import frame_has_ask_side
from runner.engines.base import (
    NATIVE_TRAILING_SL_PARAM,
    BacktestConfig,
    EngineAdapter,
    ProgressCallback,
    native_parameter_errors,
    resolve_strategy_parameters,
)
from runner.engines.mtm_equity import (
    build_mark_to_market_curve,
    closes_from_frame,
    describe_basis,
)
from shared import ohlcv_store
from shared.constants import DATA_DIR
from shared.models import BacktestMeta, BacktestResult
from shared.strategy_registry import engine_dead_signal_keys_for_path

TIMEFRAME_ORDER = contract.TIMEFRAME_ORDER

logger = logging.getLogger(__name__)

# Conformance (Cleanup 16-A, F8): the intrabar-resolution convention (spelling
# table + base→intrabar mapping) lives in ONE place, contract.py, and both the
# native and vectorbt loaders resolve through it — a private per-adapter copy
# is how the "m1" alias ended up honored in one engine and dropped in the
# other.
ONE_LOWER_SPELLINGS = contract.ONE_LOWER_SPELLINGS


def native_unsupported_signal_key_errors(path: str) -> list[str]:
    """Signal keys no supported engine executes, detected statically (#484).

    ``entry_stop`` was refused here until #525: the native engine now honours
    it as a pending stop-entry level, so the dead-key set
    (``VECTORBT_ONLY_SIGNAL_KEYS``) is currently empty and this scan only
    guards future engine-unsupported keys. ``atr*`` keys are NOT refused:
    the native engine sizes risk from them exactly like the removed adapter
    did.

    The static scan refuses on key *presence* — it cannot see values, so an
    all-NaN dead column is refused here even though the runtime backstop in
    ``TradeEngine.run`` would treat it as inert. That fail-closed asymmetry
    is deliberate: a strategy that publishes a dead key at all is almost
    certainly relying on it.
    """
    strategy_path = Path(path)
    dead_keys = engine_dead_signal_keys_for_path(strategy_path)
    errors: list[str] = []
    if dead_keys:
        errors.append(
            "strategy emits signal keys no engine executes: "
            + ", ".join(sorted(dead_keys))
            + " (no supported engine executes them; the removed vectorbt "
            + "adapter was the only one that did)"
        )
    return errors


def load_strategy_module(path: str):
    require_generated_strategy_approval(path)
    resolved = Path(path).resolve()
    spec = importlib.util.spec_from_file_location("strategy", str(resolved))
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def _signature_parameter_default(func: Any, name: str) -> Any:
    try:
        parameter = inspect.signature(func).parameters.get(name)
    except (TypeError, ValueError):
        return None
    if parameter is None or parameter.default is inspect.Parameter.empty:
        return None
    return parameter.default


def load_ohlcv(
    data_root: Path,
    symbol: str,
    timeframe: str,
    start: str,
    end: str,
    *,
    data_source: str = "",
) -> pd.DataFrame | None:
    entry = ohlcv_store.find_dataset(
        data_root, symbol, timeframe, data_source=data_source
    )
    if entry is None:
        return None
    df = ohlcv_store.read_frame(entry, start=start, end=end)
    return df if not df.empty else None


#: Why ``rules.loss_breaker`` is single-symbol only (#431, follow-up
#: #603): each symbol's engine runs the breaker on its OWN standalone
#: equity curve against the FULL ``initial_capital`` — a per-symbol
#: approximation of what is really a per-ACCOUNT limit (prop-firm
#: daily/total rules bind the account, and live gates per account). On a
#: portfolio the approximation under-trips: three symbols each down 2 %
#: is a 6 % account loss with no trip. Until the breaker is evaluated on
#: the shared-equity replay, a ruled multi-symbol run is a config error,
#: not a silently optimistic backtest. The message itself lives in
#: ``runner.engines.contract`` so every seam raising it says the same
#: words.


def _loss_breaker_needs_single_symbol(config: BacktestConfig) -> bool:
    """Whether ``config`` carries a ruled ``loss_breaker`` over MULTIPLE symbols.

    The adapter-side half of the single-symbol refusal: ``True`` means
    ``validate_config`` reports the shared message and ``run()`` raises
    it. The other three seams carry the same refusal with the same
    message — the job spec and ``expand_jobs``
    (``runner.job``) and the engine's own resolver
    (``TradeEngine._resolve_loss_breaker_rule``) — so a ruled
    multi-symbol run cannot slip through the seam a caller happens to
    use.
    """
    rules_config = getattr(config, "rules", None)
    return (
        getattr(rules_config, "loss_breaker", None) is not None
        and len(config.symbols) > 1
    )


def _is_finer(candidate: str, base: str) -> bool:
    try:
        return TIMEFRAME_ORDER.index(candidate) < TIMEFRAME_ORDER.index(base)
    except ValueError:
        return False


#: Fixed bar length per execution-vocabulary timeframe. ``tick`` has no bar
#: length and never has a finer intrabar resolution, so it is absent.
_BASE_BAR_SECONDS = {
    "s1": 1,
    "1m": 60,
    "5m": 300,
    "15m": 900,
    "30m": 1800,
    "1h": 3600,
    "4h": 14400,
    "1d": 86400,
    "1w": 604800,
}


def _intrabar_load_end(
    end: str,
    base_frame: pd.DataFrame,
    base_timeframe: str,
) -> str:
    """End bound for the intrabar load.

    A datetime ``end`` is an exact base-bar bound: the last base bar that
    OPENS at/before it still owns its whole span, so the intrabar frame must
    run to that bar's close (next open minus 1µs) rather than stopping at the
    bound itself. A date-only ``end`` already resolves to end-of-day in
    ``parse_date_bound`` and needs no extension.
    """
    if not ohlcv_store.bound_has_time(end):
        return end
    bar_seconds = _BASE_BAR_SECONDS.get(str(base_timeframe).lower())
    if bar_seconds is None:
        # Skipping the extension would load the intrabar frame only up to the
        # bound and drop the sub-bars of the last base bar — a silently
        # different result for the same window. Every executable timeframe
        # with a finer intrabar frame is in the table (pinned by a test), so
        # reaching this is a vocabulary change that forgot the table.
        raise ValueError(
            f"no bar length is known for base timeframe {base_timeframe!r}; "
            "cannot extend a datetime end bound over the last base bar's "
            "intrabar span. Add it to _BASE_BAR_SECONDS."
        )
    if base_frame.empty or "timestamp" not in base_frame:
        return end
    last_open = pd.to_datetime(base_frame["timestamp"], utc=True).max()
    if pd.isna(last_open):
        return end
    intrabar_end = (
        last_open
        + pd.Timedelta(seconds=bar_seconds)
        - pd.Timedelta(microseconds=1)
    )
    return intrabar_end.isoformat()


def _load_intrabar_data(
    data_root: Path,
    symbol: str,
    base_timeframe: str,
    modeling_resolution: str,
    start: str,
    end: str,
    *,
    data_source: str = "",
    base_frame: pd.DataFrame | None = None,
) -> pd.DataFrame | None:
    # Conformance (Cleanup 16-A, F8): resolve the spelling through the shared
    # resolver so native and vectorbt always agree on which intrabar frame a
    # configuration requests ("1-lower" → next-lower granularity, "m1" → "1m",
    # unknown spellings → no intrabar walk).
    selected = contract.resolve_intrabar_timeframe(base_timeframe, modeling_resolution)
    if not selected:
        return None
    intrabar_end = (
        _intrabar_load_end(end, base_frame, base_timeframe)
        if base_frame is not None
        else end
    )
    return load_ohlcv(
        data_root, symbol, selected, start, intrabar_end, data_source=data_source
    )


class NativeAdapter(EngineAdapter):
    #: #431: ``TradeEngine`` resolves and enforces ``config.rules``.
    supports_rules: bool = True
    #: The ``BacktestRuleSet`` fields ``TradeEngine`` implements; a
    #: configured sibling rule fails in ``build_backtest_config`` until an
    #: engine actually applies it.
    supported_rule_names: frozenset[str] = frozenset(
        {"broker_volume", "loss_breaker"}
    )

    @property
    def name(self) -> str:
        return "native"

    def validate_config(self, config: BacktestConfig) -> list[str]:
        errors = super().validate_config(config)
        errors.extend(native_parameter_errors(config.parameters))
        # Same refusal ``run()`` raises, at the seam ``run_job`` validates
        # on: a validate-only caller must not get a ruled multi-symbol
        # config that ``run()`` would refuse after work has been done.
        if _loss_breaker_needs_single_symbol(config):
            errors.append(contract.LOSS_BREAKER_SINGLE_SYMBOL_MESSAGE)
        return errors

    def run(
        self,
        config: BacktestConfig,
        strategy_path: str,
        progress_callback: ProgressCallback | None = None,
    ) -> BacktestResult:
        if _loss_breaker_needs_single_symbol(config):
            raise ValueError(contract.LOSS_BREAKER_SINGLE_SYMBOL_MESSAGE)
        rules_config = getattr(config, "rules", None)
        require_generated_strategy_approval(strategy_path)
        signal_key_errors = native_unsupported_signal_key_errors(strategy_path)
        if signal_key_errors:
            raise ValueError("; ".join(signal_key_errors))

        def emit_progress(percent: float, message: str) -> None:
            if progress_callback is None:
                return
            bounded = max(0.0, min(100.0, float(percent)))
            progress_callback(round(bounded, 2), message)

        emit_progress(5.0, "Loading market data...")
        strategy_module = load_strategy_module(strategy_path)
        if not hasattr(strategy_module, "generate_signals"):
            raise ValueError(f"Strategy {strategy_path} must define generate_signals")

        data_root = Path(config.data_dir) if config.data_dir else DATA_DIR
        resolved_parameters = resolve_strategy_parameters(strategy_path, config.parameters)
        effective_parameters = dict(resolved_parameters)
        if NATIVE_TRAILING_SL_PARAM not in effective_parameters:
            signature_default = _signature_parameter_default(
                strategy_module.generate_signals, NATIVE_TRAILING_SL_PARAM
            )
            if signature_default is not None:
                effective_parameters[NATIVE_TRAILING_SL_PARAM] = signature_default
        parameter_errors = native_parameter_errors(effective_parameters)
        if parameter_errors:
            raise ValueError("; ".join(parameter_errors))

        all_trades = []
        all_drawings: list[dict[str, Any]] = []
        used_timeframes = [config.timeframe]
        symbols_total = max(len(config.symbols), 1)
        total_loaded_bars = 0
        symbol_closes: dict[str, pd.Series] = {}
        # #130: the slippage model each symbol's engine resolved — recorded
        # in run metadata regardless of which model won.
        slippage_models: dict[str, dict[str, Any]] = {}
        # #528: per-symbol pending-entry lifecycle counters, summed across
        # symbols so ``result.stats`` carries them to the CLI/persisted JSON
        # exactly like the per-engine ``TradeEngine`` result does.
        pending_entry_orders = dict.fromkeys(
            contract.PENDING_ENTRY_STAT_KEYS, 0
        )
        pending_entry_fill_bar_fallback = 0
        # #431: broker_volume refusals and loss_breaker counters, summed
        # across symbols like the pending-entry counters so multi-symbol
        # runs report the totals. (``loss_breaker`` is refused above on
        # multi-symbol runs today — the sum stays correct for the
        # single-symbol case and for the account-level follow-up.)
        broker_volume_refusals = 0
        loss_breaker_trips = 0
        loss_breaker_refused_entries = 0
        # The engine publishes a rule's counter/provenance only under a
        # configured rule — remember which rules are configured so a
        # symbol whose result lacks them fails loudly below instead of
        # silently reporting a ruled run as rule-clean.
        configured_rule_names = (
            {
                name
                for name in type(rules_config).model_fields
                if getattr(rules_config, name) is not None
            }
            if rules_config is not None
            else set()
        )
        # #431/S-6: each engine publishes its resolved rule grids under
        # ``meta.data["rules"][<rule>][symbol]``; merge them here so the
        # adapter result carries every symbol's grid and provenance.
        merged_rules: dict[str, dict[str, Any]] = {}

        for symbol_index, symbol in enumerate(config.symbols):
            # warmup_start extends the
            # loaded window backwards for indicator warmup; the engine gates
            # trading to start_date..end_date.
            warmup_raw = str(getattr(config, "warmup_start", "") or "").strip()
            load_start = warmup_raw or config.start_date
            data = load_ohlcv(
                data_root, symbol, config.timeframe, load_start, config.end_date,
                data_source=config.data_source or "",
            )
            if data is None or data.empty:
                raise RuntimeError(
                    f"No OHLCV data for {symbol}/{config.timeframe} in "
                    f"{config.start_date}..{config.end_date} under {data_root}; "
                    "refusing to run a silent empty backtest"
                )
            total_loaded_bars += len(data)
            closes = closes_from_frame(data)
            if closes is not None:
                symbol_closes[symbol] = closes

            symbol_start = 10.0 + (80.0 * symbol_index / symbols_total)
            symbol_end = 10.0 + (80.0 * (symbol_index + 1) / symbols_total)
            emit_progress(
                symbol_start,
                f"Data loaded: {len(data)} bars"
                if symbols_total == 1
                else f"Data loaded: {symbol} ({len(data)} bars)",
            )

            intrabar = _load_intrabar_data(
                data_root,
                symbol,
                config.timeframe,
                config.modeling_resolution,
                load_start,
                config.end_date,
                data_source=config.data_source or "",
                base_frame=data,
            )
            if (
                intrabar is not None
                and not intrabar.empty
                and config.modeling_resolution not in used_timeframes
            ):
                used_timeframes.append(config.modeling_resolution)

            symbol_config = config.model_copy(
                update={"symbols": [symbol], "parameters": resolved_parameters}
            )
            # #130: classify the instrument from the manifest entry so the
            # slippage defaults apply per asset class; unclassifiable
            # datasets record "".
            entry = ohlcv_store.find_dataset(
                data_root, symbol, config.timeframe,
                data_source=config.data_source or "",
            )
            asset_class = entry.asset_class if entry is not None else ""
            engine = TradeEngine(
                symbol_config,
                symbol=symbol,
                intrabar_data=intrabar,
                progress_callback=progress_callback,
                progress_start=symbol_start,
                progress_end=symbol_end,
                asset_class=asset_class,
            )
            symbol_result = engine.run(data, strategy_module.generate_signals)
            for rule_name, per_symbol in (
                (symbol_result.meta.data.get("rules") or {}).items()
            ):
                merged_rules.setdefault(rule_name, {}).update(per_symbol)
            # #472: the fill basis is a property of the DATA, not the
            # slippage model — on a two-sided frame buys fill at the ask and
            # SHORT stops/TPs trigger on the ask whatever the resolved model
            # is, so "bid_ask" whenever the frame carries usable ask quote
            # columns (an ``ask_volume`` column or an all-NaN ask column
            # does not make the fills two-sided). The model only adds its
            # own cost on top (fixed bps) or stands down (bar spread: the
            # quoted spread is already inside the fill).
            has_two_sided = frame_has_ask_side(data)
            price_basis = "bid_ask" if has_two_sided else "single_price"
            slippage_models[symbol] = {
                **engine.slippage_model.describe(),
                "price_basis": price_basis,
            }

            symbol_stats = symbol_result.stats or {}
            symbol_meta = getattr(symbol_result, "meta", None)
            symbol_rules = (
                (getattr(symbol_meta, "data", None) or {}).get("rules") or {}
            )
            missing_rules = configured_rule_names - set(symbol_rules)
            if missing_rules:
                raise RuntimeError(
                    f"rules {sorted(missing_rules)} are configured but "
                    f"{symbol}'s engine result did not publish them under "
                    'meta.data["rules"] — refusing to report a ruled run '
                    "as rule-clean"
                )
            # Per-rule table, not per-rule ``if`` blocks: a rule added to
            # ``supported_rule_names`` must also list its stats keys here,
            # so a rule that publishes nothing (or only meta) fails loudly
            # instead of passing the declared-support gate silently. The
            # table is INDEXED, not ``.get``: an unlisted rule raises here
            # rather than yielding no keys and publishing a silent 0.
            for rule_name in sorted(configured_rule_names):
                for key in contract.RULE_STAT_KEYS[rule_name]:
                    if key not in symbol_stats:
                        raise RuntimeError(
                            f"rules.{rule_name} is configured but "
                            f"{symbol}'s engine result lacks {key} — "
                            "refusing to report a ruled run as rule-clean"
                        )
            symbol_pending = (
                symbol_stats.get(contract.PENDING_ENTRY_ORDERS_KEY) or {}
            )
            unexpected = set(symbol_pending) - set(pending_entry_orders)
            if unexpected:
                # A lifecycle outcome the summed key set does not know
                # (e.g. a future "replaced") must not vanish silently —
                # single-engine runs would report it, multi-symbol runs
                # would drop it.
                logger.warning(
                    "pending_entry_orders: dropping unlisted stat keys %s "
                    "for %s (add them to contract.PENDING_ENTRY_STAT_KEYS)",
                    sorted(unexpected),
                    symbol,
                )
            for key in pending_entry_orders:
                raw = symbol_pending.get(key, 0)
                try:
                    pending_entry_orders[key] += int(raw or 0)
                except (TypeError, ValueError, OverflowError):
                    # A non-numeric stat (NaN, mapping, …) must not crash
                    # the multi-symbol run — count it as 0 and say so.
                    logger.warning(
                        "pending_entry_orders: dropping non-numeric stat "
                        "%s=%r for %s",
                        key,
                        raw,
                        symbol,
                    )
            raw_fallback = symbol_stats.get(
                contract.PENDING_ENTRY_FILL_BAR_FALLBACK_KEY, 0
            )
            try:
                pending_entry_fill_bar_fallback += int(raw_fallback or 0)
            except (TypeError, ValueError, OverflowError):
                logger.warning(
                    "pending_entry_fill_bar_fallback: dropping "
                    "non-numeric stat %r for %s",
                    raw_fallback,
                    symbol,
                )
            raw_refusals = symbol_stats.get(
                contract.BROKER_VOLUME_REFUSALS_KEY, 0
            )
            if not isinstance(raw_refusals, int):
                raise RuntimeError(
                    f"{symbol}'s {contract.BROKER_VOLUME_REFUSALS_KEY} "
                    f"stat is {raw_refusals!r}, not an int — refusing to "
                    "sum a corrupted refusal count as zero"
                )
            broker_volume_refusals += raw_refusals
            for key in (
                contract.LOSS_BREAKER_TRIPS_KEY,
                contract.LOSS_BREAKER_REFUSED_ENTRIES_KEY,
            ):
                raw = symbol_stats.get(key, 0)
                if not isinstance(raw, int):
                    raise RuntimeError(
                        f"{symbol}'s {key} stat is {raw!r}, not an int — "
                        "refusing to sum a corrupted loss-breaker count "
                        "as zero"
                    )
                if key == contract.LOSS_BREAKER_TRIPS_KEY:
                    loss_breaker_trips += raw
                else:
                    loss_breaker_refused_entries += raw

            all_trades.extend(symbol_result.trades)
            # Normalize exactly as the vectorbt adapter does. The native engine
            # stores the strategy's drawings verbatim, so a strategy that puts a
            # pandas Timestamp in `time` (the obvious thing to write) produced a
            # payload that raised "Object of type Timestamp is not JSON
            # serializable" the moment the result was persisted.
            all_drawings.extend(
                _normalize_drawings(symbol_result.drawings, symbol=symbol)
            )

        all_trades.sort(key=lambda trade: (trade.entry_time, trade.id))
        for index, trade in enumerate(all_trades, start=1):
            trade.id = index

        # A-M4 (D5): multi-symbol runs replay all trades onto ONE running
        # portfolio equity (shared sizing basis, summed exposure) via the
        # same helper the vectorbt adapter uses. Per-symbol engines still
        # generate signals independently and size from full capital in pass
        # 1; the replay re-scales quantities chronologically from shared
        # equity (position size is linear in equity). Single-symbol runs keep
        # the legacy path bit-identical (no replay).
        # Reporting equity is MARK-TO-MARKET (portfolio, one observation per
        # bar): drawdown / Sharpe / volatility must see the paper drawdown of
        # open positions. Sizing is unaffected - it stays on realized cash
        # (``TradeEngine._sizing_equity``). Per-symbol engines each compound
        # sizing from full capital, so the portfolio curve is rebuilt once from
        # the (shared-equity-replayed) trades rather than summing per-symbol
        # equities, which would multiply capital by the symbol count.
        curve_start = (
            f"{config.start_date}T00:00:00+00:00"
            if not ohlcv_store.bound_has_time(config.start_date)
            else config.start_date
        )
        shared_summary: dict[str, Any] = {}
        if len(config.symbols) > 1 and all_trades:
            from runner.engines._shared import replay_shared_equity

            all_trades, _, shared_summary = replay_shared_equity(
                all_trades,
                config.initial_capital,
                start_time=curve_start,
            )
            all_trades.sort(key=lambda trade: (trade.entry_time, trade.id))
            for index, trade in enumerate(all_trades, start=1):
                trade.id = index
        equity_curve, unmarked_symbols = build_mark_to_market_curve(
            all_trades,
            symbol_closes,
            config.initial_capital,
            start_time=curve_start,
        )
        emit_progress(90.0, "Calculating statistics...")

        now = datetime.now(timezone.utc)
        duration_days = 0
        try:
            # start_date/end_date may carry a time of day (job-spec
            # sub-day ranges, #556): measure the elapsed span, not a
            # date subtraction that cannot parse them.
            duration_days = int(
                (
                    pd.to_datetime(config.end_date, utc=True)
                    - pd.to_datetime(config.start_date, utc=True)
                ).days
            )
        except Exception:  # except-kind: best-effort - bad dates yield duration_days=0
            duration_days = 0

        strategy_name = config.strategy_name
        if hasattr(strategy_module, "STRATEGY_META") and isinstance(
            strategy_module.STRATEGY_META, dict
        ):
            strategy_name = strategy_module.STRATEGY_META.get("name", strategy_name)

        meta = BacktestMeta(
            id=f"native-{config.strategy_name}-{now.strftime('%Y%m%d-%H%M%S')}",
            created_at=now.isoformat(),
            engine="native",
            strategies=[strategy_name],
            backtest_start=config.start_date,
            backtest_end=config.end_date,
            duration_days=duration_days,
            total_bars=total_loaded_bars,
            data={
                "timeframes": used_timeframes,
                "symbols": config.symbols,
                "universe": "",
                "source": "ohlcv",
                # A-M4 (D5): shared-equity replay summary for multi-symbol
                # runs (empty for single-symbol legacy path).
                "shared_equity": shared_summary,
                **describe_basis(unmarked_symbols),
                # #130: mandatory slippage-model record — which model each
                # symbol's fills were priced with (or the explicit "none"
                # parity opt-out / unclassified outcome).
                "slippage": {"models": slippage_models},
            },
            initial_capital=config.initial_capital,
            risk_per_trade_pct=config.risk_per_trade_pct,
            max_position_exposure_pct=config.max_position_exposure_pct,
            max_leverage=config.max_leverage,
            modeling_resolution=config.modeling_resolution,
            signal_exit_fill=config.signal_exit_fill,
            allow_fallback_stop=config.allow_fallback_stop,
            reject_missing_stop=config.reject_missing_stop,
            require_explicit_column_roles=config.require_explicit_column_roles,
            parameters=resolved_parameters,
        )
        # Published only when a rule is configured — same condition the
        # per-symbol engines use — so rule-free runs keep byte-identical
        # meta (golden fixtures pin that).
        if merged_rules:
            meta.data["rules"] = merged_rules
        # The CONFIGURED rule set verbatim (each engine publishes it too;
        # the adapter result's meta is rebuilt here, so it is set from the
        # run config). ``rules`` above holds resolved per-symbol grids
        # with provenance keys the rule models forbid — consumers that
        # rebuild a run (the optimizer's trials) need THIS block to
        # round-trip through ``BacktestRuleSet``.
        if rules_config is not None:
            configured_rules = rules_config.model_dump(exclude_none=True)
            if configured_rules:
                meta.data["rules_config"] = configured_rules

        result = BacktestResult(
            meta=meta,
            trades=all_trades,
            equity_curve=equity_curve,
            drawings=all_drawings,
        )
        # #528: the contract publishes pending-entry lifecycle counts on
        # ``result.stats`` — the per-symbol engines compute them, the
        # adapter sums them here so grid/matrix/optimizer/CLI consumers see
        # the same keys a direct ``TradeEngine`` run reports.
        result.stats[contract.PENDING_ENTRY_ORDERS_KEY] = pending_entry_orders
        result.stats[contract.PENDING_ENTRY_FILL_BAR_FALLBACK_KEY] = (
            pending_entry_fill_bar_fallback
        )
        # Published only when the rule is configured — same condition the
        # per-symbol engines use — so rule-free runs keep byte-identical
        # stats (golden fixtures pin that).
        if "broker_volume" in configured_rule_names:
            result.stats[contract.BROKER_VOLUME_REFUSALS_KEY] = (
                broker_volume_refusals
            )
            # The shared-equity replay can drop a ruled trade whose
            # re-scaled volume falls below the broker minimum — publish
            # the count on stats too, or a truncated multi-symbol run
            # reads as a thin one in stats.json.
            if len(config.symbols) > 1:
                result.stats[contract.BROKER_VOLUME_DROPPED_KEY] = int(
                    shared_summary.get("broker_volume_dropped", 0)
                )
        # Same publish-only-when-configured contract: multi-symbol runs
        # report the summed trips/refusals across every symbol's engine.
        if "loss_breaker" in configured_rule_names:
            result.stats[contract.LOSS_BREAKER_TRIPS_KEY] = loss_breaker_trips
            result.stats[contract.LOSS_BREAKER_REFUSED_ENTRIES_KEY] = (
                loss_breaker_refused_entries
            )
        return result
