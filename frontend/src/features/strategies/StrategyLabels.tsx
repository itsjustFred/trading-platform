import type { StrategyMeta } from "../../api/types";
import { strategyLabels } from "../../lib/strategyList";
import { Badge } from "../../ui";
import { cn } from "../../ui";

/** Type, source/origin, asset class and complexity chips, one tone per kind. */
export function StrategyLabels({
  strategy,
  className,
}: {
  strategy: StrategyMeta;
  className?: string;
}) {
  const labels = strategyLabels(strategy);
  if (labels.length === 0) {
    return <span className={cn("text-[11px] text-muted-foreground", className)}>—</span>;
  }
  return (
    <div className={cn("flex flex-wrap gap-1", className)}>
      {labels.map((label) => (
        <Badge
          key={`${label.kind}:${label.value}`}
          tone={label.tone}
          title={`${label.kind}: ${label.value}`}
        >
          {label.value}
        </Badge>
      ))}
    </div>
  );
}