import type { BacktestCompareSide } from "../../api/types";
import { AccountingBadge } from "../../components/AccountingVersion";

/** Heading of one compared backtest; `style` holds the side's token classes. */
export function SideIdentity({
  side,
  style,
}: Readonly<{ side: BacktestCompareSide; style: Readonly<{ text: string; border: string }> }>) {
  return (
    <div className={`rounded-md border border-border border-l-2 bg-card p-3.5 ${style.border}`}>
      <div className={`text-sm font-semibold ${style.text}`}>{side.name || side.id}</div>
      <div className="mt-1 text-xs text-muted-foreground">
        {side.symbols.join(", ") || "No symbol"} · {side.timeframe || "—"} · {side.engine}
      </div>
      <AccountingBadge accounting={side.accounting} className="mt-2" />
    </div>
  );
}
