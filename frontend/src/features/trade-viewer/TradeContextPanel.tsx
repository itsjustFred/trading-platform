import type { TradeRiskMath } from "../../api/types";
import { Card, CardBody, CardHeader, Notice } from "../../ui";
import { formatTradeMetaValue } from "../../lib/tradeReplay";

function EntryRow({ label, value }: Readonly<{ label: string; value: unknown }>) {
  return (
    <div className="flex items-start justify-between gap-3 border-b border-border/60 py-1.5 last:border-0">
      <div className="min-w-0 break-words text-xs text-muted-foreground">{label}</div>
      <div className="min-w-0 break-words text-right font-mono text-xs tabular-nums">{formatTradeMetaValue(value)}</div>
    </div>
  );
}

interface TradeContextPanelProps {
  riskMath: TradeRiskMath | null;
  riskMathNarrative: string;
  riskMathEntries: Array<[string, unknown]>;
  contextEntries: Array<[string, unknown]>;
}

/** Risk sizing and the rest of the trade's metadata, beside the chart. */
export function TradeContextPanel({
  riskMath,
  riskMathNarrative,
  riskMathEntries,
  contextEntries,
}: Readonly<TradeContextPanelProps>) {
  return (
    <Card>
      <CardHeader title="Trade context" />
      <CardBody className="flex max-h-[420px] flex-col gap-3 overflow-y-auto">
        {riskMath ? (
          <Notice tone="info" className="flex flex-col gap-2">
            <div data-testid="risk-math-box" className="flex flex-col gap-2">
              <div className="text-[10px] font-semibold uppercase tracking-widest text-primary">Risk math</div>
              {riskMathNarrative ? <div className="text-xs font-medium">{riskMathNarrative}</div> : null}
              <div>
                {riskMathEntries.map(([key, value]) => (
                  <EntryRow key={key} label={key} value={value} />
                ))}
              </div>
            </div>
          </Notice>
        ) : null}
        {contextEntries.map(([key, value]) => (
          <EntryRow key={key} label={key} value={value} />
        ))}
        {!riskMath && contextEntries.length === 0 ? (
          <div className="text-xs text-muted-foreground">This trade has no recorded context.</div>
        ) : null}
      </CardBody>
    </Card>
  );
}
