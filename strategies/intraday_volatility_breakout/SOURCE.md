# Strategy source

## Origin

- URL(s): `https://discord.com/channels/1230977283888648315/1506277517147897998/1506277517147897998` (from the EA's `#property link`)
- Author: `RobustifyTrading` (MQL5 copyright header)
- Date taken: `2026-06-24`

## Licence / redistribution status

- Status: `restricted`
- Notes: The EA header says `Copyright 2025, RobustifyTrading` and `All rights reserved`, hence `restricted`. No licence file was found in the repository. The linked Discord channel needs a login and was not checked, so any terms posted there are unknown.

## Conversion notes

- Converted from `mt5/IntradayVolatilityBreakout.mq5` to `intraday_volatility_breakout.py`.
- MT5 tester HTML report audits live in `reference/`; the audit tooling lives in `scripts/intraday_volatility_breakout_audit/`.
- Provenance of `reference/`: the `{EURUSD_H1,NAS100_M15,SP500_M1}.htm` files are DERIVED artifacts produced by `scripts/mt5_xlsx_report_to_html.py` from the original MT5 XLSX exports, which are archived unparsed under `reference/original_xlsx/` as primary evidence. They are not real MT5 HTML exports; a maintainer may replace them with genuine GUI exports.
- Conversion/parity details are documented in `README.md`, including MT5 SMA-ATR semantics, broker-clock day boundaries, D1 filler bars, and next-open exit fills.
