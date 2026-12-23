import { Badge, Table, Td, Th, THead, Tr } from "../../ui";
import type { LiveFillRow } from "../../lib/liveTradeRows";
import { formatSignedUsd, formatUsd, UNAVAILABLE_STAT_TEXT } from "../../lib/statFormat";
import { formatLivePrice, formatLiveQty, formatLiveTime, signedTextClass } from "./liveFormat";

function realizedPnlTooltip(missingReason: string | null): string {
  return missingReason === null
    ? "this fill closed no position"
    : `unknown: ${missingReason} is missing`;
}

/** Fills of a live account: signal price against fill price. Unknown values show as the em dash. */
export function LiveTradesTable({ fills }: Readonly<{ fills: readonly LiveFillRow[] }>) {
  return (
    <Table>
      <THead>
        <tr>
          <Th>Time (UTC)</Th>
          <Th>Symbol</Th>
          <Th>Side</Th>
          <Th align="right">Size</Th>
          <Th align="right">Signal price</Th>
          <Th align="right">Fill price</Th>
          <Th align="right">Slippage (bps, + = worse)</Th>
          <Th align="right">Slippage P&L</Th>
          <Th align="right">Realized P&L</Th>
          <Th align="right">Commission</Th>
          <Th>Reason</Th>
        </tr>
      </THead>
      <tbody>
        {fills.map((fill) => (
          <Tr key={fill.id}>
            <Td className="font-mono tabular-nums text-muted-foreground">{formatLiveTime(fill.time)}</Td>
            <Td className="font-medium">{fill.symbol}</Td>
            <Td>
              <Badge tone={fill.side === "SELL" ? "danger" : "success"}>{fill.side}</Badge>
            </Td>
            <Td align="right" mono>{formatLiveQty(fill.size)}</Td>
            <Td align="right" mono>{formatLivePrice(fill.signalPrice)}</Td>
            <Td align="right" mono>{formatLivePrice(fill.fillPrice)}</Td>
            <Td
              align="right"
              mono
              className={signedTextClass(fill.slippageBps === null ? null : -fill.slippageBps)}
              title={fill.slippageBps === null ? "unknown: the signal or fill price is not usable" : undefined}
            >
              {fill.slippageBps === null ? UNAVAILABLE_STAT_TEXT : fill.slippageBps.toFixed(2)}
            </Td>
            <Td
              align="right"
              mono
              className={signedTextClass(fill.slippagePnl)}
              title={fill.slippagePnl === null ? "unknown: signal price, fill price, size or pip value is missing" : undefined}
            >
              {formatSignedUsd(fill.slippagePnl)}
            </Td>
            <Td
              align="right"
              mono
              className={signedTextClass(fill.pnl)}
              title={fill.pnl === null ? realizedPnlTooltip(fill.pnlMissingReason) : undefined}
            >
              {formatSignedUsd(fill.pnl)}
            </Td>
            <Td align="right" mono>{formatUsd(fill.commission)}</Td>
            <Td className="text-muted-foreground">{fill.reason ?? UNAVAILABLE_STAT_TEXT}</Td>
          </Tr>
        ))}
      </tbody>
    </Table>
  );
}
