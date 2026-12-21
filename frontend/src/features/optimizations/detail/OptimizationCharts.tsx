import {
  CartesianGrid,
  Legend,
  ReferenceLine,
  ResponsiveContainer,
  Scatter,
  ScatterChart,
  Tooltip,
  XAxis,
  YAxis,
} from "recharts";

import { singleDistinctX, type ScatterPoint } from "../../../lib/optimizationDetail";
import { CHART_COLORS } from "../../../ui";

const AXIS_TICK = { fill: CHART_COLORS.text, fontSize: 11 };
const MARGIN = { top: 8, right: 16, bottom: 8, left: 0 };

function formatTick(value: unknown): string {
  return typeof value === "number" ? value.toFixed(2) : String(value ?? "");
}

interface Segment {
  x: number;
  y: number;
}

/** Corners of the y = x line across every series, or `null` when there are no points. */
function diagonal(series: readonly ScatterPoint[][]): [Segment, Segment] | null {
  const all = series.flat();
  if (all.length === 0) return null;
  const low = Math.min(...all.map((point) => Math.min(point.x, point.y)));
  const high = Math.max(...all.map((point) => Math.max(point.x, point.y)));
  return [
    { x: low, y: low },
    { x: high, y: high },
  ];
}

/**
 * In-sample score (x) against validation and test (y). Points on the dashed
 * line score the same out of sample; points below it degrade.
 */
export function ComparisonScatter({
  validation,
  test,
  yLabel,
}: Readonly<{ validation: ScatterPoint[]; test: ScatterPoint[]; yLabel: string }>) {
  const line = diagonal([validation, test]);
  return (
    <div className="h-72 w-full">
      <ResponsiveContainer width="100%" height="100%" minWidth={0} minHeight={1} initialDimension={{ width: 320, height: 240 }}>
        <ScatterChart margin={MARGIN}>
          <CartesianGrid strokeDasharray="3 3" stroke={CHART_COLORS.grid} />
          <XAxis type="number" dataKey="x" name="In-sample" stroke={CHART_COLORS.text} tick={AXIS_TICK} tickFormatter={formatTick} />
          <YAxis type="number" dataKey="y" name={yLabel} stroke={CHART_COLORS.text} tick={AXIS_TICK} tickFormatter={formatTick} />
          <Tooltip cursor={{ strokeDasharray: "3 3" }} />
          <Legend wrapperStyle={{ fontSize: 11 }} />
          {line ? (
            <ReferenceLine segment={line} stroke={CHART_COLORS.border} strokeDasharray="4 4" ifOverflow="extendDomain" />
          ) : null}
          <Scatter name="Validation" data={validation} fill={CHART_COLORS.warning} />
          <Scatter name="Test" data={test} fill={CHART_COLORS.success} />
        </ScatterChart>
      </ResponsiveContainer>
    </div>
  );
}

/** One parameter's value (x) against the score (y). The selected run is drawn apart. */
export function ParameterScatter({
  points,
  parameter,
  yLabel,
}: Readonly<{ points: ScatterPoint[]; parameter: string; yLabel: string }>) {
  const others = points.filter((point) => !point.isWinner);
  const winners = points.filter((point) => point.isWinner);
  const only = singleDistinctX(points);
  if (only !== null) {
    return (
      <div className="flex h-24 w-full items-center justify-center rounded-md border border-dashed border-border px-4 text-center text-xs text-muted-foreground">
        All {points.length} trial{points.length === 1 ? "" : "s"} use {parameter} = {only}, so there is no
        spread to plot. Widen this parameter's range to see its effect on the score.
      </div>
    );
  }
  return (
    <div className="h-72 w-full">
      <ResponsiveContainer width="100%" height="100%" minWidth={0} minHeight={1} initialDimension={{ width: 320, height: 240 }}>
        <ScatterChart margin={MARGIN}>
          <CartesianGrid strokeDasharray="3 3" stroke={CHART_COLORS.grid} />
          <XAxis type="number" dataKey="x" name={parameter} stroke={CHART_COLORS.text} tick={AXIS_TICK} tickFormatter={formatTick} />
          <YAxis type="number" dataKey="y" name={yLabel} stroke={CHART_COLORS.text} tick={AXIS_TICK} tickFormatter={formatTick} />
          <Tooltip cursor={{ strokeDasharray: "3 3" }} />
          <Legend wrapperStyle={{ fontSize: 11 }} />
          <Scatter name="Trials" data={others} fill={CHART_COLORS.primary} />
          <Scatter name="Selected" data={winners} fill={CHART_COLORS.violet} />
        </ScatterChart>
      </ResponsiveContainer>
    </div>
  );
}
