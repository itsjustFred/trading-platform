import { useMemo } from "react";
import { useQuery } from "@tanstack/react-query";
import { useParams, useSearchParams } from "react-router-dom";

import { getOptimization } from "../api/client";
import type { OptimizationDetail } from "../api/types";
import { StatCard } from "../components/StatCard";
import { useBaseBacktestInfo } from "../features/optimizations/baseBacktest";
import { ComparisonScatter } from "../features/optimizations/detail/OptimizationCharts";
import { ComparisonTable } from "../features/optimizations/detail/ComparisonTable";
import { ParameterExplorer } from "../features/optimizations/detail/ParameterExplorer";
import { ParameterRangesTable } from "../features/optimizations/detail/ParameterRangesTable";
import { StatsPanel } from "../features/optimizations/detail/StatsPanel";
import { ThreeWayPanels } from "../features/optimizations/detail/ThreeWayPanels";
import { describeError } from "../lib/errorMessage";
import { measuredOrNull } from "../lib/backtestListMetrics";
import {
  buildComparisonRows,
  optimizationPeriodLabel,
  overfittingState,
  scoreScatter,
} from "../lib/optimizationDetail";
import {
  classifyOptimizationOosEvidence,
  resolveCompatibleInSampleValue,
  resolveOptimizationMetricKey,
  type OptimizationOosEvidenceState,
} from "../lib/optimizationEvidence";
import {
  formatOptimizationScore,
  formatSplit,
  numericStat,
} from "../lib/optimizationList";
import {
  ButtonLink,
  Card,
  CardBody,
  CardHeader,
  ComingSoon,
  EmptyState,
  ErrorState,
  KeyValueList,
  Notice,
  PageBody,
  PageHeader,
  Skeleton,
  Tabs,
} from "../ui";

const TAB_VALUES = ["runs", "parameters", "verdict"] as const;
type DetailTab = (typeof TAB_VALUES)[number];

function parseTab(value: string | null): DetailTab {
  return TAB_VALUES.find((tab) => tab === value) ?? "runs";
}

const EVIDENCE_TONE: Record<OptimizationOosEvidenceState, "success" | "warning" | "info"> = {
  available: "success",
  decayed: "warning",
  degraded: "warning",
  unavailable: "info",
};

const OVERFIT_LABEL = {
  passed: "Passed",
  flagged: "Flagged",
  "not-computed": "Not computed",
} as const;

export function OptimizationResultsPage() {
  const { id = "" } = useParams<{ id: string }>();
  const [searchParams, setSearchParams] = useSearchParams();
  const tab = parseTab(searchParams.get("tab"));

  const optimizationQuery = useQuery({
    queryKey: ["optimization", id],
    queryFn: () => getOptimization(id),
    enabled: id.length > 0,
    staleTime: 300_000,
  });
  const optimization = optimizationQuery.data;
  const infoQuery = useBaseBacktestInfo(optimization?.base_backtest_id ?? "");
  const info = infoQuery.data;

  const rows = useMemo(
    () => (optimization ? buildComparisonRows(optimization) : []),
    [optimization],
  );

  const setTab = (next: DetailTab) => {
    const params = new URLSearchParams(searchParams);
    params.set("tab", next);
    setSearchParams(params, { replace: true });
  };

  const header = (
    <PageHeader
      title={info?.strategy_display_name || info?.strategy || "Optimization"}
      description={optimization ? describeHeader(optimization, info?.symbols, info?.data_timeframe) : undefined}
      actions={
        <ButtonLink to="/optimizations" variant="outline">
          Back
        </ButtonLink>
      }
    />
  );

  if (optimizationQuery.isPending) {
    return (
      <div className="flex flex-col">
        {header}
        <PageBody>
          <Skeleton className="h-64 w-full" />
        </PageBody>
      </div>
    );
  }

  if (optimizationQuery.isError || !optimization) {
    return (
      <div className="flex flex-col">
        {header}
        <PageBody>
          <ErrorState
            title="Could not load this optimization"
            error={describeError(optimizationQuery.error, "Optimization not found.")}
          />
        </PageBody>
      </div>
    );
  }

  const metricKey = resolveOptimizationMetricKey(optimization.target_metric);
  const threeWay = optimization.three_way ?? null;
  const hasThreeWay = threeWay !== null;

  const compatibleMetric = optimization.oos_comparison ?? {
    metric_key: optimization.best_metric_key,
    in_sample_value: optimization.best_raw_value,
    compatible: optimization.best_metric_key != null && optimization.best_raw_value != null,
  };
  // A three-way result's OOS evidence is the untouched holdout. Its test_stats is
  // the validation (selection) window, so it must not be read as out-of-sample.
  const oosEvidence = classifyOptimizationOosEvidence(
    optimization.target_metric,
    resolveCompatibleInSampleValue(optimization.target_metric, compatibleMetric),
    hasThreeWay ? optimization.final_test_stats : optimization.test_stats,
    optimization.oos_status ?? "unavailable",
  );
  const validationValue = threeWay ? numericStat(threeWay.winner.validation_metrics, metricKey) : null;
  const overfit = OVERFIT_LABEL[overfittingState(threeWay)];

  return (
    <div className="flex flex-col">
      {header}
      <PageBody>
        <div className="grid grid-cols-2 gap-3 md:grid-cols-3 xl:grid-cols-6">
          <StatCard label="Trials" value={optimization.n_trials} format="none" />
          <StatCard
            label="In-sample selected score"
            value={formatOptimizationScore(metricKey, measuredOrNull(optimization.best_value))}
            format="none"
            title="The best value the optimizer found on the train window"
          />
          <StatCard
            label="Validation (selected)"
            value={formatOptimizationScore(metricKey, validationValue)}
            format="none"
            title={hasThreeWay ? undefined : "Only runs with a validation split have this score"}
          />
          <StatCard
            label="Test / OOS"
            value={formatOptimizationScore(metricKey, oosEvidence.oosValue)}
            format="none"
            title={oosEvidence.message}
          />
          <StatCard label="Overfitting check" value={overfit} format="none" />
          <StatCard
            label="Split"
            value={formatSplit(
              optimization.train_split_pct,
              optimization.validation_split_pct,
              optimization.test_split_pct,
            )}
            format="none"
          />
        </div>

        <Notice tone={EVIDENCE_TONE[oosEvidence.state]}>
          <span className="font-medium">{oosEvidence.label}.</span> {oosEvidence.message}
        </Notice>

        <Tabs
          items={[
            { value: "runs", label: "Runs" },
            { value: "parameters", label: "Parameters" },
            { value: "verdict", label: "Verdict" },
          ]}
          value={tab}
          onChange={setTab}
        />

        {tab === "runs" ? (
          <div className="flex flex-col gap-4">
            <Card>
              <CardHeader
                title="In-sample vs out-of-sample"
                description="Each dot is a top trial: in-sample score across, out-of-sample score up. Points below the dashed line degraded out of sample."
              />
              <CardBody>
                {hasThreeWay ? (
                  <ComparisonScatter
                    validation={scoreScatter(rows, "validation")}
                    test={scoreScatter(rows, "test")}
                    yLabel={`${metricKey} (out of sample)`}
                  />
                ) : (
                  <p className="text-xs text-muted-foreground">
                    This run has no validation split, so only the selected run has an out-of-sample score.
                  </p>
                )}
              </CardBody>
            </Card>
            <Card>
              <CardHeader
                title="Best runs"
                description="Ranked by validation when the run has a split, otherwise by in-sample score."
                actions={
                  <ComingSoon
                    compact
                    title="Open trial as backtest"
                    needs="A backend change so each trial records its backtest"
                  />
                }
              />
              <CardBody>
                <ComparisonTable rows={rows} metricKey={metricKey} hasThreeWay={hasThreeWay} />
              </CardBody>
            </Card>
          </div>
        ) : null}

        {tab === "parameters" ? (
          <div className="grid gap-4 xl:grid-cols-2">
            <Card>
              <CardHeader title="Parameter ranges tested" />
              <CardBody>
                <ParameterRangesTable
                  ranges={optimization.parameter_ranges}
                  defaults={optimization.base_parameters}
                />
              </CardBody>
            </Card>
            <Card>
              <CardHeader title="In-sample selected parameters" description="The values the winning trial used." />
              <CardBody>
                {Object.keys(optimization.best_params || {}).length === 0 ? (
                  <EmptyState title="No parameters recorded" />
                ) : (
                  <KeyValueList
                    columns={2}
                    items={Object.entries(optimization.best_params).map(([name, value]) => ({
                      label: <span className="font-mono text-xs">{name}</span>,
                      value: <span className="font-mono tabular-nums">{typeof value === "string" ? `"${value}"` : String(value)}</span>,
                    }))}
                  />
                )}
              </CardBody>
            </Card>
            <Card className="xl:col-span-2">
              <CardHeader title="Parameter vs score" description="Spot outliers and flat regions. Each dot is one trial." />
              <CardBody>
                <ParameterExplorer rows={rows} metricKey={metricKey} hasThreeWay={hasThreeWay} />
              </CardBody>
            </Card>
          </div>
        ) : null}

        {tab === "verdict" ? (
          threeWay ? (
            <ThreeWayPanels
              threeWay={threeWay}
              metricKey={metricKey}
              shortSampleMetrics={optimization.oos_short_sample_metrics}
            />
          ) : (
            <div className="grid gap-3 md:grid-cols-2">
              <StatsPanel title="In-sample (train)" stats={optimization.train_stats} tone="primary" />
              <StatsPanel
                title="Out-of-sample (test)"
                stats={optimization.test_stats}
                tone="success"
                shortSampleMetrics={optimization.oos_short_sample_metrics}
              />
            </div>
          )
        ) : null}
      </PageBody>
    </div>
  );
}

function describeHeader(
  optimization: OptimizationDetail,
  symbols: readonly string[] | undefined,
  timeframe: string | undefined,
): string {
  const parts = [
    symbols?.join(", "),
    timeframe,
    optimizationPeriodLabel(optimization),
    `split ${formatSplit(optimization.train_split_pct, optimization.validation_split_pct, optimization.test_split_pct)}`,
    optimization.target_metric,
    optimization.id,
  ];
  return parts.filter((part): part is string => Boolean(part)).join(" · ");
}
