---
name: strategy-integration
description: Brings a trading strategy into the platform as `strategies/<name>/`. Use when converting an MT5 EA or a Pine script, porting a strategy from a forum, video, Discord or paper, or judging the parity comment on a `strategy-integration` PR.
---

# Strategy integration

A strategy enters the platform as one folder, `strategies/<name>/`, with a native Python port, evidence that the port does what the source does, and a golden that freezes it. The **source** is the oracle: for an MT5 EA or a Pine script that is its code, and **parity** (both run on the same bars in CI) is the evidence; for anything else it is the quoted text, and the evidence is tests plus a human review. Every place the port departs from the source is a **deviation**, recorded with a reason.

## Steps

1. **Classify the source** and read the one reference that fits now; it adds steps on top of the ones below:
   - MT5 source (`.mq5`, or `.mq4` ported to `.mq5`) → [references/mt5.md](references/mt5.md)
   - Pine script → [references/pine.md](references/pine.md)
   - anything else (forum post, video, Discord, paper, a description) → [references/external-source.md](references/external-source.md)

2. **Create the folder.** Copy `strategies/_template/SOURCE.md` into `strategies/<name>/` (snake_case name) and fill every field: origin URL, author, date, licence status, conversion notes. Put the source artifacts beside the code: MT5 sources in `mt5/`, Pine in `pine/`, third-party fixtures and reports in `reference/`. Done when `SOURCE.md` has no `<placeholder>` left.

3. **List the deviations** in `strategies/<name>/README.md`, one line each: what the port does differently from the source and why (broker hours mapped to ET, a per-tick check ported as a pending order, a parameter conflict where the code wins). The source's code already describes the strategy; the README carries only what it cannot: deviations, plus the symbols and timeframes the strategy is meant for. External sources add the quoted rules and `assumed` choices (see their reference). Done when every difference between port and source is a line in the README.

4. **Convert.** Write `strategies/<name>/<name>.py` with a `STRATEGY_META` block (name, version, source_url, notes, parameters with the source's defaults, tags) following [Conversion rules](#conversion-rules). Indicator math the port needs and the presets lack goes into `shared/indicators/presets.py` (with a characterisation test in `tests/indicators/test_presets_characterisation.py`), never inline in the strategy: `tests/indicators/test_private_copy_guard.py::test_private_indicator_copies_match_roster` fails on a private copy (a `rolling(...)` channel, an inline EMA), and adding it to `_ALLOWED` is not the fix. A strategy that draws `signal_markers` is pinned in `tests/test_strategy_markers.py::_SIGNAL_EXPECTED`. Done when every input of the source is a parameter and every deviation in the README is visible in code.

5. **Test what parity and the golden cannot catch.** Write `tests/strategies/test_<name>.py` on small synthetic frames. The golden only says "something changed" and needs R2 data; parity only covers its windows. Unit tests cover the rest: each deviation in the README, each edge case outside the parity windows (DST switch, weekend gap, day roll), and, for external sources, each `assumed` choice. Later, each port bug found in parity gets a regression test reproducing that bar. Done when every README line has a test that fails if it is broken.

6. **Open the PR** with the `strategy-integration` label (base `main`, conventional title, no issue number in the title). On these PRs only SonarCloud and `code-review` findings count; mutation testing and pre-mortem are skipped. Done when the PR is open, labelled, `gh pr checks <N>` shows the required checks green (read them, never assume them), and `platform-pr-verify` has run.

7. **Judge parity or review.** MT5 (and Pine once #543 runs): the parity comment, see [references/mt5.md](references/mt5.md#judging-the-parity-comment) (Pine follows the same procedure). External sources: the human review of the quoted rules and `assumed` choices, see [references/external-source.md](references/external-source.md). Record every **accepted deviation** in the PR as one line: what differs, how much, why it is acceptable. Done when every deviation is fixed or accepted with a reason; an unexplained deviation is a bug.

8. **Add the golden** once parity is judged or the review passed. The generator only refreshes goldens that already exist, so start one by hand: copy `strategies/gold_momentum/reference/native_golden.json` to `strategies/<name>/reference/`, set `strategy`, `job` (strategy, symbols, timeframes, range, params) and `slice` (source, symbol, timeframe, start, end) to your window, `slice.sha256` to 64 zeros and `expected` to `{"stats": {"total_trades": 0}, "trades": []}` (the validator checks `total_trades` against the trade list, seeds included). Then fill it with `python -m scripts.generate_native_goldens --data-dir <ohlcv data root> --strategy <name> --reason "initial golden"`. Pick a window with enough trades to pin behaviour (aim for 20+). Add the strategy to `tests/test_native_goldens.py::EXPECTED_STRATEGIES`. An MT5 port also needs `reference/source_hashes.json` with the sha256 of each `mt5/*.mq5` and `mt5/*.mqh` (copy the shape from `strategies/donchian_breakout_atr/reference/`, but write the note from what you know: which EA revision, broker and MT5 build produced the reports, or that it was not recorded); `python scripts/ci/check_mt5_reference_drift.py` checks it, also in CI. Regenerating a golden later (e.g. after a parity fix) needs `--reason` and a line in the PR saying what moved and why. Done when the golden runs green in the `ohlcv-data-tests` workflow.

## Conversion rules

These are platform-wide; the source's own semantics adapt to them, and each adaptation is an accepted deviation.

- **Prices.** Indicators run on **bid** bars. Market buys fill at ask, sells at bid, entries and exits alike. Long SL/TP trigger on bid, short SL/TP on ask. Spec: `docs/cross-engine-backtest-contract.md` §1.
- **Bar timing.** A signal on bar N fills at the open of bar N+1. A time exit "at 16:00" is raised on the bar *before* 16:00 so it fills at the 16:00 open. Look only at completed bars: no value from bar N+1 may reach a decision on bar N. Spec: `docs/cross-engine-backtest-contract.md` §1 "Market entry".
- **Pending entries.** Buy/sell stop and limit entries use the signal keys `entry_order_type` (`stop`/`limit`), `entry_price`, `entry_expiry_bars` / `entry_expiry_time`; the engine rests and fills them (contract §1 "Pending entry orders"). Emulating a pending order with a market entry is a deviation.
- **Time.** Bar timestamps are UTC. Express sessions in the exchange's zone (`America/New_York`, `Europe/London`, …) derived from timestamps, so DST is handled once. A source quoting broker hours gets an explicit mapping in the README.
- **Sizing.** Follow `docs/sizing-semantics.md`. Risk sizing prefers a finite stop; without one the engine sizes by ATR only if the strategy publishes an `atr*` signal (`docs/sizing-semantics.md` "ATR sizing distance"), otherwise it sizes on the documented fallback stop distance (contract §4). Port the source's risk-per-trade intent; never hard-code lot sizes.
- **Indicators.** Use the parity presets in `shared/indicators/presets.py` that match the source (`atr_mt5_iatr` for MT5, `atr_pine_ta`/`ema_pine_ta`/… for Pine) instead of a generic formula; seeds and warm-up differ.
- **Trading start.** Backtests can pass warm-up bars to `generate_signals`. A strategy whose own position state can block a later entry ignores entries on bars before `shared/trading_start.py::first_entry_bar` (0: no restriction, also live) and gets a case in `tests/test_trading_start_strategies.py`. Spec: `docs/cross-engine-backtest-contract.md` §2 "Trading start".
- **Data.** Read only through the store (`shared/ohlcv_store.py`); canonical symbols are the Dukascopy manifest names (`NAS100`, `XAUUSD`, …).
- **Versioning.** Bump `STRATEGY_META["version"]` on every behaviour change and say why in the README's version line.

## Library facts

Check language and API facts in the docs rather than from memory: Context7 has MQL5 (`/websites/mql5docs_onrender` reference, `/websites/mql5_en_book`), Pine Script (`/websites/tradingview_pine-script-reference`, `/websites/tradingview_pine-script-docs`), pandas and numpy (`ctx7 library <name> <query>`, then `ctx7 docs <id> <query>`). Cite the doc in the README where a semantic choice rests on it (e.g. which bar `iATR(...,1)` reads).
