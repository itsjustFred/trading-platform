import { memo, useLayoutEffect, useMemo, useRef, useState, type ComponentProps } from "react";

import { sparklineSeries } from "../lib/sparkline";
import { formatSignedPercent } from "../lib/statFormat";

/**
 * Sparkline — tiny SVG equity curve for card previews.
 * Green if last > first (profitable), red otherwise.
 */
export const Sparkline = memo(function Sparkline({
  data,
  width = 200,
  height = 50,
  trend,
  interactive = false,
  startDate,
  endDate,
}: Readonly<{
  data: number[];
  width?: number;
  height?: number;
  trend?: "up" | "down";
  interactive?: boolean;
  startDate?: string;
  endDate?: string;
}>): React.ReactElement | null {
  // Reduced to what the width can show; min/max come from a loop, never a
  // spread, so a six-figure balance history cannot overflow the call stack.
  const series = useMemo(
    () => sparklineSeries(Array.isArray(data) ? data : [], width),
    [data, width],
  );
  const normalized = series.values;
  const [hoverIndex, setHoverIndex] = useState<number | null>(null);

  // Drawdown of each point against the running peak up to that point.
  const drawdowns = useMemo(
    () =>
      normalized
        .reduce<{ peak: number; points: number[] }>(
          (acc, value) => {
            const peak = Math.max(acc.peak, value);
            acc.peak = peak;
            acc.points.push(
              !Number.isFinite(peak) || Math.abs(peak) < 1e-9
                ? 0
                : ((value - peak) / Math.abs(peak)) * 100,
            );
            return acc;
          },
          { peak: Number.NEGATIVE_INFINITY, points: [] },
        )
        .points,
    [normalized],
  );

  if (normalized.length < 2) return null;

  const { min, max } = series;
  const range = max - min || 1;
  const lastValue = normalized.at(-1) ?? normalized[0];
  const profitable =
    trend != null ? trend === "up" : lastValue >= normalized[0];
  const color = profitable ? "#3fb950" : "#f85149";

  const padding = 6;
  const points = normalized
    .map((v, i) => {
      const x = (i / (normalized.length - 1)) * width;
      const innerHeight = Math.max(1, height - padding * 2);
      const y = height - padding - ((v - min) / range) * innerHeight;
      return `${x},${y}`;
    })
    .join(" ");

  // Fill area under the line
  const fillPoints = `0,${height} ${points} ${width},${height}`;

  const hoverIdx =
    hoverIndex == null
      ? null
      : Math.max(0, Math.min(normalized.length - 1, hoverIndex));
  const hoverX =
    hoverIdx == null ? 0 : (hoverIdx / (normalized.length - 1)) * width;
  const hoverY =
    hoverIdx == null
      ? 0
      : height -
        padding -
        ((normalized[hoverIdx] - min) / range) *
          Math.max(1, height - padding * 2);
  const hoverValue = hoverIdx == null ? null : normalized[hoverIdx];
  const hoverDrawdown = hoverIdx == null ? null : drawdowns[hoverIdx];
  const baseValue = normalized[0];
  const hoverReturnPct =
    hoverValue == null ||
    !Number.isFinite(baseValue) ||
    Math.abs(baseValue) < 1e-12
      ? null
      : ((hoverValue - baseValue) / baseValue) * 100;
  const parsedStart = Date.parse(startDate || "");
  const parsedEnd = Date.parse(endDate || "");
  const hasDateRange =
    Number.isFinite(parsedStart) &&
    Number.isFinite(parsedEnd) &&
    parsedEnd >= parsedStart;
  let hoverDate = "";
  if (hoverIdx != null && hasDateRange) {
    hoverDate = new Date(
      parsedStart +
        ((parsedEnd - parsedStart) * hoverIdx) / (normalized.length - 1),
    )
      .toISOString()
      .slice(0, 10);
  }
  const hoverPointLabel = hoverIdx == null ? "" : `Point ${hoverIdx + 1}`;

  return (
    <div style={{ position: "relative", width, height, overflow: "visible" }}>
      <svg
        width={width}
        height={height}
        style={{ display: "block" }}
        onMouseMove={
          interactive
            ? (event) => {
                const rect = event.currentTarget.getBoundingClientRect();
                const relativeX = Math.max(
                  0,
                  Math.min(rect.width, event.clientX - rect.left),
                );
                const ratio = rect.width > 0 ? relativeX / rect.width : 0;
                setHoverIndex(Math.round(ratio * (normalized.length - 1)));
              }
            : undefined
        }
        onMouseLeave={interactive ? () => setHoverIndex(null) : undefined}
      >
        <line
          x1={0}
          x2={width}
          y1={
            height -
            padding -
            ((normalized[0] - min) / range) * Math.max(1, height - padding * 2)
          }
          y2={
            height -
            padding -
            ((normalized[0] - min) / range) * Math.max(1, height - padding * 2)
          }
          stroke="rgba(255,255,255,0.10)"
          strokeWidth="1"
        />
        <polygon points={fillPoints} fill={color} fillOpacity="0.08" />
        <polyline
          points={points}
          fill="none"
          stroke={color}
          strokeWidth="1.5"
          strokeLinejoin="round"
          strokeLinecap="round"
        />
        {interactive && hoverIdx != null ? (
          <>
            <line
              x1={hoverX}
              x2={hoverX}
              y1={padding}
              y2={height - padding}
              stroke="rgba(255,255,255,0.35)"
              strokeWidth="1"
              strokeDasharray="2 2"
            />
            <circle
              cx={hoverX}
              cy={hoverY}
              r={2.5}
              fill={color}
              stroke="rgba(15,23,42,0.85)"
              strokeWidth="1"
            />
          </>
        ) : null}
      </svg>
      {interactive && hoverValue != null ? (
        <div
          style={{
            position: "absolute",
            top: 4,
            left: Math.max(4, Math.min(width - 192, hoverX - 96)),
            background: "rgba(15, 23, 42, 0.96)",
            border: "1px solid rgba(148, 163, 184, 0.3)",
            borderRadius: 6,
            padding: "4px 6px",
            fontSize: "0.66rem",
            color: "#e5e7eb",
            pointerEvents: "none",
            whiteSpace: "nowrap",
          }}
        >
          <div>{hoverDate || hoverPointLabel}</div>
          <div>
            {hoverValue.toLocaleString("en-US", { maximumFractionDigits: 0 })}
            {hoverReturnPct != null
              ? ` · ${formatSignedPercent(hoverReturnPct)}`
              : ""}
            {hoverDrawdown != null ? ` · DD ${hoverDrawdown.toFixed(2)}%` : ""}
          </div>
        </div>
      ) : null}
    </div>
  );
});

/** Sparkline as wide as its container, following it on resize. */
export function FluidSparkline(props: Readonly<Omit<ComponentProps<typeof Sparkline>, "width">>) {
  const containerRef = useRef<HTMLDivElement>(null);
  const [width, setWidth] = useState(0);

  useLayoutEffect(() => {
    const container = containerRef.current;
    if (!container) return;
    const measure = () => setWidth(Math.floor(container.clientWidth));
    measure();
    const observer = new ResizeObserver(measure);
    observer.observe(container);
    return () => observer.disconnect();
  }, []);

  // min-w-0: the svg must never keep a shrinking card at its old width.
  return (
    <div ref={containerRef} className="w-full min-w-0" style={{ height: props.height }}>
      {width > 0 ? <Sparkline {...props} width={width} /> : null}
    </div>
  );
}
