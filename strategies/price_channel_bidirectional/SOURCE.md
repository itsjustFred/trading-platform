# Strategy source

## Origin

- URL(s): none — the EA was supplied as a local file (`/tmp/work-2026-12-17/ea/Price_Channel_Strategy_Bidirectional.mq5`, archived verbatim apart from the parity trace hooks at `mt5/Price_Channel_Strategy_Bidirectional.mq5`). Its `#property` block carries no `link`.
- Author: unknown — the header only says `Copyright 2025`.
- Date taken: `2026-12-17`

## Licence / redistribution status

- Status: `unknown`
- Notes: The EA header states `Copyright 2025` with no licence grant and no author name, so redistribution terms are unknown. No licence file accompanied the source. The `.mq5` is kept in-repo because parity needs the EA itself; a maintainer should confirm the terms before any wider distribution.

## Conversion notes

- Converted from `mt5/Price_Channel_Strategy_Bidirectional.mq5` to `price_channel_bidirectional.py` (native engine).
- Parity runs the EA on the CI custom symbol via `mt5/parity.yaml`; the workflow injects `tools/mt5_ci/TradeExport.mqh` into a copy of the EA, so the EA source itself carries `TE_Trace(...)` calls (channel bounds, prev close, bid/ask, EMA, SMA, D1 ATR) and does **not** compile without that injection — a standalone MetaEditor compile of the file as committed fails on the undefined `TE_Trace`. The injected copy compiles and exports the trade list plus `te_trace.csv`.
- Every MQL5 `input` is a `STRATEGY_META["parameters"]` entry with the same default; `fixed_risk_amount` is a platform-side sizing bridge, not an EA input (see README).
- Deviations between port and source are listed in `README.md` — the source's code already describes the strategy, the README carries what it cannot.