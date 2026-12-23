import type { SignalFeesForm } from "../../lib/signalFees";
import { Input, Select } from "../../ui";

/** Required cost declaration for signal replays; see `lib/signalFees.ts`. */
export function SignalFeesFields({
  value,
  onChange,
}: Readonly<{ value: SignalFeesForm; onChange: (next: SignalFeesForm) => void }>) {
  return (
    <div className="grid gap-2">
      <label className="grid gap-1 text-xs text-muted-foreground">
        Trading costs (required)
        <Select
          aria-label="Trading costs"
          value={value.mode}
          onChange={(event) =>
            onChange({ ...value, mode: event.target.value as SignalFeesForm["mode"] })
          }
        >
          <option value="">Choose…</option>
          <option value="custom">Fee rate and/or flat fee</option>
          <option value="zero">Zero fees (conscious no-cost run)</option>
        </Select>
      </label>
      {value.mode === "custom" ? (
        <div className="grid grid-cols-2 gap-2">
          <label className="grid gap-1 text-xs text-muted-foreground">
            Fee rate (% of notional per side)
            <Input
              aria-label="Fee rate (%)"
              inputMode="decimal"
              placeholder="e.g. 0.01"
              value={value.ratePct}
              onChange={(event) => onChange({ ...value, ratePct: event.target.value })}
            />
          </label>
          <label className="grid gap-1 text-xs text-muted-foreground">
            Flat fee per trade
            <Input
              aria-label="Flat fee per trade"
              inputMode="decimal"
              placeholder="e.g. 1.5"
              value={value.flat}
              onChange={(event) => onChange({ ...value, flat: event.target.value })}
            />
          </label>
        </div>
      ) : null}
    </div>
  );
}
