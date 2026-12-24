import { Card, CardBody, CardHeader, Table, Td, Th, THead, Tr } from "../../ui";
import {
  formatGridNumber,
  formatGridPercent,
  gridCellTone,
} from "../../lib/matrixGrid";
import type { MatrixGridRow, MatrixGridStrategySummary } from "../../api/types";
import { AccountingBadge } from "../../components/AccountingVersion";
import { leastCurrentAccounting } from "../../lib/accountingVersion";
import { TONE_TEXT } from "../../ui/tone";

/**
 * Per-strategy roll-up from the overview: averages and best/worst combinations.
 * `rows` are the unfiltered runs the roll-up was built from; a strategy is
 * marked when any of its runs is not from the current accounting.
 */
export function MatrixStrategySummary({
  summaries,
  rows,
}: Readonly<{ summaries: MatrixGridStrategySummary[]; rows: readonly MatrixGridRow[] }>) {
  return (
    <Card>
      <CardHeader title="Strategy summary" description={`${summaries.length} strategies`} />
      <CardBody className="p-0">
        <Table>
          <THead>
            <Tr>
              <Th>Strategy</Th>
              <Th align="center">OK / requested</Th>
              <Th align="right">Trades</Th>
              <Th align="right">Avg Sharpe</Th>
              <Th align="right">Best Sharpe</Th>
              <Th align="right">Avg CAGR</Th>
              <Th align="right">Best CAGR</Th>
              <Th align="right">Avg PSR</Th>
              <Th align="right">Worst DD</Th>
              <Th>Best Sharpe combo</Th>
            </Tr>
          </THead>
          <tbody>
            {summaries.map((summary) => (
              <Tr key={summary.strategy}>
                <Td className="font-medium">
                  <div className="flex flex-col items-start gap-1">
                    {summary.strategy}
                    <AccountingBadge
                      accounting={leastCurrentAccounting(
                        rows.filter((row) => row.strategy === summary.strategy).map((row) => row.accounting),
                      )}
                    />
                  </div>
                </Td>
                <Td align="center" mono>{summary.ok}/{summary.requested}</Td>
                <Td align="right" mono>{formatGridNumber(summary.total_trades, 0)}</Td>
                <Td align="right" mono>{formatGridNumber(summary.avg_sharpe, 2)}</Td>
                <Td align="right" mono className={TONE_TEXT[gridCellTone(summary.best_sharpe ?? null, "sharpe")]}>
                  {formatGridNumber(summary.best_sharpe, 2)}
                </Td>
                <Td align="right" mono>{formatGridPercent(summary.avg_cagr, "cagr", 2)}</Td>
                <Td align="right" mono>{formatGridPercent(summary.best_cagr, "cagr", 2)}</Td>
                <Td align="right" mono>{formatGridNumber(summary.avg_psr, 3)}</Td>
                <Td align="right" mono className={TONE_TEXT[gridCellTone(summary.worst_max_drawdown_pct ?? null, "max_drawdown_pct")]}>
                  {formatGridPercent(summary.worst_max_drawdown_pct, "max_drawdown_pct", 2)}
                </Td>
                <Td className="text-muted-foreground">
                  {summary.best_sharpe_combo
                    ? `${summary.best_sharpe_combo.symbol} · ${summary.best_sharpe_combo.timeframe}`
                    : "—"}
                </Td>
              </Tr>
            ))}
          </tbody>
        </Table>
      </CardBody>
    </Card>
  );
}
