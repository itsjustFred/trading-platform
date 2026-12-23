import { Input } from "../../ui";
import type {
  BacktestListBounds,
  BacktestListQuery,
  BacktestRangeKey,
  UserRange,
} from "../../lib/backtestListQuery";

interface RangeSpec {
  key: BacktestRangeKey;
  label: string;
  step: string;
  hint?: string;
}

const RANGE_SPECS: readonly RangeSpec[] = [
  { key: "sharpe", label: "Sharpe", step: "0.01" },
  { key: "totalReturn", label: "Return %", step: "0.1" },
  { key: "cagr", label: "CAGR %", step: "0.1" },
  { key: "maxDrawdown", label: "Max DD %", step: "0.1", hint: "Magnitude; lower is better" },
  { key: "pValue", label: "p-value", step: "0.001", hint: "Lower is better" },
  { key: "psr", label: "PSR", step: "0.001", hint: "Probability, 0 to 1" },
  { key: "winRate", label: "Win rate %", step: "0.1" },
  { key: "tradeCount", label: "Trades", step: "1" },
];

/** A bound as a short placeholder: the data's own edge, rounded for display. */
function formatBound(value: number): string {
  return String(Math.round(value * 1000) / 1000);
}

/**
 * One min or max box. It keeps its own text while typing and commits on blur
 * or Enter, so a half-typed "-" is never written to the URL.
 */
function BoundInput({
  label,
  value,
  placeholder,
  onCommit,
}: Readonly<{
  label: string;
  value: number | undefined;
  placeholder: string;
  onCommit: (next: number | undefined) => void;
}>) {
  const commit = (text: string) => {
    const trimmed = text.trim();
    if (trimmed === "") {
      if (value !== undefined) onCommit(undefined);
      return;
    }
    const parsed = Number(trimmed);
    if (Number.isFinite(parsed) && parsed !== value) onCommit(parsed);
  };
  return (
    <Input
      // Remounting on a committed change resets the box to the stored value.
      key={value === undefined ? "unset" : String(value)}
      type="number"
      step="any"
      inputMode="decimal"
      aria-label={label}
      placeholder={placeholder}
      defaultValue={value ?? ""}
      onBlur={(event) => commit(event.currentTarget.value)}
      onKeyDown={(event) => {
        if (event.key === "Enter") commit(event.currentTarget.value);
      }}
    />
  );
}

/**
 * Min and max boxes for each numeric metric. Empty boxes use the data's own
 * bound, so nothing is hidden until a box is set.
 */
export function BacktestRangeFilters({
  ranges,
  bounds,
  onRangeChange,
}: Readonly<{
  ranges: BacktestListQuery["ranges"];
  bounds: BacktestListBounds;
  onRangeChange: (key: BacktestRangeKey, range: UserRange) => void;
}>) {
  return (
    <div className="flex flex-col gap-3 rounded-md border border-border bg-background/40 p-3">
      <div className="grid gap-3 sm:grid-cols-2 xl:grid-cols-4">
        {RANGE_SPECS.map((spec) => {
          const current = ranges[spec.key];
          const span = bounds[spec.key];
          return (
            <div key={spec.key} className="flex min-w-0 flex-col gap-1">
              <span className="text-[11px] font-medium uppercase tracking-wider text-muted-foreground">
                {spec.label}
              </span>
              <div className="grid grid-cols-2 gap-2">
                <BoundInput
                  label={`${spec.label} minimum`}
                  value={current?.min}
                  placeholder={formatBound(span.min)}
                  onCommit={(min) =>
                    onRangeChange(spec.key, { min, max: current?.max })
                  }
                />
                <BoundInput
                  label={`${spec.label} maximum`}
                  value={current?.max}
                  placeholder={formatBound(span.max)}
                  onCommit={(max) =>
                    onRangeChange(spec.key, { min: current?.min, max })
                  }
                />
              </div>
              {spec.hint ? (
                <span className="text-[11px] text-muted-foreground">{spec.hint}</span>
              ) : null}
            </div>
          );
        })}
      </div>
      <p className="text-[11px] leading-snug text-muted-foreground">
        Empty boxes use the data&apos;s own range. Once a range is narrowed, rows
        with no measured value for that metric are hidden.
      </p>
    </div>
  );
}
