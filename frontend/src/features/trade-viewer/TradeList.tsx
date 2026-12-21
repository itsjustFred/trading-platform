import { useEffect, useRef } from "react";

import type { Trade } from "../../api/types";
import { Card, CardBody, CardHeader, cn } from "../../ui";
import {
  exitReasonLabel,
  formatChartPrice,
  formatR,
  formatSignedMoney,
  formatUtcTime,
  isLong,
  hasRecordedExit,
} from "../../lib/tradeReplayChart";

interface TradeListProps {
  trades: Trade[];
  activeNr: number;
  decimals: number;
  onSelect: (nr: number) => void;
  maxHeight: number;
}

function pnlClass(pnl: number | null | undefined): string {
  if (pnl == null || !Number.isFinite(pnl) || pnl === 0) return "text-muted-foreground";
  return pnl > 0 ? "text-success" : "text-destructive";
}

/** Every trade of the shown symbol; selecting one moves the chart to it. */
export function TradeList({ trades, activeNr, decimals, onSelect, maxHeight }: Readonly<TradeListProps>) {
  const activeRef = useRef<HTMLButtonElement>(null);

  useEffect(() => {
    activeRef.current?.scrollIntoView({ block: "nearest" });
  }, [activeNr]);

  return (
    <Card className="flex min-h-0 flex-col">
      <CardHeader title="Trades" description={`${trades.length} for this symbol`} />
      <CardBody className="min-h-0 overflow-y-auto p-0" style={{ maxHeight }}>
        <ul data-testid="trade-list">
          {trades.map((trade) => {
            const active = trade.nr === activeNr;
            const long = isLong(trade.direction);
            const held = trade.holding_bars ?? trade.bars_held;
            return (
              <li key={trade.nr}>
                <button
                  type="button"
                  ref={active ? activeRef : undefined}
                  aria-current={active ? "true" : undefined}
                  onClick={() => onSelect(trade.nr)}
                  className={cn(
                    "flex w-full flex-col gap-0.5 border-b border-border/60 px-3 py-2 text-left text-xs transition-colors hover:bg-muted/50",
                    active && "bg-primary/10 shadow-[inset_2px_0_0_var(--color-primary)]",
                  )}
                >
                  <span className="flex items-baseline justify-between gap-2">
                    <span className="flex items-baseline gap-2">
                      <span className="font-mono tabular-nums text-muted-foreground">#{trade.nr}</span>
                      <span className={cn("font-semibold", long ? "text-primary" : "text-warning")}>
                        {long ? "Long" : "Short"}
                      </span>
                      <span className="font-mono tabular-nums text-muted-foreground">
                        {formatUtcTime(trade.entry_time).replace(" UTC", "")}
                      </span>
                    </span>
                    <span className={cn("font-mono font-semibold tabular-nums", pnlClass(trade.pnl))}>
                      {formatSignedMoney(trade.pnl)}
                    </span>
                  </span>
                  <span className="flex items-baseline justify-between gap-2 font-mono tabular-nums text-muted-foreground">
                    <span className="whitespace-nowrap">
                      {formatChartPrice(trade.entry_price, decimals)} →{" "}
                      {hasRecordedExit(trade) ? formatChartPrice(trade.exit_price, decimals) : "—"}
                    </span>
                    <span title={held != null ? `${held} bars held` : undefined}>
                      {hasRecordedExit(trade) ? exitReasonLabel(trade.exit_reason) : "no exit"} · {formatR(trade.r_multiple)}
                    </span>
                  </span>
                </button>
              </li>
            );
          })}
        </ul>
      </CardBody>
    </Card>
  );
}
