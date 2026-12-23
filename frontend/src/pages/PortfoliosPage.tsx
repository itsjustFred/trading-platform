import { useCallback, useEffect, useRef, useState } from "react";
import { useNavigate, useSearchParams } from "react-router-dom";
import { Plus } from "lucide-react";

import type {
  MaintenanceDeleteItem,
  PortfolioSummary,
  PortfoliosDeduplicateConfirmResponse,
  PortfoliosDeduplicateDryRunResponse,
  PortfoliosDuplicatesResponse,
  PortfoliosRemoveEmptyConfirmResponse,
  PortfoliosRemoveEmptyDryRunResponse,
  PortfoliosSortField,
} from "../api/types";
import {
  deduplicatePortfolios,
  deletePortfolio,
  deletePortfoliosBulk,
  getPortfolioDuplicates,
  getPortfolios,
  removeEmptyPortfolios,
} from "../api/client";
import { ConfirmDialog } from "../components/ConfirmDialog";
import { DuplicateGroupsModal } from "../components/DuplicateGroupsModal";
import { DryRunConfirmModal } from "../components/DryRunConfirmModal";
import { useToast } from "../components/toastContext";
import { useDryRunConfirm } from "../hooks/useDryRunConfirm";
import { useDebouncedValue } from "../hooks/useDebouncedValue";
import { describeError } from "../lib/errorMessage";
import {
  formatMaintenanceDeletionResult,
  reconcileMaintenanceSelection,
} from "../lib/maintenanceDeletion";
import { Button, Card, EmptyState, ErrorState, Input, PageBody, PageHeader, Spinner } from "../ui";
import { PortfolioListTable } from "../features/portfolios/PortfolioListTable";
import { PortfolioCreateModal } from "../features/portfolios/PortfolioCreateModal";

const PORTFOLIO_SORT_FIELDS: readonly PortfoliosSortField[] = [
  "created_at",
  "total_return",
  "sharpe_ratio",
  "psr",
  "p_value",
  "cagr",
  "max_drawdown",
  "win_rate",
  "trade_count",
];

function parsePortfolioSort(value: string | null): PortfoliosSortField {
  return PORTFOLIO_SORT_FIELDS.includes(value as PortfoliosSortField)
    ? (value as PortfoliosSortField)
    : "created_at";
}

function parseOrder(value: string | null): "asc" | "desc" {
  return value === "asc" ? "asc" : "desc";
}

export function PortfoliosPage() {
  const navigate = useNavigate();
  const { showToast } = useToast();
  const [searchParams, setSearchParams] = useSearchParams();

  const nameFilter = searchParams.get("q") ?? "";
  const debouncedName = useDebouncedValue(nameFilter, 250);
  const sortBy = parsePortfolioSort(searchParams.get("sort"));
  const sortOrder = parseOrder(searchParams.get("order"));

  const [portfolios, setPortfolios] = useState<PortfolioSummary[]>([]);
  const [loading, setLoading] = useState(true);
  const [loadError, setLoadError] = useState("");
  const [reloadTick, setReloadTick] = useState(0);
  const [showCreate, setShowCreate] = useState(false);
  const [selectedIds, setSelectedIds] = useState<Set<string>>(new Set());
  const retrySelectionIds = useRef<Set<string>>(new Set());
  const [duplicatesInfo, setDuplicatesInfo] =
    useState<PortfoliosDuplicatesResponse | null>(null);
  const [showDuplicatesModal, setShowDuplicatesModal] = useState(false);
  const [loadingDuplicates, setLoadingDuplicates] = useState(false);
  const [deleteTargetId, setDeleteTargetId] = useState<string | null>(null);
  const [deleteBusy, setDeleteBusy] = useState(false);
  const [bulkDeleteIds, setBulkDeleteIds] = useState<string[] | null>(null);
  const [bulkDeleteBusy, setBulkDeleteBusy] = useState(false);

  const loadPortfolios = useCallback(() => {
    setReloadTick((tick) => tick + 1);
  }, []);

  useEffect(() => {
    let active = true;
    setLoading(true);
    setLoadError("");
    getPortfolios({
      name: debouncedName.trim() || undefined,
      sort: sortBy,
      order: sortOrder,
    })
      .then((rows) => {
        if (!active) return;
        const list = Array.isArray(rows) ? rows : [];
        setPortfolios(list);
        setSelectedIds((current) => {
          if (current.size === 0) return current;
          const valid = new Set(list.map((item) => String(item.id)));
          const next = new Set<string>();
          current.forEach((id) => {
            if (valid.has(id) || retrySelectionIds.current.has(id)) next.add(id);
          });
          return next;
        });
      })
      .catch((error: unknown) => {
        if (!active) return;
        const message = describeError(error, "Failed to load portfolios");
        setLoadError(message);
        showToast(message, "error");
      })
      .finally(() => {
        if (active) setLoading(false);
      });
    return () => {
      active = false;
    };
  }, [debouncedName, sortBy, sortOrder, reloadTick, showToast]);

  const selectedCount = selectedIds.size;

  const applyMaintenanceResult = (items: readonly MaintenanceDeleteItem[]) => {
    const update = reconcileMaintenanceSelection(selectedIds, items);
    retrySelectionIds.current = update.retryIds;
    setSelectedIds(update.selectedIds);
  };

  const deduplicateFlow = useDryRunConfirm<
    PortfoliosDeduplicateDryRunResponse,
    PortfoliosDeduplicateConfirmResponse
  >({
    runDryRun: () => deduplicatePortfolios({ dry_run: true }),
    runConfirm: (ids) => deduplicatePortfolios({ dry_run: false, ids }),
    emptyMessage: "No duplicate portfolios to remove.",
    dryRunErrorFallback: "Could not check duplicates",
    confirmErrorFallback: "Could not remove duplicates",
    formatResult: (payload) =>
      formatMaintenanceDeletionResult(
        "duplicate portfolio(s)",
        payload.deleted_ids.length,
        payload.items,
      ),
    describeRows: (dryRun) =>
      dryRun.items.map((item) => ({
        key: item.id,
        primary: (
          <>
            {item.name || item.id}
            {item.component_count !== undefined && (
              <> · {item.component_count} components</>
            )}
          </>
        ),
        secondary: item.fingerprint
          ? `fp: ${item.fingerprint.slice(0, 8)}`
          : undefined,
      })),
    onEmpty: () => setShowDuplicatesModal(false),
    onCandidates: () => setShowDuplicatesModal(false),
    onSuccess: (payload) => {
      applyMaintenanceResult(payload.items);
      loadPortfolios();
    },
    onCancel: () => setShowDuplicatesModal(true),
  });

  const removeEmptyFlow = useDryRunConfirm<
    PortfoliosRemoveEmptyDryRunResponse,
    PortfoliosRemoveEmptyConfirmResponse
  >({
    runDryRun: () => removeEmptyPortfolios({ dry_run: true }),
    runConfirm: (ids) => removeEmptyPortfolios({ dry_run: false, ids }),
    emptyMessage: "No empty portfolios to remove.",
    dryRunErrorFallback: "Could not check empty portfolios",
    confirmErrorFallback: "Could not remove empty portfolios",
    formatResult: (payload) =>
      formatMaintenanceDeletionResult(
        "empty portfolio(s)",
        payload.deleted,
        payload.items,
      ),
    describeRows: (dryRun) =>
      dryRun.candidates.map((candidate) => ({
        key: candidate.id,
        primary: candidate.name || candidate.id,
        secondary: `components: ${candidate.component_count}`,
      })),
    onSuccess: (payload) => {
      applyMaintenanceResult(payload.items);
      loadPortfolios();
    },
  });

  const inputStyle = "max-w-xs";

  const updateParam = useCallback(
    (key: string, value: string) => {
      setSearchParams(
        (current) => {
          const next = new URLSearchParams(current);
          if (value) next.set(key, value);
          else next.delete(key);
          return next;
        },
        { replace: true },
      );
    },
    [setSearchParams],
  );

  const handleSort = useCallback(
    (field: PortfoliosSortField) => {
      setSearchParams(
        (current) => {
          const next = new URLSearchParams(current);
          const currentSort = parsePortfolioSort(current.get("sort"));
          const currentOrder = parseOrder(current.get("order"));
          const nextOrder =
            currentSort === field
              ? currentOrder === "desc"
                ? "asc"
                : "desc"
              : field === "p_value" || field === "max_drawdown"
                ? "asc"
                : "desc";
          next.set("sort", field);
          next.set("order", nextOrder);
          return next;
        },
        { replace: true },
      );
    },
    [setSearchParams],
  );

  const toggleSelected = (id: string) => {
    setSelectedIds((current) => {
      const next = new Set(current);
      if (next.has(id)) {
        next.delete(id);
        retrySelectionIds.current.delete(id);
      } else {
        next.add(id);
      }
      return next;
    });
  };

  const handleBulkDelete = () => {
    if (selectedCount === 0) return;
    setBulkDeleteIds([...selectedIds]);
  };

  const performBulkDelete = async () => {
    if (!bulkDeleteIds || bulkDeleteIds.length === 0) return;
    const ids = bulkDeleteIds;
    setBulkDeleteBusy(true);
    try {
      const result = await deletePortfoliosBulk(ids);
      const notice = formatMaintenanceDeletionResult(
        "portfolio(s)",
        result.deleted,
        result.items,
      );
      showToast(notice.message, notice.tone);
      applyMaintenanceResult(result.items);
      loadPortfolios();
    } catch (error: unknown) {
      showToast(describeError(error, "Bulk delete failed"), "error");
    } finally {
      setBulkDeleteBusy(false);
      setBulkDeleteIds(null);
    }
  };

  const handleShowDuplicates = async () => {
    setLoadingDuplicates(true);
    try {
      const payload = await getPortfolioDuplicates();
      setDuplicatesInfo(payload);
      setShowDuplicatesModal(true);
    } catch (error: unknown) {
      showToast(describeError(error, "Could not check duplicates"), "error");
    } finally {
      setLoadingDuplicates(false);
    }
  };

  const handleDelete = (id: string, event: React.MouseEvent) => {
    event.stopPropagation();
    setDeleteTargetId(id);
  };

  const performDeletePortfolio = async (id: string) => {
    setDeleteBusy(true);
    try {
      await deletePortfolio(id);
      setSelectedIds((current) => {
        const next = new Set(current);
        next.delete(id);
        retrySelectionIds.current.delete(id);
        return next;
      });
      showToast("Portfolio deleted.", "success");
      loadPortfolios();
    } catch (error: unknown) {
      showToast(describeError(error, "Failed to delete portfolio"), "error");
    } finally {
      setDeleteBusy(false);
      setDeleteTargetId(null);
    }
  };

  return (
    <div className="flex min-h-full flex-col">
      <PageHeader
        title="Portfolios"
        description="Combine existing backtests into one weighted portfolio."
        actions={
          <Button
            icon={<Plus className="h-3.5 w-3.5" />}
            onClick={() => setShowCreate(true)}
          >
            New portfolio
          </Button>
        }
      >
        <div className="flex flex-wrap items-center gap-2">
          <Input
            value={nameFilter}
            onChange={(event) => updateParam("q", event.target.value)}
            placeholder="Search by name…"
            aria-label="Search portfolios"
            className={inputStyle}
          />
        </div>
      </PageHeader>

      <PageBody>
        <div className="flex flex-wrap items-center justify-between gap-2">
          <span className="text-[11px] uppercase tracking-widest text-muted-foreground">
            {portfolios.length} portfolio(s)
          </span>
          <div className="flex flex-wrap items-center gap-2">
            <Button
              variant="danger"
              onClick={() => void handleShowDuplicates()}
              disabled={loadingDuplicates}
            >
              {loadingDuplicates ? "Checking..." : "Remove Duplicates"}
            </Button>
            <Button variant="danger" onClick={() => void removeEmptyFlow.start()}>
              Remove Empty
            </Button>
            {selectedCount > 0 ? (
              <Button variant="danger" onClick={handleBulkDelete}>
                Delete Selected ({selectedCount})
              </Button>
            ) : null}
          </div>
        </div>

        <Card>
          {loading ? (
            <Spinner label="Loading portfolios…" />
          ) : loadError ? (
            <div className="p-4">
              <ErrorState
                title="Could not load portfolios"
                error={loadError}
                action={
                  <Button variant="outline" onClick={loadPortfolios}>
                    Retry
                  </Button>
                }
              />
            </div>
          ) : portfolios.length === 0 ? (
            <EmptyState
              title="No portfolios yet"
              description="Combine existing backtests into a weighted portfolio to track combined equity, contributions and correlation."
              action={
                <Button
                  icon={<Plus className="h-3.5 w-3.5" />}
                  onClick={() => setShowCreate(true)}
                >
                  New portfolio
                </Button>
              }
            />
          ) : (
            <PortfolioListTable
              portfolios={portfolios}
              selectedIds={selectedIds}
              onToggleSelect={toggleSelected}
              onDelete={handleDelete}
              sortBy={sortBy}
              sortOrder={sortOrder}
              onSort={handleSort}
            />
          )}
        </Card>

        <DuplicateGroupsModal
          open={showDuplicatesModal}
          onClose={() => setShowDuplicatesModal(false)}
          onStart={() => void deduplicateFlow.start()}
          running={deduplicateFlow.running}
          title="Remove Portfolio Duplicates"
          totalGroups={duplicatesInfo?.total_groups ?? 0}
          totalItems={duplicatesInfo?.total_portfolios ?? 0}
          itemNoun="portfolios"
          groups={(duplicatesInfo?.groups ?? []).slice(0, 8).map((group) => ({
            key: group.fingerprint,
            text: (
              <>
                {group.name || "Untitled"} · {group.component_count} components ·{" "}
                {group.portfolios.length} entries
              </>
            ),
          }))}
        />

        <DryRunConfirmModal
          open={deduplicateFlow.confirmOpen}
          onClose={deduplicateFlow.cancel}
          onConfirm={() => void deduplicateFlow.confirm()}
          running={deduplicateFlow.running}
          title="Confirm Remove Duplicate Portfolios"
          description={
            <>
              The following <b>{deduplicateFlow.candidateCount}</b> duplicate
              portfolio(s) will be deleted (newest kept):
            </>
          }
          rows={deduplicateFlow.rows}
        />

        <DryRunConfirmModal
          open={removeEmptyFlow.confirmOpen}
          onClose={removeEmptyFlow.cancel}
          onConfirm={() => void removeEmptyFlow.confirm()}
          running={removeEmptyFlow.running}
          title="Confirm Remove Empty Portfolios"
          description={
            <>
              The following <b>{removeEmptyFlow.candidateCount}</b> empty
              portfolio(s) will be deleted:
            </>
          }
          rows={removeEmptyFlow.rows}
        />

        <ConfirmDialog
          open={deleteTargetId !== null}
          onClose={() => setDeleteTargetId(null)}
          onConfirm={() => {
            if (deleteTargetId !== null) void performDeletePortfolio(deleteTargetId);
          }}
          title="Delete this portfolio?"
          message="This cannot be undone."
          confirmLabel="Delete"
          busy={deleteBusy}
          busyLabel="Deleting..."
        />
        <ConfirmDialog
          open={bulkDeleteIds !== null}
          onClose={() => setBulkDeleteIds(null)}
          onConfirm={() => void performBulkDelete()}
          title={`Delete ${bulkDeleteIds?.length ?? 0} selected portfolios?`}
          message="This cannot be undone."
          confirmLabel="Delete"
          busy={bulkDeleteBusy}
          busyLabel="Deleting..."
        />

        <PortfolioCreateModal
          open={showCreate}
          onClose={() => setShowCreate(false)}
          onCreated={(created) => {
            setShowCreate(false);
            if (created?.id) {
              navigate(`/portfolios/${encodeURIComponent(created.id)}`);
            } else {
              loadPortfolios();
            }
          }}
        />
      </PageBody>
    </div>
  );
}
