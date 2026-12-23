import { useMemo } from "react";
import { LayoutGrid, Plus, Table2 } from "lucide-react";

import { useBacktestsAll, useStrategies } from "../api/queries";
import { describeError } from "../lib/errorMessage";
import {
  buildStrategySharpeIndex,
  filterStrategies,
  sortStrategies,
  strategyBestSharpe,
  type StrategySortKey,
} from "../lib/strategyList";
import { Button, ButtonLink, EmptyState, ErrorState, PageBody, PageHeader, Spinner } from "../ui";
import { StrategyCards } from "../features/strategies/StrategyCards";
import { StrategyFilters } from "../features/strategies/StrategyFilters";
import { StrategyTable } from "../features/strategies/StrategyTable";
import { useStrategyListQuery } from "../features/strategies/useStrategyListQuery";

/** Strategy library: table or cards, URL-backed filters, sorting and view. */
export function StrategiesPage() {
  const query = useStrategies();
  const metadataQuery = useBacktestsAll();
  const {
    filters,
    updateFilters,
    toggleLabel,
    sortKey,
    sortDirection,
    toggleSort,
    view,
    setView,
    resetFilters,
    hasActiveFilters,
  } = useStrategyListQuery();

  const strategies = useMemo(() => query.data ?? [], [query.data]);
  const sharpeIndex = useMemo(
    () => buildStrategySharpeIndex(metadataQuery.data),
    [metadataQuery.data],
  );

  const filtered = useMemo(
    () =>
      sortStrategies(
        filterStrategies(strategies, filters),
        sortKey as StrategySortKey,
        sortDirection,
        (strategy) => strategyBestSharpe(strategy, sharpeIndex),
      ),
    [strategies, filters, sortKey, sortDirection, sharpeIndex],
  );

  if (query.isLoading) {
    return (
      <PageBody>
        <Spinner label="Loading strategies…" />
      </PageBody>
    );
  }

  if (query.error || query.data === undefined) {
    return (
      <PageBody>
        <ErrorState
          title="Could not load strategies"
          error={describeError(query.error, "The strategy library could not be loaded.")}
          action={
            <Button variant="outline" size="sm" onClick={() => void query.refetch()}>
              Retry
            </Button>
          }
        />
      </PageBody>
    );
  }

  return (
    <>
      <PageHeader
        title="Strategies"
        description={`${strategies.length} strategies`}
        actions={
          <ButtonLink
            variant="primary"
            size="sm"
            icon={<Plus className="h-3.5 w-3.5" />}
            to="/backtests/new"
          >
            New backtest
          </ButtonLink>
        }
      >
        <StrategyFilters
          strategies={strategies}
          filters={filters}
          hasActiveFilters={hasActiveFilters}
          onChange={updateFilters}
          onToggleLabel={toggleLabel}
          onReset={resetFilters}
        />
      </PageHeader>

      <PageBody>
        <div className="flex flex-wrap items-center justify-between gap-2">
          <p className="text-xs text-muted-foreground">
            {filtered.length} {filtered.length === 1 ? "strategy" : "strategies"}
            {hasActiveFilters ? " (filtered)" : ""}
          </p>
          <div className="inline-flex items-center gap-0.5 rounded-md border border-border bg-card p-0.5">
            <Button
              variant={view === "table" ? "primary" : "ghost"}
              size="sm"
              icon={<Table2 className="h-3.5 w-3.5" />}
              onClick={() => setView("table")}
            >
              Table
            </Button>
            <Button
              variant={view === "cards" ? "primary" : "ghost"}
              size="sm"
              icon={<LayoutGrid className="h-3.5 w-3.5" />}
              onClick={() => setView("cards")}
            >
              Cards
            </Button>
          </div>
        </div>

        {filtered.length === 0 ? (
          <EmptyState
            title={strategies.length === 0 ? "No strategies yet" : "No strategies match your filters"}
            description={
              strategies.length === 0
                ? "The strategy library is empty."
                : "Try a different search or clear the label filters."
            }
            action={
              hasActiveFilters ? (
                <Button variant="outline" size="sm" onClick={resetFilters}>
                  Clear filters
                </Button>
              ) : undefined
            }
          />
        ) : view === "cards" ? (
          <StrategyCards strategies={filtered} sharpeIndex={sharpeIndex} />
        ) : (
          <StrategyTable
            strategies={filtered}
            sharpeIndex={sharpeIndex}
            sortKey={sortKey}
            sortDirection={sortDirection}
            onSort={toggleSort}
          />
        )}
      </PageBody>
    </>
  );
}
