import { Link } from "react-router-dom";

import type { Trade } from "../../api/types";
import {
  Badge,
  Button,
  Card,
  CardBody,
  CardHeader,
  EmptyState,
  ErrorState,
  Spinner,
  Table,
  Td,
  Th,
  THead,
  Tr,
  type Tone,
} from "../../ui";
import {
  formatTradePrice,
  tradePnlTexts,
  tradeRowView,
  type TradeRowView,
} from "../../lib/backtestDetail";
import { UNAVAILABLE_STAT_TEXT } from "../../lib/statFormat";

function directionTone(direction: string): Tone {
  if (direction === "LONG") return "success";
  if (direction === "SHORT") return "danger";
  return "neutral";
}

function directionLabel(direction: string): string {
  return direction || UNAVAILABLE_STAT_TEXT;
}

function pnlClass(value: number | null): string {
  if (value == null || value === 0) return "text-muted-foreground";
  return value > 0 ? "text-success" : "text-destructive";
}

function TimeAndPrice({
  time,
  price,
}: Readonly<{ time: string; price: number | null }>) {
  return (
    <>
      <div className="font-mono">{time || UNAVAILABLE_STAT_TEXT}</div>
      <div className="font-mono text-[11px] text-muted-foreground">
        {formatTradePrice(price)}
      </div>
    </>
  );
}

function TradeRow({
  row,
  backtestId,
}: Readonly<{ row: TradeRowView; backtestId: string }>) {
  const pnlTexts = tradePnlTexts(row);
  return (
    <Tr>
      <Td>
        <Link
          to={`/backtests/${encodeURIComponent(backtestId)}/trade/${row.nr}`}
          className="font-mono text-primary hover:underline"
        >
          {row.nr}
        </Link>
      </Td>
      <Td>
        <Badge tone={directionTone(row.direction)}>
          {directionLabel(row.direction)}
        </Badge>
      </Td>
      <Td>
        <TimeAndPrice time={row.entryTime} price={row.entryPrice} />
      </Td>
      <Td>
        <TimeAndPrice time={row.exitTime} price={row.exitPrice} />
      </Td>
      <Td align="right" mono className={pnlClass(row.pnl)}>
        {pnlTexts.pnl}
      </Td>
      <Td align="right" mono className={pnlClass(row.pnl)}>
        {pnlTexts.pnlPct}
      </Td>
      <Td>
        <Badge
          tone={row.exitReasonTone === "warning" ? "warning" : "neutral"}
          title={row.exitReasonTitle}
        >
          {row.exitReasonLabel}
        </Badge>
      </Td>
    </Tr>
  );
}

export function BacktestTradesTab({
  backtestId,
  trades,
  loading,
  error,
  page,
  pageSize,
  hasMore,
  onPageChange,
}: Readonly<{
  backtestId: string;
  trades: Trade[];
  loading: boolean;
  error: string;
  page: number;
  pageSize: number;
  hasMore: boolean;
  onPageChange: (page: number) => void;
}>) {
  const rows = trades.map(tradeRowView);

  return (
    <Card>
      <CardHeader
        title="Trades"
        description={`Page ${page} · ${trades.length} row(s) on this page`}
      />
      <CardBody className="p-0">
        {loading && rows.length === 0 ? (
          <Spinner label="Loading trades…" />
        ) : error ? (
          <div className="p-4">
            <ErrorState title="Could not load trades" error={error} />
          </div>
        ) : rows.length === 0 ? (
          <EmptyState
            title="No trades"
            description="This backtest closed no trades."
          />
        ) : (
          <Table>
            <THead>
              <tr>
                <Th>#</Th>
                <Th>Direction</Th>
                <Th>Entry</Th>
                <Th>Exit</Th>
                <Th align="right">P&amp;L</Th>
                <Th align="right">P&amp;L %</Th>
                <Th>Exit reason</Th>
              </tr>
            </THead>
            <tbody>
              {rows.map((row) => (
                <TradeRow key={row.nr} row={row} backtestId={backtestId} />
              ))}
            </tbody>
          </Table>
        )}
      </CardBody>
      <div className="flex flex-wrap items-center justify-between gap-2 border-t border-border px-4 py-2.5 text-[11px] text-muted-foreground">
        <span>Loaded in pages of {pageSize} trades.</span>
        <div className="flex items-center gap-2">
          {loading && rows.length > 0 ? <span>Loading trades…</span> : null}
          <span className="font-mono">Page {page}</span>
          <Button
            variant="outline"
            size="sm"
            onClick={() => onPageChange(page - 1)}
            disabled={page <= 1 || loading}
          >
            Prev
          </Button>
          <Button
            variant="outline"
            size="sm"
            onClick={() => onPageChange(page + 1)}
            disabled={!hasMore || loading}
          >
            Next
          </Button>
        </div>
      </div>
    </Card>
  );
}
