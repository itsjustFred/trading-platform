import { useCallback, useMemo, useState } from "react";
import { useNavigate, useSearchParams } from "react-router-dom";
import { useQueryClient } from "@tanstack/react-query";
import { Plus, Scale, Trash2 } from "lucide-react";

import {
  deduplicateBacktests,
  deleteBacktestsBulk,
  getBacktestDuplicates,
  removeEmptyBacktests,
} from "../api/client";
import type {
  BacktestsDeduplicateConfirmResponse,
  BacktestsDeduplicateDryRunResponse,
  BacktestsDuplicatesResponse,
  BacktestsRemoveEmptyConfirmResponse,
  BacktestsRemoveEmptyDryRunResponse,
} from "../api/types";
import { BacktestFromSignalsModal } from "../components/BacktestFromSignalsModal";
import { ConfirmDialog } from "../components/ConfirmDialog";
import { DuplicateGroupsModal } from "../components/DuplicateGroupsModal";
import { DryRunConfirmModal } from "../components/DryRunConfirmModal";
import { useToast } from "../components/toastContext";
import { useDryRunConfirm } from "../hooks/useDryRunConfirm";
import {
  applyBacktestListQuery,
  BACKTEST_PAGE_SIZE,
  buildBacktestListBounds,
  clampPage,
  clearBacktestFilters,
  countActiveFilters,
  filterBacktestRows,
  listFacetOptions,
  pageCount,
  pageRows,
  parseBacktestListQuery,
  sortBacktestRows,
  sortPatch,
  withUserRange,
  type BacktestListQuery,
} from "../lib/backtestListQuery";
import { describeError } from "../lib/errorMessage";
import { formatMaintenanceDeletionResult } from "../lib/maintenanceDeletion";
import { BacktestFilterBar } from "../features/backtests/BacktestFilterBar";
import { BacktestListBody, type BacktestListStatus } from "../features/backtests/BacktestListBody";
import { BacktestMaintenanceMenu } from "../features/backtests/BacktestMaintenanceMenu";
import { BacktestPager } from "../features/backtests/BacktestPager";
import { BacktestRangeFilters } from "../features/backtests/BacktestRangeFilters";
import { BacktestViewControls } from "../features/backtests/BacktestViewControls";
import { useBacktestPreviews, useBacktestsList } from "../features/backtests/useBacktestListData";
import { BACKTESTS_ALL_QUERY_KEY } from "../api/queryKeys";
import { Button, ButtonLink, PageBody, PageHeader } from "../ui";

export function BacktestsPage() {
  const navigate = useNavigate();
  const queryClient = useQueryClient();
  const { showToast } = useToast();
  const [searchParams, setSearchParams] = useSearchParams();

  // The URL is the source of truth for every filter, sort, view and page.
  const query = useMemo(() => parseBacktestListQuery(searchParams), [searchParams]);
  const updateQuery = useCallback(
    (patch: Partial<BacktestListQuery>) => {
      setSearchParams(
        (current) =>
          applyBacktestListQuery(current, {
            ...parseBacktestListQuery(current),
            ...patch,
          }),
        { replace: true },
      );
    },
    [setSearchParams],
  );

  const listQuery = useBacktestsList();
  const items = useMemo(() => listQuery.data ?? [], [listQuery.data]);
  const bounds = useMemo(() => buildBacktestListBounds(items), [items]);
  const facets = useMemo(() => listFacetOptions(items), [items]);
  const matching = useMemo(
    () =>
      sortBacktestRows(
        filterBacktestRows(items, query, bounds),
        query.sort,
        query.order,
      ),
    [items, query, bounds],
  );
  const page = clampPage(query.page, matching.length);
  const pageItems = useMemo(() => pageRows(matching, page), [matching, page]);
  const pageIds = useMemo(() => pageItems.map((item) => item.id), [pageItems]);
  // Equity previews are fetched for the rows on screen only.
  const previews = useBacktestPreviews(pageIds).data ?? {};

  // Selection is kept only for rows the current filters still show, so a bulk
  // action can never reach a row the user cannot see.
  const [selectedIds, setSelectedIds] = useState<ReadonlySet<string>>(() => new Set());
  const matchingIds = useMemo(() => new Set(matching.map((item) => item.id)), [matching]);
  const selected = useMemo(
    () => new Set([...selectedIds].filter((id) => matchingIds.has(id))),
    [selectedIds, matchingIds],
  );
  const pageAllSelected = pageIds.length > 0 && pageIds.every((id) => selected.has(id));

  const [duplicatesInfo, setDuplicatesInfo] = useState<BacktestsDuplicatesResponse | null>(null);
  const [showDuplicatesModal, setShowDuplicatesModal] = useState(false);
  const [loadingDuplicates, setLoadingDuplicates] = useState(false);
  const [bulkDeleteIds, setBulkDeleteIds] = useState<string[] | null>(null);
  const [bulkDeleteBusy, setBulkDeleteBusy] = useState(false);
  const [showSignalsModal, setShowSignalsModal] = useState(false);

  const toggleSelected = (id: string) => {
    setSelectedIds((current) => {
      const next = new Set(current);
      if (next.has(id)) next.delete(id);
      else next.add(id);
      return next;
    });
  };

  const togglePageSelected = () => {
    setSelectedIds((current) => {
      const next = new Set(current);
      pageIds.forEach((id) => {
        if (pageAllSelected) next.delete(id);
        else next.add(id);
      });
      return next;
    });
  };

  const refreshAfterMaintenance = () => {
    setSelectedIds(new Set());
    return queryClient.invalidateQueries({ queryKey: BACKTESTS_ALL_QUERY_KEY });
  };

  const handleBulkDelete = () => {
    if (selected.size === 0) return;
    setBulkDeleteIds([...selected]);
  };

  const performBulkDelete = async () => {
    if (!bulkDeleteIds || bulkDeleteIds.length === 0) return;
    const ids = bulkDeleteIds;
    setBulkDeleteBusy(true);
    try {
      const result = await deleteBacktestsBulk(ids);
      const notice = formatMaintenanceDeletionResult(
        "backtest(s)",
        result.deleted,
        result.items,
      );
      showToast(notice.message, notice.tone);
      await refreshAfterMaintenance();
    } catch (error: unknown) {
      showToast(describeError(error, "Bulk delete failed."), "error");
    } finally {
      setBulkDeleteBusy(false);
      setBulkDeleteIds(null);
    }
  };

  const deduplicateFlow = useDryRunConfirm<
    BacktestsDeduplicateDryRunResponse,
    BacktestsDeduplicateConfirmResponse
  >({
    runDryRun: () => deduplicateBacktests({ dry_run: true }),
    runConfirm: (ids) => deduplicateBacktests({ dry_run: false, ids }),
    emptyMessage: "No duplicate backtests to remove.",
    dryRunErrorFallback: "Could not check duplicates.",
    confirmErrorFallback: "Could not remove duplicates.",
    formatResult: (payload) =>
      formatMaintenanceDeletionResult(
        "duplicate backtest(s)",
        payload.deleted_ids.length,
        payload.items,
      ),
    describeRows: (dryRun) =>
      dryRun.items.map((item) => ({
        key: item.id,
        primary: (
          <>
            {item.display_name || item.id}
            {item.strategy_name && <> · {item.strategy_name}</>}
            {item.symbols && item.symbols.length > 0 && (
              <> · {item.symbols.join(", ")}</>
            )}
            {item.timeframe && <> · {item.timeframe}</>}
          </>
        ),
        secondary: `trades: ${item.trade_count}`,
      })),
    onEmpty: () => setShowDuplicatesModal(false),
    onCandidates: () => setShowDuplicatesModal(false),
    onSuccess: () => refreshAfterMaintenance(),
    onCancel: () => setShowDuplicatesModal(true),
  });

  const removeEmptyFlow = useDryRunConfirm<
    BacktestsRemoveEmptyDryRunResponse,
    BacktestsRemoveEmptyConfirmResponse
  >({
    runDryRun: () => removeEmptyBacktests({ dry_run: true }),
    runConfirm: (ids) => removeEmptyBacktests({ dry_run: false, ids }),
    emptyMessage: "No empty backtests to remove.",
    dryRunErrorFallback: "Could not check empty backtests.",
    confirmErrorFallback: "Could not remove empty backtests.",
    formatResult: (payload) =>
      formatMaintenanceDeletionResult(
        "empty backtest(s)",
        payload.deleted,
        payload.items,
      ),
    describeRows: (dryRun) =>
      dryRun.candidates.map((candidate) => ({
        key: candidate.id,
        primary: (
          <>
            {candidate.display_name || candidate.id}
            {candidate.strategy_name && <> · {candidate.strategy_name}</>}
            {candidate.symbols && candidate.symbols.length > 0 && (
              <> · {candidate.symbols.join(", ")}</>
            )}
            {candidate.timeframe && <> · {candidate.timeframe}</>}
          </>
        ),
        secondary: `trades: ${candidate.trade_count}`,
      })),
    onSuccess: () => refreshAfterMaintenance(),
  });

  const emptyBacktestsCount = useMemo(
    () => items.filter((item) => Number(item.trade_count || 0) <= 0).length,
    [items],
  );

  const handleRemoveEmptyClick = () => {
    if (emptyBacktestsCount <= 0) {
      showToast("No empty backtests found.", "info");
      return;
    }
    void removeEmptyFlow.start();
  };

  const compareReady = selected.size === 2;
  const handleCompare = () => {
    if (!compareReady) return;
    const ids = [...selected].map((id) => encodeURIComponent(id));
    navigate(`/backtests/compare?ids=${ids.join(",")}`);
  };

  const handleShowDuplicates = async () => {
    setLoadingDuplicates(true);
    try {
      const payload = await getBacktestDuplicates();
      setDuplicatesInfo(payload);
      setShowDuplicatesModal(true);
    } catch (error: unknown) {
      showToast(describeError(error, "Could not check duplicates."), "error");
    } finally {
      setLoadingDuplicates(false);
    }
  };

  const filterPanelContent = (
    <BacktestRangeFilters
      ranges={query.ranges}
      bounds={bounds}
      onRangeChange={(key, range) =>
        updateQuery({ ranges: withUserRange(query.ranges, key, range), page: 1 })
      }
    />
  );

  const activeFilterCount = countActiveFilters(query, bounds);
  const resetFilters = () => updateQuery(clearBacktestFilters(query));
  const firstRow = matching.length === 0 ? 0 : (page - 1) * BACKTEST_PAGE_SIZE + 1;
  const lastRow = Math.min(page * BACKTEST_PAGE_SIZE, matching.length);

  const status: BacktestListStatus = listQuery.isPending
    ? "pending"
    : listQuery.isError
      ? "error"
      : items.length === 0
        ? "empty"
        : matching.length === 0
          ? "no-match"
          : "ready";

  return (
    <div className="flex min-h-full flex-col">
      <PageHeader
        title="Backtests"
        description={`${items.length} runs · ${matching.length} shown`}
        actions={
          <>
            {selected.size >= 2 ? (
              <Button
                variant="outline"
                onClick={handleCompare}
                disabled={!compareReady}
                title={compareReady ? undefined : "Compare takes exactly 2 backtests"}
                icon={<Scale className="h-3.5 w-3.5" />}
              >
                Compare ({selected.size})
              </Button>
            ) : null}
            {selected.size > 0 ? (
              <Button variant="danger" onClick={handleBulkDelete} icon={<Trash2 className="h-3.5 w-3.5" />}>
                Delete ({selected.size})
              </Button>
            ) : null}
            <BacktestMaintenanceMenu
              onRemoveDuplicates={() => void handleShowDuplicates()}
              onRemoveEmpty={handleRemoveEmptyClick}
              duplicatesBusy={loadingDuplicates}
              removeEmptyBusy={removeEmptyFlow.running}
            />
            <Button variant="outline" onClick={() => setShowSignalsModal(true)}>
              Backtest from signals
            </Button>
            <ButtonLink to="/backtests/new" variant="primary" icon={<Plus className="h-3.5 w-3.5" />}>
              New backtest
            </ButtonLink>
          </>
        }
      >
        <BacktestFilterBar
          query={query}
          options={facets}
          activeCount={activeFilterCount}
          moreFilters={filterPanelContent}
          onChange={updateQuery}
          onReset={resetFilters}
        />
      </PageHeader>

      <PageBody>
        <div className="flex flex-wrap items-center justify-between gap-2">
          <span className="text-[11px] uppercase tracking-widest text-muted-foreground">
            {matching.length === 0 ? "No rows" : `Showing ${firstRow}–${lastRow} of ${matching.length}`}
          </span>
          <BacktestViewControls query={query} onChange={updateQuery} />
        </div>

        <BacktestListBody
          status={status}
          errorMessage={listQuery.isError ? describeError(listQuery.error, "Failed to load backtests.") : ""}
          onRetry={() => void listQuery.refetch()}
          onResetFilters={resetFilters}
          view={query.view}
          rows={pageItems}
          previews={previews}
          selectedIds={selected}
          allSelected={pageAllSelected}
          onToggleSelect={toggleSelected}
          onToggleAll={togglePageSelected}
          sort={query.sort}
          order={query.order}
          onSort={(key) => updateQuery(sortPatch(query, key))}
        />

        {matching.length > 0 ? (
          <BacktestPager
            page={page}
            pages={pageCount(matching.length)}
            onPage={(next) => updateQuery({ page: next })}
          />
        ) : null}

        <DuplicateGroupsModal
          open={showDuplicatesModal}
          onClose={() => setShowDuplicatesModal(false)}
          onStart={() => void deduplicateFlow.start()}
          running={deduplicateFlow.running}
          title="Remove Backtest Duplicates"
          totalGroups={duplicatesInfo?.total_groups ?? 0}
          totalItems={duplicatesInfo?.total_backtests ?? 0}
          itemNoun="backtests"
          groups={(duplicatesInfo?.groups ?? []).slice(0, 6).map((group) => ({
            key: group.fingerprint,
            text: (
              <>
                {group.strategy_name || "Unknown"} ·{" "}
                {(group.symbols || []).join(", ") || "N/A"} ·{" "}
                {group.timeframe || "N/A"} · {group.backtests.length} entries
              </>
            ),
          }))}
        />

        <DryRunConfirmModal
          open={deduplicateFlow.confirmOpen}
          onClose={deduplicateFlow.cancel}
          onConfirm={() => void deduplicateFlow.confirm()}
          running={deduplicateFlow.running}
          title="Confirm Remove Duplicate Backtests"
          description={
            <>
              The following <b>{deduplicateFlow.candidateCount}</b> duplicate
              backtest(s) will be deleted (newest kept):
            </>
          }
          rows={deduplicateFlow.rows}
        />

        <DryRunConfirmModal
          open={removeEmptyFlow.confirmOpen}
          onClose={removeEmptyFlow.cancel}
          onConfirm={() => void removeEmptyFlow.confirm()}
          running={removeEmptyFlow.running}
          title="Confirm Remove Empty Backtests"
          description={
            <>
              The following <b>{removeEmptyFlow.candidateCount}</b> empty
              backtest(s) will be deleted:
            </>
          }
          rows={removeEmptyFlow.rows}
        />

        <ConfirmDialog
          open={bulkDeleteIds !== null}
          onClose={() => setBulkDeleteIds(null)}
          onConfirm={() => void performBulkDelete()}
          title={`Delete ${bulkDeleteIds?.length ?? 0} selected backtests?`}
          message="This cannot be undone."
          confirmLabel="Delete"
          busy={bulkDeleteBusy}
          busyLabel="Deleting..."
        />
        <BacktestFromSignalsModal
          open={showSignalsModal}
          onClose={() => setShowSignalsModal(false)}
        />
      </PageBody>
    </div>
  );
}
