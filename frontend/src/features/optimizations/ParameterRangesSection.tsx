import type { ChangeEvent } from "react";

import {
  type BoolChoiceMode,
  type NumericParameterDraft,
  type ParameterDraft,
} from "../../lib/optimizationForm";
import { parameterFieldId } from "../../lib/liveChartTime";
import { Checkbox, Input, Select, cn } from "../../ui";
import { CategoricalChoices } from "./CategoricalChoices";

const LABEL = "text-[10px] font-medium uppercase tracking-wider text-muted-foreground";

const BOOL_MODES: ReadonlyArray<{ value: BoolChoiceMode; label: string }> = [
  { value: "true", label: "Always true" },
  { value: "false", label: "Always false" },
  { value: "vary", label: "Vary" },
];

interface ParameterRangesSectionProps {
  parameters: Record<string, ParameterDraft>;
  /** Keyed `parameter.<name>`, as returned by `buildOptimizationRequest`. */
  errors: Record<string, string>;
  onChange: (name: string, next: ParameterDraft) => void;
}

/** One row per base-run parameter; a row only sends a range once it is switched on. */
export function ParameterRangesSection({ parameters, errors, onChange }: Readonly<ParameterRangesSectionProps>) {
  const names = Object.keys(parameters).sort((left, right) => left.localeCompare(right));
  return (
    <div className="flex flex-col">
      {names.map((name) => (
        <ParameterRow
          key={name}
          name={name}
          draft={parameters[name]}
          error={errors[`parameter.${name}`]}
          onChange={(next) => onChange(name, next)}
        />
      ))}
    </div>
  );
}

function formatDefault(value: ParameterDraft["currentValue"]): string {
  if (typeof value === "string") {
    return `"${value}"`;
  }
  return String(value);
}

function ParameterRow({
  name,
  draft,
  error,
  onChange,
}: Readonly<{ name: string; draft: ParameterDraft; error?: string; onChange: (next: ParameterDraft) => void }>) {
  return (
    <div className="grid gap-3 border-b border-border/60 py-3 last:border-0 md:grid-cols-[minmax(0,14rem)_minmax(0,1fr)]">
      <div className="min-w-0">
        <div className="truncate font-mono text-xs text-foreground" title={name}>
          {name}
        </div>
        <div className="text-[11px] text-muted-foreground">
          Default <span className="font-mono tabular-nums">{formatDefault(draft.currentValue)}</span>
        </div>
        {error ? <p className="mt-1 text-[11px] text-destructive">{error}</p> : null}
      </div>
      <div className="min-w-0">
        {draft.kind === "int" || draft.kind === "float" ? (
          <NumericControls name={name} draft={draft} onChange={onChange} />
        ) : null}
        {draft.kind === "bool" ? (
          <BoolControls name={name} mode={draft.mode} onChange={(mode) => onChange({ ...draft, mode })} />
        ) : null}
        {draft.kind === "categorical" ? (
          <CategoricalChoices
            name={name}
            choices={draft.choices}
            currentValue={draft.currentValue}
            onChange={(choices) => onChange({ ...draft, choices })}
          />
        ) : null}
        {draft.kind === "unsupported" ? (
          <p className="text-xs text-muted-foreground">
            Not optimizable: the base run&apos;s value is kept.
          </p>
        ) : null}
      </div>
    </div>
  );
}

function NumericControls({
  name,
  draft,
  onChange,
}: Readonly<{ name: string; draft: NumericParameterDraft; onChange: (next: NumericParameterDraft) => void }>) {
  const fieldId = parameterFieldId(name);
  const setMin = (event: ChangeEvent<HTMLInputElement>) => onChange({ ...draft, min: event.target.value });
  const setMax = (event: ChangeEvent<HTMLInputElement>) => onChange({ ...draft, max: event.target.value });
  const setStep = (event: ChangeEvent<HTMLInputElement>) => onChange({ ...draft, step: event.target.value });

  return (
    <div className="flex flex-wrap items-end gap-3">
      <Checkbox
        label="Optimize"
        checked={draft.enabled}
        onChange={(event) => onChange({ ...draft, enabled: event.target.checked })}
      />
      <div className="flex flex-col gap-1">
        <label htmlFor={`${fieldId}-kind`} className={LABEL}>
          Type
        </label>
        <Select
          id={`${fieldId}-kind`}
          value={draft.kind}
          disabled={!draft.enabled}
          onChange={(event) => onChange({ ...draft, kind: event.target.value === "float" ? "float" : "int" })}
          className="w-24"
        >
          <option value="int">Int</option>
          <option value="float">Float</option>
        </Select>
      </div>
      <div className="flex flex-col gap-1">
        <label htmlFor={`${fieldId}-min`} className={LABEL}>
          Min
        </label>
        <Input
          id={`${fieldId}-min`}
          type="number"
          step="any"
          value={draft.min}
          disabled={!draft.enabled}
          onChange={setMin}
          className="w-28 font-mono tabular-nums"
        />
      </div>
      <div className="flex flex-col gap-1">
        <label htmlFor={`${fieldId}-max`} className={LABEL}>
          Max
        </label>
        <Input
          id={`${fieldId}-max`}
          type="number"
          step="any"
          value={draft.max}
          disabled={!draft.enabled}
          onChange={setMax}
          className="w-28 font-mono tabular-nums"
        />
      </div>
      <div className="flex flex-col gap-1">
        <label htmlFor={`${fieldId}-step`} className={LABEL}>
          Step
        </label>
        <Input
          id={`${fieldId}-step`}
          type="number"
          step="any"
          placeholder="auto"
          value={draft.step}
          disabled={!draft.enabled}
          onChange={setStep}
          className="w-24 font-mono tabular-nums"
        />
      </div>
    </div>
  );
}

function BoolControls({
  name,
  mode,
  onChange,
}: Readonly<{ name: string; mode: BoolChoiceMode; onChange: (mode: BoolChoiceMode) => void }>) {
  return (
    <div role="group" aria-label={`How to vary ${name}`} className="inline-flex rounded-md border border-border p-0.5">
      {BOOL_MODES.map((option) => {
        const active = mode === option.value;
        return (
          <button
            key={option.value}
            type="button"
            aria-pressed={active}
            onClick={() => onChange(option.value)}
            className={cn(
              "h-7 rounded px-3 text-xs transition-colors",
              active ? "bg-primary/15 text-foreground" : "text-muted-foreground hover:bg-accent hover:text-foreground",
            )}
          >
            {option.label}
          </button>
        );
      })}
    </div>
  );
}
