import type { MouseEvent } from "react";
import { Trash2, Waypoints } from "lucide-react";

import { Badge, Button, EmptyState, Spinner, Table, Td, Th, THead, Tr, cn } from "../../ui";
import { formatDateLabel, formatSizeMB, humanizeSource } from "../../lib/dataCatalog.ts";
import { ValidationBadge } from "./ValidationBadge";
import type { InventoryRow } from "./types";

export interface InventoryTableProps {
  rows: readonly InventoryRow[];
  totalCount: number;
  loading: boolean;
  selectedKey: string | null;
  onSelect: (row: InventoryRow) => void;
  onResample: (row: InventoryRow) => void;
  onDeleteAll: (row: InventoryRow) => void;
  hiddenCount: number;
  pageSize: number;
  onShowMore: () => void;
}

/** Stop a row action from also selecting the row. */
const stop = (handler: () => void) => (event: MouseEvent<HTMLButtonElement>) => {
  event.stopPropagation();
  handler();
};

/**
 * Instrument inventory. Each row lists every timeframe the instrument is stored
 * in (store order), its providers and range; unknown rows count and sizes
 * render as "—". Rendering is bounded by `hiddenCount` + "Show more".
 */
export function InventoryTable({
  rows,
  totalCount,
  loading,
  selectedKey,
  onSelect,
  onResample,
  onDeleteAll,
  hiddenCount,
  pageSize,
  onShowMore,
}: Readonly<InventoryTableProps>) {
  if (loading && rows.length === 0) {
    return <Spinner label="Loading instruments…" />;
  }
  if (totalCount === 0) {
    return (
      <EmptyState
        title="No stored data yet"
        description="Download data or run a Smart harvest to start the inventory."
      />
    );
  }
  if (rows.length === 0) {
    return <EmptyState title="No instruments match these filters" />;
  }

  return (
    <div className="flex flex-col">
      <Table>
        <THead>
          <tr>
            <Th>Instrument</Th>
            <Th>Provider</Th>
            <Th>Asset class</Th>
            <Th>Timeframes</Th>
            <Th>From</Th>
            <Th>To</Th>
            <Th align="right">Rows</Th>
            <Th align="right">Size</Th>
            <Th>Health</Th>
            <Th align="right">Actions</Th>
          </tr>
        </THead>
        <tbody>
          {rows.map((row) => {
            const group = row.group;
            const selected = row.key === selectedKey;
            return (
              <Tr
                key={row.key}
                onClick={() => onSelect(row)}
                aria-selected={selected}
                className={cn("cursor-pointer", selected && "bg-primary/10")}
              >
                <Td className="font-mono font-semibold">{row.symbol}</Td>
                <Td>
                  <div className="flex flex-wrap gap-1">
                    {row.sources.map((source) => (
                      <Badge key={source} tone="info">
                        {humanizeSource(source)}
                      </Badge>
                    ))}
                  </div>
                </Td>
                <Td className="text-muted-foreground">{row.category}</Td>
                <Td>
                  <div className="flex flex-wrap gap-1">
                    {group.entries.map((entry) => (
                      <Badge key={`${entry.path}:${entry.timeframe}`} className="font-mono">
                        {entry.timeframe}
                      </Badge>
                    ))}
                  </div>
                </Td>
                <Td mono className="text-muted-foreground">{formatDateLabel(group.start)}</Td>
                <Td mono className="text-muted-foreground">{formatDateLabel(group.end)}</Td>
                <Td mono align="right">
                  {group.totalRows === null ? "—" : group.totalRows.toLocaleString("en-US")}
                </Td>
                <Td mono align="right">{formatSizeMB(group.totalSizeMb)}</Td>
                <Td>
                  <ValidationBadge status={group.validation} warningMessage={group.warningMessage} />
                </Td>
                <Td align="right">
                  <div className="flex justify-end gap-1">
                    <Button
                      variant="ghost"
                      size="sm"
                      aria-label={`Resample ${row.symbol}`}
                      onClick={stop(() => onResample(row))}
                      icon={<Waypoints className="h-3.5 w-3.5" />}
                    >
                      Resample
                    </Button>
                    <Button
                      variant="danger"
                      size="icon"
                      aria-label={`Delete all files for ${row.symbol}`}
                      title={`Delete all files for ${row.symbol}`}
                      onClick={stop(() => onDeleteAll(row))}
                    >
                      <Trash2 className="h-3.5 w-3.5" />
                    </Button>
                  </div>
                </Td>
              </Tr>
            );
          })}
        </tbody>
      </Table>
      {hiddenCount > 0 ? (
        <div className="flex items-center justify-between gap-3 border-t border-border px-3 py-2 text-xs text-muted-foreground">
          <span className="tabular-nums">
            Showing {rows.length.toLocaleString("en-US")} of {(rows.length + hiddenCount).toLocaleString("en-US")}
          </span>
          <Button variant="outline" size="sm" onClick={onShowMore}>
            Show {Math.min(hiddenCount, pageSize).toLocaleString("en-US")} more
          </Button>
        </div>
      ) : null}
    </div>
  );
}
