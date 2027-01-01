import { useMemo } from "react";

import { useBenchmark } from "../benchmark/useBenchmark";
import { BenchmarkSelect } from "../benchmark/BenchmarkSelect";
import { seriesWindow } from "../../lib/benchmarkSelect";
import {
  Card,
  CardBody,
  CardHeader,
  CHART_COLORS,
  EmptyState,
  EquityChart,
  ErrorState,
  Spinner,
  type EquityChartOverlay,
  type EquityChartPoint,
} from "../../ui";

const NO_OVERLAYS: EquityChartOverlay[] = [];

export function BacktestEquityCard({
  points,
  loading,
  error,
  tradedSymbols,
  benchmarkSymbol,
  onBenchmarkChange,
  storedDaily,
}: Readonly<{
  points: EquityChartPoint[];
  loading: boolean;
  error: string;
  tradedSymbols: readonly string[];
  benchmarkSymbol: string;
  onBenchmarkChange: (symbol: string) => void;
  /** The saved curve was compacted to one point per day. */
  storedDaily: boolean;
}>) {
  const { start, end } = useMemo(() => seriesWindow(points), [points]);
  const benchmark = useBenchmark(benchmarkSymbol, start, end, tradedSymbols);

  const overlays = useMemo<EquityChartOverlay[]>(() => {
    if (!benchmarkSymbol || benchmark.points.length < 2) return NO_OVERLAYS;
    return [
      {
        label: `${benchmarkSymbol} buy & hold`,
        data: benchmark.points,
        rebase: true,
        color: CHART_COLORS.primary,
      },
    ];
  }, [benchmark.points, benchmarkSymbol]);

  return (
    <Card>
      <CardHeader
        title="Equity curve"
        description="Drawdown in its own pane below the curve"
        actions={
          <BenchmarkSelect
            value={benchmarkSymbol}
            onChange={onBenchmarkChange}
            options={benchmark.options}
            returnPct={benchmark.returnPct}
            loading={benchmark.loading}
          />
        }
      />
      <CardBody className="flex flex-col gap-2">
        {loading ? (
          <Spinner label="Loading equity curve…" />
        ) : error ? (
          <ErrorState title="Could not load equity curve" error={error} />
        ) : points.length > 1 ? (
          <EquityChart data={points} overlays={overlays} height={420} />
        ) : (
          <EmptyState
            title="No equity curve"
            description="This run has no recorded equity points."
          />
        )}
        {storedDaily ? (
          <p className="text-[11px] text-muted-foreground">
            The curve is stored with one point per day; the metrics were computed from every bar.
          </p>
        ) : null}
        {benchmark.error ? <p className="text-[11px] text-destructive">{benchmark.error}</p> : null}
      </CardBody>
    </Card>
  );
}
