import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import type { MouseEvent } from "react";
import { useSearchParams } from "react-router-dom";
import { Download, Sparkles, Waypoints } from "lucide-react";

import {
  deleteDataSymbol,
  getDataCategory,
  getDataOverview,
  getDataTask,
} from "../api/client";
import type {
  DataCategorySummary,
  DataSourceDetail,
  DataSymbolEntry,
} from "../api/types";
import { ConfirmDialog } from "../components/ConfirmDialog";
import { DownloadModal } from "../components/DownloadModal";
import { ResampleModal } from "../components/ResampleModal";
import { SmartHarvestModal } from "../components/SmartHarvestModal";
import { useToast } from "../components/toastContext";
import { InventoryFilters } from "../features/catalog/InventoryFilters";
import { InventoryTable } from "../features/catalog/InventoryTable";
import { ProviderCards } from "../features/catalog/ProviderCards";
import { SymbolDetail } from "../features/catalog/SymbolDetail";
import type { InventoryRow, SymbolGroup, SymbolTableRow } from "../features/catalog/types";
import {
  categoryDefaultAssetClass,
  categoryDefaultSource,
  deriveValidation,
  maxDate,
  mergeWarningMessages,
  minDate,
  type ValidationState,
} from "../lib/dataCatalog.ts";
import {
  filterInventory,
  summarizeProviders,
  type DataSourceRow,
} from "../lib/dataInventory.ts";
import { describeError } from "../lib/errorMessage";
import { isTerminalTaskStatus } from "../lib/taskStatus";
import { ComingSoon, ErrorState, PageBody, PageHeader, Spinner, Button, Card, CardBody, CardHeader } from "../ui";

// Store-vocabulary ordering (#514): tick/s1 then minutes through weeks,
// then the non-bar "repo" pseudo-timeframe used by Dolthub repo rows.
const TIMEFRAME_ORDER = [
  "tick",
  "s1",
  "1m",
  "5m",
  "15m",
  "30m",
  "1h",
  "4h",
  "1d",
  "1w",
  "mn1",
  "repo",
];

// The inventory renders at most this many instruments per asset-class filter
// before the operator asks for more, so a ~20k-symbol catalogue stays
// responsive (#514).
const TREE_SYMBOL_PAGE_SIZE = 200;
const ALL_ASSET_CLASSES_KEY = "__all__";
const SELECTION_SEPARATOR = "|";

function timeframeRank(timeframe: string) {
  const rank = TIMEFRAME_ORDER.indexOf((timeframe || "").toLowerCase());
  return rank === -1 ? 99 : rank;
}

function entrySources(entry: DataSymbolEntry): string[] {
  // Manifest-backed groups carry the full `sources` list; `source` alone can
  // be the synthetic "mixed" value when several sources share a symbol+TF.
  if (entry.sources && entry.sources.length > 0) {
    return entry.sources;
  }
  return entry.source ? [entry.source] : [];
}

function entryAssetClasses(entry: DataSymbolEntry): string[] {
  let values: string[] = [];
  if (entry.asset_classes?.length) {
    values = entry.asset_classes;
  } else if (entry.asset_class) {
    values = [entry.asset_class];
  }
  return values.map((value) => value.trim().toLowerCase()).filter(Boolean);
}

function isTwoSidedEntry(entry: DataSymbolEntry): boolean {
  const columns = new Set(entry.columns || []);
  return columns.has("bid_open") && columns.has("ask_open");
}

function buildSymbolGroups(entries: DataSymbolEntry[]): SymbolGroup[] {
  const groups = new Map<string, DataSymbolEntry[]>();
  for (const entry of entries) {
    const symbol = entry.symbol || "Unknown";
    const existing = groups.get(symbol) || [];
    existing.push(entry);
    groups.set(symbol, existing);
  }

  return [...groups.entries()]
    .map(([symbol, groupEntries]) => {
      const validation: ValidationState = groupEntries.every(
        (item) => deriveValidation(item) === "OK",
      )
        ? "OK"
        : "Warning";
      const rowCounts = groupEntries
        .map((item) => item.row_count)
        .filter((count): count is number => typeof count === "number");
      return {
        symbol,
        entries: [...groupEntries].sort(
          (a, b) => timeframeRank(a.timeframe) - timeframeRank(b.timeframe),
        ),
        totalSizeMb: groupEntries.reduce(
          (total, item) => total + (item.size_mb || 0),
          0,
        ),
        totalRows: rowCounts.length > 0 ? rowCounts.reduce((a, b) => a + b, 0) : null,
        start: minDate(groupEntries.map((item) => item.start)),
        end: maxDate(groupEntries.map((item) => item.end)),
        sources: [
          ...new Set(groupEntries.flatMap(entrySources)),
        ].sort((a, b) => a.localeCompare(b)),
        assetClasses: [
          ...new Set(groupEntries.flatMap(entryAssetClasses)),
        ].sort((a, b) => a.localeCompare(b)),
        validation,
        warningMessage: mergeWarningMessages(
          groupEntries.map(
            (item) =>
              item.warning_message || item.validation_message || item.error,
          ),
        ),
      };
    })
    .sort((a, b) => a.symbol.localeCompare(b.symbol));
}

function pickResamplePath(entries: DataSymbolEntry[]) {
  const candidate = [...entries]
    .filter((entry) => !entry.repo && entry.path)
    .sort((a, b) => timeframeRank(a.timeframe) - timeframeRank(b.timeframe))[0];
  return candidate?.path || "";
}

function preferredTimeframes(entries: DataSymbolEntry[]) {
  const timeframes = [
    ...new Set(entries.map((entry) => entry.timeframe).filter(Boolean)),
  ];
  return timeframes.length > 0
    ? timeframes.sort((a, b) => timeframeRank(a) - timeframeRank(b))
    : ["d1"];
}

function primarySource(entries: DataSymbolEntry[], category: string) {
  const primary = [...new Set(entries.flatMap(entrySources))].find(
    (source) => source !== "mixed",
  );
  return primary || categoryDefaultSource(category);
}

/**
 * One stored file's rows as the UI shows them. A multi-source entry expands to
 * one variant per source carrying that source's own range, rows and path
 * (#514); a single-source entry is one variant with the merged values.
 */
interface EntrySourceVariant {
  source: string;
  path: string;
  start: string | null;
  end: string | null;
  rows: number | null;
  sizeMb: number;
  assetClass: string;
}

function entrySourceVariants(entry: DataSymbolEntry): EntrySourceVariant[] {
  const details = (entry.source_details || []).filter(
    (detail) => detail && detail.source,
  );
  if (details.length > 1) {
    return details.map((detail: DataSourceDetail) => ({
      source: detail.source,
      path: detail.path || entry.path,
      start: detail.start ?? null,
      end: detail.end ?? null,
      rows: detail.rows ?? null,
      sizeMb: detail.size_mb ?? 0,
      assetClass: detail.asset_class || entryAssetClasses(entry)[0] || "",
    }));
  }
  return [
    {
      source: entry.source,
      path: entry.path,
      start: entry.start || null,
      end: entry.end || null,
      rows: entry.row_count ?? null,
      sizeMb: entry.size_mb || 0,
      assetClass: entryAssetClasses(entry)[0] || "",
    },
  ];
}

const selectionKey = (category: string, symbol: string) =>
  `${category}${SELECTION_SEPARATOR}${symbol}`;

function parseSelectionKey(
  key: string,
): { category: string; symbol: string } | null {
  const index = key.indexOf(SELECTION_SEPARATOR);
  if (index <= 0) return null;
  const symbol = key.slice(index + 1);
  if (!symbol) return null;
  return { category: key.slice(0, index), symbol };
}

const EMPTY_RESAMPLE_TARGETS = "5m,15m,30m,1h,4h";

export function DataManagementPage() {
  const { showToast } = useToast();
  const [searchParams, setSearchParams] = useSearchParams();
  const [categories, setCategories] = useState<DataCategorySummary[]>([]);
  const [categoryEntries, setCategoryEntries] = useState<
    Record<string, DataSymbolEntry[]>
  >({});
  const [loading, setLoading] = useState(true);
  const [overviewError, setOverviewError] = useState<string | null>(null);
  const [loadingCategories, setLoadingCategories] = useState<
    Record<string, boolean>
  >({});
  const [symbolLimits, setSymbolLimits] = useState<Record<string, number>>({});
  const [downloadModalOpen, setDownloadModalOpen] = useState(false);
  const [downloadDefaults, setDownloadDefaults] = useState<{
    source: string;
    symbols: string;
    timeframes: string[];
  }>({
    source: "dukascopy",
    symbols: "",
    timeframes: ["d1"],
  });
  const [resampleModalOpen, setResampleModalOpen] = useState(false);
  const [resampleDefaults, setResampleDefaults] = useState<{
    sourcePath: string;
    targetTimeframes: string;
  }>({
    sourcePath: "",
    targetTimeframes: EMPTY_RESAMPLE_TARGETS,
  });
  const [harvestModalOpen, setHarvestModalOpen] = useState(false);
  const [harvestDefaults, setHarvestDefaults] = useState<{
    source: string;
    symbol: string;
    assetClass: string;
    startDate: string;
  }>({
    source: "dukascopy",
    symbol: "",
    assetClass: "",
    startDate: "",
  });
  const [backgroundTaskId, setBackgroundTaskId] = useState<string | null>(null);
  const [pendingDelete, setPendingDelete] = useState<
    | { kind: "entry"; entry: DataSymbolEntry; category: string }
    | { kind: "group"; group: SymbolGroup; category: string }
    | null
  >(null);
  const categoryEntriesRef = useRef<Record<string, DataSymbolEntry[]>>({});
  const loadingCategoriesRef = useRef<Record<string, boolean>>({});
  const handledTaskRefreshIdsRef = useRef<Set<string>>(new Set());

  // Filters and the open instrument live in the URL so a reload or a shared
  // link shows the same view.
  const assetClassFilter = searchParams.get("asset") ?? "";
  const providerFilter = searchParams.get("provider") ?? "";
  const searchTerm = searchParams.get("q") ?? "";
  const selection = parseSelectionKey(searchParams.get("open") ?? "");
  const selectionRef = useRef(selection);

  const updateParams = useCallback(
    (patch: Record<string, string | null>) => {
      setSearchParams(
        (current) => {
          const next = new URLSearchParams(current);
          for (const [key, value] of Object.entries(patch)) {
            if (value === null || value === "") next.delete(key);
            else next.set(key, value);
          }
          return next;
        },
        { replace: true },
      );
    },
    [setSearchParams],
  );

  useEffect(() => {
    categoryEntriesRef.current = categoryEntries;
  }, [categoryEntries]);

  useEffect(() => {
    loadingCategoriesRef.current = loadingCategories;
  }, [loadingCategories]);

  useEffect(() => {
    selectionRef.current = selection;
  });

  const loadCategoryDetails = useCallback(
    async (categoryName: string, force = false) => {
      if (!categoryName) {
        return;
      }
      if (loadingCategoriesRef.current[categoryName]) {
        return;
      }
      if (!force && categoryEntriesRef.current[categoryName]) {
        return;
      }

      setLoadingCategories((prev) => {
        const next = { ...prev, [categoryName]: true };
        loadingCategoriesRef.current = next;
        return next;
      });
      try {
        const response = await getDataCategory(categoryName);
        setCategoryEntries((prev) => {
          const next = {
            ...prev,
            [categoryName]: response.symbols || [],
          };
          categoryEntriesRef.current = next;
          return next;
        });
      } catch (err: unknown) {
        showToast(describeError(err, `Failed to load ${categoryName}.`), "error");
      } finally {
        setLoadingCategories((prev) => {
          const next = { ...prev };
          delete next[categoryName];
          loadingCategoriesRef.current = next;
          return next;
        });
      }
    },
    [showToast],
  );

  const loadOverview = useCallback(async () => {
    setLoading(true);
    try {
      const response = await getDataOverview();
      setCategories(response.categories || []);
      setOverviewError(null);
    } catch (err: unknown) {
      setOverviewError(describeError(err, "Failed to load the data catalogue."));
    } finally {
      setLoading(false);
    }
  }, []);

  const refreshCatalog = useCallback(
    async (categoryName?: string) => {
      await loadOverview();
      if (categoryName) {
        await loadCategoryDetails(categoryName, true);
      }
    },
    [loadCategoryDetails, loadOverview],
  );

  useEffect(() => {
    void loadOverview();
  }, [loadOverview]);

  const categoryNames = useMemo(
    () => categories.map((category) => category.name),
    [categories],
  );

  useEffect(() => {
    categoryNames.forEach((categoryName) => {
      void loadCategoryDetails(categoryName);
    });
  }, [categoryNames, loadCategoryDetails]);

  const groupedByCategory = useMemo(() => {
    const next: Record<string, SymbolGroup[]> = {};
    Object.entries(categoryEntries).forEach(([categoryName, entries]) => {
      next[categoryName] = buildSymbolGroups(entries);
    });
    return next;
  }, [categoryEntries]);

  const selectedCategory = selection?.category ?? null;
  const selectedSymbol = selection?.symbol ?? null;
  const selectedGroup = useMemo(() => {
    if (!selectedCategory || !selectedSymbol) return null;
    return (
      (groupedByCategory[selectedCategory] || []).find(
        (group) => group.symbol === selectedSymbol,
      ) ?? null
    );
  }, [groupedByCategory, selectedCategory, selectedSymbol]);

  useEffect(() => {
    if (!backgroundTaskId) {
      return;
    }

    let active = true;
    let intervalId = 0;
    const trackedTaskId = backgroundTaskId;

    const poll = async () => {
      try {
        const payload = await getDataTask(trackedTaskId);
        if (!active) {
          return;
        }
        const nextStatus = payload.status || "unknown";
        if (isTerminalTaskStatus(nextStatus)) {
          window.clearInterval(intervalId);
          setBackgroundTaskId((current) =>
            current === trackedTaskId ? null : current,
          );
          if (
            nextStatus === "completed" &&
            !handledTaskRefreshIdsRef.current.has(trackedTaskId)
          ) {
            handledTaskRefreshIdsRef.current.add(trackedTaskId);
            await refreshCatalog(selectionRef.current?.category);
          }
          if (!active) {
            return;
          }
        }
      } catch {
        if (!active) {
          return;
        }
      }
    };

    void poll();
    intervalId = window.setInterval(() => {
      void poll();
    }, 3000);

    return () => {
      active = false;
      window.clearInterval(intervalId);
    };
  }, [backgroundTaskId, refreshCatalog]);

  // Every stored file across categories, flattened per provider. Feeds the
  // provider overview cards and the provider filter.
  const providers = useMemo(() => {
    const rows: DataSourceRow[] = [];
    for (const categoryName of categoryNames) {
      for (const entry of categoryEntries[categoryName] || []) {
        for (const variant of entrySourceVariants(entry)) {
          rows.push({
            provider: variant.source,
            category: categoryName,
            symbol: entry.symbol,
            timeframe: entry.timeframe,
            start: variant.start,
            end: variant.end,
            rows: variant.rows,
            sizeMb: variant.sizeMb,
          });
        }
      }
    }
    return summarizeProviders(rows);
  }, [categoryEntries, categoryNames]);

  const inventoryRows = useMemo<InventoryRow[]>(() => {
    const scope = assetClassFilter
      ? categoryNames.filter((name) => name === assetClassFilter)
      : categoryNames;
    return scope.flatMap((categoryName) =>
      (groupedByCategory[categoryName] || []).map((group) => ({
        key: selectionKey(categoryName, group.symbol),
        category: categoryName,
        symbol: group.symbol,
        sources: group.sources,
        group,
      })),
    );
  }, [assetClassFilter, categoryNames, groupedByCategory]);

  const instrumentCount = useMemo(
    () =>
      new Set(
        categoryNames.flatMap((name) =>
          (groupedByCategory[name] || []).map((group) => group.symbol),
        ),
      ).size,
    [categoryNames, groupedByCategory],
  );

  const matched = useMemo(
    () =>
      filterInventory(inventoryRows, {
        provider: providerFilter || null,
        search: searchTerm,
      }),
    [inventoryRows, providerFilter, searchTerm],
  );

  // Bound the rendered row count: the inventory pages in TREE_SYMBOL_PAGE_SIZE
  // chunks behind an explicit "show more" control instead of mounting every
  // instrument at once (#514).
  const limitKey = assetClassFilter || ALL_ASSET_CLASSES_KEY;
  const limit = symbolLimits[limitKey] ?? TREE_SYMBOL_PAGE_SIZE;
  const visibleRows = matched.slice(0, limit);
  const hiddenSymbolCount = matched.length - visibleRows.length;

  const symbolRows = useMemo<SymbolTableRow[]>(() => {
    if (!selectedGroup) return [];
    const rows: SymbolTableRow[] = [];
    for (const entry of selectedGroup.entries) {
      const twoSided = isTwoSidedEntry(entry);
      const validation = deriveValidation(entry);
      const warningMessage =
        entry.warning_message || entry.validation_message || entry.error || null;
      for (const variant of entrySourceVariants(entry)) {
        rows.push({
          id: `${variant.path}:${entry.timeframe}:${variant.source}`,
          timeframe: entry.timeframe,
          start: variant.start,
          end: variant.end,
          size_mb: variant.sizeMb,
          rows: variant.rows,
          assetClass: variant.assetClass,
          twoSided,
          validation,
          warningMessage,
          source: variant.source,
          path: variant.path,
          entry: { ...entry, path: variant.path, source: variant.source },
        });
      }
    }
    return rows;
  }, [selectedGroup]);

  const selectInstrument = (row: InventoryRow) => {
    updateParams({ open: row.key });
  };

  const handleDeleteEntry = (
    entry: DataSymbolEntry,
    category: string,
    event?: MouseEvent<HTMLButtonElement>,
  ) => {
    event?.stopPropagation();
    setPendingDelete({ kind: "entry", entry, category });
  };

  const performDeleteEntry = async (entry: DataSymbolEntry, category: string) => {
    try {
      await deleteDataSymbol(entry.path);
      await refreshCatalog(category);
    } catch (err: unknown) {
      showToast(describeError(err, "Failed to delete file."), "error");
    }
  };

  const performDeleteAllForSymbol = async (group: SymbolGroup, category: string) => {
    try {
      for (const entry of group.entries) {
        await deleteDataSymbol(entry.path);
      }
      if (selection?.category === category && selection.symbol === group.symbol) {
        updateParams({ open: null });
      }
      await refreshCatalog(category);
    } catch (err: unknown) {
      showToast(describeError(err, "Failed to delete symbol files."), "error");
    }
  };

  const confirmPendingDelete = () => {
    if (!pendingDelete) return;
    const target = pendingDelete;
    setPendingDelete(null);
    if (target.kind === "entry") {
      void performDeleteEntry(target.entry, target.category);
    } else {
      void performDeleteAllForSymbol(target.group, target.category);
    }
  };

  const pendingDeleteCopy = (): { title: string; message: string } => {
    if (pendingDelete?.kind === "group") {
      return {
        title: `Delete all files for ${pendingDelete.group.symbol}?`,
        message: `Delete all ${pendingDelete.group.entries.length} file(s) for ${pendingDelete.group.symbol}?`,
      };
    }
    if (pendingDelete?.kind === "entry") {
      return {
        title: "Delete data file?",
        message: `Delete ${pendingDelete.entry.symbol} ${pendingDelete.entry.timeframe}?`,
      };
    }
    return { title: "", message: "" };
  };

  // Top-level action: opens the download dialog with an empty instrument
  // field so instruments with no stored data (and therefore no inventory row)
  // are reachable (#489).
  const openBlankDownload = () => {
    setDownloadDefaults({
      source: "dukascopy",
      symbols: "",
      timeframes: ["d1"],
    });
    setDownloadModalOpen(true);
  };

  const openDownloadForGroup = (group: SymbolGroup, category: string) => {
    setDownloadDefaults({
      source: primarySource(group.entries, category),
      symbols: group.symbol,
      timeframes: preferredTimeframes(group.entries),
    });
    setDownloadModalOpen(true);
  };

  const openResample = (sourcePath: string) => {
    setResampleDefaults({
      sourcePath,
      targetTimeframes: "5m,15m,30m,1h,4h",
    });
    setResampleModalOpen(true);
  };

  const openResampleForCurrent = () => {
    openResample(selectedGroup ? pickResamplePath(selectedGroup.entries) : "");
  };

  const openSmartHarvest = () => {
    if (selectedGroup && selectedCategory) {
      setHarvestDefaults({
        source: "dukascopy",
        symbol: selectedGroup.symbol,
        assetClass: categoryDefaultAssetClass(selectedCategory),
        startDate: "",
      });
    } else {
      setHarvestDefaults({
        source: "dukascopy",
        symbol: "",
        assetClass: categoryDefaultAssetClass(assetClassFilter),
        startDate: "",
      });
    }
    setHarvestModalOpen(true);
  };

  const handleTaskStarted = (taskId: string) => {
    setBackgroundTaskId(taskId);
  };

  const headerDescription = loading && categories.length === 0
    ? "Loading catalogue…"
    : `${instrumentCount.toLocaleString("en-US")} instruments · ${
        providers.length > 0
          ? providers.map((provider) => provider.label).join(", ")
          : "no providers yet"
      }`;

  return (
    <div className="flex min-h-0 flex-col">
      <PageHeader
        title="Data"
        description={headerDescription}
        actions={
          <>
            <Button
              variant="outline"
              onClick={openSmartHarvest}
              icon={<Sparkles className="h-3.5 w-3.5" />}
            >
              Smart harvest
            </Button>
            <Button
              variant="outline"
              onClick={openResampleForCurrent}
              icon={<Waypoints className="h-3.5 w-3.5" />}
            >
              Resample
            </Button>
            <Button
              variant="primary"
              onClick={openBlankDownload}
              icon={<Download className="h-3.5 w-3.5" />}
            >
              Download data
            </Button>
          </>
        }
      />

      <PageBody>
        {overviewError ? (
          <ErrorState
            title="Could not load the data catalogue"
            error={overviewError}
            action={
              <Button variant="outline" onClick={() => void refreshCatalog()}>
                Retry
              </Button>
            }
          />
        ) : null}

        {loading && categories.length === 0 && !overviewError ? (
          <Spinner label="Loading data catalogue…" />
        ) : null}

        {categories.length > 0 ? (
          <>
            <section className="flex flex-col gap-2">
              <h2 className="text-[10px] font-semibold uppercase tracking-widest text-muted-foreground">
                Providers
              </h2>
              {providers.length > 0 ? (
                <ProviderCards
                  providers={providers}
                  activeProvider={providerFilter || null}
                  onSelect={(provider) =>
                    updateParams({ provider: provider })
                  }
                />
              ) : (
                <p className="text-xs text-muted-foreground">No stored providers yet.</p>
              )}
            </section>

            {selectedGroup && selectedCategory ? (
              <SymbolDetail
                category={selectedCategory}
                group={selectedGroup}
                rows={symbolRows}
                onDownload={() => openDownloadForGroup(selectedGroup, selectedCategory)}
                onResample={() => openResample(pickResamplePath(selectedGroup.entries))}
                onHarvest={openSmartHarvest}
                onDeleteAll={() =>
                  setPendingDelete({ kind: "group", group: selectedGroup, category: selectedCategory })
                }
                onDeleteRow={(entry, event) => handleDeleteEntry(entry, selectedCategory, event)}
                onClose={() => updateParams({ open: null })}
              />
            ) : null}

            <Card>
              <CardHeader
                title="Inventory"
                description={`${matched.length.toLocaleString("en-US")} instruments`}
              />
              <CardBody className="flex flex-col gap-4">
                <InventoryFilters
                  search={searchTerm}
                  onSearchChange={(value) => updateParams({ q: value })}
                  provider={providerFilter}
                  providerOptions={providers.map((provider) => ({
                    value: provider.provider,
                    label: provider.label,
                  }))}
                  onProviderChange={(value) => updateParams({ provider: value })}
                  assetClass={assetClassFilter}
                  assetClassOptions={categoryNames}
                  onAssetClassChange={(value) => updateParams({ asset: value })}
                />
                <InventoryTable
                  rows={visibleRows}
                  totalCount={inventoryRows.length}
                  loading={Boolean(
                    assetClassFilter
                      ? loadingCategories[assetClassFilter]
                      : Object.keys(loadingCategories).length > 0,
                  )}
                  selectedKey={selection ? selectionKey(selection.category, selection.symbol) : null}
                  onSelect={selectInstrument}
                  onResample={(row) => openResample(pickResamplePath(row.group.entries))}
                  onDeleteAll={(row) =>
                    setPendingDelete({ kind: "group", group: row.group, category: row.category })
                  }
                  hiddenCount={hiddenSymbolCount}
                  pageSize={TREE_SYMBOL_PAGE_SIZE}
                  onShowMore={() =>
                    setSymbolLimits((prev) => ({
                      ...prev,
                      [limitKey]: (prev[limitKey] ?? TREE_SYMBOL_PAGE_SIZE) + TREE_SYMBOL_PAGE_SIZE,
                    }))
                  }
                />
              </CardBody>
            </Card>

            <Card>
              <CardHeader title="Maintenance" description="Not yet wired to this UI" />
              <CardBody className="grid gap-3 md:grid-cols-2">
                <ComingSoon
                  compact
                  title="Validate data"
                  description="Check stored files for gaps and bad bars."
                  needs="UI only (POST /api/data/validate exists)"
                />
                <ComingSoon
                  compact
                  title="Calibrate Dukascopy genesis"
                  description="Re-detect where Dukascopy history starts per instrument."
                  needs="UI only (POST /api/data/calibrate exists)"
                />
              </CardBody>
            </Card>
          </>
        ) : null}
      </PageBody>

      <DownloadModal
        open={downloadModalOpen}
        onClose={() => setDownloadModalOpen(false)}
        onTaskStarted={handleTaskStarted}
        defaultSource={downloadDefaults.source}
        defaultSymbols={downloadDefaults.symbols}
        defaultTimeframes={downloadDefaults.timeframes}
      />
      <ResampleModal
        open={resampleModalOpen}
        onClose={() => setResampleModalOpen(false)}
        onTaskStarted={handleTaskStarted}
        defaultSourcePath={resampleDefaults.sourcePath}
        defaultTargetTimeframes={resampleDefaults.targetTimeframes}
      />
      <SmartHarvestModal
        open={harvestModalOpen}
        onClose={() => setHarvestModalOpen(false)}
        onTaskStarted={handleTaskStarted}
        defaultSource={harvestDefaults.source}
        defaultSymbol={harvestDefaults.symbol}
        defaultAssetClass={harvestDefaults.assetClass}
        defaultStartDate={harvestDefaults.startDate}
      />
      <ConfirmDialog
        open={pendingDelete !== null}
        onClose={() => setPendingDelete(null)}
        onConfirm={confirmPendingDelete}
        title={pendingDeleteCopy().title}
        message={pendingDeleteCopy().message}
        confirmLabel="Delete"
      />
    </div>
  );
}
