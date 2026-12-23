import type { BreakerCounter, BrokerVolumeSummary, RuleSummary } from "../../lib/backtestDetail";
import type { BacktestConfigSummary } from "../../lib/backtestDetail";
import {
  formatPercent,
  formatUsd,
  UNAVAILABLE_STAT_TEXT,
} from "../../lib/statFormat";
import {
  Badge,
  Card,
  CardBody,
  CardHeader,
  EmptyState,
  KeyValueList,
  Notice,
  Table,
  Td,
  Th,
  THead,
  Tr,
  type Tone,
} from "../../ui";

function limitText(value: number | null): string {
  return value === null ? "Off" : formatPercent(value, 2);
}

function brokerModeLabel(mode: string): string {
  if (mode === "round_up") return "Round up";
  if (mode === "refuse") return "Refuse";
  return mode || UNAVAILABLE_STAT_TEXT;
}

function brokerSummary(volume: BrokerVolumeSummary): string {
  const details: string[] = [];
  if (volume.minVolume !== null) details.push(`min ${volume.minVolume}`);
  if (volume.volumeStep !== null) details.push(`step ${volume.volumeStep}`);
  return details.length > 0
    ? `${brokerModeLabel(volume.mode)} (${details.join(", ")})`
    : brokerModeLabel(volume.mode);
}

function ruleTone(kind: RuleSummary["kind"]): Tone {
  if (kind === "configured") return "info";
  if (kind === "unknown") return "warning";
  return "neutral";
}

function ruleToneLabel(kind: RuleSummary["kind"]): string {
  if (kind === "configured") return "Configured";
  if (kind === "unknown") return "Unknown";
  return "None";
}

function RuleSetBody({ rules }: Readonly<{ rules: RuleSummary }>) {
  if (rules.kind === "none") {
    return (
      <p className="text-xs text-muted-foreground">
        None — this run had no loss-breaker or broker-volume rules configured.
      </p>
    );
  }
  if (rules.kind === "unknown") {
    return (
      <Notice tone="warning">
        The recorded payload does not describe this run&apos;s rule set.
      </Notice>
    );
  }

  const breaker = rules.lossBreaker;
  const volume = rules.brokerVolume;
  return (
    <KeyValueList
      columns={2}
      items={[
        {
          label: "Loss breaker",
          value: breaker ? (breaker.enabled ? "Active" : "Disabled") : "None",
        },
        breaker
          ? { label: "Daily loss limit", value: limitText(breaker.dailyLossPct) }
          : null,
        breaker
          ? {
              label: "Max drawdown limit",
              value: limitText(breaker.maxDrawdownPct),
            }
          : null,
        breaker
          ? {
              label: "Flatten on trip",
              value: breaker.flattenOnTrip ? "Yes" : "No",
            }
          : null,
        {
          label: "Broker volume",
          value: volume ? brokerSummary(volume) : "None",
        },
        volume
          ? {
              label: "Min volume",
              value:
                volume.minVolume !== null
                  ? String(volume.minVolume)
                  : "Resolved from symbol",
            }
          : null,
        volume
          ? {
              label: "Volume step",
              value:
                volume.volumeStep !== null
                  ? String(volume.volumeStep)
                  : "Resolved from symbol",
            }
          : null,
      ]}
    />
  );
}

export function BacktestConfigTab({
  config,
  counters,
}: Readonly<{
  config: BacktestConfigSummary;
  counters: BreakerCounter[];
}>) {
  const period =
    config.start && config.end ? `${config.start} → ${config.end}` : UNAVAILABLE_STAT_TEXT;
  const maxPosition =
    config.maxPositionPct === null
      ? UNAVAILABLE_STAT_TEXT
      : `${formatPercent(config.maxPositionPct, 2)} of equity`;
  const maxLeverage =
    config.maxLeverage === null ? UNAVAILABLE_STAT_TEXT : `${config.maxLeverage}×`;
  const riskPerTrade =
    config.riskPerTradePct === null
      ? UNAVAILABLE_STAT_TEXT
      : formatPercent(config.riskPerTradePct, 2);

  return (
    <div className="flex flex-col gap-4">
      <Card>
        <CardHeader
          title="Configuration"
          description="Run settings recorded on the backtest"
        />
        <CardBody>
          <KeyValueList
            columns={2}
            items={[
              { label: "Strategy", value: config.strategy },
              {
                label: "Version",
                value: config.version ?? UNAVAILABLE_STAT_TEXT,
              },
              {
                label: "Symbols",
                value:
                  config.symbols.length > 0
                    ? config.symbols.join(", ")
                    : UNAVAILABLE_STAT_TEXT,
              },
              {
                label: "Timeframe",
                value: config.timeframe ?? UNAVAILABLE_STAT_TEXT,
              },
              { label: "Period", value: period },
              {
                label: "Initial capital",
                value: formatUsd(config.capital, 0),
              },
              { label: "Risk per trade", value: riskPerTrade },
              { label: "Max position", value: maxPosition },
              { label: "Max leverage", value: maxLeverage },
              {
                label: "Modeling resolution",
                value: config.modelingResolution ?? UNAVAILABLE_STAT_TEXT,
              },
              { label: "Fees", value: config.fees ?? UNAVAILABLE_STAT_TEXT },
              {
                label: "Slippage",
                value: config.slippage ?? UNAVAILABLE_STAT_TEXT,
              },
              { label: "Engine", value: config.engine ?? UNAVAILABLE_STAT_TEXT },
            ]}
          />
        </CardBody>
      </Card>

      <Card>
        <CardHeader
          title="Strategy parameters"
          description={`${config.parameters.length} parameter(s)`}
        />
        <CardBody className="p-0">
          {config.parameters.length === 0 ? (
            <EmptyState
              title="No parameters"
              description="This strategy has no recorded parameter values."
            />
          ) : (
            <Table>
              <THead>
                <tr>
                  <Th>Parameter</Th>
                  <Th>Value</Th>
                </tr>
              </THead>
              <tbody>
                {config.parameters.map((parameter) => (
                  <Tr key={parameter.key}>
                    <Td className="font-medium">{parameter.key}</Td>
                    <Td mono>{parameter.value}</Td>
                  </Tr>
                ))}
              </tbody>
            </Table>
          )}
        </CardBody>
      </Card>

      <Card>
        <CardHeader
          title="Rule set"
          description="Loss breaker and broker volume"
          actions={
            <Badge tone={ruleTone(config.rules.kind)}>
              {ruleToneLabel(config.rules.kind)}
            </Badge>
          }
        />
        <CardBody className="flex flex-col gap-3">
          <RuleSetBody rules={config.rules} />
          {counters.length > 0 ? (
            <div className="border-t border-border pt-3">
              <h4 className="mb-1 text-[10px] font-medium uppercase tracking-widest text-muted-foreground">
                Rule counters
              </h4>
              <KeyValueList
                columns={2}
                items={counters.map((counter) => ({
                  label: counter.label,
                  value: counter.value.toLocaleString("en-US"),
                }))}
              />
            </div>
          ) : null}
        </CardBody>
      </Card>
    </div>
  );
}
