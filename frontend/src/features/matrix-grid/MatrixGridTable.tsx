import { Link } from "react-router-dom";

import { Button, Card, CardBody, CardHeader, SortTh, StatusBadge, Table, Td, Th, THead, Tr } from "../../ui";
import {
  formatGridNumber,
  formatGridPercent,
  gridCellTone,
  SKIPPED_ENTRIES_HINT,
  skippedEntriesLabel,
  type MatrixSortDir,
  type MatrixSortKey,
} from "../../lib/matrixGrid";
import type { MatrixGridRow } from "../../api/types";
import { AccountingBadge } from "../../components/AccountingVersion";
import { TONE_TEXT } from "../../ui/tone";

export const MATRIX_PAGE_SIZE = 100;

interface MatrixGridTableProps {
  rows: MatrixGridRow[];
  total: number;
  sortKey: MatrixSortKey;
  sortDir: MatrixSortDir;
  onSort: (key: MatrixSortKey) => void;
  page: number;
  pageCount: number;
  onPage: (page: number) => void;
}

function NumberCell({ value, digits = 2, tone }: Readonly<{ value: number | null | undefined; digits?: number; tone?: string }>) {
  return (
    <Td align="right" mono className={tone}>
      {formatGridNumber(value, digits)}
    </Td>
  );
}

/** Up to two trade samples as "BUY +120 · SELL -30"; "—" when the run has none. */
function sampleText(row: MatrixGridRow): string {
  const trades = row.trades ?? [];
  if (trades.length === 0) return "—";
  return trades
    .slice(0, 2)
    .map((trade) => `${trade.direction} ${formatGridNumber(trade.pnl, 0)}`)
    .join(" · ");
}

function RunCell({ row }: Readonly<{ row: MatrixGridRow }>) {
  if (!row.backtest_id) {
    return <span className="text-muted-foreground" title="No stored backtest">{row.run_id}</span>;
  }
  return (
    <Link className="font-mono text-primary hover:underline" to={`/backtests/${encodeURIComponent(row.backtest_id)}`}>
      {row.backtest_id}
    </Link>
  );
}

export function MatrixGridTable({
  rows,
  total,
  sortKey,
  sortDir,
  onSort,
  page,
  pageCount,
  onPage,
}: Readonly<MatrixGridTableProps>) {
  return (
    <Card>
      <CardHeader title="All combinations" description={`${total} rows · page ${page} of ${pageCount}`} />
      <CardBody className="p-0">
        <Table>
          <THead>
            <Tr>
              <SortTh label="Strategy" sortKey="strategy" activeKey={sortKey} dir={sortDir} onSort={onSort} />
              <SortTh label="Asset" sortKey="symbol" activeKey={sortKey} dir={sortDir} onSort={onSort} />
              <SortTh label="TF" sortKey="timeframe" activeKey={sortKey} dir={sortDir} onSort={onSort} />
              <Th>Status</Th>
              <SortTh label="Trades" sortKey="total_trades" activeKey={sortKey} dir={sortDir} onSort={onSort} align="right" />
              <SortTh label="Total PnL" sortKey="total_pnl" activeKey={sortKey} dir={sortDir} onSort={onSort} align="right" />
              <SortTh label="Net %" sortKey="net_profit_pct" activeKey={sortKey} dir={sortDir} onSort={onSort} align="right" />
              <SortTh label="Sharpe" sortKey="sharpe" activeKey={sortKey} dir={sortDir} onSort={onSort} align="right" />
              <SortTh label="CAGR" sortKey="cagr" activeKey={sortKey} dir={sortDir} onSort={onSort} align="right" />
              <SortTh label="Max DD" sortKey="max_drawdown_pct" activeKey={sortKey} dir={sortDir} onSort={onSort} align="right" />
              <SortTh label="Win %" sortKey="win_rate" activeKey={sortKey} dir={sortDir} onSort={onSort} align="right" />
              <SortTh label="PSR" sortKey="psr" activeKey={sortKey} dir={sortDir} onSort={onSort} align="right" />
              <Th>Backtest</Th>
              <Th>Samples</Th>
            </Tr>
          </THead>
          <tbody>
            {rows.map((row) => (
              <Tr key={row.run_id}>
                <Td className="font-medium">{row.strategy}</Td>
                <Td className="font-mono">{row.symbol}</Td>
                <Td className="font-mono">{row.timeframe}</Td>
                <Td>
                  <div className="flex flex-col items-start gap-1">
                    <StatusBadge status={row.status} />
                    <AccountingBadge accounting={row.accounting} />
                  </div>
                </Td>
                <Td align="right" mono>
                  {formatGridNumber(row.total_trades, 0)}
                  {skippedEntriesLabel(row) ? (
                    <div className="text-[10px] text-warning" title={SKIPPED_ENTRIES_HINT}>
                      {skippedEntriesLabel(row)}
                    </div>
                  ) : null}
                </Td>
                <NumberCell value={row.total_pnl} digits={0} tone={TONE_TEXT[gridCellTone(row.total_pnl ?? null, "net_profit_pct")]} />
                <Td align="right" mono className={TONE_TEXT[gridCellTone(row.net_profit_pct ?? null, "net_profit_pct")]}>
                  {formatGridPercent(row.net_profit_pct, "net_profit_pct", 2)}
                </Td>
                <Td align="right" mono className={TONE_TEXT[gridCellTone(row.sharpe ?? null, "sharpe")]}>
                  {formatGridNumber(row.sharpe, 2)}
                </Td>
                <Td align="right" mono className={TONE_TEXT[gridCellTone(row.cagr ?? null, "net_profit_pct")]}>
                  {formatGridPercent(row.cagr, "cagr", 2)}
                </Td>
                <Td align="right" mono className={TONE_TEXT[gridCellTone(row.max_drawdown_pct ?? null, "max_drawdown_pct")]}>
                  {formatGridPercent(row.max_drawdown_pct, "max_drawdown_pct", 2)}
                </Td>
                <Td align="right" mono>
                  {formatGridPercent(row.win_rate, "win_rate", 1)}
                </Td>
                <Td align="right" mono className={TONE_TEXT[gridCellTone(row.psr ?? null, "psr")]}>
                  {formatGridNumber(row.psr, 3)}
                </Td>
                <Td>
                  <RunCell row={row} />
                </Td>
                <Td className="text-muted-foreground">{sampleText(row)}</Td>
              </Tr>
            ))}
          </tbody>
        </Table>
        <div className="flex items-center justify-between gap-3 border-t border-border px-4 py-2.5">
          <Button variant="outline" size="sm" disabled={page <= 1} onClick={() => onPage(page - 1)}>
            Previous
          </Button>
          <span className="text-xs text-muted-foreground">
            Page {page} of {pageCount}
          </span>
          <Button variant="outline" size="sm" disabled={page >= pageCount} onClick={() => onPage(page + 1)}>
            Next
          </Button>
        </div>
      </CardBody>
    </Card>
  );
}
