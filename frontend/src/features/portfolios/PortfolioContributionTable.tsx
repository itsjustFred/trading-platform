import type { PortfolioContribution } from "../../api/types";
import { toPercentPoints } from "../../api/metricScale";
import { SortTh, Table, Td, THead, Tr } from "../../ui";
import {
  formatPercent,
  formatSignedPercent,
  formatSignedUsd,
} from "../../lib/statFormat";
import { measuredNumber } from "../../lib/portfolioMath";

export type ContributionGroupBy = "component" | "strategy" | "symbol" | "timeframe";
export type ContributionSort = {
  key: keyof PortfolioContribution;
  direction: "asc" | "desc";
};

export type ContributionPercentFormatter = (
  value: number | null | undefined,
  key: "psr" | "max_drawdown" | "cagr" | "win_rate",
  digits?: number,
  options?: { prefix?: string },
) => string;

export function PortfolioContributionTable({
  rows,
  groupBy,
  sort,
  onSort,
  formatPercentCell,
  sharpeCell,
  winRateCell,
}: Readonly<{
  rows: PortfolioContribution[];
  groupBy: ContributionGroupBy;
  sort: ContributionSort;
  onSort: (key: keyof PortfolioContribution) => void;
  formatPercentCell: ContributionPercentFormatter;
  sharpeCell: (row: PortfolioContribution) => string;
  winRateCell: (row: PortfolioContribution) => string;
}>) {
  const groupLabel: Record<ContributionGroupBy, string> = {
    component: "Component",
    strategy: "Strategy",
    symbol: "Symbol",
    timeframe: "Timeframe",
  };
  return (
    <Table>
      <THead>
        <tr>
          <SortTh
            label={groupLabel[groupBy]}
            sortKey="group_value"
            activeKey={sort.key}
            dir={sort.direction}
            onSort={onSort}
          />
          <SortTh label="Return" sortKey="return_contribution" activeKey={sort.key} dir={sort.direction} onSort={onSort} align="right" />
          <SortTh label="Drawdown" sortKey="drawdown_contribution" activeKey={sort.key} dir={sort.direction} onSort={onSort} align="right" />
          <SortTh label="Sharpe" sortKey="sharpe_ratio" activeKey={sort.key} dir={sort.direction} onSort={onSort} align="right" />
          <SortTh label="PSR" sortKey="psr" activeKey={sort.key} dir={sort.direction} onSort={onSort} align="right" />
          <SortTh label="p-value" sortKey="p_value" activeKey={sort.key} dir={sort.direction} onSort={onSort} align="right" />
          <SortTh label="Max DD" sortKey="max_drawdown" activeKey={sort.key} dir={sort.direction} onSort={onSort} align="right" />
          <SortTh label="CAGR" sortKey="cagr" activeKey={sort.key} dir={sort.direction} onSort={onSort} align="right" />
          <SortTh label="Win Rate" sortKey="win_rate" activeKey={sort.key} dir={sort.direction} onSort={onSort} align="right" />
          <SortTh label="Trades" sortKey="trade_count" activeKey={sort.key} dir={sort.direction} onSort={onSort} align="right" />
          <SortTh label="PnL" sortKey="pnl_total" activeKey={sort.key} dir={sort.direction} onSort={onSort} align="right" />
        </tr>
      </THead>
      <tbody>
        {rows.map((row, index) => {
          const returnPoints = toPercentPoints(row.return_contribution, "fraction");
          const drawdownPoints = toPercentPoints(row.drawdown_contribution, "fraction");
          const pnl = measuredNumber(row.pnl_total);
          const cagr = measuredNumber(row.cagr);
          return (
            <Tr key={`${row.group_value}-${index}`}>
              <Td className="font-medium">{row.group_value || row.strategy_name || "—"}</Td>
              <Td
                align="right"
                mono
                className={
                  returnPoints == null || returnPoints === 0
                    ? "text-muted-foreground"
                    : returnPoints > 0
                      ? "text-success"
                      : "text-destructive"
                }
              >
                {formatSignedPercent(returnPoints, 2)}
              </Td>
              <Td align="right" mono className="text-destructive">
                {formatPercent(drawdownPoints, 2)}
              </Td>
              <Td align="right" mono>
                {sharpeCell(row)}
              </Td>
              <Td align="right" mono>
                {formatPercentCell(row.psr, "psr", 1)}
              </Td>
              <Td align="right" mono>
                {row.p_value != null ? Number(row.p_value).toFixed(4) : "—"}
              </Td>
              <Td align="right" mono className="text-destructive">
                {formatPercentCell(row.max_drawdown, "max_drawdown", 2, { prefix: "-" })}
              </Td>
              <Td
                align="right"
                mono
                className={
                  cagr == null
                    ? "text-muted-foreground"
                    : cagr >= 0
                      ? "text-success"
                      : "text-destructive"
                }
              >
                {formatPercentCell(row.cagr, "cagr", 2)}
              </Td>
              <Td align="right" mono>
                {winRateCell(row)}
              </Td>
              <Td align="right" mono>
                {row.trade_count == null ? "—" : row.trade_count.toLocaleString("en-US")}
              </Td>
              <Td
                align="right"
                mono
                className={
                  pnl == null || pnl === 0
                    ? "text-muted-foreground"
                    : pnl > 0
                      ? "text-success"
                      : "text-destructive"
                }
              >
                {formatSignedUsd(pnl)}
              </Td>
            </Tr>
          );
        })}
        {rows.length === 0 ? (
          <Tr>
            <Td colSpan={11} className="text-center text-muted-foreground">
              No contribution rows match the current grouping.
            </Td>
          </Tr>
        ) : null}
      </tbody>
    </Table>
  );
}
