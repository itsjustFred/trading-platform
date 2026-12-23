/** Small label/value tile used in the account cards. */
export function MiniStat({
  label,
  value,
  title,
  className,
}: {
  label: string;
  value: string;
  title?: string;
  className?: string;
}) {
  return (
    <div className="flex min-w-0 flex-col gap-0.5 rounded-md border border-border/60 bg-background/40 px-2 py-1.5">
      <span className="text-[10px] uppercase tracking-wider text-muted-foreground">{label}</span>
      <span title={title} className={`truncate font-mono text-xs tabular-nums ${className ?? "text-foreground"}`}>
        {value}
      </span>
    </div>
  );
}
