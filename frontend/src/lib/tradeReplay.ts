/**
 * Pure helpers for the trade replay viewer: replay sanitising, trade metadata
 * formatting and risk-math narration. No React; the viewer composes these.
 */
import type { IndicatorPoint, IndicatorSeriesView, MissingOHLCVDetail, OHLCVBar, Trade, TradeRiskMath } from "../api/types.ts";
import { formatSignedPercent, formatSignedUsd, formatUsd } from "./statFormat.ts";
import type { Tone } from "../ui/tone.ts";

/** Tone for a summary row: long/short direction and sign of P&L; anything else is neutral. */
export function tradeSummaryTone(label: string, trade: Trade): Tone {
  if (label === "Direction") return trade.direction === "LONG" ? "success" : "danger";
  if (label === "P&L") return trade.pnl >= 0 ? "success" : "danger";
  return "neutral";
}

export function formatTradeMetaValue(value: unknown): string {
  if (value === null || value === undefined) {
    return "—";
  }
  if (typeof value === "number") {
    return Number.isInteger(value)
      ? value.toLocaleString("en-US")
      : value.toLocaleString("en-US", { maximumFractionDigits: 4 });
  }
  if (typeof value === "boolean") {
    return value ? "True" : "False";
  }
  if (Array.isArray(value)) {
    return value.map(formatTradeMetaValue).join(", ");
  }
  if (typeof value === "string") {
    return value;
  }
  if (value == null || typeof value === "number") {
    return String(value);
  }
  return JSON.stringify(value);
}

/** Renders "P&L $x (y%)" for the summary tile. */
export function formatTradePnlSummary(trade: Trade): string {
  return `${formatSignedUsd(trade.pnl)} (${formatSignedPercent(trade.pnl_pct)})`;
}

export function toFiniteNumber(value: unknown): number | null {
  if (typeof value === "number" && Number.isFinite(value)) {
    return value;
  }
  if (typeof value === "string" && value.trim()) {
    const numeric = Number(value);
    if (Number.isFinite(numeric)) {
      return numeric;
    }
  }
  return null;
}

export function formatPrice(value: number): string {
  return `$${value.toLocaleString("en-US", {
    minimumFractionDigits: 2,
    maximumFractionDigits: 6,
  })}`;
}

export function isTradeRiskMath(value: unknown): value is TradeRiskMath {
  return Boolean(value) && typeof value === "object" && !Array.isArray(value);
}

export function buildRiskMathNarrative(riskMath: TradeRiskMath): string {
  const targetRisk = toFiniteNumber(riskMath.risk_target_usd);
  const size = toFiniteNumber(riskMath.position_size);
  const entry = toFiniteNumber(riskMath.entry_price);
  const stop = toFiniteNumber(riskMath.sl_price);
  const leverageCapped = riskMath.capped_by_max_leverage === true;
  const positionCapped = riskMath.capped_by_max_position === true;
  const maxLeverage = toFiniteNumber(riskMath.max_leverage);

  const parts: string[] = [];
  if (targetRisk !== null) {
    parts.push(`Target Risk: ${formatUsd(targetRisk)}`);
  }
  if (size !== null) {
    parts.push(
      `Size: ${size.toLocaleString("en-US", { maximumFractionDigits: 4 })} units`,
    );
  }
  if (entry !== null && stop !== null) {
    parts.push(`Entry/SL: ${formatPrice(entry)} → ${formatPrice(stop)}`);
  }
  if (leverageCapped) {
    parts.push("Size capped by max leverage");
  } else if (positionCapped) {
    parts.push("Size capped by max position");
  }
  if (maxLeverage !== null) {
    parts.push(`Max leverage: ${maxLeverage.toFixed(2)}x`);
  }
  return parts.join(" | ");
}

export function normalizeUnixTime(value: unknown): number | null {
  if (typeof value === "number" && Number.isFinite(value) && value > 0) {
    return value;
  }
  if (typeof value === "string" && value.trim()) {
    const numeric = Number(value);
    if (Number.isFinite(numeric) && numeric > 0) {
      return numeric;
    }
    const parsed = Date.parse(value);
    if (!Number.isNaN(parsed)) {
      return parsed / 1000;
    }
  }
  return null;
}

export function sanitizeOHLCVBars(bars: OHLCVBar[]): OHLCVBar[] {
  const barsByTime = new Map<number, OHLCVBar>();
  bars.forEach((bar) => {
    const time = normalizeUnixTime(bar.time);
    const open = Number(bar.open);
    const high = Number(bar.high);
    const low = Number(bar.low);
    const close = Number(bar.close);
    if (
      time === null ||
      !Number.isFinite(open) ||
      !Number.isFinite(high) ||
      !Number.isFinite(low) ||
      !Number.isFinite(close)
    ) {
      return;
    }
    const volume = Number(bar.volume);
    barsByTime.set(time, {
      time,
      open,
      high,
      low,
      close,
      volume: Number.isFinite(volume) ? volume : 0,
    });
  });
  return Array.from(barsByTime.values()).sort(
    (left, right) => left.time - right.time,
  );
}

export function sanitizeIndicatorPoints(
  points: IndicatorPoint[],
  validTimes: Set<number> | null,
): IndicatorPoint[] {
  const pointsByTime = new Map<number, IndicatorPoint>();
  points.forEach((point) => {
    const time = normalizeUnixTime(point.time);
    if (time === null) {
      return;
    }
    if (validTimes && !validTimes.has(time)) {
      return;
    }
    const rawValue = point.value;
    let value: number | null = null;
    if (rawValue !== null && rawValue !== undefined) {
      const numeric = Number(rawValue);
      if (Number.isFinite(numeric)) {
        value = numeric;
      }
    }
    const { direction } = point;
    pointsByTime.set(
      time,
      direction === 1 || direction === -1 ? { time, value, direction } : { time, value },
    );
  });
  return Array.from(pointsByTime.values()).sort(
    (left, right) => left.time - right.time,
  );
}

export function isMissingOHLCVDetail(value: unknown): value is MissingOHLCVDetail {
  if (!value || typeof value !== "object") {
    return false;
  }
  const candidate = value as Record<string, unknown>;
  return (
    candidate.code === "MISSING_OHLCV" &&
    typeof candidate.symbol === "string" &&
    typeof candidate.timeframe === "string"
  );
}

export function sourceButtonLabel(source: string): string {
  if (source === "dukascopy") return "Download from Dukascopy";
  if (source === "yfinance") return "Download from Yahoo Finance";
  if (source === "dolthub") return "Sync from DoltHub";
  return "Download data";
}

export function indicatorIsPanel(indicator: IndicatorSeriesView): boolean {
  const type = String(indicator.type || "").toLowerCase();
  const pane = String(indicator.pane || "").toLowerCase();
  const name = String(indicator.name || "").toLowerCase();
  const panelNames = [
    "adx",
    "atr",
    "macd",
    "momentum",
    "osc",
    "rsi",
    "stoch",
    "volume",
    "vwap deviation",
  ];
  return (
    type === "panel" ||
    pane === "panel" ||
    pane === "separate" ||
    type.startsWith("panel-") ||
    panelNames.some((token) => name === token || name.includes(token)) ||
    /(^|[\s_-])([+-]?di|di[+-]?)([\s_-]|$)/.test(name) ||
    /^(plusdi|minusdi|diplus|diminus|pdi|mdi)$/.test(name)
  );
}

/** Result of resolving a requested trade number against loaded trades. */
export type ResolvedTradeNr = { nr: number; changed: boolean };

/** Clamp a requested trade number to one that exists in the replay payload. */
export function resolveRequestedTradeNr(
  trades: Trade[],
  requestedNr: number | undefined,
  fallback: number,
): ResolvedTradeNr {
  const requested = Number.isFinite(requestedNr)
    ? Number(requestedNr)
    : fallback;
  const tradeNumbers = trades.map((trade) => trade.nr);
  const resolvedNr = tradeNumbers.includes(requested)
    ? requested
    : (tradeNumbers[0] ?? 1);
  return { nr: resolvedNr, changed: resolvedNr !== requested };
}

/**
 * Trade metadata as flat `parent.child` rows, sorted by key. Nested objects are
 * expanded so the context list shows readable values instead of JSON blobs;
 * `skipKeys` drops top-level keys shown elsewhere.
 */
export function flattenTradeMeta(
  meta: Record<string, unknown>,
  skipKeys: readonly string[] = [],
): Array<[string, unknown]> {
  const rows: Array<[string, unknown]> = [];
  const walk = (value: unknown, path: string) => {
    if (value === undefined || value === null) return;
    if (typeof value === "object" && !Array.isArray(value)) {
      for (const [key, inner] of Object.entries(value as Record<string, unknown>)) {
        walk(inner, `${path}.${key}`);
      }
      return;
    }
    rows.push([path, value]);
  };
  for (const [key, value] of Object.entries(meta)) {
    if (skipKeys.includes(key)) continue;
    walk(value, key);
  }
  return rows.sort(([left], [right]) => left.localeCompare(right));
}
