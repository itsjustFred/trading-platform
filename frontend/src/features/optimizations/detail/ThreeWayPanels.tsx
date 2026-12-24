import type { ThreeWayPayload } from "../../../api/types";
import { formatStatCell } from "../../../lib/optimizationDetail";
import { shortPeriod } from "../../../lib/optimizationBaseFilter";
import { Card, CardBody, CardHeader, cn, KeyValueList } from "../../../ui";
import { StatsPanel } from "./StatsPanel";

const SEGMENT_LABELS: ReadonlyArray<{
  key: keyof ThreeWayPayload["segments"];
  label: string;
  tone: string;
}> = [
  { key: "train", label: "Train", tone: "text-primary" },
  { key: "validation", label: "Validation (selection)", tone: "text-warning" },
  { key: "test", label: "Test (holdout)", tone: "text-success" },
  { key: "embargo_train_val", label: "Embargo train→validation", tone: "text-muted-foreground" },
  { key: "embargo_val_test", label: "Embargo validation→test", tone: "text-muted-foreground" },
];

function checkValue(value: number | null): string {
  return value === null || !Number.isFinite(value) ? "N/A" : value.toFixed(3);
}

/** The three windows, the winner on each, the overfitting hints and the test spread. */
export function ThreeWayPanels({
  threeWay,
  metricKey,
  shortSampleMetrics,
}: Readonly<{ threeWay: ThreeWayPayload; metricKey: string; shortSampleMetrics?: readonly string[] }>) {
  const { segments, winner, overfitting, test_distribution: distribution, selection } = threeWay;
  const flagged = !overfitting.passed;
  const checks = [
    { label: "Train → validation degradation", check: overfitting.checks.degradation },
    { label: "Deflated Sharpe (selection-luck hint)", check: overfitting.checks.deflated_sharpe },
  ];

  return (
    <div className="flex flex-col gap-4">
      <Card>
        <CardHeader title="Windows" description="Train searches, validation selects, test is the untouched holdout." />
        <CardBody>
          <KeyValueList
            columns={3}
            items={SEGMENT_LABELS.map((item) => ({
              label: <span className={item.tone}>{item.label}</span>,
              value: <span className="font-mono text-xs">{shortPeriod(segments[item.key].start, segments[item.key].end)}</span>,
            }))}
          />
        </CardBody>
      </Card>

      <div className="grid gap-3 md:grid-cols-3">
        <StatsPanel title="Winner on train" stats={winner.train_metrics} tone="primary" />
        <StatsPanel title="Winner on validation" stats={winner.validation_metrics} tone="warning" />
        <StatsPanel
          title="Winner on test (holdout)"
          stats={winner.test_metrics}
          tone="success"
          shortSampleMetrics={shortSampleMetrics}
        />
      </div>

      <Card className={cn(flagged ? "border-warning/40" : "border-success/40")}>
        <CardHeader
          title={
            <span className={cn("text-xs uppercase tracking-widest", flagged ? "text-warning" : "text-success")}>
              Overfitting check: {flagged ? "flagged" : "passed"}
            </span>
          }
          description="These are hints, not a verdict on the strategy. The deflated Sharpe asks whether the winner may be selection luck across many trials. A flag does not block the result."
        />
        <CardBody className="flex flex-col gap-3">
          <div className="grid gap-3 md:grid-cols-2">
            {checks.map((item) => (
              <div key={item.label} className="rounded-md border border-border p-3">
                <div className="text-[10px] uppercase tracking-wider text-muted-foreground">{item.label}</div>
                <div className="mt-1 flex flex-wrap items-baseline gap-2">
                  <span className={cn("font-mono text-lg tabular-nums", item.check.passed ? "text-success" : "text-warning")}>
                    {checkValue(item.check.value)}
                  </span>
                  <span className="text-xs text-muted-foreground">threshold {item.check.threshold.toFixed(3)}</span>
                  {item.check.passed ? null : <span className="text-xs text-warning">above threshold</span>}
                  {item.check.computable ? null : (
                    <span className="rounded border border-border px-1.5 text-[10px] text-muted-foreground">not computable</span>
                  )}
                </div>
              </div>
            ))}
          </div>
          {overfitting.reasons.length > 0 ? (
            <ul className="list-disc pl-5 text-xs leading-relaxed text-warning">
              {overfitting.reasons.map((reason) => (
                <li key={reason}>{reason}</li>
              ))}
            </ul>
          ) : null}
        </CardBody>
      </Card>

      <Card>
        <CardHeader
          title={`Test distribution (top ${Math.round(selection.top_fraction * 100)}% by validation)`}
          description={distribution.note || undefined}
        />
        <CardBody>
          <KeyValueList
            columns={3}
            items={[
              { label: "Candidates tested", value: <span className="font-mono tabular-nums">{distribution.count}</span> },
              {
                label: "Share profitable",
                value: <span className="font-mono tabular-nums">{`${(distribution.share_profitable * 100).toFixed(1)}%`}</span>,
              },
              {
                label: `Median ${metricKey}`,
                value: (
                  <span className="font-mono tabular-nums">
                    {formatStatCell(metricKey, distribution.median_target_metric) ?? "—"}
                  </span>
                ),
              },
              {
                label: "Rank correlation (validation → test)",
                value: (
                  <span className="font-mono tabular-nums">
                    {distribution.spearman_validation_to_test === null
                      ? "—"
                      : distribution.spearman_validation_to_test.toFixed(2)}
                  </span>
                ),
              },
            ]}
          />
        </CardBody>
      </Card>
    </div>
  );
}
