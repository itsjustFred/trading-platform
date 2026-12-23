import type { PortfolioTrade } from "../../api/types";
import { TradeTable } from "../../components/TradeTable";
import { Card, CardBody, CardHeader, EmptyState, ErrorState, Select, Spinner } from "../../ui";
import { mapPortfolioTradeRows } from "../../lib/portfolioMath";

export interface PortfolioTradeFilters {
  strategy: string;
  symbol: string;
  timeframe: string;
}

export function PortfolioTradesTab({
  trades,
  loading,
  error,
  options,
  filters,
  onFilterChange,
  onTradeClick,
}: Readonly<{
  trades: PortfolioTrade[];
  loading: boolean;
  error: string;
  options: { strategies: string[]; symbols: string[]; timeframes: string[] };
  filters: PortfolioTradeFilters;
  onFilterChange: (key: keyof PortfolioTradeFilters, value: string) => void;
  onTradeClick: (trade: PortfolioTrade) => void;
}>) {
  const rows = mapPortfolioTradeRows(trades);
  return (
    <Card>
      <CardHeader
        title="Trades"
        description={`${trades.length} combined trade(s)`}
        actions={
          <div className="flex flex-wrap items-center gap-2">
            <Select
              value={filters.strategy}
              onChange={(event) => onFilterChange("strategy", event.target.value)}
              aria-label="Filter trades by strategy"
              className="h-7 w-auto text-xs"
            >
              <option value="">All strategies</option>
              {options.strategies.map((value) => (
                <option key={value} value={value}>
                  {value}
                </option>
              ))}
            </Select>
            <Select
              value={filters.symbol}
              onChange={(event) => onFilterChange("symbol", event.target.value)}
              aria-label="Filter trades by symbol"
              className="h-7 w-auto text-xs"
            >
              <option value="">All symbols</option>
              {options.symbols.map((value) => (
                <option key={value} value={value}>
                  {value}
                </option>
              ))}
            </Select>
            <Select
              value={filters.timeframe}
              onChange={(event) => onFilterChange("timeframe", event.target.value)}
              aria-label="Filter trades by timeframe"
              className="h-7 w-auto text-xs"
            >
              <option value="">All timeframes</option>
              {options.timeframes.map((value) => (
                <option key={value} value={value}>
                  {value}
                </option>
              ))}
            </Select>
          </div>
        }
      />
      <CardBody className="p-0">
        {loading ? (
          <Spinner label="Loading trades…" />
        ) : error ? (
          <div className="p-4">
            <ErrorState title="Could not load trades" error={error} />
          </div>
        ) : trades.length === 0 ? (
          <EmptyState
            title="No trades"
            description="No combined trades match the selected filters."
          />
        ) : (
          <TradeTable
            trades={rows}
            onTradeClick={(row) => {
              const source = trades.find((item) => String(item.id || "") === row.id);
              if (source) onTradeClick(source);
            }}
          />
        )}
      </CardBody>
    </Card>
  );
}
