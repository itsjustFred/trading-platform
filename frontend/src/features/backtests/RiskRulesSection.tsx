import {
  withLossBreakerEnabled,
  type BacktestRulesForm,
  type BrokerVolumeMode,
} from "../../lib/backtestRules";
import { Checkbox, Field, FormSection, Input, Select } from "../../ui";

export function RiskRulesSection({
  rules,
  error,
  onChange,
}: {
  rules: BacktestRulesForm;
  error?: string;
  onChange: (next: BacktestRulesForm) => void;
}) {
  const update = (patch: Partial<BacktestRulesForm>) => onChange({ ...rules, ...patch });
  const volumeDisabled = rules.volumeMode === "";

  return (
    <FormSection
      title="Risk rules (live parity)"
      description="Optional guards the live runner applies, replayed by the same shared rules in a backtest. Leave them off to run without them."
    >
      <div className="flex flex-col gap-3 rounded-md border border-border bg-background/40 p-3">
        <Checkbox
          label="Loss breaker"
          checked={rules.lossBreakerEnabled}
          onChange={(event) => onChange(withLossBreakerEnabled(rules, event.target.checked))}
          help="Blocks NEW entries when equity falls below the daily or peak-equity limit. Open positions keep their stops and targets and stay open unless 'Close all positions on trip' is on. Equity is observed once per bar after that bar's fills."
        />

        <div className="grid gap-3 sm:grid-cols-2">
          <Field
            label="Max daily loss (%)"
            help="Blocks NEW entries until the next UTC day once equity is this far below the day's starting equity. Open positions stay open unless 'Close all positions on trip' is on. Blank = this limit is off; at least one limit is required."
          >
            {(id) => (
              <Input
                id={id}
                type="number"
                inputMode="decimal"
                step="any"
                min="0"
                placeholder={rules.lossBreakerEnabled ? "e.g. 5" : "off"}
                value={rules.dailyLossPct}
                disabled={!rules.lossBreakerEnabled}
                onChange={(event) => update({ dailyLossPct: event.target.value })}
              />
            )}
          </Field>

          <Field
            label="Max overall drawdown (%)"
            help="Blocks NEW entries for the rest of the run once equity is this far below its peak. Open positions stay open unless 'Close all positions on trip' is on. The drawdown latch never resets during a run. Blank = this limit is off."
          >
            {(id) => (
              <Input
                id={id}
                type="number"
                inputMode="decimal"
                step="any"
                min="0"
                placeholder={rules.lossBreakerEnabled ? "e.g. 20" : "off"}
                value={rules.maxDrawdownPct}
                disabled={!rules.lossBreakerEnabled}
                onChange={(event) => update({ maxDrawdownPct: event.target.value })}
              />
            )}
          </Field>
        </div>

        <Checkbox
          label="Close all positions on trip"
          checked={rules.flattenOnTrip}
          disabled={!rules.lossBreakerEnabled}
          onChange={(event) => update({ flattenOnTrip: event.target.checked })}
          help="Prop-firm style: on a new limit breach every open position is closed at that bar's close and resting entry orders are cancelled. Live trading does not do this — there a breach only blocks new entries."
        />
      </div>

      <div className="flex flex-col gap-3 rounded-md border border-border bg-background/40 p-3">
        <div className="grid gap-3 sm:grid-cols-3">
          <Field
            label="Broker minimum volume"
            help="What happens when the computed position size is below the broker's minimum volume. Refuse (live parity) skips the trade; Round up raises it to the minimum (legacy). Off = no rule."
          >
            {(id) => (
              <Select
                id={id}
                value={rules.volumeMode}
                onChange={(event) =>
                  update({ volumeMode: event.target.value as BrokerVolumeMode })
                }
              >
                <option value="">Off</option>
                <option value="refuse">Refuse — skip the trade (live parity)</option>
                <option value="round_up">Round up to the minimum (legacy)</option>
              </Select>
            )}
          </Field>

          <Field
            label="Min volume"
            help="Engine sizing units. Blank resolves from the verified symbol spec (EURUSD, USATECH.IDX, USA500.IDX on lot-sized runs), then the strategy's min_lot parameter; the run fails if neither exists."
          >
            {(id) => (
              <Input
                id={id}
                type="number"
                inputMode="decimal"
                step="any"
                min="0"
                placeholder={volumeDisabled ? "off" : "from strategy / spec"}
                value={rules.minVolume}
                disabled={volumeDisabled}
                onChange={(event) => update({ minVolume: event.target.value })}
              />
            )}
          </Field>

          <Field
            label="Volume step"
            help="Broker volume increment, in the same sizing units. Risk-sized volume is floored onto this grid before the minimum check; blank resolves like Min volume."
          >
            {(id) => (
              <Input
                id={id}
                type="number"
                inputMode="decimal"
                step="any"
                min="0"
                placeholder={volumeDisabled ? "off" : "from strategy / spec"}
                value={rules.volumeStep}
                disabled={volumeDisabled}
                onChange={(event) => update({ volumeStep: event.target.value })}
              />
            )}
          </Field>
        </div>
      </div>

      {error ? (
        <p role="alert" className="text-[11px] text-destructive">
          {error}
        </p>
      ) : null}
    </FormSection>
  );
}
