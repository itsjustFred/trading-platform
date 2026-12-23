import { useMemo } from "react";
import { Link, useSearchParams } from "react-router-dom";

import { toPercentPointsForKey } from "../../api/metricScale";
import {
  sortStrategyBacktests,
  type StrategyBacktestRow,
  type StrategyBacktestSortKey,
} from "../../lib/strategyList";
import { formatFixed, formatPercent, formatSignedPercent } from "../../lib/statFormat";
import { ButtonLink, EmptyState, Notice, SortTh, Table, THead, Th, Tr, Td } from "../../ui";
import {
  formatCount,
  formatDate,
  pValueTextClass,
  psrTextClass,
  sharpeTextClass,
  signedPercentTextClass,
} from "./format";

const SORT_KEYS: readonly StrategyBacktestSortKey[] = [
  "sharpe",
  "psr",
  "pValue",
  "totalReturn",
  "maxDrawdown",
  "tradeCount",
  "created",
  "symbol",
  "timeframe",
];

const DEFAULT_SORT: { key: StrategyBacktestSortKey; direction: "asc" | "desc" } = {
  key: "created",
  direction: "desc",
};

const DEFAULT_DIRECTION: Record<StrategyBacktestSortKey, "asc" | "desc"> = {
  sharpe: "desc",
  psr: "desc",
  pValue: "asc",
  totalReturn: "desc",
  maxDrawdown: "asc",
  tradeCount: "desc",
  created: "desc",
  symbol: "asc",
  timeframe: "asc",
};

function readSort(searchParams: URLSearchParams): {
  key: StrategyBacktestSortKey;
  direction: "asc" | "desc";
} {
  const match = /^([a-zA-Z]+)_(asc|desc)$/.exec(searchParams.get("bt_sort") ?? "");
  if (!match) return DEFAULT_SORT;
  const candidate = match[1] as StrategyBacktestSortKey;
  if (!SORT_KEYS.includes(candidate)) return DEFAULT_SORT;
  return {
    key: candidate,
    direction: match[2] === "desc" ? "desc" : "asc",
  };
}

/** Backtests for one strategy, enriched with measured metrics, sortable and linked. */
export function StrategyBacktestsTable({
  backtests,
  metricsError,
}: {
  backtests: readonly StrategyBacktestRow[];
  metricsError?: unknown;
}) {
  const [searchParams, setSearchParams] = useSearchParams();
  const { key, direction } = useMemo(() => readSort(searchParams), [searchParams]);

  const sorted = useMemo(
    () => sortStrategyBacktests(backtests, key, direction),
    [backtests, key, direction],
  );

  const toggleSort = (next: StrategyBacktestSortKey) => {
    setSearchParams(
      (previous) => {
        const params = new URLSearchParams(previous);
        const current = /^([a-zA-Z]+)_(asc|desc)$/.exec(previous.get("bt_sort") ?? "");
        const currentKey = current?.[1] as StrategyBacktestSortKey;
        const nextDirection =
          currentKey === next
            ? current?.[2] === "desc"
              ? "asc"
              : "desc"
            : DEFAULT_DIRECTION[next];
        params.set("bt_sort", `${next}_${nextDirection}`);
        return params;
      },
      { replace: true },
    );
  };

  if (sorted.length === 0) {
    return (
      <EmptyState
        title="No backtests for this strategy yet"
        description="Run a backtest to populate this list. The strategy stays in the library in the meantime."
        action={
          <ButtonLink variant="outline" size="sm" to="/backtests/new">
            New backtest
          </ButtonLink>
        }
      />
    );
  }

  return (
    <div className="flex flex-col gap-2">
      {metricsError ? (
        <Notice tone="warning">
          Detailed metrics for these backtests could not be loaded; unmeasured
          cells show “—”.
        </Notice>
      ) : null}
      <Table>
        <THead>
          <tr>
            <Th>Symbol</Th>
            <Th>Timeframe</Th>
            <Th>Period</Th>
            <SortTh label="Sharpe" sortKey="sharpe" activeKey={key} dir={direction} onSort={toggleSort} align="right" />
            <SortTh label="PSR" sortKey="psr" activeKey={key} dir={direction} onSort={toggleSort} align="right" />
            <SortTh label="p-value" sortKey="pValue" activeKey={key} dir={direction} onSort={toggleSort} align="right" />
            <SortTh label="Return" sortKey="totalReturn" activeKey={key} dir={direction} onSort={toggleSort} align="right" />
            <SortTh label="Max DD" sortKey="maxDrawdown" activeKey={key} dir={direction} onSort={toggleSort} align="right" />
            <SortTh label="Trades" sortKey="tradeCount" activeKey={key} dir={direction} onSort={toggleSort} align="right" />
            <SortTh label="Date" sortKey="created" activeKey={key} dir={direction} onSort={toggleSort} />
          </tr>
        </THead>
        <tbody>
          {sorted.map((row) => {
            const returnPoints = toPercentPointsForKey(
              "backtest_list",
              "total_return",
              row.totalReturn,
            );
            const drawdownPoints = toPercentPointsForKey(
              "backtest_list",
              "max_drawdown",
              row.maxDrawdown,
            );
            return (
              <Tr key={row.id} className="relative">
                <Td>
                  <Link
                    to={`/backtests/${encodeURIComponent(row.id)}`}
                    title={`Open ${row.title}`}
                    className="font-medium text-foreground after:absolute after:inset-0 after:content-[''] hover:text-primary"
                  >
                    {row.symbols.join(", ") || "—"}
                  </Link>
                </Td>
                <Td className="text-muted-foreground">
                  {row.timeframes.join(", ") || "—"}
                </Td>
                <Td className="text-muted-foreground" title={`${row.start} → ${row.end}`}>
                  {row.start && row.end ? `${row.start} → ${row.end}` : "—"}
                </Td>
                <Td align="right" mono className={sharpeTextClass(row.sharpe)}>
                  {formatFixed(row.sharpe, 2)}
                </Td>
                <Td align="right" mono className={psrTextClass(row.psr)}>
                  {formatFixed(row.psr, 3)}
                </Td>
                <Td align="right" mono className={pValueTextClass(row.pValue)}>
                  {formatFixed(row.pValue, 3)}
                </Td>
                <Td align="right" mono className={signedPercentTextClass(returnPoints)}>
                  {formatSignedPercent(returnPoints, 2)}
                </Td>
                <Td align="right" mono className="text-muted-foreground">
                  {formatPercent(drawdownPoints, 2)}
                </Td>
                <Td align="right" mono>
                  {formatCount(row.tradeCount)}
                </Td>
                <Td mono>{formatDate(row.createdAt)}</Td>
              </Tr>
            );
          })}
        </tbody>
      </Table>
    </div>
  );
}
