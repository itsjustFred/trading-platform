import { Card, CardBody, CardHeader, KeyValueList } from "../../ui";
import type { LiveDetailStats } from "../../lib/liveDetailStats";
import { metricValueTooltip, formatMetricValue, type MetricValue } from "../../lib/metricValue";
import { formatPercent, formatSignedUsd } from "../../lib/statFormat";

/** Realized trade statistics of the account, each figure with its missing reason. */
export function LiveDetailStatsTab({ stats }: Readonly<{ stats: LiveDetailStats }>) {
  const count = (metric: MetricValue) =>
    formatMetricValue(metric, (value) => value.toLocaleString("en-US"));
  const signedUsd = (metric: MetricValue) =>
    formatMetricValue(metric, (value) => formatSignedUsd(value));
  const percent = (metric: MetricValue) =>
    formatMetricValue(metric, (value) => formatPercent(value));
  return (
    <Card>
      <CardHeader title="Trade stats" description="realized, closed trades" />
      <CardBody>
        <KeyValueList
          columns={2}
          items={[
            { label: "Winning trades", value: count(stats.winningTrades), title: metricValueTooltip(stats.winningTrades) },
            { label: "Losing trades", value: count(stats.losingTrades), title: metricValueTooltip(stats.losingTrades) },
            { label: "Win rate", value: percent(stats.winRate), title: metricValueTooltip(stats.winRate) },
            { label: "Trades", value: count(stats.totalTrades), title: metricValueTooltip(stats.totalTrades) },
            { label: "Gross PnL (before commissions)", value: signedUsd(stats.totalPnl), title: metricValueTooltip(stats.totalPnl) },
            { label: "Net PnL (after commissions)", value: signedUsd(stats.netPnl), title: metricValueTooltip(stats.netPnl) },
            { label: "Max drawdown", value: percent(stats.maxDrawdown), title: metricValueTooltip(stats.maxDrawdown) },
          ]}
        />
      </CardBody>
    </Card>
  );
}
