import { useEffect, useMemo, useRef } from "react";
import {
  CandlestickSeries,
  ColorType,
  createChart,
  createSeriesMarkers,
  CrosshairMode,
  HistogramSeries,
  LineStyle,
} from "lightweight-charts";
import type {
  IChartApi,
  IPriceLine,
  ISeriesApi,
  ISeriesMarkersPluginApi,
  Time,
  UTCTimestamp,
} from "lightweight-charts";

import { signalsWithOpenLevels } from "../../lib/liveChart";
import { toChartTime } from "../../lib/liveChartTime";
import { inferPriceDecimals } from "../../lib/tradeReplayChart";
import type { LiveQuoteBar, LiveSignalLog } from "../../api/types";
import { CHART_COLORS, chartLocale } from "../../ui";

export type TradeMarker = {
  id: string;
  time: Time;
  position: "aboveBar" | "belowBar";
  color: string;
  shape: "arrowUp" | "arrowDown";
  text: string;
};

const CHART_HEIGHT = 470;
const DEFAULT_BARS_LIMIT = 500;
/** Stop-loss and take-profit lines drawn for the newest signals of the symbol. */
const PRICE_LINE_SIGNALS = 10;

/** Candles, volume, trade markers and SL/TP lines for one symbol. */
export function LiveCandlestickChart({
  symbol,
  bars,
  signals,
  markers,
}: Readonly<{
  symbol: string;
  bars: LiveQuoteBar[];
  signals: LiveSignalLog[];
  markers: TradeMarker[];
}>) {
  const containerRef = useRef<HTMLDivElement>(null);
  const chartRef = useRef<IChartApi | null>(null);
  const candleSeriesRef = useRef<ISeriesApi<"Candlestick", Time> | null>(null);
  const volumeSeriesRef = useRef<ISeriesApi<"Histogram", Time> | null>(null);
  const markersRef = useRef<ISeriesMarkersPluginApi<Time> | null>(null);
  const priceLinesRef = useRef<IPriceLine[]>([]);

  const normalizedBars = useMemo(
    () =>
      bars
        .slice(-DEFAULT_BARS_LIMIT)
        .map((bar) => ({
          time: toChartTime(bar.time),
          open: finiteOr(bar.open, 0),
          high: finiteOr(bar.high, 0),
          low: finiteOr(bar.low, 0),
          close: finiteOr(bar.close, 0),
          volume: finiteOr(bar.volume, 0),
        }))
        .filter((bar) => bar.time !== null)
        .map((bar) => ({
          time: bar.time as UTCTimestamp,
          open: bar.open,
          high: bar.high,
          low: bar.low,
          close: bar.close,
          volume: bar.volume,
        })),
    [bars],
  );

  useEffect(() => {
    if (!containerRef.current) return;
    const container = containerRef.current;
    if (chartRef.current) {
      chartRef.current.remove();
      chartRef.current = null;
    }

    const chart = createChart(container, {
      width: container.clientWidth || 960,
      height: CHART_HEIGHT,
      localization: { locale: chartLocale() },
      layout: {
        background: { type: ColorType.Solid, color: "transparent" },
        textColor: CHART_COLORS.text,
        fontSize: 11,
        attributionLogo: false,
      },
      grid: {
        vertLines: { color: CHART_COLORS.grid },
        horzLines: { color: CHART_COLORS.grid },
      },
      crosshair: { mode: CrosshairMode.Normal },
      rightPriceScale: { borderColor: CHART_COLORS.border },
      timeScale: {
        borderColor: CHART_COLORS.border,
        timeVisible: true,
        secondsVisible: false,
      },
    });

    const candleSeries = chart.addSeries(CandlestickSeries, {
      upColor: CHART_COLORS.success,
      downColor: CHART_COLORS.danger,
      wickUpColor: CHART_COLORS.success,
      wickDownColor: CHART_COLORS.danger,
      borderVisible: false,
      priceLineVisible: false,
    });
    const volumeSeries = chart.addSeries(HistogramSeries, {
      priceFormat: { type: "volume" },
      color: CHART_COLORS.primary,
      priceScaleId: "",
      lastValueVisible: false,
      priceLineVisible: false,
    });
    volumeSeries.priceScale().applyOptions({
      scaleMargins: {
        top: 0.8,
        bottom: 0,
      },
    });

    chartRef.current = chart;
    candleSeriesRef.current = candleSeries;
    volumeSeriesRef.current = volumeSeries;
    markersRef.current = createSeriesMarkers(candleSeries, []);

    const resizeObserver = new ResizeObserver(() => {
      if (container.clientWidth > 0) {
        chart.resize(container.clientWidth, CHART_HEIGHT);
      }
    });
    resizeObserver.observe(container);

    return () => {
      resizeObserver.disconnect();
      chart.remove();
      chartRef.current = null;
      candleSeriesRef.current = null;
      volumeSeriesRef.current = null;
      markersRef.current = null;
      priceLinesRef.current = [];
    };
  }, []);

  useEffect(() => {
    const candle = candleSeriesRef.current;
    const volume = volumeSeriesRef.current;
    const chart = chartRef.current;
    if (!candle || !volume || !chart) return;

    const decimals = inferPriceDecimals(normalizedBars.slice(-50).map((bar) => bar.close));
    candle.applyOptions({
      priceFormat: { type: "price", precision: decimals, minMove: 10 ** -decimals },
    });
    candle.setData(
      normalizedBars.map((bar) => ({
        time: bar.time,
        open: bar.open,
        high: bar.high,
        low: bar.low,
        close: bar.close,
      })),
    );
    volume.setData(
      normalizedBars.map((bar) => ({
        time: bar.time,
        value: bar.volume,
        color: bar.close >= bar.open ? CHART_COLORS.successFill : CHART_COLORS.dangerFill,
      })),
    );
    chart.timeScale().fitContent();
  }, [normalizedBars, symbol]);

  useEffect(() => {
    const markerPrimitive = markersRef.current;
    if (!markerPrimitive) return;
    markerPrimitive.setMarkers(
      markers.map((entry) => ({
        id: entry.id,
        time: entry.time,
        position: entry.position,
        color: entry.color,
        shape: entry.shape,
        text: entry.text,
      })),
    );
  }, [markers]);

  useEffect(() => {
    const candle = candleSeriesRef.current;
    if (!candle) return;
    for (const line of priceLinesRef.current) {
      candle.removePriceLine(line);
    }
    priceLinesRef.current = [];

    const latestSignals = signalsWithOpenLevels(signals)
      .filter((entry) => entry.symbol.toUpperCase() === symbol.toUpperCase())
      .slice(0, PRICE_LINE_SIGNALS);
    for (const signal of latestSignals) {
      const metadata = signal.signal_metadata ?? {};
      const stopLoss = Number(metadata.stop_loss ?? metadata.sl_price ?? metadata.resolved_stop_loss);
      const takeProfit = Number(metadata.take_profit ?? metadata.tp_price);
      if (Number.isFinite(stopLoss) && stopLoss > 0) {
        priceLinesRef.current.push(
          candle.createPriceLine({
            price: stopLoss,
            color: CHART_COLORS.danger,
            lineWidth: 1,
            lineStyle: LineStyle.Dashed,
            axisLabelVisible: true,
            title: "SL",
          }),
        );
      }
      if (Number.isFinite(takeProfit) && takeProfit > 0) {
        priceLinesRef.current.push(
          candle.createPriceLine({
            price: takeProfit,
            color: CHART_COLORS.success,
            lineWidth: 1,
            lineStyle: LineStyle.Dashed,
            axisLabelVisible: true,
            title: "TP",
          }),
        );
      }
    }
  }, [signals, symbol]);

  return (
    <div className="relative">
      <div ref={containerRef} className="h-[470px] w-full" />
      {!symbol ? (
        <div className="pointer-events-none absolute inset-0 grid place-items-center rounded-md bg-background/60 text-sm text-muted-foreground">
          Select a symbol to stream live bars.
        </div>
      ) : null}
    </div>
  );
}

function finiteOr(value: unknown, fallback: number): number {
  if (typeof value === "number" && Number.isFinite(value)) return value;
  if (typeof value === "string") {
    const numeric = Number(value);
    if (Number.isFinite(numeric)) return numeric;
  }
  return fallback;
}
