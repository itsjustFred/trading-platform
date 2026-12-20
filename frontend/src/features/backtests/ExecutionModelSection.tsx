import {
  modelingTimeframes,
  TIMEFRAME_LABELS,
  type BacktestFormErrorMap,
  type BacktestFormState,
  type FeesMode,
  type SlippageChoice,
} from "../../lib/backtestForm";
import { Field, FormSection, Input, Select } from "../../ui";

const FEE_OPTIONS: Array<{ value: FeesMode; label: string; help: string }> = [
  {
    value: "zero",
    label: "No fees (`fees: \"zero\"`)",
    help: "Declares zero trading costs for gross, cost-free runs.",
  },
  {
    value: "custom",
    label: "Custom (rate % per side and/or flat per trade)",
    help: "Declare a fee rate % per side and/or a flat amount per closed trade.",
  },
  {
    value: "strategy",
    label: "Strategy default (omit `fees`)",
    help: "The strategy's own default parameters already declare the fee; no explicit fees field is sent.",
  },
];

const SLIPPAGE_OPTIONS: Array<{ value: SlippageChoice; label: string }> = [
  { value: "", label: "Unspecified (engine default per asset class)" },
  { value: "none", label: "None — no slippage" },
  { value: "spread", label: "Spread — bar bid/ask, bps fallback" },
  { value: "bps", label: "Fixed basis points" },
  { value: "auto", label: "Auto — per asset class" },
];

export function ExecutionModelSection({
  form,
  errors,
  onChange,
  onModelingResolutionChange,
  strategyFeeDefaults,
}: {
  form: BacktestFormState;
  errors: BacktestFormErrorMap;
  onChange: (patch: Partial<BacktestFormState>) => void;
  onModelingResolutionChange: (value: string) => void;
  strategyFeeDefaults: boolean;
}) {
  const modelingOptions = [...modelingTimeframes(form.timeframe)].reverse();
  const feeOptions = FEE_OPTIONS.filter(
    (option) => option.value !== "strategy" || strategyFeeDefaults,
  );
  // If the strategy lost its fee defaults (user picked another strategy), the
  // radio group shows nothing selected; validation asks for a cost declaration.
  const selectedFeeMode = feeOptions.some((option) => option.value === form.feesMode)
    ? form.feesMode
    : "";

  return (
    <FormSection
      title="Execution model"
      description="How fills, intrabar stops and trading costs are modelled."
    >
      <Field
        label="Modeling resolution"
        error={errors.modelingResolution}
        help="Timeframe used for stop-loss / take-profit precision inside each bar (MT5-style modelling). Defaults to 1m when the symbol has 1m data, otherwise the finest timeframe available."
      >
        {(id) => (
          <Select
            id={id}
            value={form.modelingResolution}
            onChange={(event) => onModelingResolutionChange(event.target.value)}
            disabled={modelingOptions.length === 0}
          >
            {modelingOptions.length === 0 ? (
              <option value="">No finer resolution available</option>
            ) : (
              modelingOptions.map((timeframe) => (
                <option key={timeframe} value={timeframe}>
                  {TIMEFRAME_LABELS[timeframe] ?? timeframe}
                  {timeframe === form.timeframe ? " (no intrabar)" : ""}
                </option>
              ))
            )}
          </Select>
        )}
      </Field>

      <div className="flex flex-col gap-2">
        <Field
          label="Fees"
          required
          error={
            errors.fees ??
            (selectedFeeMode === "" ? "Declare the trading costs" : undefined)
          }
          help="The backend refuses runs without a cost declaration. Choose No fees, Custom, or the strategy default when the strategy already declares its fee."
        >
          {(id) => (
            <div id={id} role="radiogroup" aria-label="Fees" className="flex flex-col gap-2">
              {feeOptions.map((option) => (
                <label
                  key={option.value}
                  className="flex cursor-pointer items-start gap-2 text-sm"
                >
                  <input
                    type="radio"
                    name="backtest-fees-mode"
                    value={option.value}
                    checked={selectedFeeMode === option.value}
                    onChange={() => onChange({ feesMode: option.value })}
                    className="mt-0.5 h-4 w-4 cursor-pointer accent-[var(--color-primary)]"
                  />
                  <span className="flex flex-col">
                    <span>{option.label}</span>
                    <span className="text-[11px] leading-snug text-muted-foreground">
                      {option.help}
                    </span>
                  </span>
                </label>
              ))}
            </div>
          )}
        </Field>

        {selectedFeeMode === "custom" ? (
          <div className="grid gap-3 sm:grid-cols-2">
            <Field
              label="Fee rate (% per side)"
              error={errors.feeRatePct}
              help="Percent of notional charged on each side of the trade; sent as a fraction (0.05 % → 0.0005). Leave blank if only a flat fee applies."
            >
              {(id) => (
                <Input
                  id={id}
                  type="number"
                  inputMode="decimal"
                  step="any"
                  min="0"
                  placeholder="e.g. 0.05"
                  value={form.feeRatePct}
                  onChange={(event) => onChange({ feeRatePct: event.target.value })}
                />
              )}
            </Field>
            <Field
              label="Flat fee per trade"
              error={errors.feeFlat}
              help="Fixed amount in account currency charged per closed trade. Leave blank if only a rate applies."
            >
              {(id) => (
                <Input
                  id={id}
                  type="number"
                  inputMode="decimal"
                  step="any"
                  min="0"
                  placeholder="e.g. 1.00"
                  value={form.feeFlat}
                  onChange={(event) => onChange({ feeFlat: event.target.value })}
                />
              )}
            </Field>
          </div>
        ) : null}
      </div>

      <div className="grid gap-3 sm:grid-cols-2">
        <Field
          label="Slippage"
          error={errors.slippage}
          help="Optional. Unspecified uses the engine's per-asset-class default. A declared cost that also appears in the strategy parameters is refused with a 422."
        >
          {(id) => (
            <Select
              id={id}
              value={form.slippage}
              onChange={(event) => onChange({ slippage: event.target.value as SlippageChoice })}
            >
              {SLIPPAGE_OPTIONS.map((option) => (
                <option key={option.value} value={option.value}>
                  {option.label}
                </option>
              ))}
            </Select>
          )}
        </Field>

        {form.slippage === "bps" ? (
          <Field
            label="Slippage (bps)"
            required
            error={errors.slippageBps}
            help="Basis points applied per fill side. Required when slippage is fixed basis points."
          >
            {(id) => (
              <Input
                id={id}
                type="number"
                inputMode="decimal"
                step="any"
                min="0"
                value={form.slippageBps}
                onChange={(event) => onChange({ slippageBps: event.target.value })}
              />
            )}
          </Field>
        ) : null}
      </div>
    </FormSection>
  );
}
