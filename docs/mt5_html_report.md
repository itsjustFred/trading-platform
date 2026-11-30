# MT5 Strategy Tester HTML report — structure & mapping

**Format:** `.htm` / `.html` — the only MT5 report format the importer reads.
Headless `terminal64.exe /config` runs can only produce HTML (`Report=x.xlsx`
becomes `x.xlsx.htm`); XLSX export is GUI-only, so HTML is the single format
for both the GUI and CI-produced reports.

**Encoding:** UTF-16LE with BOM (what MT5 writes) or UTF-8; both are decoded
BOM-aware by `validation/importers/mt5_html.py`.

**Language:** German or English — every label the importer needs exists in
both locales (see tables below).

**Importer:** `validation/importers/mt5_html.py` (`MT5HTMLImporter`).

---

## Report layout

A report is one or more HTML `<table>` elements:

1. **Meta block** — label/value rows (`<td>Label:</td><td>value</td>`):

   | German | English | Maps to |
   |--------|---------|---------|
   | `Expertenprogramm:` | `Expert:` | `strategy_name` |
   | `Symbol:` | `Symbol:` | `symbol` |
   | `Periode:` | `Period:` | `timeframe` (text before `(`) |
   | `Ersteinlage:` | `Initial Deposit:` | `initial_capital` |
   | `Hebel:` | `Leverage:` | `leverage` |

   `key=value` cells anywhere in the report feed `settings`.

2. **Summary/stats block** — label/value pairs scanned across all tables
   (`Nettogewinn gesamt:`/`Total Net Profit:`, `Profitfaktor:`/`Profit
   Factor:`, `Gewonnene Trades ...`/`Won Trades ...`, drawdown rows, ...).
   See `_STAT_LABEL_MAP` in the importer for the full list.

3. **Orders table** — header carries `Auftrag`/`Order` plus `S / L`/`T / P`.
   Used only for the per-order stop-loss/take-profit map, joined to deals via
   the `Auftrag`/`Order` column.

4. **Deals table** (titled `Trades`/`Deals`) — header carries `Zeit`/`Time`,
   `Richtung`/`Direction`, `Preis`/`Price` and **no** `S / L`:

   | Column (DE / EN) | Use |
   |------------------|-----|
   | `Zeit` / `Time` | fill timestamp (naive → `source_timezone` or `broker_clock`) |
   | `Trade` / `Deal` | position/deal id (required; the order ticket `Auftrag`/`Order` is not a position id) |
   | `Symbol` | position scope |
   | `Typ` / `Type` | `buy`/`sell` → direction; `balance` rows are skipped |
   | `Richtung` / `Direction` | `in`/`out` |
   | `Volumen` / `Volume` | fill quantity |
   | `Preis` / `Price` | fill price |
   | `Auftrag` / `Order` | order id → SL/TP map |
   | `Kommission` / `Commission`, `Swap` | costs, summed over all fills of a position |
   | `Gewinn` / `Profit` | per-fill PnL |
   | `Kommentar` / `Comment` | exit reason hint (`sl ...`, `tp ...`) |

---

## Import rules

- **Positions, not row pairs.** Fills are grouped by the deal-id column when
  ids are shared across a position's rows; otherwise the report's deal
  sequence reconstructs positions (FIFO per symbol+entry-side scope). Split
  entries/exits become one `Trade` with aggregated quantity, one `TradeExit`
  per out-fill, `pnl` = Σ exit PnL. The entry price is the volume-weighted
  average across entry fills. Residual/open/orphan positions are
  evidence in `raw_metadata["position_fills"]`, not silently dropped.
- **Direction** comes from `Typ` (`buy`→LONG, `sell`→SHORT) combined with
  `Richtung` (`in`/`out`); a missing `Typ` column or an unrecognised entry
  type fails the import.
- **Fees:** MT5 signs costs negative, so `fees = -(commission + swap)` —
  positive means cost. Raw signed values stay in `Trade.meta`. `fees` is
  `None` only when the report has no fee columns at all; present columns
  that net to zero yield `0.0` (the retired XLSX importer collapsed exact
  zero to `None`).
- **Numbers:** German reports use `1.234,56` formatting; the report locale is
  detected table-wide (`detect_decimal_comma_evidence`) before parsing
  SL/TP cells.
- **Timestamps:** naive report times are resolved via `--source-timezone`
  (IANA) or `--broker-clock` (named broker server clock, e.g.
  `dukascopy_mt5_forex`). With neither given the importer warns and reads
  the wall time as UTC — correct only for reports whose server clock is
  UTC; always pass a clock for real broker exports.
- **Refusals:** the CLI rejects non-HTML input (including `.xlsx`/`.xls`)
  with a clear error — export the report as HTML from the Strategy Tester.
  `MT5HTMLImporter.load` itself assumes HTML input and fails on anything
  else.

## Fixtures

- `tests/fixtures/validation/mt5_html/sample_report.html` — German report.
- `tests/fixtures/validation/mt5_html/sample_report_en_utf16.htm` — English,
  UTF-16.
- `tests/fixtures/validation/mt5_html/ci_report_build6361_utf16.htm` — real
  headless-CI artifact (custom symbol, no account data).
- `tests/fixtures/validation/mt5_html/{split_fills,german_sltp,hedged_partial_open,position_id_shared,bad_typ,missing_typ}.html` — edge cases.
- `strategies/intraday_volatility_breakout/reference/{EURUSD_H1,NAS100_M15,SP500_M1}.htm` — parity baselines.
