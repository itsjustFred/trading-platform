import type { ReactNode } from "react";

import { cn } from "./cn";

/**
 * Page title band: title + one-line description on the left, actions on the
 * right, optional filter row (children) below.
 */
export function PageHeader({
  title,
  description,
  actions,
  breadcrumb,
  children,
  className,
}: {
  title: ReactNode;
  description?: ReactNode;
  actions?: ReactNode;
  breadcrumb?: ReactNode;
  children?: ReactNode;
  className?: string;
}) {
  return (
    <div className={cn("flex flex-col gap-2 border-b border-border bg-card/30 px-6 py-5", className)}>
      {breadcrumb ? <div className="text-xs text-muted-foreground">{breadcrumb}</div> : null}
      <div className="flex flex-wrap items-end justify-between gap-3">
        <div className="flex min-w-0 flex-col gap-1">
          <h1 className="truncate text-xl font-semibold tracking-tight">{title}</h1>
          {description ? <div className="text-sm text-muted-foreground">{description}</div> : null}
        </div>
        {actions ? <div className="flex flex-wrap items-center gap-2">{actions}</div> : null}
      </div>
      {children ? <div className="pt-2">{children}</div> : null}
    </div>
  );
}

/** Standard page body padding + vertical rhythm. */
export function PageBody({ className, children }: { className?: string; children: ReactNode }) {
  return <div className={cn("flex flex-col gap-4 p-6", className)}>{children}</div>;
}
