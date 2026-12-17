# Strategy source

## Origin

- URL(s): none — local EA file supplied for the strategy-integration pipeline test
- Author: `unknown` (MQL5 header says `Copyright 2025`, no author link)
- Date taken: `2026-12-17`

## Licence / redistribution status

- Status: `unknown`
- Notes: The EA carries only `#property copyright "Copyright 2025"` and no licence text or redistribution terms. No origin URL was provided, so no licence evidence exists either way.

## Conversion notes

- Converted from `mt5/Price_Channel_Strategy_Bidirectional.mq5` to `price_channel_bidirectional.py`.
- The EA is per-tick (`OnTick`); the port is bar-based and rests pending limit orders / level exits — the mapping and every approximation is documented in `README.md` ("Bekannte Abweichungen").
- No `.set` file: the EA defaults equal the `STRATEGY_META.parameters` defaults, so the parity runs exercise default inputs on both sides.
