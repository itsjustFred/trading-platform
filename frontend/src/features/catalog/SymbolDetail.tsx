import type { MouseEvent } from "react";
import { Download, Trash2, Waypoints, Sparkles, X } from "lucide-react";

import { Badge, Button, Card, CardBody, CardHeader, EmptyState, Table, Td, Th, THead, Tr } from "../../ui";
import { formatDateLabel, formatSizeMB, humanizeSource } from "../../lib/dataCatalog.ts";
import type { DataSymbolEntry } from "../../api/types";
import { ValidationBadge } from "./ValidationBadge";
import type { SymbolGroup, SymbolTableRow } from "./types";

export interface SymbolDetailProps {
  category: string;
  group: SymbolGroup;
  rows: readonly SymbolTableRow[];
  onDownload: () => void;
  onResample: () => void;
  onHarvest: () => void;
  onDeleteAll: () => void;
  onDeleteRow: (entry: DataSymbolEntry, event: MouseEvent<HTMLButtonElement>) => void;
  onClose: () => void;
}

/** Detail card for the selected instrument: one row per stored file. */
export function SymbolDetail({
  category,
  group,
  rows,
  onDownload,
  onResample,
  onHarvest,
  onDeleteAll,
  onDeleteRow,
  onClose,
}: Readonly<SymbolDetailProps>) {
  const sourceLabel = group.sources.map(humanizeSource).join(", ") || "Unknown source";
  return (
    <Card>
      <CardHeader
        title={<span className="font-mono">{group.symbol}</span>}
        description={`${category} · ${sourceLabel}`}
        actions={
          <div className="flex flex-wrap items-center gap-2">
            <Button variant="primary" onClick={onDownload} icon={<Download className="h-3.5 w-3.5" />}>
              Download
            </Button>
            <Button variant="outline" onClick={onResample} icon={<Waypoints className="h-3.5 w-3.5" />}>
              Resample
            </Button>
            <Button variant="outline" onClick={onHarvest} icon={<Sparkles className="h-3.5 w-3.5" />}>
              Smart harvest
            </Button>
            <Button variant="danger" onClick={onDeleteAll} icon={<Trash2 className="h-3.5 w-3.5" />}>
              Delete all
            </Button>
            <Button variant="ghost" size="icon" aria-label="Close instrument detail" onClick={onClose}>
              <X className="h-3.5 w-3.5" />
            </Button>
          </div>
        }
      />
      <CardBody className="p-0">
        {rows.length === 0 ? (
          <EmptyState title="No stored files for this instrument" />
        ) : (
          <Table>
            <THead>
              <tr>
                <Th>Timeframe</Th>
                <Th>Source</Th>
                <Th>Asset class</Th>
                <Th>From</Th>
                <Th>To</Th>
                <Th align="right">Rows</Th>
                <Th align="right">Size</Th>
                <Th>Health</Th>
                <Th align="right">Actions</Th>
              </tr>
            </THead>
            <tbody>
              {rows.map((row) => (
                <Tr key={row.id}>
                  <Td className="font-mono">
                    <div className="flex items-center gap-2">
                      {row.timeframe}
                      {row.twoSided ? <Badge tone="violet">Bid/Ask</Badge> : null}
                    </div>
                  </Td>
                  <Td>{humanizeSource(row.source)}</Td>
                  <Td className="text-muted-foreground">{row.assetClass || "—"}</Td>
                  <Td mono className="text-muted-foreground">{formatDateLabel(row.start)}</Td>
                  <Td mono className="text-muted-foreground">{formatDateLabel(row.end)}</Td>
                  <Td mono align="right">{row.rows === null ? "—" : row.rows.toLocaleString("en-US")}</Td>
                  <Td mono align="right">{formatSizeMB(row.size_mb)}</Td>
                  <Td>
                    <ValidationBadge status={row.validation} warningMessage={row.warningMessage} />
                  </Td>
                  <Td align="right">
                    {row.entry.repo ? (
                      <span className="text-muted-foreground">—</span>
                    ) : (
                      <Button
                        variant="danger"
                        size="icon"
                        aria-label={`Delete ${row.timeframe} file`}
                        title={`Delete ${row.timeframe}`}
                        onClick={(event) => onDeleteRow(row.entry, event)}
                      >
                        <Trash2 className="h-3.5 w-3.5" />
                      </Button>
                    )}
                  </Td>
                </Tr>
              ))}
            </tbody>
          </Table>
        )}
      </CardBody>
    </Card>
  );
}
