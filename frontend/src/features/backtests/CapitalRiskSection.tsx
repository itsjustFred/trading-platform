import type { BacktestFormErrorMap, BacktestFormState } from "../../lib/backtestForm";
import { Field, FormSection, Input } from "../../ui";

export function CapitalRiskSection({
  form,
  errors,
  onChange,
  onLeverageChange,
}: {
  form: BacktestFormState;
  errors: BacktestFormErrorMap;
  onChange: (patch: Partial<BacktestFormState>) => void;
  onLeverageChange: (value: string) => void;
}) {
  return (
    <FormSection
      title="Capital & risk"
      description="Account sizing for the run. Risk per trade is required by the backend."
    >
      <div className="grid gap-3 sm:grid-cols-2 xl:grid-cols-4">
        <Field
          label="Starting capital"
          required
          error={errors.capital}
          help="Initial account equity in account currency."
        >
          {(id) => (
            <Input
              id={id}
              type="number"
              inputMode="decimal"
              step="any"
              min="0"
              value={form.capital}
              onChange={(event) => onChange({ capital: event.target.value })}
            />
          )}
        </Field>

        <Field
          label="Risk per trade (%)"
          required
          error={errors.riskPct}
          help="Maximum loss per trade as % of equity. Must be above 0 and below 100; sent to the backend as a fraction (1 % → 0.01)."
        >
          {(id) => (
            <Input
              id={id}
              type="number"
              inputMode="decimal"
              step="0.1"
              min="0.1"
              max="99.9"
              value={form.riskPct}
              onChange={(event) => onChange({ riskPct: event.target.value })}
            />
          )}
        </Field>

        <Field
          label="Max leverage (×)"
          required
          error={errors.maxLeverage}
          help="Defaults from the first symbol's asset class: forex 30×, indices 20×, metals/commodities 10×, stocks/equities 5×, crypto 2×, otherwise 1×. 1 = no leverage; higher values only raise the notional cap."
        >
          {(id) => (
            <Input
              id={id}
              type="number"
              inputMode="decimal"
              step="0.1"
              min="0"
              value={form.maxLeverage}
              onChange={(event) => onLeverageChange(event.target.value)}
            />
          )}
        </Field>

        <Field
          label="Max position (× equity)"
          error={errors.maxPositionPct}
          help="Optional per-position notional ceiling as a multiple of equity (1 = 100 %). Empty = bounded by max leverage."
        >
          {(id) => (
            <Input
              id={id}
              type="number"
              inputMode="decimal"
              step="0.1"
              min="0"
              placeholder="optional"
              value={form.maxPositionPct}
              onChange={(event) => onChange({ maxPositionPct: event.target.value })}
            />
          )}
        </Field>
      </div>
    </FormSection>
  );
}
