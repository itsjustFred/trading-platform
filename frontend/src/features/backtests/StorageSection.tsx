import type { BacktestFormState, EquityResolution } from "../../lib/backtestForm";
import { Checkbox, Field, FormSection, Select } from "../../ui";

export function StorageSection({
  form,
  onChange,
}: Readonly<{
  form: BacktestFormState;
  onChange: (patch: Partial<BacktestFormState>) => void;
}>) {
  return (
    <FormSection
      title="Storage"
      description="What the saved backtest keeps. These options do not change the metrics."
    >
      <div className="grid gap-3 sm:grid-cols-2">
        <Field
          label="Equity curve"
          help="Every bar uses far more disk space. Some runs only produce a daily curve and keep that."
        >
          {(id) => (
            <Select
              id={id}
              value={form.equityResolution}
              onChange={(event) =>
                onChange({ equityResolution: event.target.value as EquityResolution })
              }
            >
              <option value="daily">Daily (default)</option>
              <option value="full">Every bar</option>
            </Select>
          )}
        </Field>

        <Checkbox
          label="Save indicators"
          checked={form.keepIndicators}
          onChange={(event) => onChange({ keepIndicators: event.target.checked })}
          help="Stores every indicator series with the backtest, which can take a lot of disk space."
        />
      </div>
    </FormSection>
  );
}
