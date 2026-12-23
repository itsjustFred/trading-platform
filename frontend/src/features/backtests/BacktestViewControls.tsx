import {
  ArrowDownWideNarrow,
  ArrowUpNarrowWide,
  LayoutGrid,
  Table2,
  type LucideIcon,
} from "lucide-react";

import {
  defaultSortOrder,
  type BacktestListQuery,
  type BacktestSortKey,
  type BacktestView,
} from "../../lib/backtestListQuery";
import { Button, cn, Select } from "../../ui";

const SORT_LABELS: Record<BacktestSortKey, string> = {
  created_at: "Created",
  strategy_name: "Strategy",
  total_return: "Return %",
  sharpe_ratio: "Sharpe",
  psr: "PSR",
  p_value: "p-value",
  cagr: "CAGR %",
  max_drawdown: "Max DD %",
  win_rate: "Win rate %",
  trade_count: "Trades",
};

const SORT_OPTIONS = Object.entries(SORT_LABELS) as Array<[BacktestSortKey, string]>;

const VIEWS: ReadonlyArray<{ value: BacktestView; label: string; icon: LucideIcon }> = [
  { value: "table", label: "Table", icon: Table2 },
  { value: "cards", label: "Cards", icon: LayoutGrid },
];

/** Sort key, direction and the Table / Cards switch. Both live in the URL. */
export function BacktestViewControls({
  query,
  onChange,
}: Readonly<{
  query: BacktestListQuery;
  onChange: (patch: Partial<BacktestListQuery>) => void;
}>) {
  const ascending = query.order === "asc";
  return (
    <div className="flex flex-wrap items-center gap-2">
      <Select
        aria-label="Sort by"
        className="w-40"
        value={query.sort}
        onChange={(event) => {
          const sort = event.target.value as BacktestSortKey;
          onChange({ sort, order: defaultSortOrder(sort), page: 1 });
        }}
      >
        {SORT_OPTIONS.map(([value, label]) => (
          <option key={value} value={value}>
            {label}
          </option>
        ))}
      </Select>
      <Button
        variant="outline"
        aria-label={ascending ? "Sort ascending" : "Sort descending"}
        onClick={() => onChange({ order: ascending ? "desc" : "asc", page: 1 })}
        icon={
          ascending ? (
            <ArrowUpNarrowWide className="h-3.5 w-3.5" />
          ) : (
            <ArrowDownWideNarrow className="h-3.5 w-3.5" />
          )
        }
      >
        {ascending ? "Asc" : "Desc"}
      </Button>
      <div role="group" aria-label="View" className="inline-flex rounded-md border border-border p-0.5">
        {VIEWS.map(({ value, label, icon: Icon }) => {
          const active = query.view === value;
          return (
            <button
              key={value}
              type="button"
              aria-pressed={active}
              onClick={() => onChange({ view: value })}
              className={cn(
                "inline-flex h-7 cursor-pointer items-center gap-1.5 rounded px-2.5 text-xs font-medium",
                active
                  ? "bg-accent text-foreground"
                  : "text-muted-foreground hover:text-foreground",
              )}
            >
              <Icon className="h-3.5 w-3.5" />
              {label}
            </button>
          );
        })}
      </div>
    </div>
  );
}
