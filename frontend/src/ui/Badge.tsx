import type { ReactNode } from "react";

import { cn } from "./cn";

import { statusTone, type Tone } from "./tone";

export type { Tone };

const TONE: Record<Tone, string> = {
  success: "bg-success/15 text-success border-success/30",
  danger: "bg-destructive/15 text-destructive border-destructive/30",
  warning: "bg-warning/15 text-warning border-warning/30",
  info: "bg-primary/15 text-primary border-primary/30",
  violet: "bg-violet/15 text-violet border-violet/30",
  neutral: "bg-muted text-muted-foreground border-border",
};

const DOT: Record<Tone, string> = {
  success: "bg-success",
  danger: "bg-destructive",
  warning: "bg-warning",
  info: "bg-primary",
  violet: "bg-violet",
  neutral: "bg-muted-foreground",
};

/** Small label chip (tags, categories, counts). */
export function Badge({
  children,
  tone = "neutral",
  className,
  title,
}: {
  children: ReactNode;
  tone?: Tone;
  className?: string;
  title?: string;
}) {
  return (
    <span
      title={title}
      className={cn(
        "inline-flex items-center gap-1 rounded border px-1.5 py-0.5 text-[10px] font-medium leading-none whitespace-nowrap",
        TONE[tone],
        className,
      )}
    >
      {children}
    </span>
  );
}

/** Uppercase status pill with a coloured dot. */
export function StatusBadge({
  status,
  tone,
  className,
  title,
}: {
  status: string;
  tone?: Tone;
  className?: string;
  title?: string;
}) {
  const resolved = tone ?? statusTone(status);
  return (
    <span
      title={title}
      className={cn(
        "inline-flex items-center gap-1 rounded border px-1.5 py-0.5 text-[10px] font-medium uppercase tracking-wider whitespace-nowrap",
        TONE[resolved],
        className,
      )}
    >
      <span className={cn("h-1.5 w-1.5 rounded-full", DOT[resolved])} />
      {status}
    </span>
  );
}
