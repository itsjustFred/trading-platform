# MT5 trade export and parity comparison (#476)

The MT5 side of a parity run (#477) produces a machine-readable trade list —
independent of the tester report's language or format — and both sides
compute statistics with the same code, so a stats difference can only come
from the trades themselves.

## Pieces

| File | Role |
|---|---|
| `tools/mt5_ci/TradeExport.mqh` | MQL5 include: writes one CSV row per closed position at `OnDeinit`, plus optional `TE_Trace(name, value)` signal rows. |
| `tools/mt5_ci/inject_trade_export.py` | Adds the `#include` and the `OnDeinit` hook to a **copy** of an `.mq5`; never edits the strategy source. |
| `tools/mt5_ci/read_trade_export.py` | Reads the deals CSV into the normalised trade list (`trades.parquet` schema, #541). |
| `runner/trade_stats.py::compute_trade_list_stats` | The shared stats definition: trade metrics via `runner.stats.compute_stats`, curve metrics on a realized-exit equity curve rebuilt from the trade list — the same curve shape `validation/statistics/cross_platform.py::_realized_exit_sharpe_ratio` already uses for MT5 parity Sharpes. |
| `scripts/compare_trade_exports.py` | Matches two trade lists (direction + entry time within tolerance), reports deltas, unmatched trades, first divergence, and both stats tables as Markdown + JSON. |

## CSV formats

`<prefix>_trades.csv` (default prefix `te`, one row per closed position,
deals grouped by `DEAL_POSITION_ID`):

```
position_id,symbol,direction,volume,contract_size,open_time,open_price,
close_time,close_price,sl,tp,commission,swap,profit,magic,exit_count,
comment,reason
```

- `volume` stays in **MT5 lots**; `contract_size` is the position symbol's
  `SYMBOL_TRADE_CONTRACT_SIZE` resolved in the EA. The reader converts to
  the platform's unit `quantity` as `volume * contract_size` (FX: lots ×
  100 000 = base-currency units). `--contract-size` on
  `read_trade_export.py` / `compare_trade_exports.py` overrides the column
  for every row — the explicit input for a custom symbol whose spec value
  does not match the platform's unit convention. A missing or non-positive
  `contract_size` is refused, never defaulted.
- `close_price` is the **volume-weighted mean of the exit deals**
  (`Σ price·volume / Σ volume`), the same basis `runner.job` uses for
  `trades.parquet`'s `exit_price` — a partial-exit TP ladder does not show
  the last leg's price. `close_time` remains the last exit deal's time.

`<prefix>_trace.csv` (only when the EA calls `TE_Trace`):
`time,name,value` per call.

Files land in the tester agent's sandbox —
`<terminal>\Tester\Agent-<ip>-<port>\MQL5\Files\` under `/portable` — not the
terminal's own `MQL5\Files`. The workflow globs the agent directories.

**Custom-symbol margin mode.** Index/metal symbols are imported with
`calc_mode=cfdleverage` (`tools/mt5_ci/contract_specs.py::CALC_MODES`): plain
`SYMBOL_CALC_MODE_CFD` has no leverage term, so the tester `Leverage`
setting would be ignored and orders above deposit/contract-size notional
would be refused — see `ENUM_SYMBOL_CALC_MODE` in the MQL5 docs. A
`calc_mode` outside `CALC_MODES` is rejected by `ContractSpec` and by
`tools/mt5_ci/ImportCustomSymbol.mq5::CalcMode` instead of silently
falling back to forex.

**Timestamps are server time.** On the CI custom symbol built from UTC bars
that is UTC, which is what the reader assumes. For a broker-time symbol pass
`--server-offset +HH:MM` to `read_mt5_trade_export` / the compare script.

**PnL convention.** `pnl` is `DEAL_PROFIT` summed over the position's deals
(gross); `fees = -(commission + swap)`; `net_pnl = profit + commission +
swap`, matching `net_pnl == pnl - fees` on `shared.models.Trade`.

## Injection

`python tools/mt5_ci/inject_trade_export.py --input EA.mq5 --output-dir DIR`
writes `DIR/EA.mq5` (modified copy) and copies `TradeExport.mqh` next to it so
the quoted `#include "TradeExport.mqh"` resolves at compile time.

- `#include` is inserted after the last existing `#include` (or after the
  `#property` block when the EA has none); skipped when already present.
- `TE_OnDeinit();` is inserted as the first statement of an existing
  `OnDeinit` — inline right after the `{` when the body opens on the same
  line — or a minimal `OnDeinit` is appended when the EA has none.
  `OnTester` needs no hook: the tester calls it immediately before
  `OnDeinit`, so the export still runs last.
- Re-running the injector on its own output is idempotent.
- An `OnDeinit` signature whose body cannot be hooked (no reachable `{`,
  or a brace that belongs to other code) makes the injector exit non-zero
  with an error and write nothing — it never emits an uninstrumented EA
  with exit 0.

### Cases the injector cannot handle

- `OnDeinit` defined in an **included** file, not the `.mq5` itself — the
  injector sees only the top-level source and appends a second `OnDeinit`;
  the compile fails loudly on the duplicate.
- `OnDeinit` produced by a macro — only a literal `OnDeinit(` signature is
  recognised.
- A literal `OnDeinit` signature with no reachable body brace — the
  injector exits 2 (`InjectError`) instead of guessing.
- `//` inside a string literal — the comment stripper is line-based.

The compile step is the backstop for the include-file case: an `OnDeinit`
defined in an included `.mqh` produces a duplicate definition at compile
time, never silently produces an uninstrumented run.

## TradeExport.mqh limits

- **SL/TP are exported empty** — deal history does not record the position's
  stops; the `sl`/`tp` columns exist only to keep the schema stable.
- **Position averaging is lossy** — entry time/price come from the first
  entry deal, volume is summed; there is no per-leg detail.
- **Reversals** (`DEAL_ENTRY_INOUT`) count as both an exit and an entry on
  the same position id; net volume can misstate the round trip.
- Only `DEAL_TYPE_BUY`/`SELL` deals are aggregated; balance operations are
  ignored.
- `TE_Trace` stamps `TimeCurrent()`; callers should invoke it once per bar.
- The trades CSV is written once with `FILE_WRITE`, which recreates the
  file at zero size; the trace CSV is opened the same way on first use, so
  a reused tester agent never appends a new run's rows to a previous run's
  file. Both are flushed and closed in `TE_OnDeinit`.

## Comparison

```bash
python -m scripts.compare_trade_exports \
    --left out/native__EURUSD__H1__abcd1234/trades.parquet --left-label native \
    --right mt5/te_trades.csv --right-source mt5_csv --right-label mt5 \
    --symbol EURUSD --markdown-out parity.md --json-out parity.json
```

Matching is greedy nearest on (direction, entry time within
`--match-tolerance-seconds`, default 60). Matched pairs report entry/exit
time, price, quantity and PnL deltas; `--price-tolerance` /
`--pnl-tolerance` set the identity thresholds for "first divergence" (a
matched pair exceeding them, or any unmatched trade). Both default to `0.0`
— exact match — so real MT5-vs-platform runs should pass a small epsilon or
every matched pair reports a divergence. Source is auto-detected
from the suffix (`.parquet` → native trade list, `.csv` → MT5 export); a
PineTS reader (#543) plugs into the same `--source` seam.

## Relation to #541

`trades.parquet` / `stats.json` are produced by `runner.job` on
`t3/implement-b487-subagent-task` (PR #541, open). This change aligns with
that branch's `docs/backtest_job_spec.md` output contract; if #541's schema
moves before merge, `tools/mt5_ci/read_trade_export.py::TRADE_LIST_COLUMNS`
and `runner/trade_stats.py` move with it.
