import { deploymentFigures, type DeploymentStatsState } from "../../lib/liveDeploymentStats";
import { formatMetricValue, metricValueTooltip } from "../../lib/metricValue";
import { formatPercent, formatSignedUsd, UNAVAILABLE_STAT_TEXT } from "../../lib/statFormat";
import { formatRelativeTime } from "../../lib/taskView";
import { Td, Th } from "../../ui";
import { formatLiveTime, signedTextClass } from "./liveFormat";

/** Headers of {@link DeploymentStatsCells}; both deployment tables use the pair. */
export function DeploymentStatsHeaders() {
  return (
    <>
      <Th align="right" title="Realized P&L of closed round trips, before fees">
        P&amp;L
      </Th>
      <Th align="right" title="Closed round trips and the share of them that won">
        Trades · win
      </Th>
      <Th title="Newest signal of the strategy, refused ones included">Last signal</Th>
    </>
  );
}

export function DeploymentStatsCells({ state }: Readonly<{ state: DeploymentStatsState }>) {
  const figures = deploymentFigures(state);
  const trades = formatMetricValue(figures.totalTrades, (value) => value.toLocaleString("en-US"));
  const winRate = formatMetricValue(figures.winRate, (value) => formatPercent(value, 0));
  return (
    <>
      <Td
        align="right"
        mono
        className={signedTextClass(figures.totalPnl.value)}
        title={metricValueTooltip(figures.totalPnl)}
      >
        {formatMetricValue(figures.totalPnl, formatSignedUsd)}
      </Td>
      <Td
        align="right"
        mono
        title={metricValueTooltip(figures.totalTrades) ?? metricValueTooltip(figures.winRate)}
      >
        {figures.totalTrades.value === null ? trades : `${trades} · ${winRate}`}
      </Td>
      {figures.lastSignalAt === null ? (
        <Td className="text-muted-foreground" title={figures.lastSignalMissingReason}>
          {UNAVAILABLE_STAT_TEXT}
        </Td>
      ) : (
        <Td className="text-muted-foreground" title={`${formatLiveTime(figures.lastSignalAt)} UTC`}>
          {formatRelativeTime(figures.lastSignalAt)}
          {figures.lastSignalRefused ? " · refused" : null}
        </Td>
      )}
    </>
  );
}
