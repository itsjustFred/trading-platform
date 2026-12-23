import { useMemo, useState, type ChangeEvent, type FormEvent } from "react";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { useNavigate, useSearchParams } from "react-router-dom";
import { Loader2 } from "lucide-react";

import { runOptimization } from "../../api/client";
import type { OptimizationTargetMetric } from "../../api/types";
import { useToast } from "../../components/toastContext";
import { describeError } from "../../lib/errorMessage";
import {
  buildOptimizationRequest,
  buildParameterDrafts,
  buildParameterRanges,
  buildTuningFields,
  DEFAULT_SPLIT_FORM,
  defaultTuningForm,
  parseFiniteNumber,
  TARGET_METRIC_OPTIONS,
  targetMetricDirectionHint,
  type ParameterDraft,
  type SplitForm,
  type TuningForm,
} from "../../lib/optimizationForm";
import {
  Button,
  ButtonLink,
  Card,
  CardBody,
  CardHeader,
  ErrorState,
  Field,
  FormSection,
  KeyValueList,
  Notice,
  Select,
  Spinner,
  Input,
} from "../../ui";
import { BaseBacktestPicker } from "./BaseBacktestPicker";
import { useBaseBacktestInfo } from "./baseBacktest";
import { ParameterRangesSection } from "./ParameterRangesSection";
import { SplitSection } from "./SplitSection";
import { TuningSection } from "./TuningSection";

/**
 * The "New optimization" form (`/optimizations/new`). The base run comes from
 * `?base=<id>`, so a link or reload keeps it. Inline errors appear after the
 * first submit attempt and then update as the operator types.
 */
export function NewOptimizationForm() {
  const navigate = useNavigate();
  const queryClient = useQueryClient();
  const { showToast } = useToast();
  const [searchParams, setSearchParams] = useSearchParams();
  const baseId = searchParams.get("base")?.trim() ?? "";
  const infoQuery = useBaseBacktestInfo(baseId);
  const info = infoQuery.data;

  const [targetMetric, setTargetMetric] = useState<OptimizationTargetMetric>("sharpe");
  const [nTrials, setNTrials] = useState("100");
  const [split, setSplit] = useState<SplitForm>(DEFAULT_SPLIT_FORM);
  const [tuning, setTuning] = useState<TuningForm>(defaultTuningForm);
  const [submitted, setSubmitted] = useState(false);
  // Parameter edits are kept for the base they were made on; picking another base starts over.
  const [edits, setEdits] = useState<{ baseId: string; parameters: Record<string, ParameterDraft> } | null>(
    null,
  );

  const baseParameters = useMemo(() => buildParameterDrafts(info?.parameters ?? {}), [info]);
  const parameters = edits && edits.baseId === baseId ? edits.parameters : baseParameters;

  const built = buildOptimizationRequest({
    baseBacktestId: baseId,
    targetMetric,
    nTrials,
    split,
    parameters,
    tuning,
  });
  const errors = built.ok ? {} : built.errors;
  const visibleErrors = submitted ? errors : {};
  const errorCount = Object.keys(errors).length;

  const optimizedCount = Object.keys(buildParameterRanges(parameters).ranges).length;
  const changedTuning = Object.keys(buildTuningFields(tuning).fields).length;

  const startMutation = useMutation({
    mutationFn: runOptimization,
    onSuccess: async () => {
      await queryClient.invalidateQueries({ queryKey: ["optimizations"] });
      showToast("Optimization started", "success");
      navigate("/tasks");
    },
  });

  const setBase = (id: string) => {
    const next = new URLSearchParams(searchParams);
    next.set("base", id);
    setSearchParams(next, { replace: true });
  };

  const updateParameter = (name: string, next: ParameterDraft) => {
    setEdits({ baseId, parameters: { ...parameters, [name]: next } });
  };

  const handleSubmit = (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    setSubmitted(true);
    if (!built.ok) {
      return;
    }
    startMutation.mutate(built.request);
  };

  const handleMetricChange = (event: ChangeEvent<HTMLSelectElement>) => {
    const option = TARGET_METRIC_OPTIONS.find((item) => item.value === event.target.value);
    if (option) {
      setTargetMetric(option.value);
    }
  };

  const submitError = startMutation.isError
    ? describeError(startMutation.error, "Could not start the optimization.")
    : null;

  return (
    <form
      id="new-optimization-form"
      onSubmit={handleSubmit}
      className="grid gap-4 xl:grid-cols-[minmax(0,1fr)_300px]"
    >
      <div className="flex min-w-0 flex-col gap-4">
        {submitted && errorCount > 0 ? (
          <Notice tone="danger">Fix the {errorCount === 1 ? "highlighted field" : `${errorCount} highlighted fields`} before starting.</Notice>
        ) : null}

        <FormSection
          title="1. Base backtest"
          description="The base run supplies the strategy, symbol, timeframe, period and capital."
        >
          <BaseBacktestPicker
            selectedId={baseId}
            onSelect={setBase}
            error={visibleErrors.base_backtest_id}
          />
        </FormSection>

        <FormSection
          title="2. Parameters"
          description="Turn on Optimize for the parameters to sweep. Everything else keeps the base run's value."
        >
          {!baseId ? (
            <p className="text-xs text-muted-foreground">Pick a base backtest to load its parameters.</p>
          ) : infoQuery.isPending ? (
            <Spinner label="Loading the base run's parameters…" />
          ) : infoQuery.isError ? (
            <ErrorState
              title="Could not load the base run"
              error={describeError(infoQuery.error, "Unknown error.")}
            />
          ) : Object.keys(parameters).length === 0 ? (
            <p className="text-xs text-muted-foreground">This run has no strategy parameters to sweep.</p>
          ) : (
            <ParameterRangesSection parameters={parameters} errors={visibleErrors} onChange={updateParameter} />
          )}
          {visibleErrors.parameter_ranges ? (
            <p className="text-[11px] text-destructive">{visibleErrors.parameter_ranges}</p>
          ) : null}
        </FormSection>

        <FormSection title="3. Objective and trials" description="What the sweep maximises, and how many trials it runs.">
          <div className="grid gap-3 md:grid-cols-2">
            <Field
              label="Objective metric"
              help={`${targetMetricDirectionHint(targetMetric)}. Picked on train, then checked out of sample.`}
            >
              {(id) => (
                <Select id={id} value={targetMetric} onChange={handleMetricChange}>
                  {TARGET_METRIC_OPTIONS.map((option) => (
                    <option key={option.value} value={option.value}>
                      {option.label}
                      {option.direction === "lower" ? " (lower is better)" : ""}
                    </option>
                  ))}
                </Select>
              )}
            </Field>
            <Field
              label="Trials"
              help="Optuna (TPE) trials. Each one is a full backtest on the train window."
              error={visibleErrors.n_trials}
            >
              {(id) => (
                <Input
                  id={id}
                  type="number"
                  min={1}
                  step={1}
                  value={nTrials}
                  onChange={(event) => setNTrials(event.target.value)}
                  className="font-mono tabular-nums"
                />
              )}
            </Field>
          </div>
        </FormSection>

        <FormSection
          title="4. Data split"
          description="Train picks the best run. Validation shortlists trials. Test scores the shortlist once."
        >
          <SplitSection value={split} errors={visibleErrors} onChange={setSplit} />
        </FormSection>

        <TuningSection value={tuning} errors={visibleErrors} onChange={setTuning} />

        {submitError ? <Notice tone="danger">{submitError}</Notice> : null}

        <div className="flex justify-end gap-2">
          <ButtonLink to="/optimizations" variant="outline">
            Cancel
          </ButtonLink>
          <Button type="submit" disabled={!info || startMutation.isPending}>
            {startMutation.isPending ? <Loader2 className="h-4 w-4 animate-spin" /> : null}
            Start optimization
          </Button>
        </div>
      </div>

      <aside className="flex flex-col gap-4 xl:sticky xl:top-4 xl:self-start">
        <Card>
          <CardHeader title="Summary" />
          <CardBody>
            <KeyValueList
              items={[
                { label: "Base run", value: info ? (info.strategy_display_name || info.strategy) : "—" },
                { label: "Symbols", value: info?.symbols.join(", ") || "—" },
                { label: "Objective", value: TARGET_METRIC_OPTIONS.find((item) => item.value === targetMetric)?.label },
                { label: "Trials", value: <span className="font-mono tabular-nums">{nTrials || "—"}</span> },
                {
                  label: "Split (train / val / test)",
                  value: (
                    <span className="font-mono tabular-nums">
                      {[split.train, split.validation, split.test].map((text) => parseFiniteNumber(text) ?? "—").join(" / ")}
                    </span>
                  ),
                },
                { label: "Parameters swept", value: <span className="font-mono tabular-nums">{optimizedCount}</span> },
                { label: "Advanced changed", value: <span className="font-mono tabular-nums">{changedTuning}</span> },
              ]}
            />
            <p className="mt-4 text-[11px] leading-snug text-muted-foreground">
              The best run is selected in sample on train. Validation and test are out-of-sample checks. A
              result that holds up there is more trustworthy than a high in-sample score alone.
            </p>
          </CardBody>
        </Card>
      </aside>
    </form>
  );
}
