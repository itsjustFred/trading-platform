import { useState, type ReactNode } from "react";
import { Search, SlidersHorizontal } from "lucide-react";

import { MultiSelectDropdown } from "../../components/MultiSelectDropdown";
import type { BacktestListQuery } from "../../lib/backtestListQuery";
import { Button, Input } from "../../ui";

export interface BacktestFacetOptions {
  strategies: string[];
  symbols: string[];
  timeframes: string[];
}

type FacetKey = "strategies" | "symbols" | "timeframes";

const toOptions = (values: readonly string[]) =>
  values.map((value) => ({ label: value, value }));

/**
 * Toolbar above the list: free-text search, the three facet dropdowns, the
 * collapsible numeric filters and the reset. Every change goes up through
 * `onChange`; the page owns the URL.
 */
export function BacktestFilterBar({
  query,
  options,
  activeCount,
  moreFilters,
  onChange,
  onReset,
}: Readonly<{
  query: BacktestListQuery;
  options: BacktestFacetOptions;
  activeCount: number;
  moreFilters: ReactNode;
  onChange: (patch: Partial<BacktestListQuery>) => void;
  onReset: () => void;
}>) {
  const [moreOpen, setMoreOpen] = useState(false);

  const setFacet = (key: FacetKey, next: string[]) => {
    const patch: Partial<BacktestListQuery> = { page: 1 };
    if (key === "strategies") patch.strategies = next;
    else if (key === "symbols") patch.symbols = next;
    else patch.timeframes = next;
    onChange(patch);
  };

  return (
    <div className="flex flex-col gap-2">
      <div className="flex flex-wrap items-center gap-2">
        <div className="relative w-64 max-w-full">
          <Search className="pointer-events-none absolute left-2.5 top-1/2 h-3.5 w-3.5 -translate-y-1/2 text-muted-foreground" />
          <Input
            type="search"
            aria-label="Search backtests"
            placeholder="Strategy, symbol or id…"
            value={query.search}
            onChange={(event) => onChange({ search: event.target.value, page: 1 })}
            className="pl-8"
          />
        </div>
        <MultiSelectDropdown
          label="Strategy"
          options={toOptions(options.strategies)}
          selected={query.strategies}
          onChange={(next) => setFacet("strategies", next)}
          searchable
          searchPlaceholder="Search strategy…"
          buttonWidth="180px"
        />
        <MultiSelectDropdown
          label="Symbol"
          options={toOptions(options.symbols)}
          selected={query.symbols}
          onChange={(next) => setFacet("symbols", next)}
          searchable
          searchPlaceholder="Search symbol…"
          buttonWidth="150px"
        />
        <MultiSelectDropdown
          label="Timeframe"
          options={toOptions(options.timeframes)}
          selected={query.timeframes}
          onChange={(next) => setFacet("timeframes", next)}
          buttonWidth="140px"
        />
        <Button
          variant="outline"
          aria-expanded={moreOpen}
          onClick={() => setMoreOpen((open) => !open)}
          icon={<SlidersHorizontal className="h-3.5 w-3.5" />}
        >
          More filters
        </Button>
        {activeCount > 0 ? (
          <>
            <span className="text-[11px] uppercase tracking-widest text-muted-foreground">
              {activeCount} active
            </span>
            <Button variant="ghost" onClick={onReset}>
              Reset filters
            </Button>
          </>
        ) : null}
      </div>
      {moreOpen ? moreFilters : null}
    </div>
  );
}
