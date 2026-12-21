import {
  Card,
  CardBody,
  CardHeader,
  Checkbox,
  EmptyState,
  EquityChart,
  type EquityChartOverlay,
} from "../../ui";
import type { ChartPoint } from "../../lib/portfolioMath";

const NO_OVERLAYS: EquityChartOverlay[] = [];

export function PortfolioEquityCard({
  chartPoints,
  overlays,
  showOverlays,
  onToggleOverlays,
  componentCount,
}: Readonly<{
  chartPoints: ChartPoint[];
  overlays: EquityChartOverlay[];
  showOverlays: boolean;
  onToggleOverlays: (checked: boolean) => void;
  componentCount: number;
}>) {
  return (
    <Card>
      <CardHeader
        title="Combined equity"
        description={`${componentCount} component(s)`}
        actions={
          overlays.length > 0 ? (
            <Checkbox
              label="Show component overlays"
              checked={showOverlays}
              onChange={(event) => onToggleOverlays(event.target.checked)}
            />
          ) : (
            <span className="text-[11px] text-muted-foreground">
              Per-component equity curves are not available for this portfolio
            </span>
          )
        }
      />
      <CardBody>
        {chartPoints.length > 1 ? (
          <EquityChart
            data={chartPoints}
            overlays={showOverlays ? overlays : NO_OVERLAYS}
            height={340}
          />
        ) : (
          <EmptyState
            title="No equity data"
            description="The portfolio has no combined equity curve yet."
          />
        )}
      </CardBody>
    </Card>
  );
}
