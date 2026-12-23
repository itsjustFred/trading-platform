/**
 * What the live viewer's chart may draw: fill markers at the time and price the
 * broker filled, stop and target lines only while the entry is not closed, and
 * how old the loaded bars are. Kept free of the chart library so it is testable.
 */
import type {
  LiveQuoteBar,
  LiveQuoteResponse,
  LiveSignalLog,
  LiveTradeSlippage,
} from "../api/types.ts";
import { resolveExitChartTime } from "./liveChartTime.ts";
import { fillPriceIsUsable, signalPriceIsUsable } from "./livePositionMath.ts";
import { formatRelativeTime } from "./taskView.ts";

const BROKER_CLOSE_SOURCE = "broker_close";

export interface LiveChartMarker {
  id: string;
  /** Unix seconds: the fill time, or the signal time while nothing is filled. */
  time: number;
  side: "BUY" | "SELL";
  /** false: a signal without a priced fill. */
  filled: boolean;
  qty: number | null;
  price: number | null;
}

/**
 * Broker closes that filled in several parts, keyed by their shared signal. One
 * marker cannot show each time and price, so every part gets its own (#799). A
 * part without a price could not be drawn, so then the shared marker stays.
 */
function partialBrokerCloses(
  fills: readonly LiveTradeSlippage[],
): Map<string, LiveTradeSlippage[]> {
  const bySignal = new Map<string, LiveTradeSlippage[]>();
  for (const fill of fills) {
    if (fill.signal_metadata?.broker_side_close !== true) continue;
    bySignal.set(fill.signal_id, [...(bySignal.get(fill.signal_id) ?? []), fill]);
  }
  return new Map(
    [...bySignal].filter(([, parts]) => parts.length > 1 && parts.every(fillPriceIsUsable)),
  );
}

function fillMarker(fill: LiveTradeSlippage): LiveChartMarker {
  return {
    id: fill.execution_id || `${fill.signal_id}-${fill.execution_time}`,
    time: resolveExitChartTime(fill.execution_time, fill.signal_time) ?? fill.signal_time,
    side: String(fill.action || "").toLowerCase() === "sell" ? "SELL" : "BUY",
    filled: true,
    qty: fill.filled_qty,
    price: fill.actual_price,
  };
}

/**
 * One marker per signal, plus one per priced fill whose signal is not in the
 * list: the page only holds the newest signals, but older fills can still sit
 * on the visible bars (#799). `fills` must be of the same symbol.
 */
export function liveChartMarkers(
  signals: readonly LiveSignalLog[],
  fills: readonly LiveTradeSlippage[] = [],
): LiveChartMarker[] {
  const markers: LiveChartMarker[] = [];
  const partialCloses = partialBrokerCloses(fills);
  const signalIds = new Set(signals.map((signal) => signal.signal_id));
  for (const signal of signals) {
    const parts = partialCloses.get(signal.signal_id);
    if (parts) {
      markers.push(...parts.map(fillMarker));
      continue;
    }
    const filled = fillPriceIsUsable(signal);
    const time = resolveExitChartTime(filled ? signal.execution_time : 0, signal.signal_time);
    if (time === null) continue;
    const signalPrice = signalPriceIsUsable(signal.theoretical_price)
      ? signal.theoretical_price
      : null;
    const rawQty = signal.filled_qty ?? signal.signal_metadata?.qty;
    markers.push({
      id: signal.signal_id,
      time,
      side: String(signal.action || "").toLowerCase() === "sell" ? "SELL" : "BUY",
      filled,
      qty: typeof rawQty === "number" && Number.isFinite(rawQty) ? rawQty : null,
      price: filled ? signal.actual_price : signalPrice,
    });
  }
  for (const fill of fills) {
    if (!signalIds.has(fill.signal_id) && fillPriceIsUsable(fill)) markers.push(fillMarker(fill));
  }
  return markers.sort((left, right) => left.time - right.time);
}

/** Signals whose stop and target may still apply: not a broker close, and not closed by one. */
export function signalsWithOpenLevels(signals: readonly LiveSignalLog[]): LiveSignalLog[] {
  const closed = new Set(
    signals
      .filter((signal) => signal.source === BROKER_CLOSE_SOURCE)
      .map((signal) => String(signal.signal_metadata?.parent_signal_id ?? "")),
  );
  return signals.filter(
    (signal) => signal.source !== BROKER_CLOSE_SOURCE && !closed.has(signal.signal_id),
  );
}

export interface LiveBarsWindow {
  firstTime: number;
  /** End of the newest bar: a marker after it has no candle to sit on. */
  endTime: number;
}

/** The time range the loaded bars cover, or null without bars. */
export function liveBarsWindow(
  bars: readonly Pick<LiveQuoteBar, "time">[],
): LiveBarsWindow | null {
  const times = bars.map((bar) => bar.time).filter((time) => Number.isFinite(time) && time > 0);
  const firstTime = times.at(0);
  const lastTime = times.at(-1);
  if (firstTime === undefined || lastTime === undefined) return null;
  // The smallest step is the bar interval; weekends and gaps only make steps larger.
  let interval = Number.POSITIVE_INFINITY;
  for (let index = 1; index < times.length; index += 1) {
    const step = times[index] - times[index - 1];
    if (step > 0) interval = Math.min(interval, step);
  }
  if (!Number.isFinite(interval)) interval = 60;
  return { firstTime, endTime: lastTime + interval };
}

/**
 * What follows the time of the last bar under the chart. The server judges the
 * age; a closed market is stale too, so this states the age and no fault.
 */
export function liveBarsNote(
  quote: Pick<LiveQuoteResponse, "source" | "stale" | "last_bar_at">,
): string {
  const age = quote.stale ? ` · ${formatRelativeTime(quote.last_bar_at)}` : "";
  return `${age}${quote.source === "stored" ? " · stored bars, not live prices" : ""}`;
}

/** Bars that are not live prices must stand out; an old streamed bar is just a closed market. */
export function liveBarsNoteClass(quote: Pick<LiveQuoteResponse, "source">): string {
  return quote.source === "stored" ? "text-warning" : "text-muted-foreground";
}

/** Markers the loaded bars can carry; the chart would pin any other one to the first or last bar. */
export function markersInWindow(
  markers: readonly LiveChartMarker[],
  window: LiveBarsWindow | null,
): LiveChartMarker[] {
  if (window === null) return [];
  return markers.filter(({ time }) => time >= window.firstTime && time < window.endTime);
}
