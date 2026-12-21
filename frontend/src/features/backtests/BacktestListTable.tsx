import type { MouseEvent } from "react";
import { Link, useNavigate } from "react-router-dom";

import type { BacktestMetadataItem } from "../../api/types";
import { listMetricsFor, measuredOrNull } from "../../lib/backtestListMetrics";
import {
  formatCompactDate,
  formatMaxDrawdown,
  formatPeriod,
  formatPsr,
  formatPValue,
  formatWinRate,
} from "../../lib/backtestListFormat";
import type { BacktestListQuery, BacktestSortKey } from "../../lib/backtestListQuery";
import { formatFixed, formatSignedPercent } from "../../lib/statFormat";
import { cn, SortTh, Table, Td, Th, THead, Tr } from "../../ui";
import { EquitySpark } from "./backtestCellParts";
import { pValueToneClass, signedToneClass } from "./backtestTone";

/** Hover text for a cell whose metric was not measured. */
const unmeasuredTitle = (value: number | null): string | undefined =>
  value === null ? "Not measured" : undefined;

/** A click on a control inside a row must not also open the row. */
function stop(event: MouseEvent) {
  event.stopPropagation();
}

/**
 * One page of backtests as a dense table. A row opens its detail page; the
 * checkbox and the strategy link keep their own behaviour.
 */
export function BacktestListTable({
  rows,
  previews,
  selectedIds,
  allSelected,
  onToggleSelect,
  onToggleAll,
  sort,
  order,
  onSort,
}: Readonly<{
  rows: readonly BacktestMetadataItem[];
  previews: Readonly<Record<string, number[] | undefined>>;
  selectedIds: ReadonlySet<string>;
  allSelected: boolean;
  onToggleSelect: (id: string) => void;
  onToggleAll: () => void;
  sort: BacktestListQuery["sort"];
  order: BacktestListQuery["order"];
  onSort: (key: BacktestSortKey) => void;
}>) {
  const navigate = useNavigate();
  const sortRight = { activeKey: sort, dir: order, onSort, align: "right" as const };

  return (
    <Table className="[&_td]:px-2 [&_th]:px-2">
      <THead>
        <tr>
          <Th className="w-8">
            <input
              type="checkbox"
              aria-label="Select all rows on this page"
              checked={allSelected}
              onChange={onToggleAll}
              className="h-4 w-4 cursor-pointer accent-[var(--color-primary)]"
            />
          </Th>
          <SortTh label="Strategy" sortKey="strategy_name" activeKey={sort} dir={order} onSort={onSort} align="left" />
          <Th>Symbol</Th>
          <Th>TF</Th>
          <Th>Period</Th>
          <Th>Equity</Th>
          <SortTh label="Return %" sortKey="total_return" {...sortRight} />
          <SortTh label="CAGR" sortKey="cagr" title="Compound annual growth rate (higher = better)" {...sortRight} />
          <SortTh label="Sharpe" sortKey="sharpe_ratio" title="Sharpe (higher = better)" {...sortRight} />
          <SortTh label="PSR" sortKey="psr" title="Probability of Sharpe ratio (higher = better)" {...sortRight} />
          <SortTh label="p-value" sortKey="p_value" title="p-value (lower = better)" {...sortRight} />
          <SortTh label="Max DD" sortKey="max_drawdown" title="Max drawdown (lower = better)" {...sortRight} />
          <SortTh label="Win rate" sortKey="win_rate" {...sortRight} />
          <SortTh label="Trades" sortKey="trade_count" {...sortRight} />
          <SortTh label="Created" sortKey="created_at" activeKey={sort} dir={order} onSort={onSort} align="right" />
        </tr>
      </THead>
      <tbody>
        {rows.map((item) => {
          const metrics = listMetricsFor(item);
          const selected = selectedIds.has(item.id);
          const detailPath = `/backtests/${encodeURIComponent(item.id)}`;
          const period = formatPeriod(item.start_date, item.end_date);
          const trades = measuredOrNull(item.trade_count);
          return (
            <Tr
              key={item.id}
              data-selected={selected || undefined}
              className={cn("cursor-pointer", selected && "bg-primary/10")}
              onClick={() => navigate(detailPath)}
            >
              <Td className="w-8" onClick={stop}>
                <input
                  type="checkbox"
                  aria-label={`Select ${item.strategy_name || item.id}`}
                  checked={selected}
                  onChange={() => onToggleSelect(item.id)}
                  className="h-4 w-4 cursor-pointer accent-[var(--color-primary)]"
                />
              </Td>
              <Td className="max-w-56 truncate font-medium">
                <Link to={detailPath} onClick={stop} className="hover:text-primary hover:underline">
                  {item.strategy_name || item.id}
                </Link>
              </Td>
              <Td mono>{(item.symbols ?? []).join(", ") || "—"}</Td>
              <Td mono>{item.timeframe || "—"}</Td>
              <Td mono className="text-muted-foreground" title={period}>
                {period}
              </Td>
              <Td>
                <EquitySpark
                  preview={previews[item.id]}
                  startDate={item.start_date}
                  endDate={item.end_date}
                  width={96}
                  height={32}
                />
              </Td>
              <Td align="right" mono className={signedToneClass(metrics.totalReturn)} title={unmeasuredTitle(metrics.totalReturn)}>
                {formatSignedPercent(metrics.totalReturn)}
              </Td>
              <Td align="right" mono className={signedToneClass(metrics.cagr)} title={unmeasuredTitle(metrics.cagr)}>
                {formatSignedPercent(metrics.cagr)}
              </Td>
              <Td align="right" mono className={signedToneClass(metrics.sharpe)} title={unmeasuredTitle(metrics.sharpe)}>
                {formatFixed(metrics.sharpe, 2)}
              </Td>
              <Td align="right" mono title={unmeasuredTitle(metrics.psr)}>
                {formatPsr(metrics.psr)}
              </Td>
              <Td align="right" mono className={pValueToneClass(metrics.pValue)} title={unmeasuredTitle(metrics.pValue)}>
                {formatPValue(metrics.pValue)}
              </Td>
              <Td
                align="right"
                mono
                className={metrics.maxDrawdown === null ? "text-muted-foreground" : "text-destructive"}
                title={unmeasuredTitle(metrics.maxDrawdown)}
              >
                {formatMaxDrawdown(metrics.maxDrawdown)}
              </Td>
              <Td align="right" mono title={unmeasuredTitle(metrics.winRate)}>
                {formatWinRate(metrics.winRate)}
              </Td>
              <Td align="right" mono title={trades === null ? "Not measured" : undefined}>
                {trades ?? "—"}
              </Td>
              <Td align="right" mono className="whitespace-nowrap text-muted-foreground">
                {formatCompactDate(item.created_at)}
              </Td>
            </Tr>
          );
        })}
      </tbody>
    </Table>
  );
}
