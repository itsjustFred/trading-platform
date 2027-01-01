/**
 * Pure chart logic for the trade replay viewer: mapping trades onto candles,
 * building markers and trade segments, the zoom window, and number/time
 * formatting. No React and no lightweight-charts import, so it is unit-tested.
 *
 * Conventions the viewer relies on:
 * - candles are the BID side; a fill (spread/slippage included) can therefore
 *   sit slightly outside the candle it belongs to. Fills are drawn at their
 *   real price, never clamped to the candle.
 * - a trade is anchored on the candle whose time equals its entry/exit time.
 *   Times are unix seconds and shown in UTC.
 */
import { CHART_COLORS } from "../ui/charts/chartTheme.ts";
import { formatUtcMinute } from "./utcTime.ts";

export interface ChartTradeExit {
  time: number;
  price: number;
  pnl?: number | null;
  reason?: string | null;
}

export interface ChartTrade {
  nr: number;
  symbol: string;
  direction: string;
  entry_time: number;
  entry_price: number;
  exit_time?: number | null;
  exit_price?: number | null;
  exit_reason?: string | null;
  pnl?: number | null;
  r_multiple?: number | null;
  exits?: ChartTradeExit[];
  meta?: Record<string, unknown> | null;
}

export type MarkerKind = "entry" | "exit" | "partial";

export interface TradeMarkerSpec {
  id: string;
  kind: MarkerKind;
  tradeNr: number;
  /** Time of the candle the marker is anchored on. */
  time: number;
  /** The real fill price: the marker is positioned at this price. */
  price: number;
  position: "atPriceTop" | "atPriceBottom" | "atPriceMiddle";
  shape: "arrowUp" | "arrowDown" | "circle";
  color: string;
  text: string;
  /** Multi-line text for the hover tooltip. */
  detail: string;
  /** False when no candle matched and the marker was moved to the nearest earlier one. */
  exactBar: boolean;
}

const LONG_COLOR = "#5aa2ff";
const SHORT_COLOR = "#f0a35e";
const NEUTRAL_COLOR = CHART_COLORS.muted;

export function isLong(direction: string | null | undefined): boolean {
  return String(direction ?? "").toUpperCase() !== "SHORT";
}

export function finiteNumber(value: unknown): number | null {
  return typeof value === "number" && Number.isFinite(value) ? value : null;
}

/** Index of the candle at `time`, else the last candle before it, else 0. -1 when there are no candles. */
export function findBarIndex(times: readonly number[], time: number): { index: number; exact: boolean } {
  if (times.length === 0) return { index: -1, exact: false };
  let low = 0;
  let high = times.length - 1;
  while (low <= high) {
    const mid = (low + high) >> 1;
    if (times[mid] === time) return { index: mid, exact: true };
    if (times[mid] < time) low = mid + 1;
    else high = mid - 1;
  }
  return { index: Math.max(0, high), exact: false };
}

export function formatUtcTime(unixSeconds: number | null | undefined): string {
  if (unixSeconds == null || !Number.isFinite(unixSeconds)) return "—";
  return formatUtcMinute(new Date(unixSeconds * 1000).toISOString());
}

/** Candle-axis time label, `YYYY-MM-DD HH:mm` (the chart axis is UTC). */
export function formatAxisUtc(unixSeconds: number): string {
  return new Date(unixSeconds * 1000).toISOString().slice(0, 16).replace("T", " ");
}

function decimalsOf(value: number): number {
  if (!Number.isFinite(value) || Number.isInteger(value)) return 0;
  const text = value.toFixed(8).replace(/0+$/, "");
  const dot = text.indexOf(".");
  return dot < 0 ? 0 : text.length - dot - 1;
}

/** Decimals the instrument quotes with: the most used by the sample, capped at `max`. */
export function inferPriceDecimals(values: readonly number[], max = 6): number {
  let widest = 0;
  for (const value of values) {
    widest = Math.max(widest, decimalsOf(value));
    if (widest >= max) return max;
  }
  return Math.max(2, widest);
}

const priceFormatters = new Map<number, Intl.NumberFormat>();

function priceFormatter(decimals: number): Intl.NumberFormat {
  let formatter = priceFormatters.get(decimals);
  if (!formatter) {
    formatter = new Intl.NumberFormat("en-US", {
      minimumFractionDigits: decimals,
      maximumFractionDigits: decimals,
    });
    priceFormatters.set(decimals, formatter);
  }
  return formatter;
}

const MONEY_FORMATTER = new Intl.NumberFormat("en-US", {
  minimumFractionDigits: 2,
  maximumFractionDigits: 2,
});

/** A price with the instrument's decimals and no currency sign (prices are not dollars). */
export function formatChartPrice(value: number | null | undefined, decimals: number): string {
  if (value == null || !Number.isFinite(value)) return "—";
  return priceFormatter(decimals).format(value);
}

export function formatSignedMoney(value: number | null | undefined): string {
  if (value == null || !Number.isFinite(value)) return "—";
  return `${value < 0 ? "−" : "+"}$${MONEY_FORMATTER.format(Math.abs(value))}`;
}

export function formatR(value: number | null | undefined): string {
  if (value == null || !Number.isFinite(value)) return "—";
  return `${value < 0 ? "−" : "+"}${Math.abs(value).toFixed(2)}R`;
}

/** Short label for an exit reason: TP, SL, Trailing SL, End of data or Signal. */
export function exitReasonLabel(reason: unknown): string {
  const value = typeof reason === "string" ? reason.trim().toLowerCase() : "";
  if (!value) return "Signal";
  if (value.includes("trailing")) return "Trailing SL";
  if (value === "tp" || value.includes("take_profit") || value.includes("take profit")) return "TP";
  if (value === "sl" || value.includes("stop_loss") || value.includes("stop loss") || value.includes("stopped")) {
    return "SL";
  }
  if (value.includes("end_of_data") || value.includes("end of data")) return "End of data";
  return "Signal";
}

function outcomeColor(pnl: number | null | undefined): string {
  if (pnl == null || !Number.isFinite(pnl)) return NEUTRAL_COLOR;
  if (pnl > 0) return CHART_COLORS.success;
  if (pnl < 0) return CHART_COLORS.danger;
  return NEUTRAL_COLOR;
}

function withAlpha(hex: string, alpha: number): string {
  const match = /^#([0-9a-f]{6})$/i.exec(hex);
  if (!match) return hex;
  const n = Number.parseInt(match[1], 16);
  return `rgba(${(n >> 16) & 255},${(n >> 8) & 255},${n & 255},${alpha})`;
}

/**
 * True when the trade has a recorded exit. The viewer sends `exit_time: 0` and
 * `exit_price: 0` for a trade without one (still open, or never closed), and
 * that sentinel is no fill at 1970 / price 0.
 */
export function hasRecordedExit(trade: Pick<ChartTrade, "exit_time" | "exit_price">): boolean {
  const time = finiteNumber(trade.exit_time);
  const price = finiteNumber(trade.exit_price);
  return time !== null && price !== null && time > 0 && price > 0;
}

/** The exits a trade carries: its partial/final exits, or the single closing fill. */
export function tradeExits(trade: ChartTrade): ChartTradeExit[] {
  if (trade.exits && trade.exits.length > 0) return trade.exits;
  if (!hasRecordedExit(trade)) return [];
  const time = finiteNumber(trade.exit_time);
  const price = finiteNumber(trade.exit_price);
  if (time === null || price === null) return [];
  return [{ time, price, pnl: trade.pnl ?? null, reason: trade.exit_reason ?? null }];
}

export interface BuildMarkersOptions {
  times: readonly number[];
  activeNr: number | null;
  decimals: number;
}

/**
 * Entry and exit markers for every trade. Each sits on the candle whose time is
 * the fill time, at the fill price. Only the selected trade carries text labels;
 * the rest are dimmed arrows so a long backtest stays readable.
 */
export function buildTradeMarkers(trades: readonly ChartTrade[], options: BuildMarkersOptions): TradeMarkerSpec[] {
  const { times, activeNr, decimals } = options;
  const markers: TradeMarkerSpec[] = [];
  for (const trade of trades) {
    const active = trade.nr === activeNr;
    const alpha = active || activeNr === null ? 1 : 0.5;
    const long = isLong(trade.direction);
    const side = long ? "Long" : "Short";
    const entryPrice = finiteNumber(trade.entry_price);
    const entryTime = finiteNumber(trade.entry_time);
    if (entryPrice !== null && entryTime !== null) {
      const bar = findBarIndex(times, entryTime);
      if (bar.index >= 0) {
        markers.push({
          id: `entry-${trade.nr}`,
          kind: "entry",
          tradeNr: trade.nr,
          time: times[bar.index],
          price: entryPrice,
          // A long arrow points up from below its fill, a short arrow down from above it.
          position: long ? "atPriceBottom" : "atPriceTop",
          shape: long ? "arrowUp" : "arrowDown",
          color: withAlpha(long ? LONG_COLOR : SHORT_COLOR, alpha),
          text: active ? `${side} ${formatChartPrice(entryPrice, decimals)}` : "",
          detail: [
            `Trade #${trade.nr} · ${side} entry`,
            `Price: ${formatChartPrice(entryPrice, decimals)}`,
            `Time: ${formatUtcTime(entryTime)}`,
          ].join("\n"),
          exactBar: bar.exact,
        });
      }
    }
    const exits = tradeExits(trade);
    exits.forEach((exit, index) => {
      const exitPrice = finiteNumber(exit.price);
      const exitTime = finiteNumber(exit.time);
      if (exitPrice === null || exitTime === null) return;
      const bar = findBarIndex(times, exitTime);
      if (bar.index < 0) return;
      const final = index === exits.length - 1;
      const reason = exitReasonLabel(exit.reason ?? (final ? trade.exit_reason : null));
      const pnl = exit.pnl ?? (final ? trade.pnl : null);
      const color = withAlpha(outcomeColor(pnl), alpha);
      markers.push({
        id: `exit-${trade.nr}-${index}`,
        kind: final ? "exit" : "partial",
        tradeNr: trade.nr,
        time: times[bar.index],
        price: exitPrice,
        position: final ? (long ? "atPriceTop" : "atPriceBottom") : "atPriceMiddle",
        shape: final ? (long ? "arrowDown" : "arrowUp") : "circle",
        color,
        text: active ? `${reason} ${formatChartPrice(exitPrice, decimals)}` : "",
        detail: [
          `Trade #${trade.nr} · ${final ? "Exit" : `Partial exit ${index + 1}`} (${reason})`,
          `Price: ${formatChartPrice(exitPrice, decimals)}`,
          `Time: ${formatUtcTime(exitTime)}`,
          `P&L: ${formatSignedMoney(pnl)}`,
        ].join("\n"),
        exactBar: bar.exact,
      });
    });
  }
  return markers.sort((left, right) => left.time - right.time);
}

export interface SegmentPoint {
  time: number;
  value: number;
}

export interface TradeLine {
  nr: number;
  from: SegmentPoint;
  to: SegmentPoint;
  color: string;
}

/**
 * Line from the entry fill to the final exit fill, on the candle times. A trade
 * that opens and closes on the same candle gives a vertical line. Null while
 * the trade is open or when it closed before the first candle.
 */
export function buildTradeLine(trade: ChartTrade, times: readonly number[]): TradeLine | null {
  const last = tradeExits(trade).at(-1);
  const entryPrice = finiteNumber(trade.entry_price);
  const entryTime = finiteNumber(trade.entry_time);
  const exitPrice = finiteNumber(last?.price);
  const exitTime = finiteNumber(last?.time);
  if (entryPrice === null || entryTime === null || exitPrice === null || exitTime === null) return null;
  if (times.length === 0 || exitTime < times[0]) return null;
  const from = findBarIndex(times, entryTime);
  const to = findBarIndex(times, exitTime);
  if (from.index < 0 || to.index < from.index) return null;
  return {
    nr: trade.nr,
    from: { time: times[from.index], value: entryPrice },
    to: { time: times[to.index], value: exitPrice },
    color: outcomeColor(trade.pnl),
  };
}

/** Same line for a chart series, which needs two distinct times. */
export function buildTradeSegment(trade: ChartTrade, times: readonly number[]): SegmentPoint[] | null {
  const line = buildTradeLine(trade, times);
  return line && line.to.time > line.from.time ? [line.from, line.to] : null;
}

export interface TradeLevel {
  label: "SL" | "TP";
  price: number;
}

function metaNumber(meta: Record<string, unknown> | null | undefined, keys: readonly string[]): number | null {
  for (const key of keys) {
    const value = finiteNumber(meta?.[key]);
    if (value !== null) return value;
  }
  return null;
}

/** Stop and target levels the run recorded for a trade. Nothing is derived or guessed. */
export function tradeLevels(trade: ChartTrade): TradeLevel[] {
  const levels: TradeLevel[] = [];
  const stop = metaNumber(trade.meta, ["sizing_stop_loss", "stop_loss", "sl_price"]);
  if (stop !== null) levels.push({ label: "SL", price: stop });
  const target = metaNumber(trade.meta, ["take_profit", "tp_price", "sizing_take_profit"]);
  if (target !== null) levels.push({ label: "TP", price: target });
  return levels;
}

export interface LogicalRange {
  from: number;
  to: number;
}

/**
 * Visible bar range for a trade: entry to exit plus padding on both sides. The
 * padding is a share of the trade's length with a floor so a one-bar trade is
 * still shown with its surroundings.
 */
export function tradeZoomRange(
  times: readonly number[],
  entryTime: number,
  exitTime: number | null | undefined,
  options: { minPadBars?: number; padShare?: number } = {},
): LogicalRange | null {
  if (times.length === 0) return null;
  const { minPadBars = 12, padShare = 0.3 } = options;
  const entry = findBarIndex(times, entryTime).index;
  const exit = exitTime == null ? entry : Math.max(entry, findBarIndex(times, exitTime).index);
  const pad = Math.max(minPadBars, Math.ceil((exit - entry) * padShare));
  return { from: Math.max(0, entry - pad), to: Math.min(times.length - 1, exit + pad) };
}

/** `bars` candles centred on the trade, for the fixed-width zoom presets. */
export function centeredRange(times: readonly number[], centerTime: number, bars: number): LogicalRange | null {
  if (times.length === 0) return null;
  const center = findBarIndex(times, centerTime).index;
  const half = Math.floor(bars / 2);
  return { from: Math.max(0, center - half), to: Math.min(times.length - 1, center + half) };
}

/** Panel series that belong in one pane (a MACD line and its signal). */
export function panelGroupKey(name: string): string {
  const key = name.trim().toLowerCase();
  if (key === "macd" || key === "signal" || key === "histogram" || key.startsWith("macd")) return "macd";
  return key;
}

/** Decimals for a panel series: oscillators (RSI) are 0-100, ATR-like values are price-sized. */
export function panelDecimals(name: string, priceDecimals: number): number {
  return /^rsi/i.test(name) ? 2 : priceDecimals + 1;
}

export interface IndicatorLegendItem {
  name: string;
  color: string;
  pane: "overlay" | "panel";
  autoDetected: boolean;
  /** The line is coloured by direction, not in one colour. */
  directional: boolean;
}

export interface OhlcReadout {
  open: number;
  high: number;
  low: number;
  close: number;
  /** Close minus open, as a percent of open. Null when the open is zero. */
  changePct: number | null;
}

export function ohlcReadout(bar: { open: number; high: number; low: number; close: number }): OhlcReadout {
  return {
    ...bar,
    changePct: bar.open !== 0 ? ((bar.close - bar.open) / bar.open) * 100 : null,
  };
}

/** Candle-times of trades whose fills do not land on a candle of the loaded series. */
export function unanchoredFills(trades: readonly ChartTrade[], times: readonly number[]): number {
  const set = new Set(times);
  let count = 0;
  for (const trade of trades) {
    if (!set.has(trade.entry_time)) count += 1;
    for (const exit of tradeExits(trade)) {
      if (!set.has(exit.time)) count += 1;
    }
  }
  return count;
}
