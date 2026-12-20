import { LayoutGrid, Table2, type LucideIcon } from "lucide-react";

import {
  defaultOrderFor,
  type OptimizationListQuery,
  type OptimizationListView,
  type OptimizationSortKey,
} from "../../lib/optimizationList";
import { Button, cn, Field, Input, Select } from "../../ui";

const SORT_OPTIONS: ReadonlyArray<[OptimizationSortKey, string]> = [
  ["created", "Created"],
  ["strategy", "Strategy"],
  ["symbol", "Symbol"],
  ["metric", "Objective"],
  ["best_in_sample", "Selected score (in-sample)"],
  ["best_oos", "Best OOS score"],
  ["trials", "Trials"],
];

const VIEWS: ReadonlyArray<{ value: OptimizationListView; label: string; icon: LucideIcon }> = [
  { value: "table", label: "Table", icon: Table2 },
  { value: "cards", label: "Cards", icon: LayoutGrid },
];

interface OptimizationListControlsProps {
  query: OptimizationListQuery;
  /** Objectives present in the archive, so the filter lists only what exists. */
  metrics: readonly string[];
  onChange: (patch: Partial<OptimizationListQuery>) => void;
}

/** Filters, sort and the Table / Cards switch. All of them live in the URL. */
export function OptimizationListControls({ query, metrics, onChange }: Readonly<OptimizationListControlsProps>) {
  return (
    <div className="flex flex-wrap items-end gap-3">
      <Field label="Strategy">
        {(id) => (
          <Input
            id={id}
            value={query.strategy}
            onChange={(event) => onChange({ strategy: event.target.value })}
            placeholder="Any strategy"
            className="w-44"
          />
        )}
      </Field>
      <Field label="Symbol">
        {(id) => (
          <Input
            id={id}
            value={query.symbol}
            onChange={(event) => onChange({ symbol: event.target.value })}
            placeholder="Any symbol"
            className="w-36"
          />
        )}
      </Field>
      <Field label="Objective">
        {(id) => (
          <Select id={id} value={query.metric} onChange={(event) => onChange({ metric: event.target.value })} className="w-44">
            <option value="">Any objective</option>
            {metrics.map((metric) => (
              <option key={metric} value={metric}>
                {metric}
              </option>
            ))}
          </Select>
        )}
      </Field>
      <Field label="Sort by">
        {(id) => (
          <div className="flex items-center gap-1">
            <Select
              id={id}
              value={query.sort}
              onChange={(event) => {
                const sort = SORT_OPTIONS.find(([key]) => key === event.target.value)?.[0] ?? query.sort;
                onChange({ sort, order: defaultOrderFor(sort) });
              }}
              className="w-56"
            >
              {SORT_OPTIONS.map(([value, label]) => (
                <option key={value} value={value}>
                  {label}
                </option>
              ))}
            </Select>
            <Button
              variant="outline"
              size="icon"
              aria-label={query.order === "asc" ? "Ascending, switch to descending" : "Descending, switch to ascending"}
              onClick={() => onChange({ order: query.order === "asc" ? "desc" : "asc" })}
            >
              {query.order === "asc" ? "↑" : "↓"}
            </Button>
          </div>
        )}
      </Field>
      <div role="group" aria-label="View" className="ml-auto inline-flex rounded-md border border-border p-0.5">
        {VIEWS.map((view) => {
          const active = query.view === view.value;
          const Icon = view.icon;
          return (
            <button
              key={view.value}
              type="button"
              aria-pressed={active}
              onClick={() => onChange({ view: view.value })}
              className={cn(
                "inline-flex h-7 items-center gap-1.5 rounded px-2.5 text-xs",
                active ? "bg-primary/15 text-foreground" : "text-muted-foreground hover:bg-accent hover:text-foreground",
              )}
            >
              <Icon className="h-3.5 w-3.5" />
              {view.label}
            </button>
          );
        })}
      </div>
    </div>
  );
}
