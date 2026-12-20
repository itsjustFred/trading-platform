import { useMemo } from "react";

import {
  Card,
  CardBody,
  CardHeader,
  CHART_COLORS,
  EmptyState,
  EquityChart,
  ErrorState,
  Select,
  Spinner,
  type EquityChartOverlay,
  type EquityChartPoint,
} from "../../ui";
import { BENCHMARK_SYMBOLS } from "../../lib/backtestDetail";

const NO_OVERLAYS: EquityChartOverlay[] = [];

export function BacktestEquityCard({
  points,
  loading,
  error,
  benchmarkPoints,
  benchmarkSymbol,
  benchmarkLoading,
  benchmarkError,
  onBenchmarkChange,
}: Readonly<{
  points: EquityChartPoint[];
  loading: boolean;
  error: string;
  benchmarkPoints: EquityChartPoint[];
  benchmarkSymbol: string;
  benchmarkLoading: boolean;
  benchmarkError: string;
  onBenchmarkChange: (symbol: string) => void;
}>) {
  const overlays = useMemo<EquityChartOverlay[]>(() => {
    if (!benchmarkSymbol || benchmarkPoints.length < 2) return NO_OVERLAYS;
    return [
      {
        label: `${benchmarkSymbol} (rebased buy & hold)`,
        data: benchmarkPoints,
        rebase: true,
        color: CHART_COLORS.primary,
      },
    ];
  }, [benchmarkPoints, benchmarkSymbol]);

  return (
    <Card>
      <CardHeader
        title="Equity curve"
        description="Drawdown band shown below the curve"
        actions={
          <div className="flex items-center gap-2">
            <span className="text-[11px] uppercase tracking-wider text-muted-foreground">
              Benchmark
            </span>
            <Select
              aria-label="Benchmark overlay"
              value={benchmarkSymbol}
              onChange={(event) => onBenchmarkChange(event.target.value)}
              className="h-7 w-auto text-xs"
            >
              <option value="">None</option>
              {BENCHMARK_SYMBOLS.map((symbol) => (
                <option key={symbol} value={symbol}>
                  {symbol}
                </option>
              ))}
            </Select>
          </div>
        }
      />
      <CardBody className="flex flex-col gap-2">
        {loading ? (
          <Spinner label="Loading equity curve…" />
        ) : error ? (
          <ErrorState title="Could not load equity curve" error={error} />
        ) : points.length > 1 ? (
          <EquityChart data={points} overlays={overlays} height={340} />
        ) : (
          <EmptyState
            title="No equity curve"
            description="This run has no recorded equity points."
          />
        )}
        {benchmarkLoading ? (
          <p className="text-[11px] text-muted-foreground">
            Loading {benchmarkSymbol} benchmark…
          </p>
        ) : benchmarkError ? (
          <p className="text-[11px] text-destructive">{benchmarkError}</p>
        ) : null}
      </CardBody>
    </Card>
  );
}
