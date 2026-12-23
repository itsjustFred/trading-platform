import type { ReactNode } from "react";

import { cn } from "./cn";

/** Two-column definition list for run configuration and metadata. */
export function KeyValueList({
  items,
  className,
  columns = 1,
}: {
  items: Array<{ label: ReactNode; value: ReactNode; title?: string } | null | false>;
  className?: string;
  columns?: 1 | 2 | 3;
}) {
  const grid = columns === 3 ? "md:grid-cols-3" : columns === 2 ? "md:grid-cols-2" : "";
  return (
    <dl className={cn("grid grid-cols-1 gap-x-6", grid, className)}>
      {items.filter(Boolean).map((item, index) => {
        const entry = item as { label: ReactNode; value: ReactNode; title?: string };
        return (
          <div key={index} className="flex items-baseline justify-between gap-3 border-b border-border/50 py-1.5 text-xs">
            <dt className="shrink-0 text-muted-foreground">{entry.label}</dt>
            <dd className="min-w-0 truncate text-right font-mono tabular-nums" title={entry.title}>
              {entry.value}
            </dd>
          </div>
        );
      })}
    </dl>
  );
}
