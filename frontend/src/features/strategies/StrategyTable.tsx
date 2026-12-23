import { Link } from "react-router-dom";

import type { StrategyMeta } from "../../api/types";
import { strategyBestSharpe, type StrategySortKey } from "../../lib/strategyList";
import { SortTh, Table, THead, Th, Tr, Td } from "../../ui";
import { formatCount, formatDate, formatSharpe, sharpeTextClass } from "./format";
import { StrategyLabels } from "./StrategyLabels";

export function StrategyTable({
  strategies,
  sharpeIndex,
  sortKey,
  sortDirection,
  onSort,
}: {
  strategies: readonly StrategyMeta[];
  sharpeIndex: ReadonlyMap<string, number>;
  sortKey: StrategySortKey;
  sortDirection: "asc" | "desc";
  onSort: (key: StrategySortKey) => void;
}) {
  return (
    <Table>
      <THead>
        <tr>
          <SortTh
            label="Name"
            sortKey="name"
            activeKey={sortKey}
            dir={sortDirection}
            onSort={onSort}
          />
          <Th>Labels</Th>
          <SortTh
            label="# Backtests"
            sortKey="backtests"
            activeKey={sortKey}
            dir={sortDirection}
            onSort={onSort}
            align="right"
          />
          <SortTh
            label="Best Sharpe"
            sortKey="sharpe"
            activeKey={sortKey}
            dir={sortDirection}
            onSort={onSort}
            align="right"
          />
          <Th>Engine</Th>
          <SortTh
            label="Created"
            sortKey="created"
            activeKey={sortKey}
            dir={sortDirection}
            onSort={onSort}
          />
        </tr>
      </THead>
      <tbody>
        {strategies.map((strategy) => {
          const sharpe = strategyBestSharpe(strategy, sharpeIndex);
          return (
            <Tr key={strategy.slug} className="relative">
              <Td>
                <Link
                  to={`/strategies/${encodeURIComponent(strategy.slug)}`}
                  className="font-medium text-foreground after:absolute after:inset-0 after:content-[''] hover:text-primary"
                >
                  {strategy.name}
                  <span className="mt-0.5 block font-mono text-[11px] text-muted-foreground">
                    {strategy.slug}
                  </span>
                </Link>
              </Td>
              <Td>
                <StrategyLabels strategy={strategy} />
              </Td>
              <Td align="right" mono>
                {formatCount(strategy.backtest_count)}
              </Td>
              <Td align="right" mono className={sharpeTextClass(sharpe)}>
                {formatSharpe(sharpe)}
              </Td>
              <Td className="text-muted-foreground">{strategy.engine || "—"}</Td>
              <Td mono>{formatDate(strategy.created_at)}</Td>
            </Tr>
          );
        })}
      </tbody>
    </Table>
  );
}