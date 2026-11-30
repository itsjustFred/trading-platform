import { memo, useCallback, useEffect, useRef, useState } from "react";
import { Link, useNavigate } from "react-router-dom";
import { ArrowUpDown, Plus, Trash2, X } from "lucide-react";

import type {
  MaintenanceDeleteItem,
  PortfolioSummary,
  PortfoliosDuplicatesResponse,
  PortfoliosSortField,
  SignalProcessorOption,
  PortfoliosDeduplicateDryRunResponse,
  PortfoliosRemoveEmptyDryRunResponse,
} from "../api/types";
import {
  createPortfolio,
  deduplicatePortfolios,
  deletePortfolio,
  deletePortfoliosBulk,
  getPortfolioDuplicates,
  getPortfolios,
  getSignalProcessors,
  getStrategies,
  getSymbols,
  removeEmptyPortfolios,
} from "../api/client";
import { FilterBar } from "../components/FilterBar";
import { Modal } from "../components/Modal";
import { Sparkline } from "../components/Sparkline";
// `useToast` lives in the context module so this page and the provider do not
// have to import each other (react-refresh/only-export-components).
import { useToast } from "../components/toastContext";
import {
  formatMaintenanceDeletionResult,
  reconcileMaintenanceSelection,
} from "../lib/maintenanceDeletion";
import { formatPValue, pValueColor } from "../utils/stats";

let componentIdCounter = 0;

function componentId(): string {
  if (
    typeof crypto !== "undefined" &&
    typeof crypto.randomUUID === "function"
  ) {
    return crypto.randomUUID();
  }
  // crypto.randomUUID is unavailable only in insecure contexts; the counter
  // keeps ids unique without a PRNG (S2245).
  componentIdCounter += 1;
  return `component-${Date.now()}-${componentIdCounter}`;
}

type ComponentDraft = {
  id: string;
  strategy_name: string;
  signal_processor: string;
  symbol: string;
  timeframe: string;
  weight: string;
  risk_config: string;
  settings: string;
};

type StrategyOption = {
  name: string;
  tags?: Record<string, unknown>;
};

const DEFAULT_TIMEFRAMES = ["1m", "5m", "15m", "30m", "1h", "4h", "1d"];

const PORTFOLIO_SORT_OPTIONS: Array<{
  label: string;
  value: PortfoliosSortField;
}> = [
  { label: "Created Date", value: "created_at" },
  { label: "Total Return", value: "total_return" },
  { label: "Sharpe (higher = better)", value: "sharpe_ratio" },
  { label: "PSR (higher = better)", value: "psr" },
  { label: "p-Value (lower = better)", value: "p_value" },
  { label: "CAGR (higher = better)", value: "cagr" },
  { label: "Max DD (lower = better)", value: "max_drawdown" },
  { label: "Win Rate (higher = better)", value: "win_rate" },
  { label: "Trade Count", value: "trade_count" },
];

function psrTone(psr: number): string {
  if (psr > 0.95) return "#3fb950";
  if (psr > 0.5) return "#d29922";
  return "#f85149";
}

const PortfolioCard = memo(function PortfolioCard({
  portfolio,
  onDelete,
}: {
  portfolio: PortfolioSummary & {
    equity_mini?: number[];
    max_drawdown_pct?: number | null;
    net_profit_pct?: number | null;
  };
  onDelete: (id: string, event: React.MouseEvent) => void;
}) {
  const componentCount = Number(portfolio.strategy_count || 0);
  const hasComponents = componentCount > 0;
  return (
    <div
      style={{
        background: "var(--color-surface)",
        border: "1px solid var(--color-border)",
        borderRadius: "8px",
        padding: "16px",
        cursor: "pointer",
        position: "relative",
      }}
      onMouseEnter={(e) =>
        (e.currentTarget.style.borderColor = "rgba(88,166,255,0.4)")
      }
      onMouseLeave={(e) =>
        (e.currentTarget.style.borderColor = "var(--color-border)")
      }
    >
      <Link
        to={`/portfolios/${portfolio.id}`}
        aria-label={`Open portfolio ${portfolio.name || portfolio.id}`}
        style={{
          position: "absolute",
          inset: 0,
          zIndex: 1,
          borderRadius: "8px",
        }}
      />
      <div
        style={{
          display: "flex",
          justifyContent: "space-between",
          alignItems: "start",
        }}
      >
        <div style={{ fontWeight: 600, fontSize: "0.95rem" }}>
          {portfolio.name}
        </div>
        <button
          type="button"
          onClick={(event) => onDelete(portfolio.id, event)}
          style={{
            background: "none",
            border: "none",
            color: "var(--color-text-muted)",
            cursor: "pointer",
            padding: "2px",
            position: "relative",
            zIndex: 2,
          }}
        >
          <Trash2 size={14} />
        </button>
      </div>
      <div
        style={{
          fontSize: "0.75rem",
          color: "var(--color-text-muted)",
          marginTop: "4px",
        }}
      >
        {hasComponents
          ? `${componentCount} components • $${(portfolio.account_capital || 100000).toLocaleString()}`
          : `No components • $${(portfolio.account_capital || 100000).toLocaleString()}`}
      </div>
      {portfolio.equity_mini && portfolio.equity_mini.length > 1 && (
        <div style={{ margin: "6px 0" }}>
          <Sparkline
            data={portfolio.equity_mini}
            width={260}
            height={44}
            interactive
          />
        </div>
      )}
      {hasComponents ? (
        <div
          style={{
            display: "flex",
            gap: "8px",
            fontSize: "0.7rem",
            color: "var(--color-text-muted)",
            flexWrap: "wrap",
          }}
        >
          {portfolio.sharpe != null && portfolio.sharpe !== 0 && (
            <span>
              Sharpe (higher = better){" "}
              <b
                style={{
                  color:
                    portfolio.sharpe >= 1 ? "#3fb950" : "var(--color-text)",
                }}
              >
                {Number(portfolio.sharpe).toFixed(2)}
              </b>
            </span>
          )}
          {portfolio.cagr != null && portfolio.cagr !== 0 && (
            <span>
              CAGR (higher = better){" "}
              <b style={{ color: portfolio.cagr >= 0 ? "#3fb950" : "#f85149" }}>
                {Number(portfolio.cagr).toFixed(1)}%
              </b>
            </span>
          )}
          {portfolio.max_drawdown_pct != null &&
            portfolio.max_drawdown_pct !== 0 && (
              <span>
                Max DD (lower = better){" "}
                <b style={{ color: "#f85149" }}>
                  -{Math.abs(Number(portfolio.max_drawdown_pct)).toFixed(1)}%
                </b>
              </span>
            )}
          {portfolio.net_profit_pct != null &&
            portfolio.net_profit_pct !== 0 && (
              <span>
                PnL{" "}
                <b
                  style={{
                    color:
                      portfolio.net_profit_pct >= 0 ? "#3fb950" : "#f85149",
                  }}
                >
                  {portfolio.net_profit_pct >= 0 ? "+" : ""}
                  {Number(portfolio.net_profit_pct).toFixed(1)}%
                </b>
              </span>
            )}
          {portfolio.psr != null && (
            <span>
              PSR (higher = better){" "}
              <b style={{ color: psrTone(Number(portfolio.psr)) }}>
                {(Number(portfolio.psr) * 100).toFixed(0)}%
              </b>
            </span>
          )}
          {portfolio.win_rate != null && (
            <span>
              Win Rate (higher = better){" "}
              <b
                style={{
                  color:
                    Number(portfolio.win_rate) >= 50 ? "#3fb950" : "#f85149",
                }}
              >
                {Number(portfolio.win_rate).toFixed(1)}%
              </b>
            </span>
          )}
          <span>
            p-Value (lower = better){" "}
            <b style={{ color: pValueColor(portfolio.p_value) }}>
              {formatPValue(portfolio.p_value)}
            </b>
          </span>
        </div>
      ) : (
        <div
          style={{
            marginTop: "8px",
            color: "var(--color-text-muted)",
            fontSize: "0.74rem",
          }}
        >
          No components
        </div>
      )}
    </div>
  );
});

function createDefaultComponent(index = 0): ComponentDraft {
  return {
    id: componentId(),
    strategy_name: "",
    signal_processor: "",
    symbol: "",
    timeframe: "1h",
    weight: index === 0 ? "1.0" : "0.5",
    risk_config: "",
    settings: "",
  };
}

function parseOptionalJson(text: string): Record<string, unknown> {
  const trimmed = text.trim();
  if (!trimmed) return {};
  const parsed = JSON.parse(trimmed);
  if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) {
    throw new Error("JSON must be an object");
  }
  return parsed as Record<string, unknown>;
}

export function PortfoliosPage() {
  const navigate = useNavigate();
  const { showToast } = useToast();

  const [portfolios, setPortfolios] = useState<PortfolioSummary[]>([]);
  const [strategies, setStrategies] = useState<StrategyOption[]>([]);
  const [signalProcessors, setSignalProcessors] = useState<
    SignalProcessorOption[]
  >([]);
  const [symbols, setSymbols] = useState<string[]>([]);
  const [nameFilter, setNameFilter] = useState("");
  const [sortBy, setSortBy] = useState<PortfoliosSortField>("created_at");
  const [sortOrder, setSortOrder] = useState<"asc" | "desc">("desc");
  const [loading, setLoading] = useState(true);
  const [showCreate, setShowCreate] = useState(false);
  const [selectedIds, setSelectedIds] = useState<Set<string>>(new Set());
  const retrySelectionIds = useRef<Set<string>>(new Set());
  const [duplicatesInfo, setDuplicatesInfo] =
    useState<PortfoliosDuplicatesResponse | null>(null);
  const [showDuplicatesModal, setShowDuplicatesModal] = useState(false);
  const [loadingDuplicates, setLoadingDuplicates] = useState(false);
  const [runningDeduplicate, setRunningDeduplicate] = useState(false);
  const [showDeduplicateConfirm, setShowDeduplicateConfirm] = useState(false);
  const [deduplicateCandidates, setDeduplicateCandidates] = useState<PortfoliosDeduplicateDryRunResponse | null>(null);
  const [showRemoveEmptyConfirm, setShowRemoveEmptyConfirm] = useState(false);
  const [removeEmptyCandidates, setRemoveEmptyCandidates] = useState<PortfoliosRemoveEmptyDryRunResponse | null>(null);
  const [runningRemoveEmpty, setRunningRemoveEmpty] = useState(false);

  const [formName, setFormName] = useState("");
  const [formCapital, setFormCapital] = useState("100000");
  const [componentsDraft, setComponentsDraft] = useState<ComponentDraft[]>([
    createDefaultComponent(0),
  ]);

  const loadPortfolios = useCallback(() => {
    setLoading(true);
    getPortfolios({ name: nameFilter, sort: sortBy, order: sortOrder })
      .then((portfolioRows) => {
        setPortfolios(portfolioRows as PortfolioSummary[]);
        setSelectedIds((current) => {
          if (current.size === 0) return current;
          const valid = new Set(
            (portfolioRows || []).map((item) => String(item.id)),
          );
          const next = new Set<string>();
          current.forEach((id) => {
            if (valid.has(id) || retrySelectionIds.current.has(id)) next.add(id);
          });
          return next;
        });
      })
      .catch((error: unknown) => {
        const message =
          error instanceof Error ? error.message : "Failed to load portfolios";
        showToast(message, "error");
      })
      .finally(() => setLoading(false));
  }, [nameFilter, showToast, sortBy, sortOrder]);

  useEffect(() => {
    loadPortfolios();
  }, [loadPortfolios]);

  useEffect(() => {
    Promise.all([getStrategies(), getSymbols(), getSignalProcessors()])
      .then(([strategyRows, symbolPayload, signalProcessorRows]) => {
        setStrategies((strategyRows || []) as StrategyOption[]);
        setSymbols(symbolPayload?.symbols || []);
        setSignalProcessors(signalProcessorRows || []);
      })
      .catch((error: unknown) => {
        const message =
          error instanceof Error
            ? error.message
            : "Failed to load strategy references";
        showToast(message, "error");
      });
  }, [showToast]);

  const selectedCount = selectedIds.size;

  const applyMaintenanceResult = (items: readonly MaintenanceDeleteItem[]) => {
    const update = reconcileMaintenanceSelection(selectedIds, items);
    retrySelectionIds.current = update.retryIds;
    setSelectedIds(update.selectedIds);
  };

  const setComponentField = useCallback(
    (id: string, field: keyof ComponentDraft, value: string) => {
      setComponentsDraft((prev) =>
        prev.map((row) => (row.id === id ? { ...row, [field]: value } : row)),
      );
    },
    [],
  );

  const addComponentRow = useCallback(() => {
    setComponentsDraft((prev) => [
      ...prev,
      createDefaultComponent(prev.length),
    ]);
  }, []);

  const removeComponentRow = useCallback((id: string) => {
    setComponentsDraft((prev) => {
      if (prev.length <= 1) return prev;
      return prev.filter((row) => row.id !== id);
    });
  }, []);

  const resetCreateForm = useCallback(() => {
    setFormName("");
    setFormCapital("100000");
    setComponentsDraft([createDefaultComponent(0)]);
  }, []);

  const handleCreate = async () => {
    if (!formName.trim()) {
      showToast("Portfolio name is required", "error");
      return;
    }
    if (componentsDraft.length === 0) {
      showToast("Add at least one component", "error");
      return;
    }

    let parsedCapital = Number(formCapital);
    if (!Number.isFinite(parsedCapital) || parsedCapital <= 0) {
      parsedCapital = 100000;
    }

    try {
      const components = componentsDraft.map((row, index) => {
        const strategy_name = row.strategy_name.trim();
        const signal_processor = row.signal_processor.trim();
        const symbol = row.symbol.trim().toUpperCase();
        const timeframe = row.timeframe.trim() || "1h";
        const weightValue = Number(row.weight);
        const weight =
          Number.isFinite(weightValue) && weightValue > 0 ? weightValue : 1.0;
        if (!strategy_name)
          throw new Error(`Component #${index + 1}: strategy is required`);
        if (!symbol)
          throw new Error(`Component #${index + 1}: symbol is required`);
        const settings = parseOptionalJson(row.settings);
        if (signal_processor) {
          settings.signal_processor = signal_processor;
        }
        return {
          strategy_name,
          symbol,
          timeframe,
          weight,
          risk_config: parseOptionalJson(row.risk_config),
          settings,
        };
      });

      const created = await createPortfolio({
        name: formName.trim(),
        account_capital: parsedCapital,
        components,
      });
      setShowCreate(false);
      resetCreateForm();
      if (created?.id) {
        navigate(`/portfolios/${created.id}`);
      } else {
        loadPortfolios();
      }
    } catch (error: unknown) {
      const message =
        error instanceof Error ? error.message : "Failed to create portfolio";
      showToast(message, "error");
    }
  };

  const handleDelete = async (id: string, e: React.MouseEvent) => {
    e.stopPropagation();
    if (!window.confirm("Delete this portfolio?")) return;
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
      const message =
        error instanceof Error ? error.message : "Failed to delete portfolio";
      showToast(message, "error");
    }
  };

  const toggleSelected = (id: string) => {
    setSelectedIds((current) => {
      const next = new Set(current);
      if (next.has(id)) next.delete(id);
      else next.add(id);
      if (!next.has(id)) retrySelectionIds.current.delete(id);
      return next;
    });
  };

  const handleBulkDelete = async () => {
    if (selectedCount === 0) return;
    const ids = [...selectedIds];
    if (!window.confirm(`Delete ${ids.length} selected portfolios?`)) return;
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
      const message =
        error instanceof Error ? error.message : "Bulk delete failed";
      showToast(message, "error");
    }
  };

  const handleShowDuplicates = async () => {
    setLoadingDuplicates(true);
    try {
      const payload = await getPortfolioDuplicates();
      setDuplicatesInfo(payload);
      setShowDuplicatesModal(true);
    } catch (error: unknown) {
      const message =
        error instanceof Error ? error.message : "Could not check duplicates";
      showToast(message, "error");
    } finally {
      setLoadingDuplicates(false);
    }
  };

  const handleDeduplicate = async () => {
    setRunningDeduplicate(true);
    try {
      // Phase 1: dry run to get candidates
      const dryRunPayload = await deduplicatePortfolios({ dry_run: true });
      if (dryRunPayload.dry_run && dryRunPayload.candidate_ids.length === 0) {
        showToast("No duplicate portfolios to remove.", "info");
        setShowDuplicatesModal(false);
        return;
      }
      // Store candidates and show confirmation modal
      setDeduplicateCandidates(dryRunPayload);
      setShowDeduplicateConfirm(true);
      setShowDuplicatesModal(false);
    } catch (error: unknown) {
      const message =
        error instanceof Error ? error.message : "Could not check duplicates";
      showToast(message, "error");
    } finally {
      setRunningDeduplicate(false);
    }
  };

  const handleDeduplicateConfirm = async () => {
    if (!deduplicateCandidates || runningDeduplicate) return;
    const candidateIds = deduplicateCandidates.candidate_ids;
    setRunningDeduplicate(true);
    try {
      // Phase 2: confirm with candidate ids
      const payload = await deduplicatePortfolios({ dry_run: false, ids: candidateIds });
      const notice = formatMaintenanceDeletionResult(
        "duplicate portfolio(s)",
        payload.deleted_ids.length,
        payload.items,
      );
      showToast(notice.message, notice.tone);
      applyMaintenanceResult(payload.items);
      setShowDeduplicateConfirm(false);
      setDeduplicateCandidates(null);
      loadPortfolios();
    } catch (error: unknown) {
      const message =
        error instanceof Error ? error.message : "Could not remove duplicates";
      showToast(message, "error");
    } finally {
      setRunningDeduplicate(false);
    }
  };

  const handleDeduplicateCancel = () => {
    setShowDeduplicateConfirm(false);
    setDeduplicateCandidates(null);
    setShowDuplicatesModal(true);
  };

  const handleRemoveEmpty = async () => {
    setRunningRemoveEmpty(true);
    try {
      // Phase 1: dry run to get candidates
      const dryRunPayload = await removeEmptyPortfolios({ dry_run: true });
      if (dryRunPayload.dry_run && dryRunPayload.candidate_ids.length === 0) {
        showToast("No empty portfolios to remove.", "info");
        return;
      }
      // Store candidates and show confirmation modal
      setRemoveEmptyCandidates(dryRunPayload);
      setShowRemoveEmptyConfirm(true);
    } catch (error: unknown) {
      const message =
        error instanceof Error
          ? error.message
          : "Could not check empty portfolios";
      showToast(message, "error");
    } finally {
      setRunningRemoveEmpty(false);
    }
  };

  const handleRemoveEmptyConfirm = async () => {
    if (!removeEmptyCandidates || runningRemoveEmpty) return;
    const candidateIds = removeEmptyCandidates.candidate_ids;
    setRunningRemoveEmpty(true);
    try {
      // Phase 2: confirm with candidate ids
      const payload = await removeEmptyPortfolios({ dry_run: false, ids: candidateIds });
      const notice = formatMaintenanceDeletionResult(
        "empty portfolio(s)",
        payload.deleted,
        payload.items,
      );
      showToast(notice.message, notice.tone);
      applyMaintenanceResult(payload.items);
      setShowRemoveEmptyConfirm(false);
      setRemoveEmptyCandidates(null);
      loadPortfolios();
    } catch (error: unknown) {
      const message =
        error instanceof Error
          ? error.message
          : "Could not remove empty portfolios";
      showToast(message, "error");
    } finally {
      setRunningRemoveEmpty(false);
    }
  };

  const handleRemoveEmptyCancel = () => {
    setShowRemoveEmptyConfirm(false);
    setRemoveEmptyCandidates(null);
  };

  const inputStyle: React.CSSProperties = {
    background: "var(--color-surface2)",
    border: "1px solid var(--color-border)",
    color: "var(--color-text)",
    padding: "6px 10px",
    borderRadius: "4px",
    fontSize: "0.82rem",
    width: "100%",
  };

  const createDisabled = !formName.trim() || componentsDraft.length === 0;

  return (
    <div style={{ padding: "24px" }}>
      <div
        style={{
          display: "flex",
          justifyContent: "space-between",
          alignItems: "center",
          marginBottom: "20px",
        }}
      >
        <h1 style={{ fontSize: "1.5rem", fontWeight: 600 }}>Portfolios</h1>
        <button
          type="button"
          onClick={() => setShowCreate(true)}
          style={{
            display: "flex",
            alignItems: "center",
            gap: "6px",
            background: "#58a6ff",
            color: "#fff",
            border: "none",
            borderRadius: "6px",
            padding: "6px 12px",
            fontSize: "0.82rem",
            cursor: "pointer",
          }}
        >
          <Plus size={14} /> New Portfolio
        </button>
      </div>

      <FilterBar
        searchValue={nameFilter}
        onSearchChange={setNameFilter}
        searchPlaceholder="Name (server-side contains)..."
        sortOptions={PORTFOLIO_SORT_OPTIONS}
        sortValue={sortBy}
        onSortChange={(value) => {
          const next = value as PortfoliosSortField;
          setSortBy(next);
          if (next === "p_value" || next === "max_drawdown") {
            setSortOrder("asc");
          } else {
            setSortOrder("desc");
          }
        }}
      />

      {loading && (
        <div
          style={{
            textAlign: "center",
            color: "var(--color-text-muted)",
            padding: "60px 0",
          }}
        >
          Loading...
        </div>
      )}
      {!loading && portfolios.length === 0 && (
        <div
          style={{
            textAlign: "center",
            color: "var(--color-text-muted)",
            padding: "60px 0",
          }}
        >
          No portfolios yet. Create one!
        </div>
      )}
      {!loading && portfolios.length > 0 && (
        <>
          <div
            style={{
              display: "flex",
              justifyContent: "space-between",
              alignItems: "center",
              marginBottom: "10px",
              gap: "10px",
              flexWrap: "wrap",
            }}
          >
            <span
              style={{ color: "var(--color-text-muted)", fontSize: "0.78rem" }}
            >
              {portfolios.length} result(s)
            </span>
            <div
              style={{
                display: "flex",
                alignItems: "center",
                gap: "8px",
                flexWrap: "wrap",
              }}
            >
              <button
                type="button"
                onClick={() =>
                  setSortOrder((current) =>
                    current === "desc" ? "asc" : "desc",
                  )
                }
                style={{
                  borderRadius: "8px",
                  border: "1px solid rgba(143,154,184,0.34)",
                  background: "rgba(17,24,39,0.95)",
                  color: "var(--color-text)",
                  padding: "7px 11px",
                  fontSize: "0.74rem",
                  cursor: "pointer",
                  display: "inline-flex",
                  alignItems: "center",
                  gap: "6px",
                }}
              >
                <ArrowUpDown size={14} />
                {sortOrder === "desc" ? "Desc" : "Asc"}
              </button>
              <button
                type="button"
                onClick={() => void handleShowDuplicates()}
                disabled={loadingDuplicates}
                style={{
                  borderRadius: "8px",
                  border: "1px solid rgba(248,113,113,0.4)",
                  background: "rgba(127,29,29,0.2)",
                  color: "#fecaca",
                  padding: "7px 11px",
                  fontSize: "0.74rem",
                  cursor: loadingDuplicates ? "not-allowed" : "pointer",
                  opacity: loadingDuplicates ? 0.6 : 1,
                }}
              >
                {loadingDuplicates ? "Checking..." : "Remove Duplicates"}
              </button>
              <button
                type="button"
                onClick={() => void handleRemoveEmpty()}
                style={{
                  borderRadius: "8px",
                  border: "1px solid rgba(248,113,113,0.4)",
                  background: "rgba(127,29,29,0.2)",
                  color: "#fecaca",
                  padding: "7px 11px",
                  fontSize: "0.74rem",
                  cursor: "pointer",
                }}
              >
                Remove Empty
              </button>
              {selectedCount > 0 ? (
                <button
                  type="button"
                  onClick={() => void handleBulkDelete()}
                  style={{
                    borderRadius: "8px",
                    border: "1px solid rgba(248,113,113,0.4)",
                    background: "rgba(127,29,29,0.2)",
                    color: "#fecaca",
                    padding: "7px 11px",
                    fontSize: "0.74rem",
                    cursor: "pointer",
                  }}
                >
                  Delete Selected ({selectedCount})
                </button>
              ) : null}
            </div>
          </div>
          <div
            style={{
              display: "grid",
              gridTemplateColumns: "repeat(auto-fit, minmax(300px, 1fr))",
              gap: "12px",
            }}
          >
            {portfolios.map((portfolio) => (
              <div key={portfolio.id} style={{ position: "relative" }}>
                <input
                  type="checkbox"
                  checked={selectedIds.has(String(portfolio.id))}
                  onChange={() => toggleSelected(String(portfolio.id))}
                  style={{
                    position: "absolute",
                    top: "10px",
                    left: "10px",
                    zIndex: 2,
                    accentColor: "#58a6ff",
                    marginTop: "2px",
                  }}
                  aria-label={`Select portfolio ${portfolio.name || portfolio.id}`}
                />
                <PortfolioCard portfolio={portfolio} onDelete={handleDelete} />
              </div>
            ))}
          </div>
        </>
      )}

      <Modal
        open={showDuplicatesModal}
        onClose={() => {
          if (runningDeduplicate) return;
          setShowDuplicatesModal(false);
        }}
        title="Remove Portfolio Duplicates"
        width="520px"
      >
        <div style={{ display: "grid", gap: "14px" }}>
          <div
            style={{
              color: "var(--color-text-muted)",
              fontSize: "0.84rem",
              lineHeight: 1.45,
            }}
          >
            Found <b>{duplicatesInfo?.total_groups ?? 0}</b> duplicate group(s)
            across <b>{duplicatesInfo?.total_portfolios ?? 0}</b> portfolios.
          </div>
          {duplicatesInfo && duplicatesInfo.total_groups > 0 ? (
            <div
              style={{
                maxHeight: "180px",
                overflowY: "auto",
                border: "1px solid var(--color-border)",
                borderRadius: "8px",
                padding: "8px 10px",
                fontSize: "0.76rem",
                color: "var(--color-text-muted)",
              }}
            >
              {duplicatesInfo.groups.slice(0, 8).map((group) => (
                <div
                  key={group.fingerprint}
                  style={{
                    padding: "5px 0",
                    borderBottom: "1px solid rgba(255,255,255,0.06)",
                  }}
                >
                  {group.name || "Untitled"} · {group.component_count}{" "}
                  components · {group.portfolios.length} entries
                </div>
              ))}
            </div>
          ) : null}
          <div
            style={{ display: "flex", justifyContent: "flex-end", gap: "8px" }}
          >
            <button
              type="button"
              onClick={() => setShowDuplicatesModal(false)}
              disabled={runningDeduplicate}
              style={{
                borderRadius: "8px",
                border: "1px solid var(--color-border)",
                background: "transparent",
                color: "var(--color-text-muted)",
                padding: "8px 12px",
                cursor: runningDeduplicate ? "not-allowed" : "pointer",
              }}
            >
              Cancel
            </button>
            <button
              type="button"
              onClick={() => void handleDeduplicate()}
              disabled={
                runningDeduplicate || (duplicatesInfo?.total_groups ?? 0) === 0
              }
              style={{
                borderRadius: "8px",
                border: "1px solid rgba(248,113,113,0.4)",
                background: "rgba(127,29,29,0.24)",
                color: "#fecaca",
                padding: "8px 12px",
                cursor: runningDeduplicate ? "not-allowed" : "pointer",
                opacity:
                  runningDeduplicate ||
                  (duplicatesInfo?.total_groups ?? 0) === 0
                    ? 0.6
                    : 1,
              }}
            >
              {runningDeduplicate ? "Removing..." : "Confirm Remove Duplicates"}
            </button>
          </div>
        </div>
      </Modal>

      <Modal
        open={showDeduplicateConfirm}
        onClose={handleDeduplicateCancel}
        title="Confirm Remove Duplicate Portfolios"
        width="600px"
      >
        {deduplicateCandidates && (
          <div style={{ display: "grid", gap: "14px" }}>
            <div
              style={{
                color: "var(--color-text-muted)",
                fontSize: "0.84rem",
                lineHeight: 1.45,
              }}
            >
              The following <b>{deduplicateCandidates.candidate_ids.length}</b>
              duplicate portfolio(s) will be deleted (newest kept):
            </div>
            <div
              style={{
                maxHeight: "240px",
                overflowY: "auto",
                border: "1px solid var(--color-border)",
                borderRadius: "8px",
                padding: "8px 10px",
                fontSize: "0.76rem",
                color: "var(--color-text)",
              }}
            >
              {deduplicateCandidates.items.map((item) => (
                <div
                  key={item.id}
                  style={{
                    padding: "5px 0",
                    borderBottom:
                      "1px solid rgba(255,255,255,0.06)",
                    display: "flex",
                    justifyContent: "space-between",
                    gap: "10px",
                  }}
                >
                  <span>
                    {item.name || item.id}
                    {item.component_count !== undefined && (
                      <> · {item.component_count} components</>
                    )}
                  </span>
                  <span style={{ color: "var(--color-text-muted)" }}>
                    {item.fingerprint ? `fp: ${item.fingerprint.slice(0, 8)}` : ""}
                  </span>
                </div>
              ))}
            </div>
            <div
              style={{ display: "flex", justifyContent: "flex-end", gap: "8px" }}
            >
              <button
                type="button"
                onClick={handleDeduplicateCancel}
                disabled={runningDeduplicate}
                style={{
                  borderRadius: "8px",
                  border: "1px solid var(--color-border)",
                  background: "transparent",
                  color: "var(--color-text-muted)",
                  padding: "8px 12px",
                  cursor: runningDeduplicate ? "not-allowed" : "pointer",
                }}
              >
                Cancel
              </button>
              <button
                type="button"
                onClick={() => void handleDeduplicateConfirm()}
                disabled={runningDeduplicate}
                style={{
                  borderRadius: "8px",
                  border: "1px solid rgba(248,113,113,0.4)",
                  background: "rgba(127,29,29,0.24)",
                  color: "#fecaca",
                  padding: "8px 12px",
                  cursor: runningDeduplicate ? "not-allowed" : "pointer",
                  opacity: runningDeduplicate ? 0.6 : 1,
                }}
              >
                {runningDeduplicate ? "Removing..." : "Confirm Delete"}
              </button>
            </div>
          </div>
        )}
      </Modal>

      <Modal
        open={showRemoveEmptyConfirm}
        onClose={handleRemoveEmptyCancel}
        title="Confirm Remove Empty Portfolios"
        width="600px"
      >
        {removeEmptyCandidates && (
          <div style={{ display: "grid", gap: "14px" }}>
            <div
              style={{
                color: "var(--color-text-muted)",
                fontSize: "0.84rem",
                lineHeight: 1.45,
              }}
            >
              The following <b>{removeEmptyCandidates.candidate_ids.length}</b>
              empty portfolio(s) will be deleted:
            </div>
            <div
              style={{
                maxHeight: "240px",
                overflowY: "auto",
                border: "1px solid var(--color-border)",
                borderRadius: "8px",
                padding: "8px 10px",
                fontSize: "0.76rem",
                color: "var(--color-text)",
              }}
            >
              {removeEmptyCandidates.candidates.map((candidate) => (
                <div
                  key={candidate.id}
                  style={{
                    padding: "5px 0",
                    borderBottom:
                      "1px solid rgba(255,255,255,0.06)",
                    display: "flex",
                    justifyContent: "space-between",
                    gap: "10px",
                  }}
                >
                  <span>
                    {candidate.name || candidate.id}
                  </span>
                  <span style={{ color: "var(--color-text-muted)" }}>
                    components: {candidate.component_count}
                  </span>
                </div>
              ))}
            </div>
            <div
              style={{ display: "flex", justifyContent: "flex-end", gap: "8px" }}
            >
              <button
                type="button"
                onClick={handleRemoveEmptyCancel}
                disabled={runningRemoveEmpty}
                style={{
                  borderRadius: "8px",
                  border: "1px solid var(--color-border)",
                  background: "transparent",
                  color: "var(--color-text-muted)",
                  padding: "8px 12px",
                  cursor: runningRemoveEmpty ? "not-allowed" : "pointer",
                }}
              >
                Cancel
              </button>
              <button
                type="button"
                onClick={() => void handleRemoveEmptyConfirm()}
                disabled={runningRemoveEmpty}
                style={{
                  borderRadius: "8px",
                  border: "1px solid rgba(248,113,113,0.4)",
                  background: "rgba(127,29,29,0.24)",
                  color: "#fecaca",
                  padding: "8px 12px",
                  cursor: runningRemoveEmpty ? "not-allowed" : "pointer",
                  opacity: runningRemoveEmpty ? 0.6 : 1,
                }}
              >
                {runningRemoveEmpty ? "Removing..." : "Confirm Delete"}
              </button>
            </div>
          </div>
        )}
      </Modal>

      <Modal
        open={showCreate}
        onClose={() => setShowCreate(false)}
        title="Create Portfolio"
        width="1100px"
      >
        <div style={{ display: "flex", flexDirection: "column", gap: "14px" }}>
          <div
            style={{
              display: "grid",
              gridTemplateColumns: "1fr 240px",
              gap: "10px",
            }}
          >
            <div>
              <label
                htmlFor="portfolio-name-input"
                style={{
                  color: "var(--color-text-muted)",
                  fontSize: "0.75rem",
                  display: "block",
                  marginBottom: "4px",
                }}
              >
                Portfolio Name
              </label>
              <input
                id="portfolio-name-input"
                value={formName}
                onChange={(e) => setFormName(e.target.value)}
                style={inputStyle}
                placeholder="My Multi-Strategy Portfolio"
              />
            </div>
            <div>
              <label
                htmlFor="portfolio-capital-input"
                style={{
                  color: "var(--color-text-muted)",
                  fontSize: "0.75rem",
                  display: "block",
                  marginBottom: "4px",
                }}
              >
                Account Capital ($)
              </label>
              <input
                id="portfolio-capital-input"
                type="number"
                value={formCapital}
                onChange={(e) => setFormCapital(e.target.value)}
                style={inputStyle}
              />
            </div>
          </div>

          <div
            style={{
              border: "1px solid var(--color-border)",
              borderRadius: "8px",
              overflow: "hidden",
            }}
          >
            <div
              style={{
                display: "grid",
                gridTemplateColumns: "1.2fr 1fr 1fr 110px 100px 1fr 1fr 44px",
                gap: "8px",
                padding: "10px 10px",
                fontSize: "0.7rem",
                color: "var(--color-text-muted)",
                borderBottom: "1px solid var(--color-border)",
                background: "var(--color-surface2)",
                textTransform: "uppercase",
                letterSpacing: "0.02em",
              }}
            >
              <div>Strategy</div>
              <div>Signal Processor</div>
              <div>Symbol</div>
              <div>Timeframe</div>
              <div>Weight</div>
              <div>Risk Config (JSON)</div>
              <div>Settings (JSON)</div>
              <div />
            </div>
            <div style={{ maxHeight: "360px", overflowY: "auto" }}>
              {componentsDraft.map((row) => (
                <div
                  key={row.id}
                  style={{
                    display: "grid",
                    gridTemplateColumns:
                      "1.2fr 1fr 1fr 110px 100px 1fr 1fr 44px",
                    gap: "8px",
                    padding: "10px",
                    borderBottom: "1px solid rgba(255,255,255,0.04)",
                  }}
                >
                  <div>
                    <input
                      list="portfolio-strategy-options"
                      value={row.strategy_name}
                      onChange={(e) =>
                        setComponentField(
                          row.id,
                          "strategy_name",
                          e.target.value,
                        )
                      }
                      style={inputStyle}
                      placeholder="Select strategy"
                    />
                  </div>
                  <div>
                    <select
                      value={row.signal_processor}
                      onChange={(e) =>
                        setComponentField(
                          row.id,
                          "signal_processor",
                          e.target.value,
                        )
                      }
                      style={inputStyle}
                    >
                      <option value="">None</option>
                      {signalProcessors.map((option) => (
                        <option key={option.id} value={option.id}>
                          {option.label}
                        </option>
                      ))}
                    </select>
                  </div>
                  <div>
                    <input
                      list="portfolio-symbol-options"
                      value={row.symbol}
                      onChange={(e) =>
                        setComponentField(
                          row.id,
                          "symbol",
                          e.target.value.toUpperCase(),
                        )
                      }
                      style={inputStyle}
                      placeholder="EURUSD"
                    />
                  </div>
                  <div>
                    <select
                      value={row.timeframe}
                      onChange={(e) =>
                        setComponentField(row.id, "timeframe", e.target.value)
                      }
                      style={inputStyle}
                    >
                      {DEFAULT_TIMEFRAMES.map((tf) => (
                        <option key={tf} value={tf}>
                          {tf}
                        </option>
                      ))}
                    </select>
                  </div>
                  <div>
                    <input
                      type="number"
                      step="0.01"
                      min="0.01"
                      value={row.weight}
                      onChange={(e) =>
                        setComponentField(row.id, "weight", e.target.value)
                      }
                      style={inputStyle}
                      placeholder="1.0"
                    />
                  </div>
                  <div>
                    <input
                      value={row.risk_config}
                      onChange={(e) =>
                        setComponentField(row.id, "risk_config", e.target.value)
                      }
                      style={inputStyle}
                      placeholder='{"max_positions": 3}'
                    />
                  </div>
                  <div>
                    <input
                      value={row.settings}
                      onChange={(e) =>
                        setComponentField(row.id, "settings", e.target.value)
                      }
                      style={inputStyle}
                      placeholder='{"variant":"A"}'
                    />
                  </div>
                  <button
                    type="button"
                    onClick={() => removeComponentRow(row.id)}
                    style={{
                      border: "1px solid var(--color-border)",
                      borderRadius: "6px",
                      background: "transparent",
                      color: "var(--color-text-muted)",
                      cursor:
                        componentsDraft.length <= 1 ? "not-allowed" : "pointer",
                      opacity: componentsDraft.length <= 1 ? 0.4 : 1,
                    }}
                    disabled={componentsDraft.length <= 1}
                    title="Remove component"
                  >
                    <X size={14} />
                  </button>
                </div>
              ))}
            </div>
          </div>

          <datalist id="portfolio-strategy-options">
            {strategies.map((strategy) => (
              <option key={strategy.name} value={strategy.name} />
            ))}
          </datalist>
          <datalist id="portfolio-symbol-options">
            {symbols.map((symbol) => (
              <option key={symbol} value={symbol} />
            ))}
          </datalist>

          <div
            style={{
              display: "flex",
              justifyContent: "space-between",
              alignItems: "center",
              gap: "10px",
            }}
          >
            <button
              type="button"
              onClick={addComponentRow}
              style={{
                border: "1px solid rgba(88,166,255,0.45)",
                borderRadius: "6px",
                background: "rgba(88,166,255,0.12)",
                color: "#9ecbff",
                padding: "8px 12px",
                fontSize: "0.82rem",
                cursor: "pointer",
              }}
            >
              + Add Component
            </button>
            <button
              type="button"
              onClick={() => void handleCreate()}
              disabled={createDisabled}
              style={{
                background: createDisabled ? "#333" : "#58a6ff",
                color: "#fff",
                border: "none",
                borderRadius: "6px",
                padding: "9px 14px",
                fontSize: "0.85rem",
                cursor: createDisabled ? "not-allowed" : "pointer",
              }}
            >
              Create Portfolio
            </button>
          </div>
        </div>
      </Modal>
    </div>
  );
}
