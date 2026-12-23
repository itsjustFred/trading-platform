import type { ReactNode } from "react";
import { AlertTriangle, Clock, Inbox, Loader2 } from "lucide-react";

import { cn } from "./cn";

export function Spinner({ className, label }: { className?: string; label?: string }) {
  return (
    <div className={cn("flex items-center justify-center gap-2 p-8 text-sm text-muted-foreground", className)}>
      <Loader2 className="h-4 w-4 animate-spin" />
      {label ?? "Loading…"}
    </div>
  );
}

export function Skeleton({ className }: { className?: string }) {
  return <div className={cn("animate-pulse rounded bg-muted/60", className)} />;
}

export function EmptyState({
  title,
  description,
  action,
  icon,
  className,
}: {
  title: ReactNode;
  description?: ReactNode;
  action?: ReactNode;
  icon?: ReactNode;
  className?: string;
}) {
  return (
    <div className={cn("flex flex-col items-center justify-center gap-2 p-10 text-center", className)}>
      <span className="text-muted-foreground">{icon ?? <Inbox className="h-6 w-6" />}</span>
      <div className="text-sm font-medium">{title}</div>
      {description ? <div className="max-w-md text-xs text-muted-foreground">{description}</div> : null}
      {action ? <div className="pt-2">{action}</div> : null}
    </div>
  );
}

export function ErrorState({ title, error, action }: { title?: ReactNode; error: ReactNode; action?: ReactNode }) {
  return (
    <div className="flex items-start gap-3 rounded-md border border-destructive/40 bg-destructive/10 p-4 text-sm">
      <AlertTriangle className="mt-0.5 h-4 w-4 shrink-0 text-destructive" />
      <div className="flex flex-col gap-1">
        <div className="font-medium text-destructive">{title ?? "Could not load data"}</div>
        <div className="text-xs text-muted-foreground">{error}</div>
        {action ? <div className="pt-1">{action}</div> : null}
      </div>
    </div>
  );
}

/**
 * Honest placeholder for a feature the backend does not support yet. Always
 * say what is missing (`needs`) so nobody mistakes it for a broken page.
 */
export function ComingSoon({
  title,
  description,
  needs,
  compact,
  className,
}: {
  title: ReactNode;
  description?: ReactNode;
  needs?: ReactNode;
  compact?: boolean;
  className?: string;
}) {
  return (
    <div
      className={cn(
        "flex gap-3 rounded-md border border-dashed border-border bg-background/40 text-sm",
        compact ? "items-center p-3" : "flex-col items-start p-5",
        className,
      )}
      data-coming-soon="true"
    >
      <span className="inline-flex items-center gap-1 rounded border border-violet/30 bg-violet/15 px-1.5 py-0.5 text-[10px] font-semibold uppercase tracking-wider text-violet">
        <Clock className="h-3 w-3" />
        Coming soon
      </span>
      <div className="flex flex-col gap-0.5">
        <div className="font-medium">{title}</div>
        {description ? <div className="text-xs text-muted-foreground">{description}</div> : null}
        {needs ? <div className="text-[11px] text-muted-foreground/80">Needs: {needs}</div> : null}
      </div>
    </div>
  );
}

/** Inline banner for notices (info / warning / danger). */
export function Notice({
  tone = "info",
  children,
  className,
}: {
  tone?: "info" | "warning" | "danger" | "success";
  children: ReactNode;
  className?: string;
}) {
  const toneClass = {
    info: "border-primary/30 bg-primary/10",
    warning: "border-warning/30 bg-warning/10",
    danger: "border-destructive/40 bg-destructive/10",
    success: "border-success/30 bg-success/10",
  }[tone];
  return <div className={cn("rounded-md border px-3 py-2 text-xs", toneClass, className)}>{children}</div>;
}
