import { Link } from "react-router-dom";

import type { OptimizationListRow, OptimizationSortKey, SortDirection } from "../../lib/optimizationList";
import { formatCreatedAt, formatOptimizationScore } from "../../lib/optimizationList";
import { Table, Td, Th, THead, Tr, SortTh } from "../../ui";
import { evidenceToneClass } from "./optimizationListCells";

const UNMEASURED = "Not measured";

interface OptimizationsTableProps {
  rows: readonly OptimizationListRow[];
  sort: OptimizationSortKey;
  order: SortDirection;
  onSort: (key: OptimizationSortKey) => void;
}

/** One row per saved optimization. The first cell links to the detail page. */
export function OptimizationsTable({ rows, sort, order, onSort }: Readonly<OptimizationsTableProps>) {
  const sortRight = { activeKey: sort, dir: order, onSort, align: "right" as const };
  return (
    <Table>
      <THead>
        <tr>
          <SortTh label="Strategy" sortKey="strategy" activeKey={sort} dir={order} onSort={onSort} align="left" />
          <SortTh label="Symbol" sortKey="symbol" activeKey={sort} dir={order} onSort={onSort} align="left" />
          <Th>TF</Th>
          <SortTh label="Objective" sortKey="metric" activeKey={sort} dir={order} onSort={onSort} align="left" />
          <SortTh
            label="Selected (in-sample)"
            sortKey="best_in_sample"
            title="In-sample selected score: the best value on the train window"
            {...sortRight}
          />
          <SortTh
            label="Best OOS"
            sortKey="best_oos"
            title="Same objective on held-out data. Shown only when the OOS check passes."
            {...sortRight}
          />
          <SortTh label="Trials" sortKey="trials" {...sortRight} />
          <Th>Split</Th>
          <Th>OOS check</Th>
          <SortTh label="Created" sortKey="created" activeKey={sort} dir={order} onSort={onSort} align="right" />
        </tr>
      </THead>
      <tbody>
        {rows.map((row) => {
          const detail = `/optimizations/${encodeURIComponent(row.id)}`;
          const inSample = formatOptimizationScore(row.metricKey, row.bestInSample);
          const oos = formatOptimizationScore(row.metricKey, row.bestOos);
          return (
            <Tr key={row.id}>
              <Td align="left">
                <Link to={detail} className="font-medium text-foreground hover:text-primary">
                  {row.strategy ?? "—"}
                </Link>
              </Td>
              <Td align="left" className="font-mono text-xs text-muted-foreground">
                {row.symbols.join(", ") || "—"}
              </Td>
              <Td align="left" className="font-mono text-xs text-muted-foreground">
                {row.timeframe ?? "—"}
              </Td>
              <Td align="left" className="font-mono text-xs">
                {row.metric}
              </Td>
              <Td align="right" className="font-mono tabular-nums" title={inSample === null ? UNMEASURED : undefined}>
                {inSample ?? "—"}
              </Td>
              <Td align="right" className="font-mono tabular-nums" title={oos === null ? row.oosEvidence.message : undefined}>
                {oos ?? "—"}
              </Td>
              <Td align="right" className="font-mono tabular-nums">
                {row.nTrials ?? "—"}
              </Td>
              <Td align="left" className="font-mono text-xs text-muted-foreground">
                {row.split}
              </Td>
              <Td align="left" className={`text-xs ${evidenceToneClass(row.oosEvidence.state)}`}>
                {row.oosEvidence.label}
              </Td>
              <Td align="right" className="font-mono text-xs text-muted-foreground">
                {formatCreatedAt(row.createdAt)}
              </Td>
            </Tr>
          );
        })}
      </tbody>
    </Table>
  );
}
