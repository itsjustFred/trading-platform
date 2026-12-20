import type { ParameterInput } from "../../lib/backtestForm";
import { Button, Checkbox, Field, FormSection, Input } from "../../ui";

export function StrategyParametersSection({
  parameters,
  errors,
  strategySelected,
  onChange,
  onReset,
}: {
  parameters: Record<string, ParameterInput>;
  errors?: Record<string, string>;
  strategySelected: boolean;
  onChange: (key: string, next: ParameterInput) => void;
  onReset: () => void;
}) {
  const entries = Object.entries(parameters);

  return (
    <FormSection
      title="Strategy parameters"
      description="Prefilled from the strategy's defaults. Invalid numbers are refused before the run is started. Cost parameters (fees, fee_rate, slippage…) are managed in Execution model above: choosing a cost there replaces them, while Strategy default / unspecified slippage keeps the strategy's own."
      actions={
        entries.length > 0 ? (
          <Button variant="outline" size="sm" onClick={onReset}>
            Reset to defaults
          </Button>
        ) : undefined
      }
    >
      {entries.length === 0 ? (
        <p className="text-xs text-muted-foreground">
          {strategySelected
            ? "This strategy declares no parameters."
            : "Select a strategy to load its parameters."}
        </p>
      ) : (
        <div className="grid gap-3 md:grid-cols-2 xl:grid-cols-3">
          {entries.map(([key, input]) => {
            const error = errors?.[key];
            if (input.kind === "boolean") {
              return (
                <div key={key} className="flex items-start pt-5">
                  <Checkbox
                    label={key}
                    checked={Boolean(input.value)}
                    onChange={(event) => onChange(key, { kind: "boolean", value: event.target.checked })}
                  />
                </div>
              );
            }
            if (input.kind === "number") {
              return (
                <Field key={key} label={key} error={error}>
                  {(id) => (
                    <Input
                      id={id}
                      type="number"
                      inputMode="decimal"
                      step="any"
                      value={String(input.value)}
                      onChange={(event) => onChange(key, { kind: "number", value: event.target.value })}
                    />
                  )}
                </Field>
              );
            }
            if (input.kind === "null") {
              return (
                <Field
                  key={key}
                  label={key}
                  error={error}
                  help="Not set by default; leave blank to omit."
                >
                  {(id) => (
                    <Input
                      id={id}
                      type="text"
                      value={String(input.value)}
                      onChange={(event) => onChange(key, { kind: "null", value: event.target.value })}
                    />
                  )}
                </Field>
              );
            }
            return (
              <Field key={key} label={key} error={error}>
                {(id) => (
                  <Input
                    id={id}
                    type="text"
                    value={String(input.value)}
                    onChange={(event) => onChange(key, { kind: "string", value: event.target.value })}
                  />
                )}
              </Field>
            );
          })}
        </div>
      )}
    </FormSection>
  );
}
