import { useMemo } from "react";
import type { ColDef, RowClickedEvent, ValueFormatterParams } from "ag-grid-community";
import { AllCommunityModule } from "ag-grid-community";
import { AgGridReact } from "ag-grid-react";
import "ag-grid-community/styles/ag-grid.css";
import "ag-grid-community/styles/ag-theme-alpine.css";

import { formatTradePrice, formatTradeSize } from "../lib/tradeFormat";
import { formatSignedPercent, formatSignedUsd } from "../lib/statFormat";

export interface TradeTableRow {
  id: string;
  date?: string;
  time: string;
  entryTime?: string | null;
  exitTime?: string | null;
  strategy?: string;
  symbol: string;
  side: string;
  signalSource?: string | null;
  signalTime?: string | null;
  fillLagSec?: number | null;
  size?: number | null;
  entryPrice?: number | null;
  exitPrice?: number | null;
  processorStopLoss?: number | null;
  processorTakeProfit?: number | null;
  pnl?: number | null;
  pnlPct?: number | null;
  exitReason?: string | null;
  duration?: string | null;
}

interface TradeTableProps {
  trades: TradeTableRow[];
  onTradeClick?: (trade: TradeTableRow) => void;
  showSignalColumns?: boolean;
}

function toFiniteNumber(value: unknown): number | null {
  if (typeof value === "number" && Number.isFinite(value)) {
    return value;
  }
  if (typeof value === "string") {
    const parsed = Number(value);
    if (Number.isFinite(parsed)) {
      return parsed;
    }
  }
  return null;
}

function formatTimestamp(value: string): string {
  if (!value) return "—";
  const parsed = Date.parse(value);
  if (!Number.isFinite(parsed)) {
    return value;
  }
  return new Date(parsed).toISOString().slice(0, 19).replace("T", " ");
}

/** `2018-03-25 00:00`: UTC to the minute, the column header carries the "(UTC)". */
function formatUtcMinute(value: string): string {
  if (!value) return "—";
  const parsed = Date.parse(value);
  if (!Number.isFinite(parsed)) {
    return value;
  }
  return new Date(parsed).toISOString().slice(0, 16).replace("T", " ");
}

function formatLag(value: unknown): string {
  const numeric = toFiniteNumber(value);
  if (numeric == null || numeric < 0) return "—";
  const seconds = Math.trunc(numeric);
  if (seconds < 60) return `${seconds}s`;
  const minutes = Math.trunc(seconds / 60);
  const rest = seconds % 60;
  if (minutes < 60) return `${minutes}m ${rest}s`;
  const hours = Math.trunc(minutes / 60);
  const restMinutes = minutes % 60;
  return `${hours}h ${restMinutes}m`;
}

const pnlCellStyle = (value: unknown) => {
  const numeric = toFiniteNumber(value);
  if (numeric == null || numeric === 0) {
    return undefined;
  }
  return {
    color: numeric > 0 ? "#3fb950" : "#f85149",
    fontWeight: 700,
  };
};

export function TradeTable({
  trades,
  onTradeClick,
  showSignalColumns = false,
}: Readonly<TradeTableProps>) {
  // Signal SL/TP only exist for signal-driven trades: hide the pair when no row has one.
  const hasProtection = useMemo(
    () =>
      trades.some(
        (trade) =>
          toFiniteNumber(trade.processorStopLoss) !== null ||
          toFiniteNumber(trade.processorTakeProfit) !== null,
      ),
    [trades],
  );
  const columnDefs = useMemo<ColDef<TradeTableRow>[]>(
    () => {
      const signalColumns: ColDef<TradeTableRow>[] = showSignalColumns
        ? [
            {
              field: "signalSource",
              headerName: "Signal Source",
              minWidth: 150,
              flex: 1.1,
              valueFormatter: (params: ValueFormatterParams<TradeTableRow>) =>
                String(params.value ?? "").trim() || "—",
            },
            {
              field: "signalTime",
              headerName: "Signal Time",
              minWidth: 150,
              flex: 1.05,
              valueFormatter: (params: ValueFormatterParams<TradeTableRow>) =>
                formatTimestamp(String(params.value ?? "")),
            },
            {
              field: "fillLagSec",
              headerName: "Fill Lag",
              minWidth: 105,
              flex: 0.8,
              type: "numericColumn",
              valueFormatter: (params: ValueFormatterParams<TradeTableRow>) =>
                formatLag(params.value),
            },
          ]
        : [];

      const protectionColumns: ColDef<TradeTableRow>[] = hasProtection
        ? [
          {
              field: "processorStopLoss",
              headerName: "Signal SL",
              minWidth: 120,
              flex: 0.9,
              type: "numericColumn",
              valueFormatter: (params: ValueFormatterParams<TradeTableRow>) =>
                formatTradePrice(params.value),
            },
            {
              field: "processorTakeProfit",
              headerName: "Signal TP",
              minWidth: 120,
              flex: 0.9,
              type: "numericColumn",
              valueFormatter: (params: ValueFormatterParams<TradeTableRow>) =>
                formatTradePrice(params.value),
            },
          ]
        : [];

      return [
        {
          field: "entryTime",
          headerName: "Entry (UTC)",
          minWidth: 150,
          flex: 1,
          valueFormatter: (params: ValueFormatterParams<TradeTableRow>) =>
            formatUtcMinute(String(params.value ?? "")),
        },
        {
          field: "exitTime",
          headerName: "Exit (UTC)",
          minWidth: 150,
          flex: 1,
          valueFormatter: (params: ValueFormatterParams<TradeTableRow>) =>
            formatUtcMinute(String(params.value ?? "")),
        },
        {
          field: "strategy",
          tooltipField: "strategy",
          headerName: "Strategy",
          minWidth: 140,
          flex: 1.6,
          valueFormatter: (params: ValueFormatterParams<TradeTableRow>) =>
            String(params.value ?? "").trim() || "—",
        },
        {
          field: "symbol",
          headerName: "Symbol",
          minWidth: 90,
          flex: 0.8,
          valueFormatter: (params: ValueFormatterParams<TradeTableRow>) =>
            String(params.value ?? "").toUpperCase(),
        },
        {
          field: "side",
          headerName: "Side",
          minWidth: 80,
          flex: 0.7,
          valueFormatter: (params: ValueFormatterParams<TradeTableRow>) =>
            String(params.value ?? "").toUpperCase(),
        },
        ...signalColumns,
        {
          field: "size",
          headerName: "Size",
          minWidth: 85,
          flex: 0.9,
          type: "numericColumn",
          valueFormatter: (params: ValueFormatterParams<TradeTableRow>) =>
            formatTradeSize(params.value),
        },
        {
          field: "entryPrice",
          headerName: "Entry Price",
          minWidth: 100,
          flex: 0.95,
          type: "numericColumn",
          valueFormatter: (params: ValueFormatterParams<TradeTableRow>) =>
            formatTradePrice(params.value),
        },
        {
          field: "exitPrice",
          headerName: "Exit Price",
          minWidth: 100,
          flex: 0.95,
          type: "numericColumn",
          valueFormatter: (params: ValueFormatterParams<TradeTableRow>) =>
            formatTradePrice(params.value),
        },
        {
          field: "pnl",
          headerName: "P&L",
          minWidth: 100,
          flex: 0.95,
          type: "numericColumn",
          valueFormatter: (params: ValueFormatterParams<TradeTableRow>) =>
            formatSignedUsd(toFiniteNumber(params.value)),
          cellStyle: (params) => pnlCellStyle(params.value),
        },
        {
          field: "pnlPct",
          headerName: "P&L%",
          minWidth: 80,
          flex: 0.8,
          type: "numericColumn",
          valueFormatter: (params: ValueFormatterParams<TradeTableRow>) =>
            formatSignedPercent(toFiniteNumber(params.value)),
          cellStyle: (params) => pnlCellStyle(params.value),
        },
        ...protectionColumns,
        {
          field: "exitReason",
          headerName: "Exit Reason",
          minWidth: 100,
          flex: 1.2,
          valueFormatter: (params: ValueFormatterParams<TradeTableRow>) =>
            String(params.value ?? "").trim() || "—",
        },
      ];
    },
    [showSignalColumns, hasProtection],
  );

  return (
    <div
      className="ag-theme-alpine-dark"
      style={{
        width: "100%",
        height: "560px",
        borderRadius: "8px",
        overflow: "hidden",
        "--ag-cell-horizontal-padding": "10px",
      } as React.CSSProperties}
    >
      <AgGridReact<TradeTableRow>
        modules={[AllCommunityModule]}
        theme="legacy"
        rowData={trades}
        columnDefs={columnDefs}
        defaultColDef={{
          sortable: true,
          resizable: true,
          filter: false,
          suppressHeaderMenuButton: true,
        }}
        animateRows
        tooltipShowDelay={300}
        rowHeight={36}
        pagination
        paginationPageSize={50}
        paginationPageSizeSelector={[25, 50, 100, 200]}
        onRowClicked={(event: RowClickedEvent<TradeTableRow>) => {
          if (!event.data || !onTradeClick) return;
          onTradeClick(event.data);
        }}
        getRowId={(params) => params.data.id}
        suppressMovableColumns
      />
    </div>
  );
}
