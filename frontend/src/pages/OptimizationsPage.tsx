import { useMemo } from "react";
import { useSearchParams } from "react-router-dom";

import { useBacktestsAll, useOptimizations } from "../api/queries";
import type { BacktestMetadataItem, OptimizationSummary } from "../api/types";
import { describeError } from "../lib/errorMessage";
import { measuredOrNull } from "../lib/backtestListMetrics";
import {
  classifyOptimizationOosEvidence,
  resolveCompatibleInSampleValue,
  resolveOptimizationMetricKey,
} from "../lib/optimizationEvidence";
import {
  defaultOrderFor,
  filterOptimizationRows,
  formatSplit,
  parseOptimizationListQuery,
  rowSymbols,
  serializeOptimizationListQuery,
  sortOptimizationRows,
  type OptimizationListQuery,
  type OptimizationListRow,
  type OptimizationSortKey,
} from "../lib/optimizationList";
import {
  ButtonLink,
  EmptyState,
  ErrorState,
  Notice,
  PageBody,
  PageHeader,
  Skeleton,
} from "../ui";
import { OptimizationCards } from "../features/optimizations/OptimizationCards";
import { OptimizationListControls } from "../features/optimizations/OptimizationListControls";
import { OptimizationsTable } from "../features/optimizations/OptimizationsTable";

/** Builds one list row. Scores come from the run's own stats; the OOS verdict comes from the evidence check. */
function toRow(optimization: OptimizationSummary, base: BacktestMetadataItem | undefined): OptimizationListRow {
  const comparison = optimization.oos_comparison ?? {
    metric_key: optimization.best_metric_key,
    in_sample_value: optimization.best_raw_value,
    compatible: optimization.best_metric_key != null && optimization.best_raw_value != null,
  };
  const oosEvidence = classifyOptimizationOosEvidence(
    optimization.target_metric,
    resolveCompatibleInSampleValue(optimization.target_metric, comparison),
    optimization.final_test_stats ?? optimization.test_stats,
    optimization.oos_status ?? "unavailable",
  );
  return {
    id: optimization.id,
    baseBacktestId: optimization.base_backtest_id,
    strategy: base?.strategy_name ?? null,
    symbols: rowSymbols(optimization, base?.symbols),
    timeframe: base?.timeframe || null,
    metric: optimization.target_metric,
    metricKey: resolveOptimizationMetricKey(optimization.target_metric),
    bestInSample: measuredOrNull(optimization.best_value),
    bestOos: oosEvidence.oosValue,
    nTrials: measuredOrNull(optimization.n_trials),
    split: formatSplit(
      optimization.train_split_pct,
      optimization.validation_split_pct,
      optimization.test_split_pct,
    ),
    createdAt: optimization.created_at || "",
    oosEvidence,
  };
}

export function OptimizationsPage() {
  const [searchParams, setSearchParams] = useSearchParams();
  const query = useMemo(() => parseOptimizationListQuery(searchParams), [searchParams]);
  const optimizationsQuery = useOptimizations();
  const backtestsQuery = useBacktestsAll();

  const rows = useMemo(() => {
    const baseRuns = new Map((backtestsQuery.data ?? []).map((item) => [item.id, item]));
    return (optimizationsQuery.data ?? []).map((optimization) =>
      toRow(optimization, baseRuns.get(optimization.base_backtest_id)),
    );
  }, [optimizationsQuery.data, backtestsQuery.data]);

  const metrics = useMemo(() => [...new Set(rows.map((row) => row.metric))].sort((a, b) => a.localeCompare(b)), [rows]);
  const visible = useMemo(
    () => sortOptimizationRows(filterOptimizationRows(rows, query), query.sort, query.order),
    [rows, query],
  );

  const update = (patch: Partial<OptimizationListQuery>) => {
    setSearchParams(serializeOptimizationListQuery({ ...query, ...patch }), { replace: true });
  };

  const sortBy = (key: OptimizationSortKey) => {
    if (key === query.sort) {
      update({ order: query.order === "asc" ? "desc" : "asc" });
    } else {
      update({ sort: key, order: defaultOrderFor(key) });
    }
  };

  const header = (
    <PageHeader
      title="Optimizations"
      description="Optuna sweeps of a base backtest. Scores are in-sample unless labelled OOS."
      actions={
        <ButtonLink to="/optimizations/new" variant="primary">
          New optimization
        </ButtonLink>
      }
    >
      <OptimizationListControls query={query} metrics={metrics} onChange={update} />
    </PageHeader>
  );

  if (optimizationsQuery.isPending) {
    return (
      <div className="flex flex-col">
        {header}
        <PageBody>
          <Skeleton className="h-64 w-full" />
        </PageBody>
      </div>
    );
  }

  if (optimizationsQuery.isError) {
    return (
      <div className="flex flex-col">
        {header}
        <PageBody>
          <ErrorState error={describeError(optimizationsQuery.error, "Could not load optimizations.")} />
        </PageBody>
      </div>
    );
  }

  return (
    <div className="flex flex-col">
      {header}
      <PageBody>
        <Notice tone="info">
          <span className="font-medium">In-sample selected score</span> is the best value the optimizer found on the
          train window. The OOS columns re-score that choice on held-out data; a row without a passing OOS check shows
          “—” there.
        </Notice>
        {backtestsQuery.isError ? (
          <Notice tone="warning">Strategy and symbol names are missing because the backtest list could not load.</Notice>
        ) : null}

        {rows.length === 0 ? (
          <EmptyState
            title="No optimizations yet"
            description="Start a sweep from a base backtest. The results will appear here."
            action={
              <ButtonLink to="/optimizations/new" variant="primary">
                New optimization
              </ButtonLink>
            }
          />
        ) : visible.length === 0 ? (
          <EmptyState title="No optimizations match these filters" description="Clear a filter to see the rest." />
        ) : query.view === "cards" ? (
          <OptimizationCards rows={visible} />
        ) : (
          <div className="overflow-x-auto rounded-md border border-border bg-card">
            <OptimizationsTable rows={visible} sort={query.sort} order={query.order} onSort={sortBy} />
          </div>
        )}
      </PageBody>
    </div>
  );
}
