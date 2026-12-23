import { Search } from "lucide-react";

import { Field, Input, Select, Tabs } from "../../ui";
import {
  GRID_METRICS,
  type GridMetric,
  type MatrixGridQuery,
} from "../../lib/matrixGrid";

export interface MatrixFilterOptions {
  strategies: string[];
  symbols: string[];
  timeframes: string[];
  statuses: string[];
}

interface MatrixGridFiltersProps {
  query: MatrixGridQuery;
  options: MatrixFilterOptions;
  onFilterChange: (key: keyof MatrixGridQuery["filters"], value: string) => void;
  onQueryChange: (patch: Partial<MatrixGridQuery>) => void;
  onReset: () => void;
}

function SelectFilter({
  label,
  value,
  options,
  onChange,
}: Readonly<{
  label: string;
  value: string;
  options: string[];
  onChange: (value: string) => void;
}>) {
  return (
    <Field label={label}>
      {(id) => (
        <Select id={id} value={value} onChange={(event) => onChange(event.target.value)} className="w-44">
          <option value="">All</option>
          {options.map((option) => (
            <option key={option} value={option}>
              {option}
            </option>
          ))}
        </Select>
      )}
    </Field>
  );
}

/** Search, dimension filters, view and metric controls. All state lives in the URL. */
export function MatrixGridFilters({
  query,
  options,
  onFilterChange,
  onQueryChange,
  onReset,
}: Readonly<MatrixGridFiltersProps>) {
  const { filters } = query;
  return (
    <div className="flex flex-wrap items-end gap-3">
      <Field label="Search">
        {(id) => (
          <div className="relative">
            <Search className="pointer-events-none absolute left-2.5 top-2 h-3.5 w-3.5 text-muted-foreground" />
            <Input
              id={id}
              value={filters.query}
              onChange={(event) => onFilterChange("query", event.target.value)}
              placeholder="Strategy, asset, timeframe, run id"
              className="w-64 pl-8"
            />
          </div>
        )}
      </Field>
      <SelectFilter label="Strategy" value={filters.strategy} options={options.strategies} onChange={(value) => onFilterChange("strategy", value)} />
      <SelectFilter label="Asset" value={filters.symbol} options={options.symbols} onChange={(value) => onFilterChange("symbol", value)} />
      <SelectFilter label="Timeframe" value={filters.timeframe} options={options.timeframes} onChange={(value) => onFilterChange("timeframe", value)} />
      <SelectFilter label="Status" value={filters.status} options={options.statuses} onChange={(value) => onFilterChange("status", value)} />
      {query.view === "grid" ? (
        <Field label="Cell value">
          {(id) => (
            <Select
              id={id}
              value={query.metric}
              onChange={(event) => onQueryChange({ metric: event.target.value as GridMetric })}
              className="w-56"
            >
              {GRID_METRICS.map((metric) => (
                <option key={metric.value} value={metric.value}>
                  {metric.label}
                </option>
              ))}
            </Select>
          )}
        </Field>
      ) : null}
      <Tabs
        items={[
          { value: "grid", label: "Grid" },
          { value: "table", label: "Table" },
        ]}
        value={query.view}
        onChange={(view) => onQueryChange({ view, page: 1 })}
      />
      <button
        type="button"
        onClick={onReset}
        className="h-8 cursor-pointer rounded-md px-2 text-xs text-muted-foreground hover:text-foreground"
      >
        Reset
      </button>
    </div>
  );
}
