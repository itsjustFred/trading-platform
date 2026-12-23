import type { ReactNode } from "react";

import {
  DEPLOYMENT_SETTINGS_DEFAULTS,
  advancedJsonOverlaps,
  type DeploymentSettingsErrors,
  type DeploymentSettingsForm,
} from "../../lib/deploymentSettings";
import { Field, FormSection, Input, Select, Textarea } from "../../ui";

/**
 * Structured controls for the deployment `settings` object. Every field is
 * optional: an empty field sends nothing and the backend default applies (shown
 * as the placeholder). Percent inputs are converted to fractions by the builder.
 */
export function RiskSettingsSection({
  form,
  errors,
  onChange,
}: {
  form: DeploymentSettingsForm;
  errors: DeploymentSettingsErrors | undefined;
  onChange: (next: DeploymentSettingsForm) => void;
}) {
  const set = (key: keyof DeploymentSettingsForm) => (value: string) =>
    onChange({ ...form, [key]: value });
  const overlaps = advancedJsonOverlaps(form.advancedJson);

  return (
    <div className="grid gap-3">
      <FormSection
        title="Automatic trading"
        description="Lets the backend run the strategy and send its orders. Without it the deployment is stored as ACTIVE but never trades."
      >
        <div className="grid gap-3 sm:grid-cols-2">
          <BoolField
            label="Automatic trading"
            help="Default: disabled. Enable it to let this deployment trade."
            value={form.autoTradingEnabled}
            error={errors?.autoTradingEnabled}
            onChange={set("autoTradingEnabled")}
          />
          <NumberField
            label="Max open entries per symbol"
            help="Entries this deployment may hold at once on one symbol (1 to 5)."
            placeholder={DEPLOYMENT_SETTINGS_DEFAULTS.maxOpenPerSymbol}
            value={form.maxOpenPerSymbol}
            error={errors?.maxOpenPerSymbol}
            onChange={set("maxOpenPerSymbol")}
          />
        </div>
      </FormSection>

      <FormSection
        title="Position sizing"
        description="Per-trade risk and exposure. Leave a field empty to use the backend default."
      >
        <div className="grid gap-3 sm:grid-cols-3">
          <NumberField
            label="Risk per trade (%)"
            help="Loss allowed on one trade, as a percent of equity."
            placeholder={DEPLOYMENT_SETTINGS_DEFAULTS.maxRiskPerTradePct}
            value={form.maxRiskPerTradePct}
            error={errors?.maxRiskPerTradePct}
            onChange={set("maxRiskPerTradePct")}
          />
          <NumberField
            label="Total open risk (%)"
            help="Combined open risk across all positions, as a percent of equity."
            placeholder={DEPLOYMENT_SETTINGS_DEFAULTS.maxTotalExposurePct}
            value={form.maxTotalExposurePct}
            error={errors?.maxTotalExposurePct}
            onChange={set("maxTotalExposurePct")}
          />
          <NumberField
            label="Max notional per trade (× equity)"
            help="Largest position as a multiple of equity. Capped by the broker's leverage."
            placeholder={DEPLOYMENT_SETTINGS_DEFAULTS.maxNotionalPerTrade}
            value={form.maxNotionalPerTrade}
            error={errors?.maxNotionalPerTrade}
            onChange={set("maxNotionalPerTrade")}
          />
          <NumberField
            label="Max positions (account)"
            help="Open positions across every deployment on this account."
            placeholder={DEPLOYMENT_SETTINGS_DEFAULTS.maxPositions}
            value={form.maxPositions}
            error={errors?.maxPositions}
            onChange={set("maxPositions")}
          />
          <NumberField
            label="Max positions (deployment)"
            help="Open positions this deployment may hold. Clamped to the account cap."
            placeholder={DEPLOYMENT_SETTINGS_DEFAULTS.maxDeploymentPositions}
            value={form.maxDeploymentPositions}
            error={errors?.maxDeploymentPositions}
            onChange={set("maxDeploymentPositions")}
          />
          <NumberField
            label="Stop distance (ATR ×)"
            help="Stop distance when a signal has no stop: ATR × this multiple."
            placeholder={DEPLOYMENT_SETTINGS_DEFAULTS.defaultSlAtrMultiplier}
            value={form.defaultSlAtrMultiplier}
            error={errors?.defaultSlAtrMultiplier}
            onChange={set("defaultSlAtrMultiplier")}
          />
        </div>
      </FormSection>

      <FormSection title="Stops and direction">
        <div className="grid gap-3 sm:grid-cols-2 xl:grid-cols-4">
          <NumberField
            label="Fallback stop (%)"
            help="Stop used when a signal has no stop and no ATR is available: percent of the entry price."
            placeholder={DEPLOYMENT_SETTINGS_DEFAULTS.fallbackStopPct}
            value={form.fallbackStopPct}
            error={errors?.fallbackStopPct}
            onChange={set("fallbackStopPct")}
          />
          <BoolField
            label="Allow fallback stop"
            help="Default: enabled. Disabled refuses signals without a stop."
            value={form.allowFallbackStop}
            error={errors?.allowFallbackStop}
            onChange={set("allowFallbackStop")}
          />
          <BoolField
            label="Reject signals without a stop"
            help="Enabled refuses signals without a stop instead of using a fallback."
            value={form.rejectMissingStop}
            error={errors?.rejectMissingStop}
            onChange={set("rejectMissingStop")}
          />
          <BoolField
            label="Allow short"
            help="Default: disabled."
            value={form.allowShort}
            error={errors?.allowShort}
            onChange={set("allowShort")}
          />
        </div>
      </FormSection>

      <FormSection
        title="Loss breaker"
        description="Blocks NEW entries when the account's equity falls too far. Open positions stay open."
      >
        <div className="grid gap-3 sm:grid-cols-3">
          <BoolField
            label="Loss breaker"
            help="Default: the account or environment setting applies."
            value={form.lossBreakerEnabled}
            error={errors?.lossBreakerEnabled}
            onChange={set("lossBreakerEnabled")}
          />
          <NumberField
            label="Max daily loss (%)"
            help="Blocks NEW entries when equity is this far below the start-of-day equity. Resets at the next UTC day."
            placeholder={DEPLOYMENT_SETTINGS_DEFAULTS.lossBreakerDailyLossPct}
            value={form.lossBreakerDailyLossPct}
            error={errors?.lossBreakerDailyLossPct}
            onChange={set("lossBreakerDailyLossPct")}
          />
          <NumberField
            label="Max drawdown (%)"
            help="Blocks NEW entries when equity is this far below its peak. Stays blocked until an operator resets it."
            placeholder={DEPLOYMENT_SETTINGS_DEFAULTS.lossBreakerMaxDrawdownPct}
            value={form.lossBreakerMaxDrawdownPct}
            error={errors?.lossBreakerMaxDrawdownPct}
            onChange={set("lossBreakerMaxDrawdownPct")}
          />
        </div>
      </FormSection>

      <FormSection title="Entry gate" description="Refuses entries that have drifted from the signal.">
        <div className="grid gap-3 sm:grid-cols-2">
          <NumberField
            label="Max entry deviation (% of stop distance)"
            help="How far the price may move from the signal price, as a share of the stop distance."
            placeholder={DEPLOYMENT_SETTINGS_DEFAULTS.maxEntryDeviationSlPct}
            value={form.maxEntryDeviationSlPct}
            error={errors?.maxEntryDeviationSlPct}
            onChange={set("maxEntryDeviationSlPct")}
          />
          <NumberField
            label="Max quote age (seconds)"
            help="Entries are refused when the quote is older than this."
            placeholder={DEPLOYMENT_SETTINGS_DEFAULTS.maxEntryQuoteAgeSeconds}
            value={form.maxEntryQuoteAgeSeconds}
            error={errors?.maxEntryQuoteAgeSeconds}
            onChange={set("maxEntryQuoteAgeSeconds")}
          />
        </div>
      </FormSection>

      <FormSection
        title="Pre-submit caps"
        description="Hard limits checked just before an order is sent. A breach refuses the order."
      >
        <div className="grid gap-3 sm:grid-cols-2 xl:grid-cols-4">
          <NumberField
            label="Max quantity"
            help="Largest order quantity, in broker units."
            placeholder={DEPLOYMENT_SETTINGS_DEFAULTS.preSubmitMaxQty}
            value={form.preSubmitMaxQty}
            error={errors?.preSubmitMaxQty}
            onChange={set("preSubmitMaxQty")}
          />
          <NumberField
            label="Max notional (% of equity)"
            help="Largest order value as a percent of equity."
            placeholder={DEPLOYMENT_SETTINGS_DEFAULTS.preSubmitMaxNotionalEquityPct}
            value={form.preSubmitMaxNotionalEquityPct}
            error={errors?.preSubmitMaxNotionalEquityPct}
            onChange={set("preSubmitMaxNotionalEquityPct")}
          />
          <NumberField
            label="Max price deviation (%)"
            help="How far an order price may move from the reference price."
            placeholder={DEPLOYMENT_SETTINGS_DEFAULTS.preSubmitMaxPriceDeviationPct}
            value={form.preSubmitMaxPriceDeviationPct}
            error={errors?.preSubmitMaxPriceDeviationPct}
            onChange={set("preSubmitMaxPriceDeviationPct")}
          />
          <NumberField
            label="Max risk multiple"
            help="Largest risk at the stop, as a multiple of the configured per-trade risk."
            placeholder={DEPLOYMENT_SETTINGS_DEFAULTS.preSubmitMaxRiskMultiple}
            value={form.preSubmitMaxRiskMultiple}
            error={errors?.preSubmitMaxRiskMultiple}
            onChange={set("preSubmitMaxRiskMultiple")}
          />
        </div>
      </FormSection>

      <FormSection
        title="Broker reconciliation"
        description="Compares the ledger with the broker's positions. A persistent mismatch halts new entries."
      >
        <div className="grid gap-3 sm:grid-cols-2 xl:grid-cols-4">
          <BoolField
            label="Reconciliation"
            help="Default: enabled."
            value={form.brokerReconciliationEnabled}
            error={errors?.brokerReconciliationEnabled}
            onChange={set("brokerReconciliationEnabled")}
          />
          <NumberField
            label="Interval (seconds)"
            help="Between 30 and 86400."
            placeholder={DEPLOYMENT_SETTINGS_DEFAULTS.brokerReconciliationIntervalSeconds}
            value={form.brokerReconciliationIntervalSeconds}
            error={errors?.brokerReconciliationIntervalSeconds}
            onChange={set("brokerReconciliationIntervalSeconds")}
          />
          <NumberField
            label="Quantity tolerance"
            help="Allowed difference in quantity, 0 to 1 unit."
            placeholder={DEPLOYMENT_SETTINGS_DEFAULTS.brokerReconciliationQtyTolerance}
            value={form.brokerReconciliationQtyTolerance}
            error={errors?.brokerReconciliationQtyTolerance}
            onChange={set("brokerReconciliationQtyTolerance")}
          />
          <NumberField
            label="Mismatches before halt"
            help="Consecutive mismatches that halt new entries (1 to 10)."
            placeholder={DEPLOYMENT_SETTINGS_DEFAULTS.brokerReconciliationConsecutiveMismatches}
            value={form.brokerReconciliationConsecutiveMismatches}
            error={errors?.brokerReconciliationConsecutiveMismatches}
            onChange={set("brokerReconciliationConsecutiveMismatches")}
          />
        </div>
      </FormSection>

      <details className="group rounded-md border border-border bg-background/40 p-4">
        <summary className="cursor-pointer text-xs font-semibold uppercase tracking-widest text-foreground">
          Advanced (JSON)
        </summary>
        <div className="mt-3 grid gap-2">
          <Field
            label="Other settings keys"
            help="Any settings key without a field above, e.g. pre_submit_symbol_caps. A key that also has a field above is ignored here: the field wins."
            error={errors?.advancedJson}
          >
            {(id) => (
              <Textarea
                id={id}
                rows={6}
                spellCheck={false}
                placeholder='{"pre_submit_symbol_caps": {"EURUSD": {"pre_submit_max_qty": 1000}}}'
                value={form.advancedJson}
                onChange={(event) => set("advancedJson")(event.target.value)}
              />
            )}
          </Field>
          {overlaps.length > 0 && (
            <p className="text-[11px] text-warning">
              These JSON keys are also set by fields above; the fields win: {overlaps.join(", ")}.
            </p>
          )}
        </div>
      </details>
    </div>
  );
}

function NumberField({
  label,
  help,
  placeholder,
  value,
  error,
  onChange,
}: {
  label: string;
  help: string;
  placeholder: string;
  value: string;
  error: string | undefined;
  onChange: (value: string) => void;
}) {
  return (
    <Field label={label} help={help} error={error}>
      {(id) => (
        <Input
          id={id}
          type="number"
          inputMode="decimal"
          step="any"
          placeholder={placeholder}
          value={value}
          aria-invalid={error ? true : undefined}
          onChange={(event) => onChange(event.target.value)}
        />
      )}
    </Field>
  );
}

function BoolField({
  label,
  help,
  value,
  error,
  onChange,
}: {
  label: ReactNode;
  help: string;
  value: string;
  error: string | undefined;
  onChange: (value: string) => void;
}) {
  return (
    <Field label={label} help={help} error={error}>
      {(id) => (
        <Select id={id} value={value} onChange={(event) => onChange(event.target.value)}>
          <option value="">Default</option>
          <option value="true">Enabled</option>
          <option value="false">Disabled</option>
        </Select>
      )}
    </Field>
  );
}
