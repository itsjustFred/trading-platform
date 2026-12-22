import { useEffect, useMemo, useRef, useState } from "react";
import {
  CandlestickSeries,
  ColorType,
  CrosshairMode,
  HistogramSeries,
  LineSeries,
  LineStyle,
  createChart,
  createSeriesMarkers,
} from "lightweight-charts";
import { isDirectional, styledLineData, type IndicatorLinePoint } from "../lib/indicatorLine";
import type {
  CandlestickData,
  HistogramData,
  IChartApi,
  IPriceLine,
  ISeriesApi,
  ISeriesMarkersPluginApi,
  LineData,
  MouseEventParams,
  SeriesMarker,
  Time,
  UTCTimestamp,
  WhitespaceData,
} from "lightweight-charts";

import { cn } from "../ui/cn";
import { CHART_COLORS, chartLocale } from "../ui/charts/chartTheme";
import {
  buildTradeMarkers,
  buildTradeSegment,
  centeredRange,
  formatAxisUtc,
  formatChartPrice,
  formatUtcTime,
  ohlcReadout,
  panelDecimals,
  panelGroupKey,
  segmentColor,
  tradeLevels,
  tradeZoomRange,
  type ChartTrade,
  type IndicatorLegendItem,
  type LogicalRange,
} from "../lib/tradeReplayChart";

export type TradingViewChartBar = {
  time: number;
  open: number;
  high: number;
  low: number;
  close: number;
  volume?: number;
};

export type TradingViewChartIndicator = {
  name: string;
  color: string;
  pane: "overlay" | "panel";
  autoDetected: boolean;
  lineStyle?: number;
  data: IndicatorLinePoint[];
};

type RangeMode = "trade" | "100" | "250" | "all";

const RANGE_BUTTONS: Array<{ mode: RangeMode; label: string; title: string }> = [
  { mode: "trade", label: "Trade", title: "Fit the selected trade with padding" },
  { mode: "100", label: "100 bars", title: "100 bars around the selected trade" },
  { mode: "250", label: "250 bars", title: "250 bars around the selected trade" },
  { mode: "all", label: "All", title: "The whole backtest" },
];

interface TradingViewChartProps {
  candles: TradingViewChartBar[];
  trades: ChartTrade[];
  indicators: TradingViewChartIndicator[];
  activeNr: number | null;
  symbol: string;
  timeframe: string;
  priceDecimals: number;
  height?: number;
  dataTestId?: string;
  isFullscreen?: boolean;
  onToggleFullscreen?: () => void;
  onSelectTrade?: (nr: number) => void;
}

interface HoverState {
  time: number;
  tooltip: string | null;
  x: number;
  y: number;
  width: number;
}

const TOOLTIP_WIDTH = 220;

const asTime = (value: number) => value as UTCTimestamp;

/** Effect cleanups run after the chart effect's own cleanup removed the chart; skip series of a removed chart. */
function removeSeriesSafely(
  chartRef: { current: IChartApi | null },
  chart: IChartApi,
  series: ISeriesApi<"Line", Time>,
) {
  if (chartRef.current === chart) chart.removeSeries(series);
}

function applyRange(chart: IChartApi, range: LogicalRange | null, mode: RangeMode) {
  if (mode === "all" || !range) {
    chart.timeScale().fitContent();
    return;
  }
  chart.timeScale().setVisibleLogicalRange(range);
}

export function TradingViewChart({
  candles,
  trades,
  indicators,
  activeNr,
  symbol,
  timeframe,
  priceDecimals,
  height = 560,
  dataTestId = "trade-chart-canvas",
  isFullscreen = false,
  onToggleFullscreen,
  onSelectTrade,
}: Readonly<TradingViewChartProps>) {
  const containerRef = useRef<HTMLDivElement>(null);
  const chartRef = useRef<IChartApi | null>(null);
  const candleSeriesRef = useRef<ISeriesApi<"Candlestick", Time> | null>(null);
  const volumeSeriesRef = useRef<ISeriesApi<"Histogram", Time> | null>(null);
  const markersRef = useRef<ISeriesMarkersPluginApi<Time> | null>(null);
  const segmentSeriesRef = useRef<Map<number, ISeriesApi<"Line", Time>>>(new Map());
  const entryLineRef = useRef<IPriceLine | null>(null);
  const markerDetailsRef = useRef<Map<string, string>>(new Map());
  const onSelectTradeRef = useRef(onSelectTrade);

  const [rangeMode, setRangeMode] = useState<RangeMode>("trade");
  const [showVolume, setShowVolume] = useState(false);
  const [hidden, setHidden] = useState<ReadonlySet<string>>(new Set());
  const [hover, setHover] = useState<HoverState | null>(null);

  useEffect(() => {
    onSelectTradeRef.current = onSelectTrade;
  }, [onSelectTrade]);

  const candleData = useMemo<CandlestickData<Time>[]>(
    () =>
      candles.map((bar) => ({
        time: asTime(bar.time),
        open: bar.open,
        high: bar.high,
        low: bar.low,
        close: bar.close,
      })),
    [candles],
  );
  const times = useMemo(() => candles.map((bar) => bar.time), [candles]);
  const barByTime = useMemo(() => new Map(candles.map((bar) => [bar.time, bar])), [candles]);

  const activeTrade = useMemo(
    () => trades.find((trade) => trade.nr === activeNr) ?? null,
    [trades, activeNr],
  );
  const markers = useMemo(
    () => buildTradeMarkers(trades, { times, activeNr, decimals: priceDecimals }),
    [trades, times, activeNr, priceDecimals],
  );

  const valuesByIndicator = useMemo(() => {
    const map = new Map<string, Map<number, number>>();
    for (const indicator of indicators) {
      const values = new Map<number, number>();
      for (const point of indicator.data) {
        if (point.value !== null && Number.isFinite(point.value)) values.set(point.time, point.value);
      }
      map.set(indicator.name, values);
    }
    return map;
  }, [indicators]);

  const legendItems = useMemo<IndicatorLegendItem[]>(
    () =>
      indicators.map((indicator) => ({
        name: indicator.name,
        color: indicator.color,
        pane: indicator.pane,
        autoDetected: indicator.autoDetected,
        directional: isDirectional(indicator.data),
      })),
    [indicators],
  );

  // The chart itself: created once, sized by the container, torn down on unmount.
  useEffect(() => {
    const container = containerRef.current;
    if (!container) return;
    const chart = createChart(container, {
      autoSize: true,
      localization: {
        locale: chartLocale(),
        timeFormatter: (time: Time) => formatAxisUtc(Number(time)),
      },
      layout: {
        background: { type: ColorType.Solid, color: "transparent" },
        textColor: CHART_COLORS.text,
        fontSize: 11,
        attributionLogo: false,
        panes: { separatorColor: CHART_COLORS.border, separatorHoverColor: CHART_COLORS.primary, enableResize: true },
      },
      grid: { vertLines: { color: CHART_COLORS.grid }, horzLines: { color: CHART_COLORS.grid } },
      crosshair: { mode: CrosshairMode.Normal },
      rightPriceScale: { borderColor: CHART_COLORS.border, scaleMargins: { top: 0.16, bottom: 0.08 } },
      timeScale: { borderColor: CHART_COLORS.border, timeVisible: true, rightOffset: 6 },
    });
    const candleSeries = chart.addSeries(CandlestickSeries, {
      upColor: CHART_COLORS.success,
      downColor: CHART_COLORS.danger,
      wickUpColor: CHART_COLORS.success,
      wickDownColor: CHART_COLORS.danger,
      borderVisible: false,
      priceLineVisible: false,
      lastValueVisible: false,
    });
    const volumeSeries = chart.addSeries(HistogramSeries, {
      priceScaleId: "volume",
      priceFormat: { type: "volume" },
      lastValueVisible: false,
      priceLineVisible: false,
    });
    chart.priceScale("volume").applyOptions({ scaleMargins: { top: 0.82, bottom: 0 }, borderVisible: false });

    chartRef.current = chart;
    candleSeriesRef.current = candleSeries;
    volumeSeriesRef.current = volumeSeries;
    markersRef.current = createSeriesMarkers(candleSeries, []);

    const onMove = (param: MouseEventParams<Time>) => {
      if (param.time === undefined || !param.point) {
        setHover(null);
        return;
      }
      const hoveredId = typeof param.hoveredObjectId === "string" ? param.hoveredObjectId : null;
      const tooltip = hoveredId ? (markerDetailsRef.current.get(hoveredId) ?? null) : null;
      const next: HoverState = {
        time: Number(param.time),
        tooltip,
        x: param.point.x,
        y: param.point.y,
        width: container.clientWidth,
      };
      setHover((previous) =>
        previous && previous.time === next.time && previous.tooltip === next.tooltip && !tooltip ? previous : next,
      );
    };
    const onClick = (param: MouseEventParams<Time>) => {
      const hoveredId = typeof param.hoveredObjectId === "string" ? param.hoveredObjectId : "";
      const match = /^(?:entry|exit)-(\d+)/.exec(hoveredId);
      if (match) onSelectTradeRef.current?.(Number(match[1]));
    };
    chart.subscribeCrosshairMove(onMove);
    chart.subscribeClick(onClick);

    const segments = segmentSeriesRef.current;
    return () => {
      chart.unsubscribeCrosshairMove(onMove);
      chart.unsubscribeClick(onClick);
      chart.remove();
      chartRef.current = null;
      candleSeriesRef.current = null;
      volumeSeriesRef.current = null;
      markersRef.current = null;
      entryLineRef.current = null;
      segments.clear();
    };
  }, []);

  useEffect(() => {
    candleSeriesRef.current?.applyOptions({
      priceFormat: { type: "price", precision: priceDecimals, minMove: 1 / 10 ** priceDecimals },
    });
  }, [priceDecimals]);

  useEffect(() => {
    candleSeriesRef.current?.setData(candleData);
  }, [candleData]);

  useEffect(() => {
    const series = volumeSeriesRef.current;
    if (!series) return;
    const data: HistogramData<Time>[] = showVolume
      ? candles.map((bar) => ({
          time: asTime(bar.time),
          value: bar.volume ?? 0,
          color: bar.close >= bar.open ? CHART_COLORS.successFill : CHART_COLORS.dangerFill,
        }))
      : [];
    series.setData(data);
  }, [candles, showVolume]);

  // Indicators: overlays share the price pane, each panel group gets its own pane below it.
  useEffect(() => {
    const chart = chartRef.current;
    if (!chart) return;
    const added: ISeriesApi<"Line", Time>[] = [];
    const paneByGroup = new Map<string, number>();
    const barTimes = new Set(times);
    for (const indicator of indicators) {
      if (hidden.has(indicator.name)) continue;
      let paneIndex = 0;
      if (indicator.pane === "panel") {
        const group = panelGroupKey(indicator.name);
        if (!paneByGroup.has(group)) paneByGroup.set(group, paneByGroup.size + 1);
        paneIndex = paneByGroup.get(group) ?? 1;
      }
      const series = chart.addSeries(
        LineSeries,
        {
          color: indicator.color,
          lineWidth: 2,
          lineStyle: (indicator.lineStyle as LineStyle | undefined) ?? LineStyle.Solid,
          priceLineVisible: false,
          lastValueVisible: indicator.pane === "panel",
          crosshairMarkerVisible: false,
          title: indicator.pane === "panel" ? indicator.name : "",
          // Panel values (ATR) are price-sized; RSI-like oscillators are 0-100.
          priceFormat:
            indicator.pane === "panel"
              ? {
                  type: "price",
                  precision: panelDecimals(indicator.name, priceDecimals),
                  minMove: 1 / 10 ** panelDecimals(indicator.name, priceDecimals),
                }
              : undefined,
        },
        paneIndex,
      );
      const data: Array<LineData<Time> | WhitespaceData<Time>> = styledLineData(
        indicator.data.filter((point) => barTimes.has(point.time)),
      ).map((point) => ({ ...point, time: asTime(point.time) }));
      series.setData(data);
      added.push(series);
    }
    const panes = chart.panes();
    panes[0]?.setStretchFactor(paneByGroup.size > 0 ? 3 : 1);
    panes.slice(1).forEach((pane) => pane.setStretchFactor(1));
    return () => {
      for (const series of added) removeSeriesSafely(chartRef, chart, series);
    };
  }, [indicators, hidden, times, priceDecimals]);

  // One entry-to-exit line per trade, so the whole backtest reads at a glance.
  useEffect(() => {
    const chart = chartRef.current;
    if (!chart) return;
    const created = segmentSeriesRef.current;
    for (const trade of trades) {
      const points = buildTradeSegment(trade, times);
      if (!points) continue;
      const series = chart.addSeries(LineSeries, {
        color: segmentColor(trade),
        lineWidth: 1,
        lineStyle: LineStyle.Dashed,
        priceLineVisible: false,
        lastValueVisible: false,
        crosshairMarkerVisible: false,
      });
      series.setData(points.map((point) => ({ time: asTime(point.time), value: point.value })));
      created.set(trade.nr, series);
    }
    return () => {
      for (const series of created.values()) removeSeriesSafely(chartRef, chart, series);
      created.clear();
    };
  }, [trades, times]);

  // Selected trade: highlight its segment and mark entry/exit on the price axis.
  useEffect(() => {
    for (const [nr, series] of segmentSeriesRef.current) {
      const selected = nr === activeNr;
      series.applyOptions({
        lineWidth: selected ? 2 : 1,
        lineStyle: selected ? LineStyle.Solid : LineStyle.Dashed,
        lastValueVisible: selected,
        title: selected ? "Exit" : "",
        visible: activeNr === null || selected || trades.length <= 120,
      });
    }
  }, [activeNr, trades, times]);

  // SL (and TP, when the run recorded one) of the selected trade, drawn over its holding period.
  useEffect(() => {
    const chart = chartRef.current;
    const candleSeries = candleSeriesRef.current;
    if (!chart || !candleSeries) return;
    const added: ISeriesApi<"Line", Time>[] = [];
    if (entryLineRef.current) {
      candleSeries.removePriceLine(entryLineRef.current);
      entryLineRef.current = null;
    }
    if (activeTrade) {
      entryLineRef.current = candleSeries.createPriceLine({
        price: activeTrade.entry_price,
        color: CHART_COLORS.primary,
        lineVisible: false,
        axisLabelVisible: true,
        title: "Entry",
      });
      const span = buildTradeSegment(activeTrade, times);
      for (const level of tradeLevels(activeTrade)) {
        if (!span) continue;
        const series = chart.addSeries(LineSeries, {
          color: level.label === "SL" ? CHART_COLORS.danger : CHART_COLORS.success,
          lineWidth: 1,
          lineStyle: LineStyle.Dotted,
          priceLineVisible: false,
          lastValueVisible: true,
          crosshairMarkerVisible: false,
          title: level.label,
        });
        series.setData([
          { time: asTime(span[0].time), value: level.price },
          { time: asTime(span[1].time), value: level.price },
        ]);
        added.push(series);
      }
    }
    return () => {
      for (const series of added) removeSeriesSafely(chartRef, chart, series);
    };
  }, [activeTrade, times]);

  useEffect(() => {
    const plugin = markersRef.current;
    if (!plugin) return;
    markerDetailsRef.current = new Map(markers.map((marker) => [marker.id, marker.detail]));
    plugin.setMarkers(
      markers.map(
        (marker): SeriesMarker<Time> => ({
          id: marker.id,
          time: asTime(marker.time),
          position: marker.position,
          price: marker.price,
          shape: marker.shape,
          color: marker.color,
          text: marker.text,
          size: marker.tradeNr === activeNr ? 1.4 : 0.9,
        }),
      ),
    );
  }, [markers, activeNr]);

  // Visible window: follows the selected trade and the chosen range, after data is in place.
  useEffect(() => {
    const chart = chartRef.current;
    if (!chart || times.length === 0) return;
    let range: LogicalRange | null = null;
    if (activeTrade) {
      if (rangeMode === "trade") {
        range = tradeZoomRange(times, activeTrade.entry_time, activeTrade.exit_time);
      } else if (rangeMode !== "all") {
        range = centeredRange(times, activeTrade.entry_time, Number(rangeMode));
      }
    } else if (rangeMode !== "all") {
      range = centeredRange(times, times[times.length - 1], Number(rangeMode === "trade" ? "250" : rangeMode));
    }
    applyRange(chart, range, rangeMode);
  }, [activeTrade, rangeMode, times]);

  const readoutTime = hover?.time ?? activeTrade?.entry_time ?? null;
  const readoutBar = readoutTime === null ? undefined : barByTime.get(readoutTime);
  const readout = readoutBar ? ohlcReadout(readoutBar) : null;
  const readoutLabel = hover ? "" : "Entry bar";
  const autoDetectedCount = indicators.filter((indicator) => indicator.autoDetected).length;
  const allAutoDetected = indicators.length > 0 && autoDetectedCount === indicators.length;
  const toggleHidden = (name: string) =>
    setHidden((previous) => {
      const next = new Set(previous);
      if (next.has(name)) next.delete(name);
      else next.add(name);
      return next;
    });
  const buttonClass = (active: boolean) =>
    cn(
      "rounded-md border px-2.5 py-1 text-xs font-medium transition-colors",
      active
        ? "border-primary/50 bg-primary/15 text-primary"
        : "border-border bg-card text-muted-foreground hover:text-foreground",
    );

  return (
    <div className="flex flex-col gap-2">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex flex-wrap items-center gap-1.5" role="group" aria-label="Visible range">
          {RANGE_BUTTONS.map((button) => (
            <button
              key={button.mode}
              type="button"
              title={button.title}
              aria-pressed={rangeMode === button.mode}
              className={buttonClass(rangeMode === button.mode)}
              onClick={() => setRangeMode(button.mode)}
            >
              {button.label}
            </button>
          ))}
        </div>
        <div className="flex flex-wrap items-center gap-1.5">
          <button
            type="button"
            aria-pressed={showVolume}
            className={buttonClass(showVolume)}
            onClick={() => setShowVolume((value) => !value)}
          >
            Volume
          </button>
          {onToggleFullscreen ? (
            <button type="button" className={buttonClass(false)} onClick={onToggleFullscreen}>
              {isFullscreen ? "Exit fullscreen" : "Fullscreen"}
            </button>
          ) : null}
        </div>
      </div>

      <div className="relative overflow-hidden rounded-md border border-border" style={{ height }}>
        <div ref={containerRef} data-testid={dataTestId} className="absolute inset-0" />

        <div className="pointer-events-none absolute left-2 top-2 z-10 flex max-w-[calc(100%-5rem)] flex-col gap-1 text-[11px]">
          <div className="flex flex-wrap items-center gap-x-3 gap-y-0.5 font-mono tabular-nums" data-testid="chart-readout">
            <span className="font-sans font-semibold text-foreground">
              {symbol} · {timeframe}
            </span>
            {readout ? (
              <>
                <span className="text-muted-foreground">
                  O <span className="text-foreground">{formatChartPrice(readout.open, priceDecimals)}</span>
                </span>
                <span className="text-muted-foreground">
                  H <span className="text-foreground">{formatChartPrice(readout.high, priceDecimals)}</span>
                </span>
                <span className="text-muted-foreground">
                  L <span className="text-foreground">{formatChartPrice(readout.low, priceDecimals)}</span>
                </span>
                <span className="text-muted-foreground">
                  C <span className="text-foreground">{formatChartPrice(readout.close, priceDecimals)}</span>
                </span>
                {readout.changePct !== null ? (
                  <span className={readout.changePct >= 0 ? "text-success" : "text-destructive"}>
                    {readout.changePct >= 0 ? "+" : "−"}
                    {Math.abs(readout.changePct).toFixed(2)}%
                  </span>
                ) : null}
                <span className="font-sans text-muted-foreground">
                  {readoutLabel ? `${readoutLabel} · ` : ""}
                  {formatUtcTime(readoutTime)}
                </span>
              </>
            ) : null}
          </div>
          {legendItems.length > 0 ? (
            <ul className="pointer-events-auto flex flex-wrap items-center gap-x-3 gap-y-0.5" data-testid="chart-legend">
              {allAutoDetected ? (
                <li
                  className="rounded border border-border px-1 text-[9px] uppercase tracking-wide text-muted-foreground"
                  title="Derived from the strategy source and the run's parameters, not recorded by the backtest"
                >
                  auto-detected
                </li>
              ) : null}
              {legendItems.map((item) => {
                const off = hidden.has(item.name);
                const value =
                  readoutTime === null ? undefined : valuesByIndicator.get(item.name)?.get(readoutTime);
                return (
                  <li key={item.name}>
                    <button
                      type="button"
                      onClick={() => toggleHidden(item.name)}
                      title={off ? "Show on chart" : "Hide from chart"}
                      className={cn("flex items-center gap-1.5 hover:text-foreground", off && "opacity-40")}
                    >
                      <span
                        className="inline-block h-0.5 w-3 rounded"
                        style={{
                          background: item.directional
                            ? `linear-gradient(90deg, ${CHART_COLORS.success} 50%, ${CHART_COLORS.danger} 50%)`
                            : item.color,
                        }}
                      />
                      <span className="text-foreground">{item.name}</span>
                      {value !== undefined && !off ? (
                        <span className="font-mono tabular-nums text-muted-foreground">
                          {formatChartPrice(value, item.pane === "panel" ? panelDecimals(item.name, priceDecimals) : priceDecimals + 1)}
                        </span>
                      ) : null}
                      {item.autoDetected && !allAutoDetected ? (
                        <span
                          className="rounded border border-border px-1 text-[9px] uppercase tracking-wide text-muted-foreground"
                          title="Derived from the strategy source and the run's parameters, not recorded by the backtest"
                        >
                          auto-detected
                        </span>
                      ) : null}
                    </button>
                  </li>
                );
              })}
            </ul>
          ) : null}
        </div>

        {hover?.tooltip ? (
          <div
            className="pointer-events-none absolute z-20 whitespace-pre-line rounded-md border border-border bg-card px-2.5 py-2 text-[11px] leading-snug text-foreground shadow-lg"
            style={{
              width: TOOLTIP_WIDTH,
              left: Math.max(8, Math.min(hover.x + 14, hover.width - TOOLTIP_WIDTH - 70)),
              top: Math.max(8, hover.y + 14),
            }}
          >
            {hover.tooltip}
          </div>
        ) : null}
      </div>

      <p className="text-[11px] text-muted-foreground">
        Candles: bid. Fills include spread/slippage, so a fill can sit slightly outside its candle. Times in UTC.
        {autoDetectedCount > 0
          ? " Indicators marked auto-detected are derived from the strategy source and this run's parameters."
          : ""}
      </p>
    </div>
  );
}

export default TradingViewChart;
