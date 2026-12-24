import { Field, Input } from "../../ui";
import { parseFiniteNumber, type SplitForm } from "../../lib/optimizationForm";

interface SplitSectionProps {
  value: SplitForm;
  /** Keyed `split.train`, `split.validation`, `split.test`, `split.total`. */
  errors: Record<string, string>;
  onChange: (next: SplitForm) => void;
}

function segmentWidth(text: string): string {
  const value = parseFiniteNumber(text);
  const clamped = value === null ? 0 : Math.min(100, Math.max(0, value));
  return `${clamped}%`;
}

/** Train / validation / test percentages, with a bar showing the shares. */
export function SplitSection({ value, errors, onChange }: Readonly<SplitSectionProps>) {
  const set = (field: keyof SplitForm) => (text: string) => onChange({ ...value, [field]: text });

  return (
    <div className="flex flex-col gap-3">
      <div className="grid gap-3 md:grid-cols-3">
        <Field
          label="Train %"
          help="In-sample. The sweep picks its best run here. 10 to 95."
          error={errors["split.train"]}
        >
          {(id) => (
            <Input
              id={id}
              type="number"
              step="any"
              value={value.train}
              onChange={(event) => set("train")(event.target.value)}
              className="font-mono tabular-nums"
            />
          )}
        </Field>
        <Field
          label="Validation %"
          help="Out-of-sample check. Used to shortlist trials for the test."
          error={errors["split.validation"]}
        >
          {(id) => (
            <Input
              id={id}
              type="number"
              step="any"
              value={value.validation}
              onChange={(event) => set("validation")(event.target.value)}
              className="font-mono tabular-nums"
            />
          )}
        </Field>
        <Field label="Test %" help="Held out. Scores the shortlisted trials once." error={errors["split.test"]}>
          {(id) => (
            <Input
              id={id}
              type="number"
              step="any"
              value={value.test}
              onChange={(event) => set("test")(event.target.value)}
              className="font-mono tabular-nums"
            />
          )}
        </Field>
      </div>

      <div
        role="img"
        aria-label={`Train ${value.train}%, validation ${value.validation}%, test ${value.test}%`}
        className="flex h-3 w-full overflow-hidden rounded-full border border-border bg-muted/40"
      >
        <div className="h-full bg-primary" style={{ width: segmentWidth(value.train) }} />
        <div className="h-full bg-violet" style={{ width: segmentWidth(value.validation) }} />
        <div className="h-full bg-success" style={{ width: segmentWidth(value.test) }} />
      </div>
      <div className="flex flex-wrap items-center justify-between gap-2 text-[11px] text-muted-foreground">
        <span className="flex gap-3">
          <span className="text-primary">Train</span>
          <span className="text-violet">Validation</span>
          <span className="text-success">Test</span>
        </span>
        {errors["split.total"] ? (
          <span className="text-destructive">{errors["split.total"]}</span>
        ) : (
          <span>The three shares must add up to 100%.</span>
        )}
      </div>
    </div>
  );
}
