import { Checkbox, Field, Input } from "../../ui";
import {
  describeTuningBounds,
  TUNING_NUMBER_FIELDS,
  type TuningForm,
} from "../../lib/optimizationForm";

interface TuningSectionProps {
  value: TuningForm;
  /** Keyed `tuning.<backend field>`. */
  errors: Record<string, string>;
  onChange: (next: TuningForm) => void;
}

/**
 * Advanced objective and validation knobs, collapsed by default. Each field
 * shows the backend default and its bounds; only values that differ from the
 * default are sent.
 */
export function TuningSection({ value, errors, onChange }: Readonly<TuningSectionProps>) {
  return (
    <details className="rounded-md border border-border bg-background/40 p-4">
      <summary className="cursor-pointer text-xs font-semibold uppercase tracking-widest text-foreground">
        Advanced tuning
      </summary>
      <p className="mt-2 text-xs text-muted-foreground">
        The defaults fit most runs. Only values you change are sent to the backend.
      </p>
      <div className="mt-4 grid gap-3 md:grid-cols-2 xl:grid-cols-3">
        <div className="md:col-span-2 xl:col-span-3">
          <Checkbox
            label="Risk-adjust the objective"
            help="Haircut return-like objectives for few trades and deep drawdowns. Default: on."
            checked={value.risk_adjust_objective}
            onChange={(event) => onChange({ ...value, risk_adjust_objective: event.target.checked })}
          />
        </div>
        {TUNING_NUMBER_FIELDS.map((spec) => (
          <Field
            key={spec.key}
            label={spec.label}
            help={`${spec.help} Default ${spec.fallback}; ${describeTuningBounds(spec)}.`}
            error={errors[`tuning.${spec.key}`]}
          >
            {(id) => (
              <Input
                id={id}
                type="number"
                step={spec.integer ? 1 : "any"}
                value={value.numbers[spec.key]}
                onChange={(event) =>
                  onChange({ ...value, numbers: { ...value.numbers, [spec.key]: event.target.value } })
                }
                className="font-mono tabular-nums"
              />
            )}
          </Field>
        ))}
      </div>
    </details>
  );
}
