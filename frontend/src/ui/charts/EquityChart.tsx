import { useEffect, useRef, useState } from "react";
import {
  AreaSeries,
  ColorType,
  CrosshairMode,
  HistogramSeries,
  LineSeries,
  createChart,
  type Time,
} from "lightweight-charts";

import { CHART_COLORS, chartLocale } from "./chartTheme";
import { normalizeEquitySeries, type EquityChartPoint } from "./equitySeries";

export interface EquityChartOverlay {
  label: string;
  data: EquityChartPoint[];
  /** Rescale the overlay so it starts at the main series' first value. */
  rebase?: boolean;
  color?: string;
}

interface Tooltip {
  x: number;
  y: number;
  date: string;
  equity: string;
  ret: string;
  dd: string;
}

const usd = (value: number) => `$${value.toLocaleString("en-US", { maximumFractionDigits: 0 })}`;
const NO_OVERLAYS: EquityChartOverlay[] = [];

/**
 * Interactive equity curve: area series, optional drawdown histogram in the
 * bottom band, optional overlays (benchmark, components), hover tooltip with
 * date / equity / return / drawdown.
 *
 * Pass `overlays` and `formatValue` as stable references (useMemo / module
 * constants): a new array per render rebuilds the chart.
 */
export function EquityChart({
  data,
  overlays = NO_OVERLAYS,
  height = 340,
  showDrawdown = true,
  formatValue = usd,
  timeVisible = false,
}: {
  data: EquityChartPoint[];
  overlays?: EquityChartOverlay[];
  height?: number;
  showDrawdown?: boolean;
  formatValue?: (value: number) => string;
  timeVisible?: boolean;
}) {
  const containerRef = useRef<HTMLDivElement>(null);
  const [tooltip, setTooltip] = useState<Tooltip | null>(null);
  const [width, setWidth] = useState(0);
  const hasData = normalizeEquitySeries(data).length > 0;

  useEffect(() => {
    const container = containerRef.current;
    const series = normalizeEquitySeries(data);
    if (!container || series.length === 0) return;

    const chart = createChart(container, {
      width: container.clientWidth || 800,
      height,
      localization: { locale: chartLocale() },
      layout: {
        background: { type: ColorType.Solid, color: "transparent" },
        textColor: CHART_COLORS.text,
        fontSize: 11,
        attributionLogo: false,
      },
      grid: { vertLines: { color: CHART_COLORS.grid }, horzLines: { color: CHART_COLORS.grid } },
      crosshair: { mode: CrosshairMode.Normal },
      // Fixed edges keep the first and last time labels inside the plot instead
      // of half-clipped at the frame; price margins keep the current-value tag
      // off the top and bottom tick labels.
      timeScale: {
        borderColor: CHART_COLORS.border,
        timeVisible,
        minBarSpacing: 0.05,
        fixLeftEdge: true,
        fixRightEdge: true,
      },
      rightPriceScale: {
        borderColor: CHART_COLORS.border,
        scaleMargins: { top: 0.1, bottom: 0.1 },
        // Drop the top/bottom labels that would be cut in half at the frame.
        entireTextOnly: true,
      },
    });

    const first = series[0].equity;
    const profit = (series.at(-1)?.equity ?? first) >= first;
    const main = chart.addSeries(AreaSeries, {
      lineColor: profit ? CHART_COLORS.success : CHART_COLORS.danger,
      topColor: profit ? CHART_COLORS.successFill : CHART_COLORS.dangerFill,
      bottomColor: "rgba(0,0,0,0)",
      lineWidth: 2,
      priceFormat: { type: "custom", formatter: formatValue },
    });
    main.setData(series.map((p) => ({ time: p.time as Time, value: p.equity })));

    overlays.forEach((overlay, index) => {
      const points = normalizeEquitySeries(overlay.data);
      if (points.length < 2) return;
      const scale = overlay.rebase && points[0].equity !== 0 ? first / points[0].equity : 1;
      const line = chart.addSeries(LineSeries, {
        color: overlay.color ?? CHART_COLORS.palette[(index + 1) % CHART_COLORS.palette.length],
        lineWidth: 1,
        lineStyle: 2,
        title: overlay.label,
        priceFormat: { type: "custom", formatter: formatValue },
      });
      line.setData(points.map((p) => ({ time: p.time as Time, value: p.equity * scale })));
    });

    // Running peak and drawdown per point, shared by histogram and tooltip.
    const drawdownByTime = new Map<number, number>();
    let peak = first;
    for (const point of series) {
      if (point.equity > peak) peak = point.equity;
      drawdownByTime.set(point.time, peak > 0 ? (point.equity - peak) / peak : 0);
    }

    if (showDrawdown) {
      const dd = chart.addSeries(HistogramSeries, {
        priceScaleId: "dd",
        priceFormat: { type: "custom", formatter: (v: number) => `${(v * 100).toFixed(1)}%` },
        lastValueVisible: false,
        priceLineVisible: false,
      });
      dd.setData(
        series.map((p) => {
          const value = drawdownByTime.get(p.time) ?? 0;
          return {
            time: p.time as Time,
            value,
            color: value < -0.1 ? "rgba(236,90,82,0.55)" : "rgba(236,90,82,0.28)",
          };
        }),
      );
      chart.priceScale("dd").applyOptions({ scaleMargins: { top: 0.85, bottom: 0 } });
    }

    chart.subscribeCrosshairMove((param) => {
      if (!param.time || !param.point) {
        setTooltip(null);
        return;
      }
      const hit = param.seriesData.get(main) as { value?: number } | undefined;
      if (!hit || typeof hit.value !== "number") {
        setTooltip(null);
        return;
      }
      const time = Number(param.time);
      setTooltip({
        x: param.point.x,
        y: param.point.y,
        date: new Date(time * 1000).toISOString().slice(0, timeVisible ? 16 : 10).replace("T", " "),
        equity: formatValue(hit.value),
        ret: first === 0 ? "—" : `${(((hit.value - first) / first) * 100).toFixed(2)}%`,
        dd: `${((drawdownByTime.get(time) ?? 0) * 100).toFixed(2)}%`,
      });
    });

    chart.timeScale().fitContent();
    const observer = new ResizeObserver(() => {
      if (container.clientWidth > 0) {
        chart.resize(container.clientWidth, height);
        setWidth(container.clientWidth);
      }
    });
    observer.observe(container);

    return () => {
      observer.disconnect();
      chart.remove();
    };
  }, [data, overlays, height, showDrawdown, formatValue, timeVisible]);

  if (!hasData) {
    return (
      <div className="flex items-center justify-center text-xs text-muted-foreground" style={{ height }}>
        No equity data for this run.
      </div>
    );
  }

  return (
    <div className="relative">
      <div ref={containerRef} style={{ width: "100%", height }} />
      {tooltip ? (
        <div
          className="pointer-events-none absolute z-10 rounded-md border border-border bg-popover/95 px-2.5 py-1.5 font-mono text-[11px] shadow-lg"
          style={{ left: Math.min(tooltip.x + 14, (width || 800) - 170), top: Math.max(4, tooltip.y - 70) }}
        >
          <div className="text-muted-foreground">{tooltip.date}</div>
          <div>Equity {tooltip.equity}</div>
          <div>Return {tooltip.ret}</div>
          <div className="text-destructive">DD {tooltip.dd}</div>
        </div>
      ) : null}
    </div>
  );
}
