import { Link } from "react-router-dom";

import type { StrategyBacktestRow } from "../../lib/strategyList";
import { buildStrategyMatrix } from "../../lib/strategyList";
import { formatFixed } from "../../lib/statFormat";
import { EmptyState, Table, THead, Th, Tr, Td } from "../../ui";

/**
 * Symbol x timeframe grid of the best Sharpe per cell. Each cell with a run
 * links to that backtest; an empty cell shows "—" and a small Run link that
 * starts a backtest for the exact symbol and timeframe.
 */
export function StrategyMatrix({
  backtests,
  strategySlug,
}: {
  backtests: readonly StrategyBacktestRow[];
  strategySlug: string;
}) {
  const matrix = buildStrategyMatrix(backtests);

  if (backtests.length === 0) {
    return (
      <EmptyState
        title="No backtests to map yet"
        description="Run this strategy on a symbol and timeframe to fill the matrix."
      />
    );
  }

  const runHref = (symbol: string, timeframe: string) =>
    `/backtests/new?strategy=${encodeURIComponent(strategySlug)}&symbol=${encodeURIComponent(symbol)}&timeframe=${encodeURIComponent(timeframe)}`;

  return (
    <div className="flex flex-col gap-2">
      <Table>
        <THead>
          <tr>
            <Th>Symbol</Th>
            {matrix.timeframes.map((timeframe) => (
              <Th key={timeframe} align="center">
                {timeframe}
              </Th>
            ))}
          </tr>
        </THead>
        <tbody>
          {matrix.symbols.map((symbol, symbolIndex) => (
            <Tr key={symbol}>
              <Td className="font-mono text-xs">{symbol}</Td>
              {matrix.timeframes.map((timeframe, timeframeIndex) => {
                const cell = matrix.cells[symbolIndex]?.[timeframeIndex];
                if (!cell) return <Td key={timeframe} align="center" mono>—</Td>;
                return (
                  <Td key={timeframe} align="center" mono>
                    <div className="flex items-center justify-center gap-1.5">
                      {cell.hasRun && cell.backtestId ? (
                        <Link
                          to={`/backtests/${encodeURIComponent(cell.backtestId)}`}
                          title="Open this backtest"
                          className="rounded px-1 py-0.5 font-mono text-xs tabular-nums text-foreground hover:bg-accent hover:text-primary"
                        >
                          {formatFixed(cell.sharpe, 2)}
                        </Link>
                      ) : (
                        <span
                          className="text-muted-foreground"
                          title={
                            cell.hasRun
                              ? "A run exists but its Sharpe was not measured"
                              : "No run for this symbol and timeframe"
                          }
                        >
                          {formatFixed(cell.sharpe, 2)}
                        </span>
                      )}
                      {!cell.hasRun ? (
                        <Link
                          to={runHref(symbol, timeframe)}
                          className="text-[10px] text-primary hover:underline"
                        >
                          Run
                        </Link>
                      ) : null}
                    </div>
                  </Td>
                );
              })}
            </Tr>
          ))}
        </tbody>
      </Table>
      <p className="text-[11px] text-muted-foreground">
        Best Sharpe per symbol and timeframe. A cell with a run links to that
        backtest; “Run” starts one for an empty cell.
      </p>
    </div>
  );
}
