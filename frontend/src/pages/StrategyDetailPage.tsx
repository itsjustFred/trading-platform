import { useMemo, useState } from "react";
import { useParams, useSearchParams } from "react-router-dom";
import { ArrowLeft, ExternalLink, PencilLine, Plus } from "lucide-react";

import { useQueryClient } from "@tanstack/react-query";

import { renameStrategy } from "../api/client";
import { useBacktestsAll, useOptimizations, useStrategyDetail } from "../api/queries";
import { StatCard } from "../components/StatCard";
import { RenameModal } from "../components/RenameModal";
import { describeError } from "../lib/errorMessage";
import {
  buildStrategyBacktestRows,
  filterOptimizationsForStrategy,
  isMeasured,
} from "../lib/strategyList";
import { StrategyLabels } from "../features/strategies/StrategyLabels";
import { StrategyBacktestsTable } from "../features/strategies/StrategyBacktestsTable";
import { StrategyMatrix } from "../features/strategies/StrategyMatrix";
import { StrategyOptimizationsList } from "../features/strategies/StrategyOptimizationsList";
import { StrategyOverview } from "../features/strategies/StrategyOverview";
import { StrategyPortfoliosList } from "../features/strategies/StrategyPortfoliosList";
import {
  Button,
  ButtonLink,
  Card,
  CardBody,
  ErrorState,
  PageBody,
  PageHeader,
  Spinner,
  Tabs,
  buttonClass,
  type TabItem,
} from "../ui";

type DetailTab = "backtests" | "optimizations" | "portfolios" | "matrix";

const TAB_VALUES: readonly DetailTab[] = ["backtests", "optimizations", "portfolios", "matrix"];

export function StrategyDetailPage() {
  const { name } = useParams<{ name: string }>();
  const [searchParams, setSearchParams] = useSearchParams();
  const [renameOpen, setRenameOpen] = useState(false);
  const [savingRename, setSavingRename] = useState(false);
  const [renameError, setRenameError] = useState("");
  const queryClient = useQueryClient();

  const detailQuery = useStrategyDetail(name ?? "");
  const detail = detailQuery.data;

  // The embedded backtest summaries carry ids and descriptors; the measured
  // metrics come from the unpaged metadata list joined by id. Missing metrics
  // stay null and render as "—".
  const metadataQuery = useBacktestsAll({ enabled: Boolean(detail) });
  const optimizationsQuery = useOptimizations({ enabled: Boolean(detail) });

  const rows = useMemo(
    () => (detail ? buildStrategyBacktestRows(detail, metadataQuery.data) : []),
    [detail, metadataQuery.data],
  );

  const strategyOptimizations = useMemo(
    () =>
      detail
        ? filterOptimizationsForStrategy(
            optimizationsQuery.data ?? [],
            rows.map((row) => row.id),
          )
        : [],
    [detail, optimizationsQuery.data, rows],
  );

  const measuredSharpe = rows.map((row) => row.sharpe).filter(isMeasured);
  const measuredPsr = rows.map((row) => row.psr).filter(isMeasured);
  const measuredPValues = rows.map((row) => row.pValue).filter(isMeasured);
  const bestSharpe = measuredSharpe.length > 0 ? Math.max(...measuredSharpe) : null;
  const bestPsr = measuredPsr.length > 0 ? Math.max(...measuredPsr) : null;
  const lowestPValue = measuredPValues.length > 0 ? Math.min(...measuredPValues) : null;

  const tabParam = searchParams.get("tab");
  const tab: DetailTab = TAB_VALUES.includes(tabParam as DetailTab)
    ? (tabParam as DetailTab)
    : "backtests";

  const setTab = (next: DetailTab) => {
    setSearchParams(
      (previous) => {
        const params = new URLSearchParams(previous);
        params.set("tab", next);
        return params;
      },
      { replace: true },
    );
  };

  const portfolioCount = detail?.portfolios.length ?? 0;

  const tabItems = useMemo<TabItem<DetailTab>[]>(
    () => [
      { value: "backtests", label: "Backtests", count: rows.length },
      {
        value: "optimizations",
        label: "Optimizations",
        count: optimizationsQuery.data ? strategyOptimizations.length : undefined,
      },
      { value: "portfolios", label: "Portfolios", count: portfolioCount },
      { value: "matrix", label: "Matrix" },
    ],
    [rows.length, optimizationsQuery.data, strategyOptimizations.length, portfolioCount],
  );

  const handleRename = async (nextName: string) => {
    if (!detail) return;
    setSavingRename(true);
    setRenameError("");
    try {
      await renameStrategy(detail.slug, nextName);
      await Promise.all([
        queryClient.invalidateQueries({ queryKey: ["strategy-detail", detail.slug] }),
        queryClient.invalidateQueries({ queryKey: ["strategies"] }),
      ]);
      setRenameOpen(false);
    } catch (error: unknown) {
      setRenameError(describeError(error, "Could not rename strategy"));
    } finally {
      setSavingRename(false);
    }
  };

  if (!name) {
    return (
      <PageBody>
        <ErrorState
          title="Strategy not found"
          error="The strategy route is missing a strategy name."
          action={<ButtonLink variant="outline" size="sm" to="/strategies">Back to strategies</ButtonLink>}
        />
      </PageBody>
    );
  }

  if (detailQuery.isLoading) {
    return (
      <PageBody>
        <Spinner label="Loading strategy…" />
      </PageBody>
    );
  }

  if (detailQuery.error || !detail) {
    return (
      <PageBody>
        <ErrorState
          title="Strategy not found"
          error={describeError(detailQuery.error, "The strategy could not be loaded.")}
          action={<ButtonLink variant="outline" size="sm" to="/strategies">Back to strategies</ButtonLink>}
        />
      </PageBody>
    );
  }

  const sourceUrl = (detail.source_url || detail.tags?.link || detail.link || "").trim();

  return (
    <>
      <PageHeader
        breadcrumb={
          <ButtonLink variant="ghost" size="sm" icon={<ArrowLeft className="h-3.5 w-3.5" />} to="/strategies">
            Strategies
          </ButtonLink>
        }
        title={detail.name}
        description={`${detail.slug} · ${detail.version || "1.0.0"} · ${detail.engine}`}
        actions={
          <>
            {sourceUrl ? (
              <a href={sourceUrl} target="_blank" rel="noreferrer" className={buttonClass("outline", "sm")}>
                <ExternalLink className="h-3.5 w-3.5" />
                Source
              </a>
            ) : null}
            <Button
              variant="outline"
              size="sm"
              icon={<PencilLine className="h-3.5 w-3.5" />}
              onClick={() => setRenameOpen(true)}
            >
              Rename
            </Button>
            <ButtonLink
              variant="primary"
              size="sm"
              icon={<Plus className="h-3.5 w-3.5" />}
              to={`/backtests/new?strategy=${encodeURIComponent(detail.slug)}`}
            >
              New backtest
            </ButtonLink>
          </>
        }
      >
        <div className="flex flex-wrap items-center gap-1.5 pt-1">
          <StrategyLabels strategy={detail} />
          <span className="rounded border border-border px-1.5 py-0.5 font-mono text-[10px] text-muted-foreground" title="Strategy file">
            {detail.file}
          </span>
        </div>
      </PageHeader>

      <PageBody>
        <div className="grid grid-cols-2 gap-3 md:grid-cols-3 xl:grid-cols-6">
          <StatCard label="Backtests" value={rows.length} format="number" />
          <StatCard label="Best Sharpe" value={bestSharpe} format="number" />
          <StatCard label="Best PSR" value={bestPsr} format="number" />
          <StatCard label="Lowest p-value" value={lowestPValue} format="number" />
          <StatCard label="Portfolios" value={detail.portfolios.length} format="number" />
          <StatCard
            label="Optimizations"
            value={optimizationsQuery.data ? strategyOptimizations.length : null}
            format="number"
          />
        </div>

        <StrategyOverview strategy={detail} />

        <Card>
          <div className="flex flex-wrap items-center justify-between gap-2 border-b border-border px-4 py-2.5">
            <Tabs<DetailTab> items={tabItems} value={tab} onChange={setTab} />
            <span className="text-[11px] text-muted-foreground">
              {tab === "backtests"
                ? `${rows.length} run${rows.length === 1 ? "" : "s"}`
                : tab === "optimizations"
                  ? `${strategyOptimizations.length} optimization${strategyOptimizations.length === 1 ? "" : "s"}`
                  : tab === "portfolios"
                    ? `${detail.portfolios.length} portfolio${detail.portfolios.length === 1 ? "" : "s"}`
                    : "Best Sharpe by symbol and timeframe"}
            </span>
          </div>
          <CardBody>
            {tab === "backtests" ? (
              <StrategyBacktestsTable backtests={rows} metricsError={metadataQuery.error} />
            ) : null}
            {tab === "optimizations" ? (
              <StrategyOptimizationsList
                optimizations={strategyOptimizations}
                isLoading={optimizationsQuery.isLoading}
                error={optimizationsQuery.error}
              />
            ) : null}
            {tab === "portfolios" ? <StrategyPortfoliosList portfolios={detail.portfolios} /> : null}
            {tab === "matrix" ? <StrategyMatrix backtests={rows} strategySlug={detail.slug} /> : null}
          </CardBody>
        </Card>

      </PageBody>

      <RenameModal
        open={renameOpen}
        title="Rename Strategy"
        label="Displayed strategy name"
        value={detail.name}
        helperText={renameError || `This updates the display name while keeping the slug ${detail.slug} stable.`}
        saving={savingRename}
        onClose={() => {
          setRenameOpen(false);
          setRenameError("");
        }}
        onSave={handleRename}
      />
    </>
  );
}
