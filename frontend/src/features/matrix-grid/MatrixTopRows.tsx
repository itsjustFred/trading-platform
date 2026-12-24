import { Card, CardBody, CardHeader } from "../../ui";
import {
  formatGridNumber,
  formatRanking,
  rankingTone,
  rankingValue,
  topRowsBy,
  type RankingMetric,
} from "../../lib/matrixGrid";
import type { MatrixGridRow } from "../../api/types";
import { AccountingBadge } from "../../components/AccountingVersion";
import { TONE_TEXT } from "../../ui/tone";

const TITLES: Record<RankingMetric, string> = {
  sharpe: "Top Sharpe",
  cagr: "Top CAGR",
  psr: "Top PSR",
};

function RankingCard({ metric, rows }: Readonly<{ metric: RankingMetric; rows: MatrixGridRow[] }>) {
  const top = topRowsBy(rows, metric);
  return (
    <Card>
      <CardHeader title={TITLES[metric]} />
      <CardBody className="flex flex-col gap-1 p-2">
        {top.length === 0 ? (
          <div className="px-2 py-3 text-xs text-muted-foreground">No measured values in this selection.</div>
        ) : null}
        {top.map((row) => {
          const value = rankingValue(row, metric);
          const tone = rankingTone(metric, value);
          return (
            <div key={row.run_id} className="flex items-center justify-between gap-3 rounded-md px-2 py-1.5 hover:bg-accent/40">
              <div className="min-w-0">
                <div className="truncate text-xs font-medium">{row.strategy}</div>
                <div className="font-mono text-[10px] text-muted-foreground">
                  {row.symbol} · {row.timeframe} · {formatGridNumber(row.total_trades, 0)} trades
                </div>
                <AccountingBadge accounting={row.accounting} className="mt-0.5" />
              </div>
              <div className={`font-mono text-sm font-semibold tabular-nums ${TONE_TEXT[tone]}`}>
                {formatRanking(metric, value)}
              </div>
            </div>
          );
        })}
      </CardBody>
    </Card>
  );
}

export function MatrixTopRows({ rows }: Readonly<{ rows: MatrixGridRow[] }>) {
  return (
    <div className="grid grid-cols-1 gap-3 xl:grid-cols-3">
      <RankingCard metric="sharpe" rows={rows} />
      <RankingCard metric="cagr" rows={rows} />
      <RankingCard metric="psr" rows={rows} />
    </div>
  );
}
