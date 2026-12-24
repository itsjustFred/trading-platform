import { Link } from "react-router-dom";

import { Card, CardBody, CardHeader, Table, Td, Th, THead, Tr } from "../../ui";
import {
  formatGridMetric,
  formatGridNumber,
  formatGridPercent,
  gridCellTone,
  gridMetricValue,
  GRID_METRICS,
  runBacktestHref,
  SKIPPED_ENTRIES_HINT,
  skippedEntriesLabel,
  type GridCell,
  type GridMetric,
  type MatrixGridModel,
} from "../../lib/matrixGrid";
import type { MatrixGridRow } from "../../api/types";
import { AccountingBadge } from "../../components/AccountingVersion";
import { TONE_TEXT } from "../../ui/tone";

function FilledCell({ row, metric }: Readonly<{ row: MatrixGridRow; metric: GridMetric }>) {
  const value = gridMetricValue(row, metric);
  const skipped = skippedEntriesLabel(row);
  const body = (
    <>
      <div className={`font-mono text-sm font-semibold tabular-nums ${TONE_TEXT[gridCellTone(value, metric)]}`}>
        {formatGridMetric(value, metric)}
      </div>
      <div className="mt-0.5 font-mono text-[10px] text-muted-foreground tabular-nums">
        Sharpe {formatGridNumber(row.sharpe, 2)} · PSR {formatGridNumber(row.psr, 3)}
      </div>
      <div className="font-mono text-[10px] text-muted-foreground tabular-nums">
        {formatGridNumber(row.total_trades, 0)} trades · win {formatGridPercent(row.win_rate, "win_rate", 1)}
      </div>
      {skipped ? (
        <div className="font-mono text-[10px] text-warning tabular-nums" title={SKIPPED_ENTRIES_HINT}>
          {skipped}
        </div>
      ) : null}
      <AccountingBadge accounting={row.accounting} className="mt-1" />
    </>
  );
  if (!row.backtest_id) {
    // A run without a stored backtest has nothing to open; say so instead of linking nowhere.
    return (
      <div title={`Run ${row.run_id} has no stored backtest (${row.status})`} className="rounded-md border border-border/60 p-2">
        {body}
        <div className="text-[10px] uppercase tracking-wider text-muted-foreground">{row.status}</div>
      </div>
    );
  }
  return (
    <Link
      to={`/backtests/${encodeURIComponent(row.backtest_id)}`}
      className="block rounded-md border border-border bg-background/40 p-2 hover:border-primary/60"
    >
      {body}
    </Link>
  );
}

function EmptyCell({ strategy, symbol, timeframe }: Readonly<{ strategy: string; symbol: string; timeframe: string }>) {
  return (
    <Link
      to={runBacktestHref({ strategy, symbol, timeframe })}
      className="flex items-center justify-center rounded-md border border-dashed border-border p-2 text-[11px] text-muted-foreground hover:border-primary/60 hover:text-foreground"
    >
      Run
    </Link>
  );
}

function GridCellView({
  cell,
  strategy,
  symbol,
  metric,
}: Readonly<{ cell: GridCell; strategy: string; symbol: string; metric: GridMetric }>) {
  if (cell.row) return <FilledCell row={cell.row} metric={metric} />;
  return <EmptyCell strategy={strategy} symbol={symbol} timeframe={cell.timeframe} />;
}

/** Strategy x asset lines by timeframe columns; each cell links to its backtest or to a run. */
export function MatrixGridMatrix({
  model,
  metric,
}: Readonly<{ model: MatrixGridModel; metric: GridMetric }>) {
  const metricLabel = GRID_METRICS.find((option) => option.value === metric)?.label ?? metric;
  return (
    <Card>
      <CardHeader
        title="Strategy × asset × timeframe"
        description={`${metricLabel} · — = unmeasured`}
      />
      <CardBody className="p-0">
        <Table>
          <THead>
            <Tr>
              <Th className="sticky left-0 z-[2] bg-card">Strategy · asset</Th>
              {model.timeframes.map((timeframe) => (
                <Th key={timeframe} align="center">
                  {timeframe}
                </Th>
              ))}
            </Tr>
          </THead>
          <tbody>
            {model.lines.map((line) => (
              <Tr key={line.key}>
                <Td className="sticky left-0 z-[1] bg-card align-top">
                  <div className="font-medium">{line.strategy}</div>
                  <div className="font-mono text-[11px] text-muted-foreground">{line.symbol}</div>
                </Td>
                {line.cells.map((cell) => (
                  <Td key={cell.timeframe} className="min-w-36 align-top">
                    <GridCellView cell={cell} strategy={line.strategy} symbol={line.symbol} metric={metric} />
                  </Td>
                ))}
              </Tr>
            ))}
          </tbody>
        </Table>
      </CardBody>
    </Card>
  );
}
