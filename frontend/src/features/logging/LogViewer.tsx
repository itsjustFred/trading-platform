import { useMemo, type RefObject } from "react";
import { ChevronDown, ChevronUp } from "lucide-react";
import { useVirtualizer } from "@tanstack/react-virtual";

import { EmptyState, Spinner, cn } from "../../ui";
import type { LogLevel, ParsedLogLine } from "../../lib/logLines.ts";

const LEVEL_TEXT: Record<LogLevel, string> = {
  ERROR: "text-destructive",
  WARNING: "text-warning",
  INFO: "text-primary",
  DEBUG: "text-muted-foreground",
};

/** Same column template for the header and every row, so they line up. */
const ROW_GRID =
  "grid grid-cols-[96px_72px_160px_160px_minmax(360px,1fr)] items-start";

interface EntryRow {
  key: string;
  rowType: "entry" | "detail";
  entry: ParsedLogLine;
  rowId: string;
}

export interface LogViewerProps {
  entries: readonly ParsedLogLine[];
  loading: boolean;
  emptyText: string;
  containerRef: RefObject<HTMLDivElement | null>;
  expandedRows: ReadonlySet<string>;
  onToggleExpanded: (rowId: string) => void;
}

/** Virtualised, monospace log table. Rows with structured data expand in place. */
export function LogViewer({
  entries,
  loading,
  emptyText,
  containerRef,
  expandedRows,
  onToggleExpanded,
}: Readonly<LogViewerProps>) {
  const virtualRows = useMemo<EntryRow[]>(() => {
    const rows: EntryRow[] = [];
    entries.forEach((entry, index) => {
      const rowId = `${index}:${entry.timestampLong}:${entry.module}`;
      rows.push({ key: rowId, rowType: "entry", entry, rowId });
      if (entry.data && expandedRows.has(rowId)) {
        rows.push({ key: `${rowId}:detail`, rowType: "detail", entry, rowId });
      }
    });
    return rows;
  }, [entries, expandedRows]);

  const virtualizer = useVirtualizer({
    count: virtualRows.length,
    getScrollElement: () => containerRef.current,
    estimateSize: (index) => (virtualRows[index]?.rowType === "detail" ? 190 : 30),
    measureElement: (element) => element?.getBoundingClientRect().height ?? 0,
    overscan: 15,
  });

  const showBody = !loading && entries.length > 0;

  return (
    <div className="flex min-h-0 flex-1 flex-col overflow-hidden rounded-md border border-border bg-background">
      <div ref={containerRef} className="min-h-0 flex-1 overflow-auto">
        <div className="min-w-[1000px]">
          <div
            className={cn(
              ROW_GRID,
              "sticky top-0 z-[1] h-8 border-b border-border bg-card text-[10px] font-medium uppercase tracking-wider text-muted-foreground",
            )}
          >
            <div className="px-3 py-2">Time</div>
            <div className="px-3 py-2">Level</div>
            <div className="px-3 py-2">Module</div>
            <div className="px-3 py-2">Function</div>
            <div className="px-3 py-2">Message</div>
          </div>

          {loading ? <Spinner label="Loading logs…" /> : null}
          {!loading && entries.length === 0 ? (
            <EmptyState title={emptyText} className="py-12" />
          ) : null}

          {showBody ? (
            <div className="relative" style={{ height: `${virtualizer.getTotalSize()}px` }}>
              {virtualizer.getVirtualItems().map((item) => {
                const row = virtualRows[item.index];
                if (!row) return null;
                const offset = { transform: `translateY(${item.start}px)` };

                if (row.rowType === "detail") {
                  return (
                    <div
                      key={row.key}
                      data-index={item.index}
                      ref={virtualizer.measureElement}
                      className="absolute left-0 top-0 w-full border-b border-border/50 bg-card/60 p-3"
                      style={offset}
                    >
                      <div className="grid gap-1.5 font-mono text-[11px] text-muted-foreground">
                        <div>
                          <span className="text-muted-foreground/70">Timestamp:</span>{" "}
                          <span className="text-foreground">{row.entry.timestampLong}</span>
                        </div>
                        <div>
                          <span className="text-muted-foreground/70">Format:</span>{" "}
                          <span className="text-foreground">{row.entry.isJson ? "JSON" : "Plain text"}</span>
                        </div>
                        <pre className="m-0 whitespace-pre-wrap break-words rounded-md border border-border bg-background p-2.5 text-primary">
                          {JSON.stringify(row.entry.data, null, 2)}
                        </pre>
                      </div>
                    </div>
                  );
                }

                const expandable = row.entry.data !== null;
                const expanded = expandedRows.has(row.rowId);
                return (
                  <div
                    key={row.key}
                    data-index={item.index}
                    ref={virtualizer.measureElement}
                    role="button"
                    tabIndex={0}
                    aria-expanded={expandable ? expanded : undefined}
                    onClick={() => {
                      if (expandable) onToggleExpanded(row.rowId);
                    }}
                    onKeyDown={(event) => {
                      if (expandable && (event.key === "Enter" || event.key === " ")) {
                        event.preventDefault();
                        onToggleExpanded(row.rowId);
                      }
                    }}
                    className={cn(
                      ROW_GRID,
                      "absolute left-0 top-0 w-full border-b border-border/40 font-mono text-xs hover:bg-accent/40",
                      expandable ? "cursor-pointer" : "cursor-default",
                    )}
                    style={offset}
                  >
                    <div className="whitespace-nowrap px-3 py-1.5 tabular-nums text-muted-foreground">
                      {row.entry.timestampShort}
                    </div>
                    <div className={cn("whitespace-nowrap px-3 py-1.5 font-semibold", LEVEL_TEXT[row.entry.level])}>
                      {row.entry.level}
                    </div>
                    <div className="truncate px-3 py-1.5 text-foreground/80">{row.entry.module}</div>
                    <div className="truncate px-3 py-1.5 text-muted-foreground">{row.entry.func}</div>
                    <div className="flex items-start gap-1.5 break-words px-3 py-1.5 text-foreground">
                      <span className="min-w-0 whitespace-pre-wrap break-words">{row.entry.message}</span>
                      {expandable ? (
                        expanded ? (
                          <ChevronUp aria-hidden className="mt-0.5 h-3 w-3 shrink-0 text-primary" />
                        ) : (
                          <ChevronDown aria-hidden className="mt-0.5 h-3 w-3 shrink-0 text-primary" />
                        )
                      ) : null}
                    </div>
                  </div>
                );
              })}
            </div>
          ) : null}
        </div>
      </div>
    </div>
  );
}
