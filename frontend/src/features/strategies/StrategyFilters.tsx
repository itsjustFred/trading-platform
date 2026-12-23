import { useMemo } from "react";
import { Search, X } from "lucide-react";

import type { StrategyMeta } from "../../api/types";
import {
  strategyLabels,
  type StrategyFilters,
  type StrategyLabelKind,
} from "../../lib/strategyList";
import { Button, Input, cn } from "../../ui";

type LabelGroup = "types" | "sources" | "assetClasses" | "complexities";

interface Option {
  value: string;
  count: number;
}

interface Group {
  kind: LabelGroup;
  label: string;
  labelKind: StrategyLabelKind;
}

const GROUPS: readonly Group[] = [
  { kind: "types", label: "Type", labelKind: "type" },
  { kind: "sources", label: "Source", labelKind: "source" },
  { kind: "assetClasses", label: "Asset class", labelKind: "asset_class" },
  { kind: "complexities", label: "Complexity", labelKind: "complexity" },
];

function labelOptions(strategies: readonly StrategyMeta[], kind: StrategyLabelKind): Option[] {
  const counts = new Map<string, number>();
  for (const strategy of strategies) {
    for (const label of strategyLabels(strategy)) {
      if (label.kind !== kind) continue;
      counts.set(label.value, (counts.get(label.value) ?? 0) + 1);
    }
  }
  return [...counts.entries()]
    .map(([value, count]) => ({ value, count }))
    .sort((left, right) => left.value.localeCompare(right.value, undefined, { sensitivity: "base" }));
}

/** Search plus multi-select label chips built from the loaded strategies. */
export function StrategyFilters({
  strategies,
  filters,
  hasActiveFilters,
  onChange,
  onToggleLabel,
  onReset,
}: {
  strategies: readonly StrategyMeta[];
  filters: StrategyFilters;
  hasActiveFilters: boolean;
  onChange: (patch: Partial<StrategyFilters>) => void;
  onToggleLabel: (kind: LabelGroup, value: string) => void;
  onReset: () => void;
}) {
  const options = useMemo(
    () =>
      GROUPS.map((group) => ({
        ...group,
        options: labelOptions(strategies, group.labelKind),
      })),
    [strategies],
  );

  return (
    <div className="flex flex-col gap-2 pb-1 lg:flex-row lg:items-start">
      <div className="relative min-w-[220px] flex-1">
        <Search className="pointer-events-none absolute left-2.5 top-1/2 h-3.5 w-3.5 -translate-y-1/2 text-muted-foreground" />
        <Input
          value={filters.search}
          onChange={(event) => onChange({ search: event.target.value })}
          placeholder="Search strategies…"
          className="pl-8"
          aria-label="Search strategies"
        />
      </div>

      <div className="flex flex-wrap items-start gap-x-4 gap-y-2">
        {options.map((group) => (
          <div key={group.kind} className="flex flex-col gap-1">
            <span className="text-[10px] uppercase tracking-widest text-muted-foreground">
              {group.label}
            </span>
            <div className="flex flex-wrap gap-1">
              {group.options.length === 0 ? (
                <span className="text-[11px] text-muted-foreground">—</span>
              ) : (
                group.options.map((option) => {
                  const active = filters[group.kind].includes(option.value);
                  return (
                    <button
                      key={option.value}
                      type="button"
                      aria-pressed={active}
                      onClick={() => onToggleLabel(group.kind, option.value)}
                      className={cn(
                        "inline-flex items-center gap-1 rounded border px-1.5 py-0.5 text-[11px] transition-colors cursor-pointer",
                        active
                          ? "border-primary/40 bg-primary/15 text-primary"
                          : "border-border text-muted-foreground hover:bg-accent hover:text-foreground",
                      )}
                    >
                      {option.value}
                      <span className="font-mono text-[10px] opacity-60">{option.count}</span>
                    </button>
                  );
                })
              )}
            </div>
          </div>
        ))}

        <label className="flex items-center gap-2 pb-0.5 pt-3 text-xs text-muted-foreground">
          <input
            type="checkbox"
            checked={filters.hasBacktests}
            onChange={(event) => onChange({ hasBacktests: event.target.checked })}
            className="h-4 w-4 cursor-pointer accent-[var(--color-primary)]"
          />
          Has backtests
        </label>

        <Button
          variant="ghost"
          size="sm"
          icon={<X className="h-3 w-3" />}
          onClick={onReset}
          disabled={!hasActiveFilters}
        >
          Reset
        </Button>
      </div>
    </div>
  );
}