import type { BacktestMetadataItem } from "../../api/types";
import type { BacktestSortKey, BacktestView, SortOrder } from "../../lib/backtestListQuery";
import { Button, ButtonLink, Card, EmptyState, ErrorState, Spinner } from "../../ui";
import { BacktestCards } from "./BacktestCards";
import { BacktestListTable } from "./BacktestListTable";

/** What the list area shows instead of rows, or `ready` when it has rows. */
export type BacktestListStatus = "pending" | "error" | "empty" | "no-match" | "ready";

/**
 * The body under the toolbar: loading, error, empty, no match, or the rows in
 * the chosen view. Presentational only; the page owns the data and the URL.
 */
export function BacktestListBody({
  status,
  errorMessage,
  onRetry,
  onResetFilters,
  view,
  rows,
  previews,
  selectedIds,
  allSelected,
  onToggleSelect,
  onToggleAll,
  sort,
  order,
  onSort,
}: Readonly<{
  status: BacktestListStatus;
  errorMessage: string;
  onRetry: () => void;
  onResetFilters: () => void;
  view: BacktestView;
  rows: readonly BacktestMetadataItem[];
  previews: Readonly<Record<string, number[] | undefined>>;
  selectedIds: ReadonlySet<string>;
  allSelected: boolean;
  onToggleSelect: (id: string) => void;
  onToggleAll: () => void;
  sort: BacktestSortKey;
  order: SortOrder;
  onSort: (key: BacktestSortKey) => void;
}>) {
  switch (status) {
    case "pending":
      return (
        <Card>
          <Spinner label="Loading backtests…" />
        </Card>
      );
    case "error":
      return (
        <ErrorState
          title="Could not load backtests"
          error={errorMessage}
          action={
            <Button variant="outline" onClick={onRetry}>
              Retry
            </Button>
          }
        />
      );
    case "empty":
      return (
        <Card>
          <EmptyState
            title="No backtests yet"
            description="Run a backtest and it appears here."
            action={
              <ButtonLink to="/backtests/new" variant="primary">
                New backtest
              </ButtonLink>
            }
          />
        </Card>
      );
    case "no-match":
      return (
        <Card>
          <EmptyState
            title="No backtests match these filters"
            action={
              <Button variant="outline" onClick={onResetFilters}>
                Reset filters
              </Button>
            }
          />
        </Card>
      );
    case "ready":
      if (view === "cards") {
        return (
          <BacktestCards
            rows={rows}
            previews={previews}
            selectedIds={selectedIds}
            onToggleSelect={onToggleSelect}
          />
        );
      }
      return (
        <Card>
          <BacktestListTable
            rows={rows}
            previews={previews}
            selectedIds={selectedIds}
            allSelected={allSelected}
            onToggleSelect={onToggleSelect}
            onToggleAll={onToggleAll}
            sort={sort}
            order={order}
            onSort={onSort}
          />
        </Card>
      );
  }
}
