import { useEffect, useId, useMemo, useRef, useState } from "react";

import { filterBenchmarkOptions, formatSignedPct, type BenchmarkOption } from "../../lib/benchmarkSelect";
import { cn, Input } from "../../ui";

/**
 * Searchable buy-and-hold benchmark picker ("None" + symbols that have data).
 * Shows the benchmark's return over the chart window next to the trigger.
 */
export function BenchmarkSelect({
  value,
  onChange,
  options,
  returnPct,
  loading = false,
}: Readonly<{
  value: string;
  onChange: (symbol: string) => void;
  options: ReadonlyArray<BenchmarkOption>;
  returnPct: number | null;
  loading?: boolean;
}>) {
  const [open, setOpen] = useState(false);
  const [query, setQuery] = useState("");
  const rootRef = useRef<HTMLDivElement>(null);
  const listId = useId();
  const visible = useMemo(() => filterBenchmarkOptions(options, query), [options, query]);

  useEffect(() => {
    if (!open) return;
    const onDown = (event: MouseEvent) => {
      if (!rootRef.current?.contains(event.target as Node)) setOpen(false);
    };
    const onKey = (event: KeyboardEvent) => {
      if (event.key === "Escape") setOpen(false);
    };
    document.addEventListener("mousedown", onDown);
    document.addEventListener("keydown", onKey);
    return () => {
      document.removeEventListener("mousedown", onDown);
      document.removeEventListener("keydown", onKey);
    };
  }, [open]);

  const pick = (symbol: string) => {
    onChange(symbol);
    setOpen(false);
    setQuery("");
  };

  return (
    <div className="flex items-center gap-2">
      <span className="text-[11px] uppercase tracking-wider text-muted-foreground">Benchmark</span>
      <div ref={rootRef} className="relative">
        <button
          type="button"
          aria-haspopup="listbox"
          aria-expanded={open}
          aria-label="Benchmark buy and hold"
          onClick={() => setOpen((v) => !v)}
          className="flex h-7 min-w-24 items-center justify-between gap-2 rounded-md border border-border bg-input/60 px-2.5 text-xs hover:border-primary/60"
        >
          <span>{value || "None"}</span>
          <span aria-hidden className="text-muted-foreground">▾</span>
        </button>
        {open ? (
          <div className="absolute right-0 z-30 mt-1 w-56 rounded-md border border-border bg-popover p-1.5 shadow-lg">
            <Input
              autoFocus
              value={query}
              onChange={(event) => setQuery(event.target.value)}
              placeholder="Search symbol…"
              aria-label="Search benchmark symbol"
              aria-controls={listId}
              className="h-7 text-xs"
            />
            <ul id={listId} role="listbox" className="mt-1.5 max-h-64 overflow-y-auto text-xs">
              {!query ? (
                <li role="option" aria-selected={!value}>
                  <button
                    type="button"
                    onClick={() => pick("")}
                    className={cn("w-full rounded px-2 py-1 text-left hover:bg-muted", !value && "text-primary")}
                  >
                    None
                  </button>
                </li>
              ) : null}
              {visible.map((option, index) => (
                <li key={option.symbol} role="option" aria-selected={option.symbol === value}>
                  {!query && (index === 0 || visible[index - 1].group !== option.group) ? (
                    <div className="px-2 pb-0.5 pt-1.5 text-[10px] uppercase tracking-wider text-muted-foreground">
                      {option.group === "All" ? "All symbols" : option.group}
                    </div>
                  ) : null}
                  <button
                    type="button"
                    onClick={() => pick(option.symbol)}
                    className={cn(
                      "w-full rounded px-2 py-1 text-left font-mono hover:bg-muted",
                      option.symbol === value && "text-primary",
                    )}
                  >
                    {option.symbol}
                  </button>
                </li>
              ))}
              {visible.length === 0 ? (
                <li className="px-2 py-1.5 text-muted-foreground">No symbol matches “{query}”.</li>
              ) : null}
            </ul>
          </div>
        ) : null}
      </div>
      {value ? (
        <span className="font-mono text-[11px] text-muted-foreground" aria-live="polite">
          {value} B&amp;H {loading ? "…" : formatSignedPct(returnPct)}
        </span>
      ) : null}
    </div>
  );
}
