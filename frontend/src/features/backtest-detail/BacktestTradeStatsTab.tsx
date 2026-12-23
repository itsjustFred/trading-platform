import { StatCard } from "../../components/StatCard";
import { Card, CardBody, CardHeader } from "../../ui";
import type { BreakerCounter } from "../../lib/backtestDetail";
import { UNAVAILABLE_STAT_TEXT } from "../../lib/statFormat";

export interface TradeStatsSummary {
  totalTrades: number;
  longTrades: number;
  shortTrades: number;
  pageTrades: number;
  statsAreWholeBacktest: boolean;
  wins: number;
  losses: number;
  totalPnl: number | null;
  avgPnl: number | null;
  bestTradeText: string;
  worstTradeText: string;
  avgWin: number | null;
  avgLoss: number | null;
  avgHoldText: string;
  pageScopedNote: string;
}

function splitPercent(part: number, total: number): string {
  if (total <= 0) return "0%";
  return `${((part / total) * 100).toFixed(1)}%`;
}

export function BacktestTradeStatsTab({
  summary,
  counters,
}: Readonly<{
  summary: TradeStatsSummary;
  counters: BreakerCounter[];
}>) {
  const scoped = !summary.statsAreWholeBacktest;
  const splitTotal = summary.longTrades + summary.shortTrades;
  const longWidth = splitTotal > 0 ? (summary.longTrades / splitTotal) * 100 : 0;
  const shortWidth =
    splitTotal > 0 ? (summary.shortTrades / splitTotal) * 100 : 0;

  return (
    <div className="flex flex-col gap-4">
      <Card>
        <CardHeader
          title="Trade statistics"
          description={
            scoped ? summary.pageScopedNote : "Whole-backtest figures"
          }
        />
        <CardBody className="flex flex-col gap-4">
          <div className="grid grid-cols-2 gap-3 md:grid-cols-3 xl:grid-cols-5">
            <StatCard
              label="Total trades"
              value={summary.totalTrades}
              format="number"
            />
            <StatCard
              label="Wins / Losses"
              value={`${summary.wins} / ${summary.losses}`}
            />
            <StatCard
              label="Total P&L"
              value={summary.totalPnl}
              format="currency"
            />
            <StatCard
              label="Avg P&L"
              value={summary.avgPnl}
              format="currency"
            />
            <StatCard
              label="Avg bars held"
              value={summary.avgHoldText}
            />
            <StatCard label="Avg win" value={summary.avgWin} format="currency" />
            <StatCard
              label="Avg loss"
              value={summary.avgLoss}
              format="currency"
            />
            <StatCard
              label="Largest win"
              value={summary.bestTradeText}
              color={
                summary.bestTradeText === UNAVAILABLE_STAT_TEXT
                  ? undefined
                  : "var(--color-success)"
              }
            />
            <StatCard
              label="Largest loss"
              value={summary.worstTradeText}
              color={
                summary.worstTradeText === UNAVAILABLE_STAT_TEXT
                  ? undefined
                  : "var(--color-destructive)"
              }
            />
          </div>

          <div className="rounded-md border border-border bg-background/40 p-3">
            <div className="flex flex-wrap items-baseline justify-between gap-2 text-xs">
              <span className="font-medium">
                Long{" "}
                <span className="font-mono tabular-nums text-success">
                  {summary.longTrades}
                </span>{" "}
                · {splitPercent(summary.longTrades, splitTotal)}
              </span>
              <span className="font-medium">
                Short{" "}
                <span className="font-mono tabular-nums text-destructive">
                  {summary.shortTrades}
                </span>{" "}
                · {splitPercent(summary.shortTrades, splitTotal)}
              </span>
            </div>
            <div className="mt-2 flex h-1.5 overflow-hidden rounded-full bg-muted">
              {splitTotal > 0 ? (
                <>
                  <div
                    className="bg-primary"
                    style={{ width: `${longWidth}%` }}
                  />
                  <div className="bg-violet" style={{ width: `${shortWidth}%` }} />
                </>
              ) : null}
            </div>
            <p className="mt-1.5 text-[11px] text-muted-foreground">
              {scoped
                ? summary.pageScopedNote
                : `Long/short counts cover the ${summary.totalTrades} trades in this run.`}
            </p>
          </div>
        </CardBody>
      </Card>

      {counters.length > 0 ? (
        <Card>
          <CardHeader
            title="Rule counters"
            description="Loss-breaker and broker-volume events recorded on this run"
          />
          <CardBody>
            <div className="grid grid-cols-2 gap-3 md:grid-cols-4">
              {counters.map((counter) => (
                <StatCard
                  key={counter.key}
                  label={counter.label}
                  value={counter.value}
                  format="number"
                />
              ))}
            </div>
          </CardBody>
        </Card>
      ) : null}
    </div>
  );
}
