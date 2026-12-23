import { StatCard } from "../../components/StatCard";
import { metricValueTooltip } from "../../lib/metricValue";
import type { LiveDetailStats } from "../../lib/liveDetailStats";
import { ComingSoon } from "../../ui";

const NO_BALANCE_REASON = "no balance snapshots recorded yet";

/** KPI row of the live account page. Unknown figures render as the em dash. */
export function LiveDetailKpis({
  stats,
  openPositions,
}: Readonly<{ stats: LiveDetailStats; openPositions: number | null }>) {
  const noBalance = stats.currentBalance === null;
  return (
    <div className="flex flex-col gap-3">
      <div className="grid grid-cols-2 gap-3 md:grid-cols-3 xl:grid-cols-4">
        <StatCard
          label="Equity"
          value={stats.currentEquity}
          format="currency"
          title={stats.currentEquity === null ? NO_BALANCE_REASON : undefined}
        />
        <StatCard
          label="Balance"
          value={stats.currentBalance}
          format="currency"
          title={noBalance ? NO_BALANCE_REASON : undefined}
        />
        <StatCard
          label="Total PnL (gross)"
          value={stats.totalPnl.value}
          format="currency"
          title={metricValueTooltip(stats.totalPnl)}
        />
        <StatCard
          label="Max DD (lower = better)"
          value={stats.maxDrawdown.value}
          format="percent"
          percentScale="points"
          title={metricValueTooltip(stats.maxDrawdown)}
          color={stats.maxDrawdown.value === null ? undefined : "var(--color-destructive)"}
        />
        <StatCard
          label="Win rate (higher = better)"
          value={stats.winRate.value}
          format="percent"
          percentScale="points"
          title={metricValueTooltip(stats.winRate)}
        />
        <StatCard
          label="Trades"
          value={stats.totalTrades.value}
          format="number"
          title={metricValueTooltip(stats.totalTrades)}
        />
        <StatCard
          label="Open positions"
          value={openPositions}
          format="number"
          subtitle={openPositions === null ? "positions not loaded" : "live"}
        />
      </div>
      <ComingSoon
        compact
        title="Return %"
        needs="a starting-capital figure on the live account, which no endpoint returns yet"
      />
    </div>
  );
}
