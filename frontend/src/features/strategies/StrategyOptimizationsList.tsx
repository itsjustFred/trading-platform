import { Link } from "react-router-dom";

import type { OptimizationSummary } from "../../api/types";
import { toPercentPointsForKey, type PercentMetricKey } from "../../api/metricScale";
import { describeError } from "../../lib/errorMessage";
import { formatFixed, formatPercent } from "../../lib/statFormat";
import {
  ButtonLink,
  EmptyState,
  ErrorState,
  Spinner,
  Table,
  THead,
  Th,
  Tr,
  Td,
} from "../../ui";
import { formatDate } from "./format";

const PERCENT_METRICS = new Set<PercentMetricKey>([
  "total_return",
  "cagr",
  "win_rate",
  "max_drawdown",
  "max_drawdown_pct",
  "net_profit_pct",
]);

function formatBest(optimization: OptimizationSummary): string {
  const value = optimization.best_value;
  if (value === null || value === undefined) return "—";
  const metric = optimization.target_metric as PercentMetricKey;
  if (PERCENT_METRICS.has(metric)) {
    return formatPercent(
      toPercentPointsForKey("optimization_panel_stats", metric, value),
      2,
    );
  }
  return formatFixed(value, 3);
}

/** Optimizations whose base backtest belongs to the strategy. */
export function StrategyOptimizationsList({
  optimizations,
  isLoading,
  error,
}: {
  optimizations: readonly OptimizationSummary[];
  isLoading: boolean;
  error: unknown;
}) {
  if (isLoading) return <Spinner label="Loading optimizations…" />;
  if (error) {
    return (
      <ErrorState
        title="Could not load optimizations"
        error={describeError(error, "The optimization list could not be loaded.")}
      />
    );
  }
  if (optimizations.length === 0) {
    return (
      <EmptyState
        title="No optimizations for this strategy yet"
        description="Optimizations tune a base backtest. Start one from the Optimizations page."
        action={
          <ButtonLink variant="outline" size="sm" to="/optimizations/new">
            New optimization
          </ButtonLink>
        }
      />
    );
  }

  return (
    <Table>
      <THead>
        <tr>
          <Th>Optimization</Th>
          <Th>Base backtest</Th>
          <Th>Target</Th>
          <Th align="right">Trials</Th>
          <Th align="right">Best</Th>
          <Th>Created</Th>
        </tr>
      </THead>
      <tbody>
        {optimizations.map((optimization) => (
          <Tr key={optimization.id} className="relative">
            <Td>
              <Link
                to={`/optimizations/${encodeURIComponent(optimization.id)}`}
                className="font-medium text-foreground after:absolute after:inset-0 after:content-[''] hover:text-primary"
              >
                {optimization.filename || optimization.id}
              </Link>
            </Td>
            <Td mono className="text-muted-foreground">
              {optimization.base_backtest_id}
            </Td>
            <Td className="text-muted-foreground">{optimization.target_metric || "—"}</Td>
            <Td align="right" mono>{optimization.n_trials.toLocaleString("en-US")}</Td>
            <Td align="right" mono>{formatBest(optimization)}</Td>
            <Td mono>{formatDate(optimization.created_at)}</Td>
          </Tr>
        ))}
      </tbody>
    </Table>
  );
}
