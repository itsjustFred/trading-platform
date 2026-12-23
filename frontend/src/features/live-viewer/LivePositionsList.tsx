import type { LivePosition } from "../../api/types";
import { positionPnlPercent } from "../../lib/liveViewerTrades";
import { formatSignedPercent, formatSignedUsd } from "../../lib/statFormat";
import { Badge, cn } from "../../ui";
import { formatLivePrice, formatLiveQty, signedTextClass } from "../live/liveFormat";

/** Open positions as selectable cards; the active symbol drives the chart. */
export function LivePositionsList({
  positions,
  activeSymbol,
  onSelect,
}: Readonly<{
  positions: LivePosition[];
  activeSymbol: string;
  onSelect: (symbol: string) => void;
}>) {
  return (
    <div className="flex max-h-[520px] flex-col gap-2 overflow-y-auto pr-0.5">
      {positions.map((position) => {
        const active = position.symbol.toUpperCase() === activeSymbol.toUpperCase();
        const pnlPct = positionPnlPercent(position);
        return (
          <button
            key={`${position.symbol}-${position.qty}`}
            type="button"
            onClick={() => onSelect(position.symbol)}
            className={cn(
              "flex w-full cursor-pointer flex-col gap-2 rounded-md border px-3 py-2 text-left transition-colors",
              active ? "border-primary/50 bg-primary/10" : "border-border bg-background/40 hover:bg-accent/40",
            )}
          >
            <div className="flex items-center justify-between">
              <span className="font-semibold">{position.symbol}</span>
              <Badge tone={position.qty === null ? "neutral" : position.qty >= 0 ? "success" : "danger"}>
                {positionSideLabel(position.qty)}
              </Badge>
            </div>
            <div className="grid grid-cols-2 gap-x-3 gap-y-2">
              <MiniMetric label="Size" value={formatLiveQty(position.qty)} />
              <MiniMetric label="Entry" value={formatLivePrice(position.entry_price)} />
              <MiniMetric label="Current" value={formatLivePrice(position.current_price)} />
              <MiniMetric
                label="P&L"
                value={formatSignedUsd(position.unrealized_pnl)}
                className={signedTextClass(position.unrealized_pnl)}
              />
              <MiniMetric label="P&L %" value={formatSignedPercent(pnlPct)} className={signedTextClass(pnlPct)} />
            </div>
          </button>
        );
      })}
    </div>
  );
}

/** Side text: an unstated size is unknown, not a direction (G22). */
function positionSideLabel(qty: number | null): string {
  if (qty === null) return "—";
  return qty >= 0 ? "LONG" : "SHORT";
}

function MiniMetric({ label, value, className }: Readonly<{ label: string; value: string; className?: string }>) {
  return (
    <div className="flex flex-col gap-0.5">
      <span className="text-[10px] uppercase tracking-widest text-muted-foreground">{label}</span>
      <span className={cn("font-mono text-xs font-semibold tabular-nums", className)}>{value}</span>
    </div>
  );
}
