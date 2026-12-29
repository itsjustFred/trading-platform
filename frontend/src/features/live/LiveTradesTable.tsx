import { useMemo, useRef } from "react";

import { Badge, Table, Td, Th, THead, Tr } from "../../ui";
import { useRowWindow } from "../../ui/useRowWindow";
import { widestRow } from "../../lib/rowWindow";
import type { LiveFillRow } from "../../lib/liveTradeRows";
import { formatSignedUsd, formatUsd, UNAVAILABLE_STAT_TEXT } from "../../lib/statFormat";
import { formatLivePrice, formatLiveQty, formatLiveTime, signedTextClass } from "./liveFormat";

function realizedPnlTooltip(missingReason: string | null): string {
  return missingReason === null
    ? "this fill closed no position"
    : `unknown: ${missingReason} is missing`;
}

/** Up to here every row is in the page: the browser's own search finds them all. */
const ALL_ROWS_LIMIT = 200;
const COLUMNS = 11;

function FillCells({ fill }: Readonly<{ fill: LiveFillRow }>) {
  return (
    <>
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
    </>
  );
}

/**
 * The longest value of each column in one row without height, so that the columns keep their
 * width while other rows scroll into view.
 */
function widestFill(fills: readonly LiveFillRow[]): LiveFillRow {
  const at = (read: (fill: LiveFillRow) => string | number | null) => fills[widestRow(fills, read)];
  return {
    ...fills[0],
    symbol: at((fill) => fill.symbol).symbol,
    size: at((fill) => fill.size).size,
    signalPrice: at((fill) => fill.signalPrice).signalPrice,
    fillPrice: at((fill) => fill.fillPrice).fillPrice,
    slippageBps: at((fill) => fill.slippageBps).slippageBps,
    slippagePnl: at((fill) => fill.slippagePnl).slippagePnl,
    pnl: at((fill) => fill.pnl).pnl,
    commission: at((fill) => fill.commission).commission,
    reason: at((fill) => fill.reason).reason,
  };
}

function Gap({ rows, rowHeight }: Readonly<{ rows: number; rowHeight: number }>) {
  if (rows <= 0) return null;
  return (
    <tr aria-hidden="true">
      <td colSpan={COLUMNS} style={{ height: rows * rowHeight, padding: 0 }} />
    </tr>
  );
}

/**
 * Fills of a live account: signal price against fill price. Unknown values show as the em dash.
 *
 * A long list only has the rows around the visible part in the page: 20,000 fills are 300,000
 * elements and block the browser for many seconds.
 */
export function LiveTradesTable({ fills }: Readonly<{ fills: readonly LiveFillRow[] }>) {
  const bodyRef = useRef<HTMLTableSectionElement>(null);
  const windowed = fills.length > ALL_ROWS_LIMIT;
  const { start, end, rowHeight } = useRowWindow(bodyRef, fills.length, windowed);
  const widest = useMemo(() => (windowed ? widestFill(fills) : null), [fills, windowed]);
  const shown = windowed ? fills.slice(start, end) : fills;

  return (
    <Table aria-rowcount={windowed ? fills.length + 1 : undefined}>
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
      {widest ? (
        <tbody aria-hidden="true" style={{ visibility: "collapse" }}>
          <tr>
            <FillCells fill={widest} />
          </tr>
        </tbody>
      ) : null}
      <tbody ref={bodyRef}>
        {windowed ? <Gap rows={start} rowHeight={rowHeight} /> : null}
        {shown.map((fill, index) => (
          <Tr key={fill.id} data-row="" aria-rowindex={windowed ? start + index + 2 : undefined}>
            <FillCells fill={fill} />
          </Tr>
        ))}
        {windowed ? <Gap rows={fills.length - end} rowHeight={rowHeight} /> : null}
      </tbody>
    </Table>
  );
}
