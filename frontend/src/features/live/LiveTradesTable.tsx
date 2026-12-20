import { Badge, Table, Td, Th, THead, Tr } from "../../ui";
import type { LiveTradeRow } from "../../lib/liveTradeRows";
import {
  formatSignedPercent,
  formatSignedUsd,
  formatUsd,
  UNAVAILABLE_STAT_TEXT,
} from "../../lib/statFormat";
import { formatLivePrice, formatLiveQty, formatLiveTime, signedTextClass } from "./liveFormat";

/** Closed trades of a live account. Unknown P&L and fees show as the em dash. */
export function LiveTradesTable({
  trades,
  showCommission = false,
}: Readonly<{ trades: readonly LiveTradeRow[]; showCommission?: boolean }>) {
  return (
    <Table>
      <THead>
        <tr>
          <Th>Time (UTC)</Th>
          <Th>Symbol</Th>
          <Th>Side</Th>
          <Th align="right">Size</Th>
          <Th align="right">Entry</Th>
          <Th align="right">Exit</Th>
          <Th align="right">PnL</Th>
          <Th align="right">PnL %</Th>
          {showCommission ? <Th align="right">Commission</Th> : null}
          <Th>Exit reason</Th>
          <Th>Duration</Th>
        </tr>
      </THead>
      <tbody>
        {trades.map((trade) => (
          <Tr key={trade.id}>
            <Td className="font-mono tabular-nums text-muted-foreground">{formatLiveTime(trade.time)}</Td>
            <Td className="font-medium">{trade.symbol}</Td>
            <Td>
              <Badge tone={trade.side === "SELL" ? "danger" : "success"}>{trade.side}</Badge>
            </Td>
            <Td align="right" mono>{formatLiveQty(trade.size)}</Td>
            <Td align="right" mono>{formatLivePrice(trade.entryPrice)}</Td>
            <Td align="right" mono>{formatLivePrice(trade.exitPrice)}</Td>
            <Td align="right" mono className={signedTextClass(trade.pnl)} title={trade.pnl === null ? "unknown: the fill's price or size is not measured" : undefined}>
              {formatSignedUsd(trade.pnl)}
            </Td>
            <Td align="right" mono className={signedTextClass(trade.pnlPct)}>
              {formatSignedPercent(trade.pnlPct)}
            </Td>
            {showCommission ? (
              <Td align="right" mono>
                {formatUsd(trade.commission)}
              </Td>
            ) : null}
            <Td className="text-muted-foreground">{trade.exitReason ?? UNAVAILABLE_STAT_TEXT}</Td>
            <Td className="text-muted-foreground">{trade.duration ?? UNAVAILABLE_STAT_TEXT}</Td>
          </Tr>
        ))}
      </tbody>
    </Table>
  );
}
