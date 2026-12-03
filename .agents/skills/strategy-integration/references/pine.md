# Pine scripts

Adds to the steps in `SKILL.md` when the source is a TradingView Pine script.

**Status:** Pine parity in CI is #543 and not running yet. Until it lands, follow [external-source.md](external-source.md) for the evidence (quoted rules, `assumed` choices, human review) and use this file for the Pine-specific semantics below.

The port is judged by **parity**, like an MT5 EA: CI runs the script in [PineTS](https://github.com/LuxAlgo/PineTS) and the native port on the same bars and posts the comparison on the PR (#543). Parity is informational; judge it with the procedure in [mt5.md](mt5.md#judging-the-parity-comment), starting at the first divergent bar.

## What the script needs

- **Source.** The `.pine` file goes into `strategies/<name>/pine/`. It must be a `strategy()` script; an `indicator()` with alert conditions has no trades to compare: add a minimal `strategy()` wrapper that enters and exits on those conditions and record that in `SOURCE.md`.
- **Inputs.** Every `input.*` becomes a `STRATEGY_META["parameters"]` entry with the same default.
- **`parity.yaml`** in `pine/`, same shape and run-selection rules as for MT5 (choose runs by edge-case risk, `reason` per run), with `script:` instead of `ea:` and no `model:`.

## Execution model

Read the `strategy()` header first; its settings change bar timing and each one goes into the README as a deviation or a matching choice:

- **Default:** orders placed on bar N fill at bar N+1's open, as in the native engine.
- `process_orders_on_close=true` fills at bar N's close; `calc_on_every_tick=true` and `calc_on_order_fills=true` re-run the script intrabar. Neither has an exact bar-level equivalent: port as the nearest native behaviour and record it.
- `strategy.entry(..., stop=, limit=)` rests a pending order: map to `entry_order_type`/`entry_price`. `strategy.exit(..., stop=, limit=, trail_*)` are protective exits.
- `pyramiding`, `default_qty_type`, `commission_*`, `slippage` map to the platform's sizing and cost settings or are recorded as deviations.
- `request.security` higher-timeframe values repaint with `lookahead_on` or without a `[1]` offset: the port uses the last closed higher-timeframe bar; a repainting source is a deviation.

## Prices and indicators

- **No bid/ask in Pine.** In a Pine parity run the native side uses a one-sided frame (ask = bid), so spread is not a deviation class. The production port still trades bid/ask like every strategy.
- Use the Pine parity presets in `shared/indicators/presets.py` (`atr_pine_ta`, `ema_pine_ta`, `dema_pine_ta`, `supertrend_pine_ta`, …): `ta.*` seeds and warm-up differ from textbook formulas.

## Extra deviation class

The reference is PineTS, not TradingView. PineTS's own docs list strategy scripts that still diverge from TradingView and features not enforced (OCA groups). A divergence can therefore be **PineTS differs from TradingView**: accept it only with evidence (a TradingView export of the same window, a PineTS issue, or the doc line), never by assumption.

Check Pine semantics in Context7 (`/websites/tradingview_pine-script-reference`, `/websites/tradingview_pine-script-docs`).
