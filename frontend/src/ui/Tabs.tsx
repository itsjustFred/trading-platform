import type { ReactNode } from "react";

import { cn } from "./cn";

export interface TabItem<T extends string> {
  value: T;
  label: ReactNode;
  count?: number;
  disabled?: boolean;
}

/**
 * Segmented tab strip. Controlled: the caller owns the value (keep it in the
 * URL search params when it should survive reloads).
 */
export function Tabs<T extends string>({
  items,
  value,
  onChange,
  className,
  size = "sm",
}: {
  items: TabItem<T>[];
  value: T;
  onChange: (value: T) => void;
  className?: string;
  size?: "xs" | "sm";
}) {
  return (
    <div
      role="tablist"
      className={cn("inline-flex items-center gap-0.5 rounded-md border border-border bg-background/60 p-0.5", className)}
    >
      {items.map((item) => {
        const active = item.value === value;
        return (
          <button
            key={item.value}
            type="button"
            role="tab"
            aria-selected={active}
            disabled={item.disabled}
            onClick={() => onChange(item.value)}
            className={cn(
              "inline-flex items-center gap-1.5 rounded px-2.5 font-medium transition-colors cursor-pointer disabled:cursor-not-allowed disabled:opacity-40",
              size === "xs" ? "h-6 text-[11px]" : "h-7 text-xs",
              active ? "bg-accent text-foreground shadow-sm" : "text-muted-foreground hover:text-foreground",
            )}
          >
            {item.label}
            {item.count !== undefined ? (
              <span className="font-mono text-[10px] text-muted-foreground">{item.count}</span>
            ) : null}
          </button>
        );
      })}
    </div>
  );
}
