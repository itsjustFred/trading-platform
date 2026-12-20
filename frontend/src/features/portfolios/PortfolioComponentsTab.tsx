import { useMemo } from "react";
import { useQueries } from "@tanstack/react-query";
import { Link } from "react-router-dom";
import { ArrowUpRight } from "lucide-react";

import { getBacktestEquity } from "../../api/client";
import type { PortfolioComponent, PortfolioContribution } from "../../api/types";
import { Card, CardBody, CardHeader, EmptyState, Table, Td, Th, THead, Tr } from "../../ui";
import { formatFixed, formatPercent, formatSignedPercent, UNAVAILABLE_STAT_TEXT } from "../../lib/statFormat";
import {
  componentBacktestLink,
  componentCorrelationToPortfolio,
  componentEquitySeries,
  componentLabel,
  componentMaxDrawdownPoints,
  componentReturnPoints,
  componentSharpe,
  type EquitySeriesPoint,
} from "../../lib/portfolioMath";

function signedTone(value: number | null): string {
  if (value == null || value === 0) return "text-muted-foreground";
  return value > 0 ? "text-success" : "text-destructive";
}

export function PortfolioComponentsTab({
  components,
  contributions,
  combinedEquity,
}: Readonly<{
  components: PortfolioComponent[];
  contributions: PortfolioContribution[];
  combinedEquity: ReadonlyArray<Partial<EquitySeriesPoint>>;
}>) {
  const contributionsByComponent = useMemo(() => {
    const map = new Map<string, PortfolioContribution>();
    for (const row of contributions) {
      if (row.component_id) map.set(row.component_id, row);
      if (row.group_value) map.set(row.group_value, row);
    }
    return map;
  }, [contributions]);

  // The portfolio payload carries no per-component equity, so each
  // component's own backtest equity is loaded for the correlation column.
  const equityQueries = useQueries({
    queries: components.map((component) => ({
      queryKey: ["portfolio-component-equity", component.backtest_id ?? ""],
      queryFn: () => getBacktestEquity(String(component.backtest_id), { max_points: 5000 }),
      enabled: Boolean(component.backtest_id),
      staleTime: 300_000,
    })),
  });

  return (
    <Card>
      <CardHeader
        title="Components"
        description={`${components.length} component(s) combined into this portfolio`}
      />
      <CardBody className="p-0">
        {components.length === 0 ? (
          <EmptyState
            title="No components"
            description="This portfolio was created without components."
          />
        ) : (
          <Table>
            <THead>
              <tr>
                <Th>Strategy</Th>
                <Th>Symbol</Th>
                <Th>TF</Th>
                <Th align="right">Weight</Th>
                <Th align="right">Return</Th>
                <Th align="right">Sharpe</Th>
                <Th align="right">Max DD</Th>
                <Th align="right">Trades</Th>
                <Th align="right" title="Correlation of this component's daily returns to the combined portfolio">
                  Corr. to total
                </Th>
                <Th>Backtest</Th>
              </tr>
            </THead>
            <tbody>
              {components.map((component, index) => {
                const key = component.component_id || `${componentLabel(component)}-${index}`;
                const contribution =
                  contributionsByComponent.get(component.component_id) ??
                  contributionsByComponent.get(componentLabel(component)) ??
                  null;
                const returnPoints =
                  componentReturnPoints(component) ??
                  componentReturnPoints({
                    return_contribution: contribution?.return_contribution,
                  });
                const sharpe = componentSharpe(component, contribution);
                const maxDrawdown = componentMaxDrawdownPoints(contribution);
                const trades =
                  component.trade_count != null && Number.isFinite(Number(component.trade_count))
                    ? Number(component.trade_count)
                    : contribution?.trade_count ?? null;
                const fetched = equityQueries[index]?.data as EquitySeriesPoint[] | undefined;
                const correlation = componentCorrelationToPortfolio({
                  componentEquity: fetched ?? componentEquitySeries(component),
                  combinedEquity,
                });
                const backtestLink = componentBacktestLink(component);
                return (
                  <Tr key={key}>
                    <Td className="font-medium">{component.strategy_name || "—"}</Td>
                    <Td mono>{String(component.symbol || "—").toUpperCase()}</Td>
                    <Td mono>{component.timeframe || "—"}</Td>
                    <Td align="right" mono>
                      {formatFixed(component.weight, 2)}
                    </Td>
                    <Td align="right" mono className={signedTone(returnPoints)}>
                      {formatSignedPercent(returnPoints, 2)}
                    </Td>
                    <Td align="right" mono className={signedTone(sharpe)}>
                      {formatFixed(sharpe, 2)}
                    </Td>
                    <Td align="right" mono className="text-destructive">
                      {maxDrawdown == null ? UNAVAILABLE_STAT_TEXT : formatPercent(-maxDrawdown, 2)}
                    </Td>
                    <Td align="right" mono>
                      {trades == null ? UNAVAILABLE_STAT_TEXT : trades.toLocaleString("en-US")}
                    </Td>
                    <Td align="right" mono>
                      {formatFixed(correlation, 2)}
                    </Td>
                    <Td>
                      {backtestLink ? (
                        <Link
                          to={backtestLink}
                          className="inline-flex items-center gap-1 text-primary hover:underline"
                        >
                          Open
                          <ArrowUpRight className="h-3 w-3" />
                        </Link>
                      ) : (
                        <span className="text-muted-foreground">{UNAVAILABLE_STAT_TEXT}</span>
                      )}
                    </Td>
                  </Tr>
                );
              })}
            </tbody>
          </Table>
        )}
      </CardBody>
    </Card>
  );
}
