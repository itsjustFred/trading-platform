/**
 * Pure helpers for the backtest detail page: config extraction from the
 * `getBacktestInfo` payload, rule/counter summaries, trade row mapping and
 * URL-param parsing. No React and no API calls so `node --test` can cover it.
 */

// Explicit `.ts` so `node --test` can load this module directly.
import { toPercentPoints } from "../api/metricScale.ts";
import { rulesFormFromRuleSet } from "./backtestRules.ts";
import { isCostParameterKey } from "./backtestForm.ts";
import type { BacktestInfo, BacktestStats, Trade } from "../api/types.ts";
import { normalizeEquitySeries, type EquityChartPoint } from "../ui/charts/equitySeries.ts";
import { formatSignedPercent, formatSignedUsd, UNAVAILABLE_STAT_TEXT } from "./statFormat.ts";

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

export function finiteNumber(value: unknown): number | null {
  if (typeof value === "number" && Number.isFinite(value)) return value;
  if (typeof value === "string" && value.trim() !== "") {
    const parsed = Number(value);
    if (Number.isFinite(parsed)) return parsed;
  }
  return null;
}

function nonEmptyString(value: unknown): string | null {
  return typeof value === "string" && value.trim() ? value.trim() : null;
}

/** Convert an equity/benchmark payload into sorted, finite chart points. */
export function toEquityPoints(raw: unknown): EquityChartPoint[] {
  if (!Array.isArray(raw)) return [];
  const mapped = raw
    .map((entry) => {
      if (!isRecord(entry)) return null;
      const time = finiteNumber(entry.time);
      const equity = finiteNumber(entry.equity);
      if (time === null || equity === null) return null;
      return { time, equity };
    })
    .filter((point): point is EquityChartPoint => point !== null);
  return normalizeEquitySeries(mapped);
}

/* ── Exit reasons & trades ─────────────────────────────────────────────── */

export interface ExitReasonView {
  label: string;
  tone: "warning" | "neutral";
  title?: string;
}

const EXIT_REASON_LABELS: Record<string, string> = {
  loss_breaker: "Loss breaker",
  stop_loss: "Stop loss",
  take_profit: "Take profit",
  trailing_stop: "Trailing stop",
  time_exit: "Time exit",
  signal_exit: "Signal exit",
  end_of_data: "End of data",
};

export function exitReasonView(reason: string | null | undefined): ExitReasonView {
  const raw = typeof reason === "string" ? reason.trim() : "";
  if (!raw) return { label: UNAVAILABLE_STAT_TEXT, tone: "neutral" };
  if (raw.toLowerCase() === "loss_breaker") {
    return {
      label: EXIT_REASON_LABELS.loss_breaker,
      tone: "warning",
      title: "closed by the loss breaker (flatten on trip)",
    };
  }
  const known = EXIT_REASON_LABELS[raw.toLowerCase()];
  if (known) return { label: known, tone: "neutral" };
  const humanized = raw.replace(/[_-]+/g, " ").trim();
  return {
    label: humanized.charAt(0).toUpperCase() + humanized.slice(1),
    tone: "neutral",
  };
}

export function formatTradeTimestamp(iso: unknown, unixSeconds: unknown): string {
  let ms: number | null = null;
  if (typeof iso === "string" && iso.trim()) {
    const parsed = Date.parse(iso);
    if (Number.isFinite(parsed)) ms = parsed;
  }
  const numericUnix = finiteNumber(unixSeconds);
  if (ms === null && numericUnix !== null) {
    ms = Math.abs(numericUnix) < 1e12 ? numericUnix * 1000 : numericUnix;
  }
  if (ms === null) return "";
  const date = new Date(ms);
  if (!Number.isFinite(date.getTime())) return "";
  return date.toISOString().slice(0, 16).replace("T", " ");
}

// The price rule lives in tradeFormat.ts; re-exported for existing callers.
export { formatTradePrice } from "./tradeFormat.ts";

export interface TradeRowView {
  nr: number;
  direction: string;
  entryTime: string;
  entryPrice: number | null;
  exitTime: string;
  exitPrice: number | null;
  pnl: number | null;
  pnlPct: number | null;
  exitReasonLabel: string;
  exitReasonTone: "warning" | "neutral";
  exitReasonTitle?: string;
}

function lastExitReason(trade: Trade): string | null {
  if (Array.isArray(trade.exits)) {
    for (let index = trade.exits.length - 1; index >= 0; index -= 1) {
      const reason = nonEmptyString(trade.exits[index]?.reason);
      if (reason) return reason;
    }
  }
  return null;
}

export function tradeRowView(trade: Trade): TradeRowView {
  const direction = typeof trade.direction === "string" ? trade.direction.trim().toUpperCase() : "";
  const reason = nonEmptyString(trade.exit_reason) ?? lastExitReason(trade) ?? "";
  const reasonView = exitReasonView(reason);
  return {
    nr: trade.nr,
    direction,
    entryTime: formatTradeTimestamp(trade.entry_time_iso, trade.entry_time),
    entryPrice: finiteNumber(trade.entry_price),
    exitTime: formatTradeTimestamp(trade.exit_time_iso, trade.exit_time),
    exitPrice: finiteNumber(trade.exit_price),
    pnl: finiteNumber(trade.pnl),
    pnlPct: finiteNumber(trade.pnl_pct),
    exitReasonLabel: reasonView.label,
    exitReasonTone: reasonView.tone,
    exitReasonTitle: reasonView.title,
  };
}

export function tradePnlTexts(row: TradeRowView): { pnl: string; pnlPct: string } {
  return {
    pnl: formatSignedUsd(row.pnl),
    pnlPct: formatSignedPercent(row.pnlPct),
  };
}

/* ── Rule set & breaker counters ───────────────────────────────────────── */

export const DEFAULT_DAILY_LOSS_FRACTION = 0.05;
export const DEFAULT_MAX_DRAWDOWN_FRACTION = 0.2;

export interface LossBreakerSummary {
  enabled: boolean;
  /** Percent points (5 = 5%); null when that limit is off. */
  dailyLossPct: number | null;
  /** Percent points (20 = 20%); null when that limit is off. */
  maxDrawdownPct: number | null;
  flattenOnTrip: boolean;
}

export interface BrokerVolumeSummary {
  mode: string;
  minVolume: number | null;
  volumeStep: number | null;
}

export type RulesKind = "none" | "configured" | "unknown";

export interface RuleSummary {
  kind: RulesKind;
  lossBreaker: LossBreakerSummary | null;
  brokerVolume: BrokerVolumeSummary | null;
}

const BREAKER_COUNTER_LABELS: Record<string, string> = {
  loss_breaker_trips: "Loss breaker trips",
  loss_breaker_refused_entries: "Loss breaker refused entries",
  broker_volume_refusals: "Broker volume refusals",
  broker_volume_dropped: "Broker volume dropped",
};

export interface BreakerCounter {
  key: string;
  label: string;
  value: number;
}

function isBreakerCounterKey(key: string): boolean {
  return (
    key.startsWith("loss_breaker_") ||
    key === "broker_volume_refusals" ||
    key === "broker_volume_dropped"
  );
}

/** Numeric loss-breaker / broker-volume counters published on stats, if any. */
export function breakerCountersFromStats(stats: unknown): BreakerCounter[] {
  if (!isRecord(stats)) return [];
  return Object.entries(stats)
    .filter(
      (entry): entry is [string, number] =>
        isBreakerCounterKey(entry[0]) &&
        typeof entry[1] === "number" &&
        Number.isFinite(entry[1]),
    )
    .sort((left, right) => left[0].localeCompare(right[0]))
    .map(([key, value]) => ({
      key,
      label:
        BREAKER_COUNTER_LABELS[key] ??
        key.replace(/_/g, " ").replace(/^\w/, (letter) => letter.toUpperCase()),
      value,
    }));
}

function findRawRules(info: BacktestInfo): Record<string, unknown> | null {
  const record = info as unknown as Record<string, unknown>;
  if (isRecord(record.rules)) return record.rules;
  const riskConfig = record.risk_config;
  if (isRecord(riskConfig) && isRecord(riskConfig.rules)) return riskConfig.rules;
  return null;
}

function parsePercentText(text: string): number | null {
  if (!text.trim()) return null;
  const numeric = finiteNumber(text);
  return numeric === null ? null : numeric;
}

function parseLossBreaker(block: Record<string, unknown>): LossBreakerSummary {
  const form = rulesFormFromRuleSet({ loss_breaker: block });
  const dailyLossPct = parsePercentText(form.dailyLossPct);
  const maxDrawdownPct = parsePercentText(form.maxDrawdownPct);
  return {
    enabled: block.enabled !== false && (dailyLossPct !== null || maxDrawdownPct !== null),
    dailyLossPct,
    maxDrawdownPct,
    flattenOnTrip: form.flattenOnTrip,
  };
}

function parseBrokerVolume(block: Record<string, unknown>): BrokerVolumeSummary {
  const form = rulesFormFromRuleSet({ broker_volume: block });
  return {
    mode: form.volumeMode || "refuse",
    minVolume: finiteNumber(form.minVolume),
    volumeStep: finiteNumber(form.volumeStep),
  };
}

export function extractRuleSummary(
  info: BacktestInfo,
  stats?: Partial<BacktestStats> | null,
): RuleSummary {
  const raw = findRawRules(info);
  const hasCounters = breakerCountersFromStats(stats).length > 0;
  if (raw) {
    const hasLossBlock = isRecord(raw.loss_breaker);
    const hasVolumeBlock = isRecord(raw.broker_volume);
    if (hasLossBlock || hasVolumeBlock) {
      return {
        kind: "configured",
        lossBreaker: hasLossBlock
          ? parseLossBreaker(raw.loss_breaker as Record<string, unknown>)
          : null,
        brokerVolume: hasVolumeBlock
          ? parseBrokerVolume(raw.broker_volume as Record<string, unknown>)
          : null,
      };
    }
    const empty = Object.keys(raw).length === 0;
    // Rule counters on stats are evidence that a rule ran, so never claim
    // "none" beside a counter when the payload records no rule set.
    return {
      kind: empty && !hasCounters ? "none" : "unknown",
      lossBreaker: null,
      brokerVolume: null,
    };
  }
  return {
    kind: hasCounters ? "unknown" : "none",
    lossBreaker: null,
    brokerVolume: null,
  };
}

/* ── Config summary ────────────────────────────────────────────────────── */

export interface BacktestConfigSummary {
  strategy: string;
  version: string | null;
  symbols: string[];
  timeframe: string | null;
  start: string | null;
  end: string | null;
  capital: number | null;
  /** Percent points (1 = 1%). */
  riskPerTradePct: number | null;
  /** Percent points (5 = 5%). */
  maxPositionPct: number | null;
  maxLeverage: number | null;
  modelingResolution: string | null;
  fees: string | null;
  slippage: string | null;
  engine: string | null;
  parameters: Array<{ key: string; value: string }>;
  rules: RuleSummary;
}

function fractionParam(value: unknown): number | null {
  const numeric = finiteNumber(value);
  return numeric === null ? null : toPercentPoints(numeric, "fraction");
}

function formatFees(record: Record<string, unknown>, params: Record<string, unknown>): string | null {
  const direct = record.fees;
  if (typeof direct === "string" && direct.trim().toLowerCase() === "zero") return "Zero";
  if (isRecord(direct)) {
    const rate = finiteNumber(direct.rate);
    const flat = finiteNumber(direct.flat_per_trade);
    if (rate !== null || flat !== null) {
      const parts: string[] = [];
      if (rate !== null) parts.push(`${(rate * 100).toFixed(3)}% of notional`);
      if (flat !== null) parts.push(`$${flat} flat per trade`);
      return parts.join(" + ");
    }
  }
  if (typeof params.fees === "string" && params.fees.trim().toLowerCase() === "zero") {
    return "Zero (explicit)";
  }
  const rate = finiteNumber(params.fee_rate);
  const flat = finiteNumber(params.fee_flat_per_trade);
  if (rate !== null || flat !== null) {
    const parts: string[] = [];
    if (rate !== null) parts.push(`${(rate * 100).toFixed(3)}% of notional`);
    if (flat !== null) parts.push(`$${flat} flat per trade`);
    return parts.join(" + ");
  }
  return typeof direct === "string" && direct.trim() ? direct.trim() : null;
}

function describeSlippageModel(model: unknown): string | null {
  if (!isRecord(model)) return nonEmptyString(model);
  const name = nonEmptyString(model.model);
  if (!name) return null;
  if (name === "none") return "None";
  const parts = [name];
  const bps = finiteNumber(model.bps);
  if (bps !== null) parts.push(`@ ${bps} bps`);
  const defaultBps = finiteNumber(model.default_bps);
  if (defaultBps !== null) parts.push(`default ${defaultBps} bps`);
  const spreadSource = nonEmptyString(model.spread_source);
  if (spreadSource) parts.push(`(${spreadSource})`);
  const reason = nonEmptyString(model.reason);
  if (reason) parts.push(`(${reason})`);
  return parts.join(" ");
}

/** Slippage from explicit parameters, else the resolved per-symbol models. */
function formatSlippage(
  record: Record<string, unknown>,
  params: Record<string, unknown>,
  resolved: unknown,
): string | null {
  const base = nonEmptyString(params.slippage ?? params.slippage_model);
  const bps = finiteNumber(params.slippage_bps);
  const defaultBps = finiteNumber(params.slippage_default_bps);
  if (base) {
    const parts = [base];
    if (bps !== null) parts.push(`${bps} bps`);
    if (defaultBps !== null) parts.push(`default ${defaultBps} bps`);
    return parts.join(" · ");
  }
  if (bps !== null) return `${bps} bps`;
  if (defaultBps !== null) return `default ${defaultBps} bps`;
  if (isRecord(resolved)) {
    const models = resolved.models;
    if (isRecord(models) && Object.keys(models).length > 0) {
      const entries = Object.entries(models)
        .sort(([left], [right]) => left.localeCompare(right))
        .map(([symbol, model]) => {
          const text = describeSlippageModel(model);
          return text ? `${symbol}: ${text}` : null;
        })
        .filter((entry): entry is string => entry !== null);
      if (entries.length > 0) {
        const unique = new Set(entries.map((entry) => entry.slice(entry.indexOf(": "))));
        return unique.size === 1 && entries.length > 3
          ? `${entries.length} symbols${[...unique][0]}`
          : entries.join(" · ");
      }
    }
    const note = nonEmptyString(resolved.note);
    if (note) return note;
    const described = describeSlippageModel(resolved);
    if (described) return described;
  }
  const direct = record.slippage;
  if (typeof direct === "string" && direct.trim()) return direct.trim();
  return null;
}

export function extractBacktestConfig(
  info: BacktestInfo,
  stats?: Partial<BacktestStats> | null,
): BacktestConfigSummary {
  const record = info as unknown as Record<string, unknown>;
  const riskConfig = isRecord(record.risk_config) ? record.risk_config : {};
  const params = isRecord(info.parameters) ? info.parameters : {};
  const version = nonEmptyString(record.strategy_version) ?? nonEmptyString(record.version);
  const parameters = Object.entries(params)
    .filter(([key]) => !isCostParameterKey(key))
    .sort(([left], [right]) => left.localeCompare(right))
    .map(([key, value]) => ({
      key,
      value: value === null || value === undefined ? UNAVAILABLE_STAT_TEXT : String(value),
    }));
  return {
    strategy:
      nonEmptyString(info.strategy_display_name) ??
      nonEmptyString(info.strategy) ??
      nonEmptyString(info.strategy_slug) ??
      info.id,
    version,
    symbols: Array.isArray(info.symbols) ? info.symbols.filter(Boolean) : [],
    timeframe: nonEmptyString(info.data_timeframe) ?? nonEmptyString(info.timeframes?.[0]),
    start: nonEmptyString(info.timeframe?.start)?.slice(0, 10) ?? null,
    end: nonEmptyString(info.timeframe?.end)?.slice(0, 10) ?? null,
    capital: finiteNumber(info.initial_capital),
    riskPerTradePct:
      fractionParam(riskConfig.risk_per_trade_pct) ??
      fractionParam(riskConfig.risk_pct),
    maxPositionPct:
      fractionParam(riskConfig.max_position_exposure_pct) ??
      fractionParam(riskConfig.max_position_pct),
    maxLeverage: finiteNumber(riskConfig.max_leverage),
    modelingResolution:
      nonEmptyString(riskConfig.modeling_resolution) ??
      nonEmptyString(record.modeling_resolution),
    fees: formatFees(record, params),
    slippage: formatSlippage(record, params, info.slippage),
    engine: nonEmptyString(info.engine),
    parameters,
    rules: extractRuleSummary(info, stats),
  };
}

/** Buy-and-hold benchmark choices offered as equity overlays. */
export const BENCHMARK_SYMBOLS = ["SPY", "QQQ", "IWM", "DIA", "GLD", "TLT", "XAUUSD"];

/** Default CAPM benchmarks, in preference order. */
const CAPM_DEFAULT_BENCHMARKS = ["SPY", "QQQ", "IWM"];

/**
 * Benchmark the CAPM tab regresses against. A user pick wins. Otherwise use
 * the first default the backtest does not trade: CAPM against the traded
 * instrument is meaningless, so it is never the default.
 */
export function capmBenchmarkFor(chosen: string, tradedSymbols: readonly string[]): string {
  const pick = chosen.trim();
  if (pick !== "") return pick;
  const traded = new Set(tradedSymbols.map((symbol) => symbol.trim().toUpperCase()));
  return (
    CAPM_DEFAULT_BENCHMARKS.find((symbol) => !traded.has(symbol)) ??
    CAPM_DEFAULT_BENCHMARKS[0]
  );
}

/** True for the CAPM endpoint's 404 "No data for <benchmark>" (an `ApiError` with status 404). */
export function isNoBenchmarkDataError(error: unknown): boolean {
  return (
    typeof error === "object" &&
    error !== null &&
    "status" in error &&
    error.status === 404
  );
}

/* ── URL param parsing ─────────────────────────────────────────────────── */

export type BacktestDetailTab = "trades" | "stats" | "capm" | "config";

const DETAIL_TABS: readonly BacktestDetailTab[] = ["trades", "stats", "capm", "config"];

export function parseBacktestDetailTab(value: string | null | undefined): BacktestDetailTab {
  return DETAIL_TABS.includes(value as BacktestDetailTab)
    ? (value as BacktestDetailTab)
    : "trades";
}

export function parseTradePage(value: string | null | undefined): number {
  const parsed = Number.parseInt(String(value ?? ""), 10);
  return Number.isFinite(parsed) && parsed >= 1 ? parsed : 1;
}
