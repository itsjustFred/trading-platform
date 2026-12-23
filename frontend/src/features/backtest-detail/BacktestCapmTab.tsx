import {
  CartesianGrid,
  ReferenceLine,
  ResponsiveContainer,
  Scatter,
  ScatterChart,
  Tooltip,
  XAxis,
  YAxis,
} from "recharts";

import type { BacktestCapmResponse, CapmScatterPoint } from "../../api/types";
import { StatCard } from "../../components/StatCard";
import { BENCHMARK_SYMBOLS } from "../../lib/backtestDetail";
import {
  Card,
  CardBody,
  CardHeader,
  CHART_COLORS,
  EmptyState,
  ErrorState,
  Notice,
  Select,
  Spinner,
} from "../../ui";
import { formatPValue, pValueColor } from "../../utils/stats";

function finiteOrNull(value: unknown): number | null {
  // Number(null) is 0: an unmeasured metric must not read as a measured zero.
  if (value == null) return null;
  const numeric = typeof value === "number" ? value : Number(value);
  return Number.isFinite(numeric) ? numeric : null;
}

function fixedOrUndefined(
  value: unknown,
  digits = 2,
): string | undefined {
  const numeric = finiteOrNull(value);
  return numeric === null ? undefined : numeric.toFixed(digits);
}

function formatReturnTick(value: number | string): string {
  const numeric = Number(value);
  if (!Number.isFinite(numeric)) return String(value ?? "");
  return `${(numeric * 100).toFixed(2)}%`;
}

function CapmScatter({ data }: Readonly<{ data: BacktestCapmResponse }>) {
  const points = (Array.isArray(data.scatter_data) ? data.scatter_data : []).filter(
    (point): point is CapmScatterPoint =>
      finiteOrNull(point?.x) !== null && finiteOrNull(point?.y) !== null,
  );

  if (points.length === 0) {
    return (
      <EmptyState
        title="No scatter data"
        description="No aligned daily returns available for the CAPM scatter plot."
      />
    );
  }

  let minX = points[0].x;
  let maxX = points[0].x;
  for (const point of points) {
    if (point.x < minX) minX = point.x;
    if (point.x > maxX) maxX = point.x;
  }

  const slope = finiteOrNull(data.regression_line?.slope);
  const intercept = finiteOrNull(data.regression_line?.intercept);
  const segment: [{ x: number; y: number }, { x: number; y: number }] | null =
    slope !== null && intercept !== null
      ? [
          { x: minX, y: slope * minX + intercept },
          { x: maxX, y: slope * maxX + intercept },
        ]
      : null;

  return (
    <div className="h-[340px] w-full min-w-0">
      <ResponsiveContainer width="100%" height="100%" minWidth={0} minHeight={1} initialDimension={{ width: 320, height: 240 }}>
        <ScatterChart margin={{ top: 10, right: 20, bottom: 28, left: 4 }}>
          <CartesianGrid stroke={CHART_COLORS.grid} strokeDasharray="3 3" />
          <XAxis
            type="number"
            dataKey="x"
            name="Market daily return"
            tickFormatter={formatReturnTick}
            stroke={CHART_COLORS.text}
            tick={{ fill: CHART_COLORS.text, fontSize: 11 }}
            label={{
              value: "Market daily return",
              position: "insideBottom",
              offset: -16,
              fill: CHART_COLORS.text,
              fontSize: 11,
            }}
          />
          <YAxis
            type="number"
            dataKey="y"
            name="Strategy daily return"
            tickFormatter={formatReturnTick}
            stroke={CHART_COLORS.text}
            tick={{ fill: CHART_COLORS.text, fontSize: 11 }}
            label={{
              value: "Strategy daily return",
              angle: -90,
              position: "insideLeft",
              fill: CHART_COLORS.text,
              fontSize: 11,
            }}
          />
          <Tooltip
            cursor={{ stroke: CHART_COLORS.text, strokeDasharray: "3 3" }}
            contentStyle={{
              backgroundColor: "var(--color-popover)",
              border: "1px solid var(--color-border)",
              borderRadius: 6,
              color: "var(--color-foreground)",
              fontSize: 11,
            }}
          />
          <Scatter
            name="Daily returns"
            data={points}
            fill={CHART_COLORS.primary}
            isAnimationActive={false}
          />
          {segment ? (
            <ReferenceLine
              segment={segment}
              stroke={CHART_COLORS.danger}
              strokeWidth={2}
            />
          ) : null}
        </ScatterChart>
      </ResponsiveContainer>
    </div>
  );
}

export function BacktestCapmTab({
  loading,
  error,
  noBenchmarkData,
  data,
  fallbackBenchmark,
  onBenchmarkChange,
}: Readonly<{
  loading: boolean;
  error: string;
  /** The backend has no price data for the benchmark (HTTP 404). Not a failure. */
  noBenchmarkData: boolean;
  data: BacktestCapmResponse | null;
  fallbackBenchmark: string;
  onBenchmarkChange: (symbol: string) => void;
}>) {
  const benchmark = data?.benchmark_symbol || fallbackBenchmark || "N/A";

  return (
    <Card>
      <CardHeader
        title="CAPM analysis"
        description={`CAPM benchmark: ${benchmark} · separate from the equity-curve benchmark`}
        actions={
          <label className="flex items-center gap-2 text-[11px] uppercase tracking-wider text-muted-foreground">
            CAPM benchmark
            <Select
              aria-label="CAPM benchmark"
              value={BENCHMARK_SYMBOLS.includes(benchmark) ? benchmark : ""}
              onChange={(event) => onBenchmarkChange(event.target.value)}
              className="h-7 w-auto text-xs normal-case tracking-normal"
            >
              {BENCHMARK_SYMBOLS.includes(benchmark) ? null : (
                <option value="" disabled>
                  {benchmark}
                </option>
              )}
              {BENCHMARK_SYMBOLS.map((symbol) => (
                <option key={symbol} value={symbol}>
                  {symbol}
                </option>
              ))}
            </Select>
          </label>
        }
      />
      <CardBody className="flex flex-col gap-4">
        {loading ? (
          <Spinner label="Loading CAPM analysis…" />
        ) : error ? (
          <ErrorState title="Could not load CAPM analysis" error={error} />
        ) : noBenchmarkData ? (
          <Notice tone="warning">
            <div className="flex flex-wrap items-center justify-between gap-3">
              <span>No benchmark data for {benchmark} — pick another benchmark.</span>
              <Select
                aria-label="Pick another CAPM benchmark"
                value=""
                onChange={(event) => onBenchmarkChange(event.target.value)}
                className="w-auto"
              >
                <option value="" disabled>
                  Pick a benchmark
                </option>
                {BENCHMARK_SYMBOLS.filter((symbol) => symbol !== benchmark).map((symbol) => (
                  <option key={symbol} value={symbol}>
                    {symbol}
                  </option>
                ))}
              </Select>
            </div>
          </Notice>
        ) : !data ? (
          <EmptyState
            title="No CAPM data"
            description="CAPM statistics were not available for this run."
          />
        ) : (
          <>
            <div className="grid grid-cols-2 gap-3 md:grid-cols-4">
              <StatCard
                label="Alpha (ann.)"
                value={
                  finiteOrNull(data.alpha) === null
                    ? undefined
                    : (finiteOrNull(data.alpha) as number) * 100
                }
                format="percent"
                percentScale="points"
                color={
                  finiteOrNull(data.alpha) === null
                    ? undefined
                    : (data.alpha as number) >= 0
                      ? "var(--color-success)"
                      : "var(--color-destructive)"
                }
              />
              <StatCard label="Beta" value={fixedOrUndefined(data.beta)} />
              <StatCard label="R²" value={fixedOrUndefined(data.r_squared)} />
              <StatCard
                label="p-Value (lower = better)"
                value={formatPValue(data.p_value)}
                color={pValueColor(data.p_value)}
              />
            </div>
            <CapmScatter data={data} />
          </>
        )}
      </CardBody>
    </Card>
  );
}
