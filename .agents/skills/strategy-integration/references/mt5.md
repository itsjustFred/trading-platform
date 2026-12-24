# MT5 sources

Adds to the steps in `SKILL.md` when the source is an MT5 Expert Advisor. The port is judged by **parity**: CI (`.github/workflows/parity.yml`) runs the EA in the MT5 Strategy Tester and the native port on the same data, then posts a comparison on the PR. It runs when the PR has the `strategy-integration` label and touches `strategies/*/mt5/**`. Parity is informational; the check goes red only when a run breaks, never because trades differ. You judge the differences. "Different OHLCV data" in the comment means the mirror was updated between the two jobs: re-run all jobs of the workflow, not only the failed ones.

## What the EA needs

- **Source.** The `.mq5` goes into `strategies/<name>/mt5/`. A compiled `.ex5` without source cannot run parity: treat the strategy as an external source and say so in `SOURCE.md`. An `.mq4` is ported to `.mq5` first; that port is itself a conversion and its choices go into `SOURCE.md`.
- **Inputs.** Every `input` becomes a `STRATEGY_META["parameters"]` entry with the same default. When the run uses non-default inputs, add a setfile (`<SYMBOL>_<TF>.set`) beside the `.mq5`. An input whose `enum` the EA declares itself also needs its names and codes in `scripts/mt5_parity.py::_SETFILE_ENUM_VALUES` and `scripts/mt5_parity.py::_SETFILE_ENUM_CODES`, and a `_normalize_<input name in lower case>()` in the strategy module that accepts the mapped values and the codes. An `ENUM_TIMEFRAMES` input needs neither, but `scripts/mt5_parity.py::_setfile_native_value` must translate it, which it does by input name (today only `Confirmation_Timeframe`). The check does not support other built-in enums (e.g. `ENUM_MA_METHOD`) yet: it fails on them until it is extended. `tests/test_mt5_parity_setfile_enums.py` checks this.
- **Signal trace (optional, recommended for anything with more than two indicators).** Add `TE_Trace("<name>", value)` calls for the values that drive decisions (indicator values, levels, filter states), once per bar. The workflow injects `tools/mt5_ci/TradeExport.mqh` and the `OnDeinit` hook into a copy (see `docs/mt5_trade_export.md` for the shapes it cannot handle); leave the EA's logic untouched. The trace lands in the run's artifacts (`te_trace.csv`); log the same values from the native port while debugging, so you can find the **first divergent bar** behind the first divergent trade the comment reports.

**Read the logic before you port it.** If the EA's entry conditions contradict each other (e.g. "close below the 20-bar low while SMA9 rises", which needs close above close[t−9] at the same time), it barely trades (that example is impossible on bid alone: a close below the prior 20-bar low is also below close[t−9]), and MT5's few trades are spread or session artifacts. Do not re-engineer the logic into a strategy that trades: stop and report it, because the port would no longer be this EA.

## parity.yaml

Lives at `strategies/<name>/mt5/parity.yaml`:

```yaml
version: 1
ea: IntradayVolatilityBreakout.mq5
setfile: EURUSD_H1.set          # optional
model: 1                        # 1 = "1 minute OHLC"
runs:
  - {symbol: EURUSD, tf: H1, from: 2023-01-01, to: 2024-12-31}
  - {symbol: NAS100, tf: M15, from: 2024-01-01, to: 2024-12-31}
reason: "EURUSD covers the 24h FX session and the 2023/2024 DST switches; NAS100 M15 covers session gaps, the 16:00 ET flatten and fast stop hits."
```

Choose runs by **edge-case risk**, not by where the strategy looks good. Cover what the EA's logic is most likely to get wrong in the port:

- every timeframe and higher-timeframe read the EA uses (`iATR(_Symbol, PERIOD_D1, …)` needs a run long enough for D1 warm-up);
- both DST switches (late March, late October, and the US dates two to three weeks apart) when the EA uses clock times;
- weekend and holiday gaps for anything with stops, sessions or day rolls;
- both directions, and the reverse/fade mode if the EA has one;
- an instrument from each asset class the strategy targets.

Keep it small: two to four runs, each at most about two years on H1 and a few months on M1–M15 (the MT5 tester job has a 120-minute timeout, `.github/workflows/backtest-mt5.yml`). More data finds the same bugs more slowly. `reason` says which edge case each run covers.

Each run also needs **enough trades to compare**: aim for 20 or more per run. Below 10 across both sides the parity comment warns "too few to say much" (`scripts/parity_compare.py::_LOW_TRADE_WARNING`), and a run with 0–3 trades cannot tell a faithful port from a dead one. Before you push, check the file with `python -m scripts.mt5_parity plan --parity strategies/<name>/mt5/parity.yaml` (it validates the YAML and prints the runs CI will start), then run the port natively on each window the way `.github/workflows/backtest-platform.yml` does and count its trades:

```bash
rm -rf /tmp/<name>-specs /tmp/<name>-jobs   # stale run_*.yaml from an earlier window would run too
sha=$(python -m runner.job manifest-sha --source dukascopy --data-dir <ohlcv data root>)
python -m scripts.mt5_parity write-platform-specs --parity strategies/<name>/mt5/parity.yaml \
    --manifest-sha "$sha" --source dukascopy --out-dir /tmp/<name>-specs
python -m runner.job run --data-dir <ohlcv data root> --out /tmp/<name>-jobs \
    $(for f in /tmp/<name>-specs/run_*.yaml; do printf -- '--spec %s ' "$f"; done)
```

A strategy that trades rarely needs a longer window or a busier instrument or timeframe.

**Warm-up.** The platform runs the strategy over `warmup_days` (default 30) before `from`; keep that default. A port with its own position state (one position at a time, a simulated pending fill) opens nothing on bars before `shared/trading_start.py::first_entry_bar`, or a phantom warm-up position blocks the first real entry (contract §2 "Trading start"). Indicators still use the warm-up bars. Pin it with a unit test that has a signal before the start, and check that each run's first trade matches: the tester can act on the last warm-up bar at its first tick, the native engine cannot.

## Tester quirks ("1 minute OHLC", `model: 1`)

The MT5 tester builds a custom symbol from our Dukascopy M1 bid bars plus a per-bar spread (`MqlRates.spread` from ask − bid). So:

- **Tick synthesis.** Each M1 bar becomes a few synthetic ticks: open, then the high and low in the order MT5 derives from the bar's shape, then close. A stop and a target touched in the same M1 bar resolve in that order, which can differ from the native engine's same-bar priority (contract §3). Check the tester docs (Context7 `/websites/mql5docs_onrender`, "tick generation") before calling a same-bar difference a bug.
- **Spread is per bar,** not per tick. Ask = bid + that bar's spread. Entries near a spread spike can differ by the spread change inside the bar.
- **Gaps.** The tester fills a stop that gaps at the next synthetic tick, i.e. the bar's open; the native engine does the same (gap rule, contract §1). A gap fill at the level on one side and at the open on the other is a port bug.
- **Missing bars.** Where Dukascopy has no M1 bar the custom symbol has none either; the EA's `iTime`/`iBarShift` arithmetic can then skip a bar the port does not, or vice versa. D1 bars are built on the custom symbol's clock (UTC), not a broker's GMT+2/+3 clock: an EA relying on broker-day D1 bars changes behaviour, and the README records the mapping.
- **Indicator shift.** `iATR(…, 1)`, `CopyBuffer(…, 1, …)` read the last *closed* bar; index 0 is the forming bar. Array direction depends on `ArraySetAsSeries`. Get this right first: it causes most one-bar offsets.
- **Indicator history.** An MT5 indicator has no value until it has its full period of bars: `iMA(…, 200, …)` returns nothing for the first 200 bars, so `CopyBuffer` fails and a typical EA returns early and does not trade. Presets that seed from bar 0 (e.g. `ema_first_seed`) emit values from the start, so gate the port's entries on the same history (`i >= period - 1`) and pin the exact first eligible bar in a unit test. The first trade of each run is the check.
- **New-bar logic.** EAs usually act in `OnTick` behind a "new bar" check. The first tick of bar N+1 is where the EA acts on bar N's close, which is exactly the native next-open fill. An EA acting on every tick (`SYMBOL_LAST`, `SymbolInfoDouble(SYMBOL_BID)`) inside a bar has no exact bar-level equivalent; port it as a pending order (stop/limit at the level) and record the deviation.
- **Known harness gaps** (accept with the issue number until fixed): native percent-risk sizes are not floored to the volume step, so matched trades differ by under one lot step and balance-based sizing compounds it into the P&L (#746).
- **Broker constraints.** `SYMBOL_TRADE_STOPS_LEVEL`, volume steps and `NormalizeDouble` rounding come from the custom symbol's spec, which CI sets; differences in the last digit of a price are not deviations.

## Judging the parity comment

The comment shows matched trade pairs with time and price deltas, unmatched trades on each side, the first divergent trade, and both stats tables computed by the same code.

1. **Check the trade counts first.** If the comment warns "too few to say much" for a run, that run gives no verdict yet: widen its window up to the limits above (or move it to a busier instrument or timeframe), say why in `reason`, push, and judge the new comment. Only if the widest allowed window still has too few trades, keep it and say in the PR that this path is covered by unit tests only.
2. Start at the **first divergent bar** (or trade). Everything after it can be a consequence; never explain a later difference before the first one is understood.
3. Classify it: a **port bug** (fix the port, push, let parity run again), a **documented engine difference** (same-bar priority, spread granularity, tick synthesis: accept with a reason), or a **data difference** (missing bar, D1 clock: accept with a reason or change the run window).
4. Repeat from the next divergence until the remaining ones are all accepted.
5. Record each accepted deviation in the PR: trade or bar, size of the difference, class, reason. "Small" is not a reason; "same-bar SL/TP on 2024-03-12 14:31, tester tick order hit TP first, contract §3" is.

Done when every run has enough trades to judge (or the PR says why it cannot), the trade counts match or every unmatched trade is explained, and no divergence class is left unexplained.

## Debug loop

When the first divergence is a port bug and the cause is not obvious:

1. Take the bar's timestamp and both sides' trace values (`TE_Trace` on MT5, the port's debug output natively).
2. Find the first traced value that differs. Its inputs are the next suspects: compare those bars' OHLC and spread between the custom symbol and the store.
3. Fix the smallest thing that explains it, add a unit test for that exact case (synthetic bars reproducing it), push, and read the new comment from the top.
