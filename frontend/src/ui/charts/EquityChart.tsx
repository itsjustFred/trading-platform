import { useEffect, useRef, useState } from "react";
import {
  AreaSeries,
  ColorType,
  CrosshairMode,
  LineSeries,
  createChart,
  type Time,
  type TickMarkType,
} from "lightweight-charts";

import {
  DRAWDOWN_UNIT_STORAGE_KEY,
  drawdownSeries,
  formatDrawdown,
  parseDrawdownUnit,
  type DrawdownUnit,
} from "../../lib/drawdown.ts";
import { formatTimeTick } from "../../lib/chartTicks.ts";
import { cn } from "../cn";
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

function readStoredUnit(): DrawdownUnit {
  try {
    return parseDrawdownUnit(window.localStorage.getItem(DRAWDOWN_UNIT_STORAGE_KEY));
  } catch {
    return "percent";
  }
}

/** Drawdown unit shared by every chart, persisted in localStorage (default %). */
function useDrawdownUnit(): [DrawdownUnit, (unit: DrawdownUnit) => void] {
  const [unit, setUnit] = useState<DrawdownUnit>(readStoredUnit);
  const update = (next: DrawdownUnit) => {
    setUnit(next);
    try {
      window.localStorage.setItem(DRAWDOWN_UNIT_STORAGE_KEY, next);
    } catch {
      /* storage unavailable (private mode): the choice just is not persisted */
    }
  };
  return [unit, update];
}

const usd = (value: number) => `$${value.toLocaleString("en-US", { maximumFractionDigits: 0 })}`;
const NO_OVERLAYS: EquityChartOverlay[] = [];

type EquityInput = ReadonlyArray<Partial<EquityChartPoint>>;
const normalizedSeriesCache = new WeakMap<EquityInput, EquityChartPoint[]>();

/**
 * normalizeEquitySeries per distinct input array: the same array is read in the
 * render body, the chart effect and the overlay legend, so sorting it once per
 * array instead of per call keeps a 20k-point render cheap. Callers must not
 * mutate the array in place (same contract as useMemo/useEffect deps).
 */
function normalizeOnce(points: EquityInput | null | undefined): EquityChartPoint[] {
  if (!Array.isArray(points)) return [];
  const cached = normalizedSeriesCache.get(points);
  if (cached) return cached;
  const normalized = normalizeEquitySeries(points);
  normalizedSeriesCache.set(points, normalized);
  return normalized;
}

/**
 * Interactive equity curve: area series, optional drawdown in its own pane
 * below (shared time axis and crosshair, switchable between % and $), optional
 * overlays (benchmark, components) with a legend, hover tooltip with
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
  const hasData = normalizeOnce(data).length > 0;
  const [unit, setUnit] = useDrawdownUnit();

  useEffect(() => {
    const container = containerRef.current;
    const series = normalizeOnce(data);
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
        tickMarkFormatter: (time: Time, tickType: TickMarkType) =>
          formatTimeTick(time as number | string | { year: number; month: number; day: number }, tickType),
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
      const points = normalizeOnce(overlay.data);
      if (points.length < 2) return;
      const scale = overlay.rebase && points[0].equity !== 0 ? first / points[0].equity : 1;
      const line = chart.addSeries(LineSeries, {
        color: overlay.color ?? CHART_COLORS.palette[(index + 1) % CHART_COLORS.palette.length],
        lineWidth: 1,
        lineStyle: 2,
        priceFormat: { type: "custom", formatter: formatValue },
      });
      line.setData(points.map((p) => ({ time: p.time as Time, value: p.equity * scale })));
    });

    // Drawdown lives in its own pane (index 1) with a shared time axis.
    const ddPoints = showDrawdown ? drawdownSeries(series, unit) : [];
    const drawdownByTime = new Map(ddPoints.map((p) => [p.time, p.value]));
    const ddFormat = (value: number) => formatDrawdown(value, unit, formatValue);
    if (showDrawdown) {
      const dd = chart.addSeries(
        AreaSeries,
        {
          lineColor: CHART_COLORS.danger,
          topColor: CHART_COLORS.dangerFill,
          bottomColor: CHART_COLORS.dangerFill,
          invertFilledArea: true,
          lineWidth: 1,
          priceFormat: { type: "custom", formatter: ddFormat },
          lastValueVisible: false,
          priceLineVisible: false,
        },
        1,
      );
      dd.setData(ddPoints.map((p) => ({ time: p.time as Time, value: p.value })));
      dd.priceScale().applyOptions({ scaleMargins: { top: 0.08, bottom: 0.05 }, entireTextOnly: true });
      const panes = chart.panes();
      panes[0]?.setStretchFactor(0.7);
      panes[1]?.setStretchFactor(0.3);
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
        dd: ddFormat(drawdownByTime.get(time) ?? 0),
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
  }, [data, overlays, height, showDrawdown, formatValue, timeVisible, unit]);

  if (!hasData) {
    return (
      <div className="flex items-center justify-center text-xs text-muted-foreground" style={{ height }}>
        No equity data for this run.
      </div>
    );
  }

  const series = normalizeOnce(data);
  const profitable = (series.at(-1)?.equity ?? 0) >= (series[0]?.equity ?? 0);
  const legend = [
    { label: "Equity", color: profitable ? CHART_COLORS.success : CHART_COLORS.danger },
    ...overlays
      .map((overlay, index) => ({
        label: overlay.label,
        color: overlay.color ?? CHART_COLORS.palette[(index + 1) % CHART_COLORS.palette.length],
        drawn: normalizeOnce(overlay.data).length >= 2,
      }))
      .filter((item) => item.drawn),
  ];

  return (
    <div className="relative">
      <div className="mb-1 flex flex-wrap items-center justify-between gap-2 text-[11px] text-muted-foreground">
        <ul className="flex flex-wrap items-center gap-x-3 gap-y-0.5" aria-label="Chart legend">
          {legend.map((item) => (
            <li key={item.label} className="flex items-center gap-1.5">
              <span className="inline-block h-0.5 w-3 rounded" style={{ background: item.color }} />
              {item.label}
            </li>
          ))}
        </ul>
        {showDrawdown ? (
          <div className="flex items-center gap-1" role="group" aria-label="Drawdown unit">
            <span className="uppercase tracking-wider">DD</span>
            {(["percent", "dollar"] as const).map((option) => (
              <button
                key={option}
                type="button"
                aria-pressed={unit === option}
                onClick={() => setUnit(option)}
                className={cn(
                  "h-5 min-w-6 rounded border px-1.5 font-mono text-[11px] transition-colors",
                  unit === option
                    ? "border-primary bg-primary/15 text-foreground"
                    : "border-border hover:text-foreground",
                )}
              >
                {option === "percent" ? "%" : "$"}
              </button>
            ))}
          </div>
        ) : null}
      </div>
      <div ref={containerRef} style={{ width: "100%", height }} />
      {tooltip ? (
        <div
          className="pointer-events-none absolute z-10 rounded-md border border-border bg-popover/95 px-2.5 py-1.5 font-mono text-[11px] shadow-lg"
          style={{ left: Math.min(tooltip.x + 14, (width || 800) - 170), top: Math.max(30, tooltip.y) }}
        >
          <div className="text-muted-foreground">{tooltip.date}</div>
          <div>Equity {tooltip.equity}</div>
          <div>Return {tooltip.ret}</div>
          {showDrawdown ? <div className="text-destructive">DD {tooltip.dd}</div> : null}
        </div>
      ) : null}
    </div>
  );
}
