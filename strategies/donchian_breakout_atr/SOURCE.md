# Strategy source

## Origin

- URL(s): `DonchianBreakoutATR.mq5` supplied directly with the port request (no public URL)
- Author: `Minh Hung Nguyen` (MQL5 copyright header)
- Date taken: `2026-12-20`

## Licence / redistribution status

- Status: `unknown`
- Notes: The EA header carries `#property copyright "Minh Hung Nguyen"` and no licence statement; no licence file or distribution terms were found. The `.mq5` is kept verbatim under `mt5/` as the parity oracle.

## Conversion notes

- Converted from `mt5/DonchianBreakoutATR.mq5` to `donchian_breakout_atr.py`; the `.mq5` is unchanged.
- Every EA `input` maps to a `STRATEGY_META["parameters"]` entry with the same default, except `InpRiskPct`: percent-of-equity sizing is engine configuration on this platform (`risk_per_trade_pct` on the job; `mt5/parity.yaml` declares `0.01` to mirror `InpRiskPct = 1.0`). See `README.md` for the full deviation list.
- Parity artifacts: `mt5/parity.yaml` (EURUSD H1 ~2y, XAUUSD H1 ~1.5y, model 1 "1 minute OHLC").
