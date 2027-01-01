import { useMemo, useState, type FormEvent } from "react";
import { useQuery } from "@tanstack/react-query";
import { Link, useNavigate, useSearchParams } from "react-router-dom";
import { ArrowLeft, Loader2, Play } from "lucide-react";

import { getBacktestInfo, runBacktest } from "../api/client";
import { useStrategies, useStrategyDetail } from "../api/queries";
import { useToast } from "../components/toastContext";
import {
  buildBacktestPayload,
  categoryForSymbol,
  createDefaultForm,
  defaultLeverageForCategory,
  defaultModelingResolution,
  formatBacktestSummary,
  hasStrategyFeeDefaults,
  initialParameterInputs,
  isCostParameterKey,
  parseSymbolList,
  toDateInput,
  type BacktestFormErrorMap,
  type BacktestFormState,
  type ParameterInput,
} from "../lib/backtestForm";
import { describeRequestError } from "../lib/errorMessage";
import { Button, ButtonLink, ErrorState, Notice, PageBody, PageHeader } from "../ui";
import { CapitalRiskSection } from "../features/backtests/CapitalRiskSection";
import { ExecutionModelSection } from "../features/backtests/ExecutionModelSection";
import {
  overlayParameterPrefill,
  prefillFromBacktest,
  type BacktestPrefill,
} from "../features/backtests/prefillFromBacktest";
import { RiskRulesSection } from "../features/backtests/RiskRulesSection";
import { StrategyMarketSection } from "../features/backtests/StrategyMarketSection";
import { StorageSection } from "../features/backtests/StorageSection";
import { StrategyParametersSection } from "../features/backtests/StrategyParametersSection";
import { useBacktestData } from "../features/backtests/useBacktestData";
import {
  parseNewBacktestLink,
  resolveStrategyKey,
  type NewBacktestLink,
} from "../lib/newBacktestLink";

const FORM_ID = "new-backtest-form";
const EMPTY_NEW_BACKTEST_LINK: NewBacktestLink = { strategy: "", symbols: "", timeframe: "" };

function PageBreadcrumb() {
  return (
    <Link to="/backtests" className="inline-flex items-center gap-1 hover:text-foreground">
      <ArrowLeft className="h-3 w-3" />
      Backtests
    </Link>
  );
}

/** Page shell for `/backtests/new`; resolves `?from=` before mounting the form. */
export function NewBacktestPage() {
  const [searchParams] = useSearchParams();
  const fromId = searchParams.get("from")?.trim() ?? "";
  if (fromId) return <PrefillLoader fromId={fromId} />;
  const link = parseNewBacktestLink(searchParams);
  if (link.strategy) return <StrategyLinkLoader link={link} />;
  return <BacktestForm initialLink={link} />;
}

/**
 * A link names its strategy by slug; the form keys strategies by file. Wait for
 * the list so the slug resolves before the form's state is created.
 */
function StrategyLinkLoader({ link }: { link: NewBacktestLink }) {
  const strategiesQuery = useStrategies();
  if (strategiesQuery.isPending) {
    return <LoadingForm message="Loading strategies…" />;
  }
  const strategy = resolveStrategyKey(link.strategy, strategiesQuery.data ?? []);
  return <BacktestForm initialLink={{ ...link, strategy }} />;
}

function LoadingForm({ message }: { message: string }) {
  return (
    <div className="flex min-h-full flex-col">
      <PageHeader
        title="New backtest"
        description="Run a strategy on the pinned OHLCV store with explicit costs and optional live-parity risk rules."
        breadcrumb={<PageBreadcrumb />}
      />
      <PageBody>
        <Notice tone="info">{message}</Notice>
      </PageBody>
    </div>
  );
}

function PrefillLoader({ fromId }: { fromId: string }) {
  const strategiesQuery = useStrategies();
  const infoQuery = useQuery({
    queryKey: ["backtest-info", fromId],
    queryFn: () => getBacktestInfo(fromId),
    enabled: Boolean(fromId),
    staleTime: 60_000,
    retry: false,
  });

  if (infoQuery.isPending || strategiesQuery.isPending) {
    return <LoadingForm message={`Loading backtest ${fromId} settings…`} />;
  }

  if (infoQuery.isError) {
    const message = describeRequestError(infoQuery.error, "Could not load backtest");
    return (
      <BacktestForm
        key={fromId}
        prefillError={`Could not prefill from backtest ${fromId}: ${message}. Fill the form manually.`}
      />
    );
  }

  const info = infoQuery.data;
  const prefill = prefillFromBacktest(info, strategiesQuery.data ?? []);
  return (
    <BacktestForm
      key={fromId}
      prefill={prefill}
      prefillLabel={info.title || info.id}
    />
  );
}

function createInitialForm(
  link: NewBacktestLink,
  prefill?: BacktestPrefill,
): BacktestFormState {
  if (prefill) {
    const base = createDefaultForm();
    return { ...base, ...prefill.patch, parameters: base.parameters };
  }
  // The timeframe seeds the defaults (modeling resolution follows it), so it is
  // passed in before the rest of the form is derived from it.
  const base = createDefaultForm(link.timeframe ? { timeframe: link.timeframe } : {});
  return {
    ...base,
    strategy: link.strategy,
    symbols: link.symbols,
  };
}

function BacktestForm({
  initialLink = EMPTY_NEW_BACKTEST_LINK,
  prefill,
  prefillLabel,
  prefillError,
}: {
  initialLink?: NewBacktestLink;
  prefill?: BacktestPrefill;
  prefillLabel?: string;
  prefillError?: string;
}) {
  const navigate = useNavigate();
  const { showToast } = useToast();
  const strategiesQuery = useStrategies();
  const strategies = useMemo(() => strategiesQuery.data ?? [], [strategiesQuery.data]);

  const [form, setForm] = useState<BacktestFormState>(() =>
    createInitialForm(initialLink, prefill),
  );
  const [errors, setErrors] = useState<BacktestFormErrorMap>({});
  const [submitError, setSubmitError] = useState<string | null>(null);
  const [running, setRunning] = useState(false);

  // Auto defaults are derived until the operator explicitly edits that field,
  // so a loaded data catalog, a new symbol or a new timeframe updates them
  // without effects writing state back during render.
  const [leverageEdited, setLeverageEdited] = useState(
    Boolean(prefill?.leveragePrefilled),
  );
  const [modelingEdited, setModelingEdited] = useState(
    Boolean(prefill?.modelingPrefilled),
  );
  const [endEdited, setEndEdited] = useState(Boolean(prefill?.patch.end));
  const [editedParameters, setEditedParameters] = useState<Record<
    string,
    ParameterInput
  > | null>(null);
  const [overridesActive, setOverridesActive] = useState(
    Boolean(prefill && Object.keys(prefill.parameterOverrides).length > 0),
  );

  const symbols = useMemo(() => parseSymbolList(form.symbols), [form.symbols]);
  const data = useBacktestData(
    symbols,
    form.timeframe,
    form.start,
    endEdited ? form.end : "",
  );

  const activeMeta = useMemo(
    () =>
      strategies.find(
        (strategy) =>
          (strategy.file || strategy.slug) === form.strategy ||
          strategy.slug === form.strategy ||
          strategy.name === form.strategy,
      ),
    [strategies, form.strategy],
  );
  const strategyDetailKey = activeMeta?.slug || form.strategy;
  const strategyDetailQuery = useStrategyDetail(strategyDetailKey, {
    enabled: Boolean(strategyDetailKey),
  });
  // The list and detail endpoints use the same parameter source, so defaults
  // can be shown immediately while detail loads.
  const strategyParameters =
    strategyDetailQuery.data?.parameters ?? activeMeta?.parameters;
  const strategyFeeDefaults = hasStrategyFeeDefaults(strategyParameters);

  const autoLeverage = defaultLeverageForCategory(
    categoryForSymbol(data.categories, symbols[0] ?? ""),
  );
  const effectiveLeverage = leverageEdited ? form.maxLeverage : autoLeverage;

  const effectiveEnd = endEdited
    ? form.end
    : toDateInput(data.coverage?.timeframeEnd ?? "");

  const autoModeling = defaultModelingResolution(
    form.timeframe,
    data.coverage?.timeframes,
  );
  const effectiveModeling = modelingEdited
    ? form.modelingResolution
    : autoModeling || form.modelingResolution;

  const defaultParameterInputs = initialParameterInputs(strategyParameters);
  const prefilledParameterInputs =
    overridesActive && prefill
      ? overlayParameterPrefill(defaultParameterInputs, prefill.parameterOverrides)
      : defaultParameterInputs;
  const effectiveParameters = editedParameters ?? prefilledParameterInputs;
  // Cost parameters are managed by the Execution model section above. They
  // stay in the effective values (so "Strategy default" / an unspecified
  // slippage keeps the strategy's own costs) but are not duplicated as inputs.
  const visibleParameters = Object.fromEntries(
    Object.entries(effectiveParameters).filter(([key]) => !isCostParameterKey(key)),
  );

  const effectiveStrategy = activeMeta
    ? activeMeta.file || activeMeta.slug
    : form.strategy;

  const effectiveForm: BacktestFormState = {
    ...form,
    strategy: effectiveStrategy,
    end: effectiveEnd,
    maxLeverage: effectiveLeverage,
    modelingResolution: effectiveModeling,
    parameters: effectiveParameters,
  };

  const applyPatch = (patch: Partial<BacktestFormState>) => {
    setForm((previous) => ({ ...previous, ...patch }));
    setSubmitError(null);
    setErrors((previous) => {
      const next = { ...previous };
      let changed = false;
      for (const key of Object.keys(patch) as Array<keyof BacktestFormErrorMap>) {
        if (key in next) {
          delete next[key];
          changed = true;
        }
      }
      if ("feesMode" in patch) {
        for (const key of ["fees", "feeRatePct", "feeFlat"] as const) {
          if (next[key]) {
            delete next[key];
            changed = true;
          }
        }
      }
      if ("slippage" in patch && next.slippageBps) {
        delete next.slippageBps;
        changed = true;
      }
      return changed ? next : previous;
    });
  };

  const handleFormChange = (patch: Partial<BacktestFormState>) => {
    if ("symbols" in patch || "timeframe" in patch) {
      // Defaults that depend on the market data derivation: a new symbol or
      // timeframe re-derives them unless the operator had edited the setting.
      // (Leverage is keyed to the asset class and stays editable; modeling
      // resolution resets to the default for the new timeframe/symbol.)
      setModelingEdited(false);
    }
    applyPatch(patch);
  };

  const handleStrategyChange = (value: string) => {
    setEditedParameters(null);
    setOverridesActive(false);
    applyPatch({ strategy: value, parameters: {} });
  };

  const handleEndChange = (value: string) => {
    setEndEdited(true);
    applyPatch({ end: value });
  };

  const handleLeverageChange = (value: string) => {
    setLeverageEdited(true);
    applyPatch({ maxLeverage: value });
  };

  const handleModelingResolutionChange = (value: string) => {
    setModelingEdited(true);
    applyPatch({ modelingResolution: value });
  };

  const handleParameterChange = (key: string, next: ParameterInput) => {
    setEditedParameters((previous) => ({
      ...(previous ?? prefilledParameterInputs),
      [key]: next,
    }));
    applyPatch({ parameters: { ...effectiveParameters, [key]: next } });
  };

  const handleResetParameters = () => {
    setEditedParameters(null);
    setOverridesActive(false);
    setErrors((previous) => {
      if (!previous.parameters) return previous;
      const next = { ...previous };
      delete next.parameters;
      return next;
    });
    setSubmitError(null);
  };

  const handleSubmit = async (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    if (running) return;
    const result = buildBacktestPayload(effectiveForm, {
      strategyFeeDefaults,
    });
    if (!result.ok) {
      setErrors(result.errors);
      setSubmitError(null);
      return;
    }
    setErrors({});
    setSubmitError(null);
    setRunning(true);
    try {
      const res = await runBacktest(result.payload);
      const taskId = res.task_id || res.job_id;
      showToast(
        taskId
          ? `Backtest started (task ${taskId}). Track it in Task Manager.`
          : "Backtest started.",
        "success",
      );
      setRunning(false);
      navigate("/tasks");
    } catch (err: unknown) {
      setRunning(false);
      setSubmitError(describeRequestError(err, "Failed to start backtest"));
    }
  };

  return (
    <div className="flex min-h-full flex-col">
      <PageHeader
        title="New backtest"
        description="Run a strategy on the pinned OHLCV store with explicit costs and optional live-parity risk rules."
        breadcrumb={<PageBreadcrumb />}
      />

      <form id={FORM_ID} onSubmit={handleSubmit} noValidate className="flex flex-1 flex-col">
        <PageBody className="pb-6">
          {prefillError ? <Notice tone="warning">{prefillError}</Notice> : null}
          {prefillLabel ? (
            <Notice tone="info">Prefilled from backtest {prefillLabel}</Notice>
          ) : null}
          {prefill?.rulesRebuilt ? (
            <Notice tone="warning">
              The old run predates per-run rule records, so its risk rules were rebuilt from the
              values it resolved per symbol. Check the risk rules below against what you
              originally configured.
            </Notice>
          ) : null}
          {prefill?.rulesUnrecoverable ? (
            <Notice tone="warning">
              The old run used risk rules, but its rules could not be rebuilt (it predates
              per-run rule records and covered several symbols). Set the risk rules below
              before running.
            </Notice>
          ) : null}
          {strategiesQuery.isError ? (
            <ErrorState
              title="Could not load strategies"
              error={describeRequestError(strategiesQuery.error, "Failed to load strategies")}
              action={
                <Button variant="outline" onClick={() => void strategiesQuery.refetch()}>
                  Retry
                </Button>
              }
            />
          ) : null}

          <div className="mx-auto flex w-full max-w-5xl flex-col gap-4">
            <StrategyMarketSection
              form={effectiveForm}
              errors={errors}
              onChange={handleFormChange}
              onEndChange={handleEndChange}
              onStrategyChange={handleStrategyChange}
              strategies={strategies}
              strategiesLoading={strategiesQuery.isLoading}
              strategyHelp={
                strategyDetailQuery.isFetching
                  ? "Loading strategy defaults…"
                  : "The strategy file and its default parameters. Search by name, slug or tag."
              }
              data={data}
            />

            <CapitalRiskSection
              form={effectiveForm}
              errors={errors}
              onChange={applyPatch}
              onLeverageChange={handleLeverageChange}
            />

            <ExecutionModelSection
              form={effectiveForm}
              errors={errors}
              onChange={applyPatch}
              onModelingResolutionChange={handleModelingResolutionChange}
              strategyFeeDefaults={strategyFeeDefaults}
            />

            <StrategyParametersSection
              parameters={visibleParameters}
              errors={errors.parameters}
              strategySelected={Boolean(effectiveStrategy)}
              onChange={handleParameterChange}
              onReset={handleResetParameters}
            />

            <RiskRulesSection
              rules={form.rules}
              error={errors.rules}
              onChange={(rules) => applyPatch({ rules })}
            />

            <StorageSection form={effectiveForm} onChange={applyPatch} />

            {submitError ? (
              <ErrorState title="Could not start backtest" error={submitError} />
            ) : null}
          </div>
        </PageBody>

        <div className="sticky bottom-0 z-20 mt-auto border-t border-border bg-card/95 px-6 py-3 backdrop-blur">
          <div className="mx-auto flex w-full max-w-5xl flex-wrap items-center justify-between gap-3">
            <div className="flex min-w-0 flex-col gap-0.5">
              <span className="text-[10px] font-semibold uppercase tracking-widest text-muted-foreground">
                Run summary
              </span>
              <span className="truncate text-sm font-medium tabular-nums">
                {formatBacktestSummary(effectiveForm)}
              </span>
            </div>
            <div className="flex flex-wrap items-center gap-2">
              <ButtonLink to="/backtests" variant="ghost">
                Cancel
              </ButtonLink>
              <Button
                type="submit"
                form={FORM_ID}
                size="md"
                disabled={running}
                icon={
                  running ? (
                    <Loader2 className="h-4 w-4 animate-spin" />
                  ) : (
                    <Play className="h-4 w-4" />
                  )
                }
              >
                {running ? "Starting backtest…" : "Run backtest"}
              </Button>
            </div>
          </div>
        </div>
      </form>
    </div>
  );
}
