import { useMemo, useState } from "react";

import { BenchmarkSelect } from "../benchmark/BenchmarkSelect";
import { useBenchmark } from "../benchmark/useBenchmark";
import { seriesWindow } from "../../lib/benchmarkSelect";
import type { ChartPoint } from "../../lib/portfolioMath";
import {
  Card,
  CardBody,
  CardHeader,
  CHART_COLORS,
  Checkbox,
  EmptyState,
  EquityChart,
  type EquityChartOverlay,
} from "../../ui";

const NO_OVERLAYS: EquityChartOverlay[] = [];

export function PortfolioEquityCard({
  chartPoints,
  overlays,
  showOverlays,
  onToggleOverlays,
  componentCount,
  tradedSymbols,
}: Readonly<{
  chartPoints: ChartPoint[];
  overlays: EquityChartOverlay[];
  showOverlays: boolean;
  onToggleOverlays: (checked: boolean) => void;
  componentCount: number;
  tradedSymbols: readonly string[];
}>) {
  const [benchmarkSymbol, setBenchmarkSymbol] = useState("");
  const { start, end } = useMemo(() => seriesWindow(chartPoints), [chartPoints]);
  const benchmark = useBenchmark(benchmarkSymbol, start, end, tradedSymbols);

  const chartOverlays = useMemo<EquityChartOverlay[]>(() => {
    const list = showOverlays ? [...overlays] : [];
    if (benchmarkSymbol && benchmark.points.length >= 2) {
      list.push({
        label: `${benchmarkSymbol} buy & hold`,
        data: benchmark.points,
        rebase: true,
        color: CHART_COLORS.violet,
      });
    }
    return list.length > 0 ? list : NO_OVERLAYS;
  }, [overlays, showOverlays, benchmark.points, benchmarkSymbol]);

  return (
    <Card>
      <CardHeader
        title="Combined equity"
        description={`${componentCount} component(s)`}
        actions={
          <div className="flex flex-wrap items-center justify-end gap-x-4 gap-y-1">
            <BenchmarkSelect
              value={benchmarkSymbol}
              onChange={setBenchmarkSymbol}
              options={benchmark.options}
              returnPct={benchmark.returnPct}
              loading={benchmark.loading}
            />
            {overlays.length > 0 ? (
              <Checkbox
                label="Show component overlays"
                checked={showOverlays}
                onChange={(event) => onToggleOverlays(event.target.checked)}
              />
            ) : (
              <span className="text-[11px] text-muted-foreground">
                Per-component equity curves are not available for this portfolio
              </span>
            )}
          </div>
        }
      />
      <CardBody className="flex flex-col gap-2">
        {chartPoints.length > 1 ? (
          <EquityChart data={chartPoints} overlays={chartOverlays} height={420} />
        ) : (
          <EmptyState
            title="No equity data"
            description="The portfolio has no combined equity curve yet."
          />
        )}
        {benchmark.error ? <p className="text-[11px] text-destructive">{benchmark.error}</p> : null}
      </CardBody>
    </Card>
  );
}
