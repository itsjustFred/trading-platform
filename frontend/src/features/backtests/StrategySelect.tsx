import type { ReactNode } from "react";
import { useMemo, useState } from "react";

import type { StrategyMeta } from "../../api/types";
import { Field, Input, Select } from "../../ui";

export function StrategySelect({
  strategies,
  value,
  onChange,
  error,
  help,
  loading,
}: {
  strategies: StrategyMeta[];
  value: string;
  onChange: (value: string) => void;
  error?: string;
  help?: ReactNode;
  loading?: boolean;
}) {
  const [query, setQuery] = useState("");

  const options = useMemo(() => {
    const needle = query.trim().toLowerCase();
    if (!needle) return strategies;
    const matches = strategies.filter((strategy) =>
      [strategy.name, strategy.slug, strategy.file, ...(strategy.type ?? [])]
        .filter(Boolean)
        .some((text) => String(text).toLowerCase().includes(needle)),
    );
    // Keep the current selection in the list so the select never shows a blank
    // value just because the search box filters it out.
    const selected = strategies.find((strategy) => (strategy.file || strategy.slug) === value);
    if (selected && !matches.includes(selected)) return [selected, ...matches];
    return matches;
  }, [strategies, query, value]);

  return (
    <Field label="Strategy" required error={error} help={help}>
      {(id) => (
        <div className="flex flex-col gap-2">
          <Input
            type="search"
            aria-label="Filter strategies"
            placeholder={loading ? "Loading strategies…" : "Filter strategies by name, slug or tag…"}
            value={query}
            onChange={(event) => setQuery(event.target.value)}
          />
          <Select
            id={id}
            value={value}
            onChange={(event) => onChange(event.target.value)}
            disabled={strategies.length === 0}
          >
            <option value="">
              {loading
                ? "Loading strategies…"
                : strategies.length === 0
                  ? "— No strategies loaded —"
                  : "— Select strategy —"}
            </option>
            {options.map((strategy) => {
              const key = strategy.file || strategy.slug;
              return (
                <option key={key} value={key}>
                  {strategy.name}
                  {strategy.slug && strategy.slug !== strategy.name ? ` (${strategy.slug})` : ""}
                </option>
              );
            })}
          </Select>
          {query.trim() !== "" && options.length === 0 ? (
            <p className="text-[11px] text-muted-foreground">No strategies match “{query.trim()}”.</p>
          ) : null}
        </div>
      )}
    </Field>
  );
}
