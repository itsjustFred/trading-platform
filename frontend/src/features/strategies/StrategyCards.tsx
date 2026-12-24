import { Link } from "react-router-dom";

import type { StrategyMeta } from "../../api/types";
import { strategyBestSharpe } from "../../lib/strategyList";
import { formatCount, formatDate, formatSharpe, sharpeTextClass } from "./format";
import { StrategyLabels } from "./StrategyLabels";

export function StrategyCards({
  strategies,
  sharpeIndex,
}: {
  strategies: readonly StrategyMeta[];
  sharpeIndex: ReadonlyMap<string, number>;
}) {
  return (
    <div className="grid gap-3 md:grid-cols-2 xl:grid-cols-3">
      {strategies.map((strategy) => {
        const sharpe = strategyBestSharpe(strategy, sharpeIndex);
        return (
          <Link
            key={strategy.slug}
            to={`/strategies/${encodeURIComponent(strategy.slug)}`}
            className="group block rounded-md border border-border bg-card p-4 transition-colors hover:border-primary/40 hover:bg-accent/30"
          >
            <div className="flex items-start justify-between gap-2">
              <div className="min-w-0">
                <div className="truncate text-sm font-medium text-foreground group-hover:text-primary">
                  {strategy.name}
                </div>
                <div className="mt-0.5 font-mono text-[11px] text-muted-foreground">
                  {strategy.slug}
                </div>
              </div>
              <span className="shrink-0 font-mono text-[11px] text-muted-foreground">
                {formatDate(strategy.created_at)}
              </span>
            </div>

            <div className="mt-3">
              <StrategyLabels strategy={strategy} />
            </div>

            <dl className="mt-3 grid grid-cols-2 gap-2 border-t border-border/60 pt-3 text-xs">
              <div>
                <dt className="text-[10px] uppercase tracking-widest text-muted-foreground">
                  Backtests
                </dt>
                <dd className="mt-0.5 font-mono text-sm tabular-nums">
                  {formatCount(strategy.backtest_count)}
                </dd>
              </div>
              <div>
                <dt className="text-[10px] uppercase tracking-widest text-muted-foreground">
                  Best Sharpe
                </dt>
                <dd className={`mt-0.5 font-mono text-sm tabular-nums ${sharpeTextClass(sharpe)}`}>
                  {formatSharpe(sharpe)}
                </dd>
              </div>
              <div>
                <dt className="text-[10px] uppercase tracking-widest text-muted-foreground">
                  Engine
                </dt>
                <dd className="mt-0.5 truncate text-muted-foreground">{strategy.engine || "—"}</dd>
              </div>
              <div>
                <dt className="text-[10px] uppercase tracking-widest text-muted-foreground">
                  Complexity
                </dt>
                <dd className="mt-0.5 truncate text-muted-foreground">
                  {strategy.complexity || "—"}
                </dd>
              </div>
            </dl>
          </Link>
        );
      })}
    </div>
  );
}