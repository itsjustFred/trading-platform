import type { MouseEvent } from "react";
import { Link } from "react-router-dom";
import { Trash2 } from "lucide-react";

import type { PortfolioSummary, PortfoliosSortField } from "../../api/types";
import { Badge, SortTh, Table, Td, Th, THead, Tr } from "../../ui";
import { formatFixed, formatPercent, formatSignedPercent } from "../../lib/statFormat";
import { formatPValue } from "../../utils/stats";
import { countNoun } from "../../lib/countNoun";
import { portfolioSummaryMetrics, summaryChips, summaryComponentCount } from "../../lib/portfolioMath";
import { Sparkline } from "../../components/Sparkline";

function createdDate(value: string): string {
  if (!value) return "—";
  const parsed = Date.parse(value);
  if (!Number.isFinite(parsed)) return value;
  return new Date(parsed).toISOString().slice(0, 10);
}

function signedTone(value: number | null): string {
  if (value == null || value === 0) return "text-muted-foreground";
  return value > 0 ? "text-success" : "text-destructive";
}

function Chips({ portfolio }: Readonly<{ portfolio: PortfolioSummary }>) {
  const chips = summaryChips(portfolio);
  const entries = [
    ...chips.strategies.map((label) => ({ label, kind: "strategy" })),
    ...chips.symbols.map((label) => ({ label, kind: "symbol" })),
  ];
  if (entries.length === 0) {
    const count = summaryComponentCount(portfolio);
    return count == null ? (
      <span className="text-muted-foreground">—</span>
    ) : (
      <span className="text-muted-foreground">{countNoun(count, "strategy")}</span>
    );
  }
  const visible = entries.slice(0, 4);
  const hidden = entries.length - visible.length;
  return (
    <div className="flex max-w-56 flex-wrap items-center gap-1">
      {visible.map((entry) => (
        <Badge key={`${entry.kind}-${entry.label}`} tone={entry.kind === "strategy" ? "info" : "neutral"}>
          {entry.label}
        </Badge>
      ))}
      {hidden > 0 ? <Badge tone="neutral">+{hidden}</Badge> : null}
    </div>
  );
}

export function PortfolioListTable({
  portfolios,
  selectedIds,
  onToggleSelect,
  onDelete,
  sortBy,
  sortOrder,
  onSort,
}: Readonly<{
  portfolios: PortfolioSummary[];
  selectedIds: ReadonlySet<string>;
  onToggleSelect: (id: string) => void;
  onDelete: (id: string, event: MouseEvent) => void;
  sortBy: PortfoliosSortField;
  sortOrder: "asc" | "desc";
  onSort: (field: PortfoliosSortField) => void;
}>) {
  return (
    <Table>
      <THead>
        <tr>
          <Th className="w-8" />
          <Th>Name</Th>
          <Th align="right">Components</Th>
          <Th>Strategies / symbols</Th>
          <SortTh label="Return" sortKey="total_return" activeKey={sortBy} dir={sortOrder} onSort={onSort} align="right" />
          <SortTh label="CAGR" sortKey="cagr" activeKey={sortBy} dir={sortOrder} onSort={onSort} align="right" />
          <SortTh label="Sharpe" sortKey="sharpe_ratio" activeKey={sortBy} dir={sortOrder} onSort={onSort} align="right" title="Sharpe (higher = better)" />
          <SortTh label="PSR" sortKey="psr" activeKey={sortBy} dir={sortOrder} onSort={onSort} align="right" title="Probability of Sharpe ratio (higher = better)" />
          <SortTh label="p-value" sortKey="p_value" activeKey={sortBy} dir={sortOrder} onSort={onSort} align="right" title="p-value (lower = better)" />
          <SortTh label="Max DD" sortKey="max_drawdown" activeKey={sortBy} dir={sortOrder} onSort={onSort} align="right" title="Max drawdown (lower = better)" />
          <SortTh label="Trades" sortKey="trade_count" activeKey={sortBy} dir={sortOrder} onSort={onSort} align="right" />
          <SortTh label="Created" sortKey="created_at" activeKey={sortBy} dir={sortOrder} onSort={onSort} align="right" />
          <Th>Equity</Th>
          <Th className="w-10" />
        </tr>
      </THead>
      <tbody>
        {portfolios.map((portfolio) => {
          const id = String(portfolio.id);
          const name = portfolio.name || id;
          const metrics = portfolioSummaryMetrics(portfolio);
          const componentCount = Number(portfolio.strategy_count);
          const preview = portfolio.equity_mini;
          return (
            <Tr key={id}>
              <Td>
                <input
                  type="checkbox"
                  checked={selectedIds.has(id)}
                  onChange={() => onToggleSelect(id)}
                  aria-label={`Select portfolio ${name}`}
                  className="h-3.5 w-3.5 cursor-pointer accent-[var(--color-primary)]"
                />
              </Td>
              <Td>
                <Link
                  to={`/portfolios/${encodeURIComponent(id)}`}
                  className="font-medium text-foreground hover:text-primary"
                >
                  {name}
                </Link>
              </Td>
              <Td align="right" mono>
                {Number.isFinite(componentCount) ? componentCount : "—"}
              </Td>
              <Td>
                <Chips portfolio={portfolio} />
              </Td>
              <Td align="right" mono className={signedTone(metrics.totalReturn)}>
                {formatSignedPercent(metrics.totalReturn, 1)}
              </Td>
              <Td align="right" mono className={signedTone(metrics.cagr)}>
                {formatSignedPercent(metrics.cagr, 1)}
              </Td>
              <Td align="right" mono className={signedTone(metrics.sharpe)}>
                {formatFixed(metrics.sharpe, 2)}
              </Td>
              <Td align="right" mono>
                {formatPercent(metrics.psr, 0)}
              </Td>
              <Td
                align="right"
                mono
                className={
                  metrics.pValue == null
                    ? "text-muted-foreground"
                    : metrics.pValue < 0.05
                      ? "text-success"
                      : "text-destructive"
                }
              >
                {metrics.pValue == null ? "—" : formatPValue(metrics.pValue)}
              </Td>
              <Td align="right" mono className="text-destructive">
                {metrics.maxDrawdown == null
                  ? "—"
                  : formatPercent(-metrics.maxDrawdown, 1)}
              </Td>
              <Td align="right" mono>
                {metrics.trades == null
                  ? "—"
                  : Math.trunc(metrics.trades).toLocaleString("en-US")}
              </Td>
              <Td align="right" mono className="text-muted-foreground">
                {createdDate(portfolio.created_at)}
              </Td>
              <Td>
                {Array.isArray(preview) && preview.length > 1 ? (
                  <Sparkline data={preview} width={96} height={28} />
                ) : null}
              </Td>
              <Td>
                <button
                  type="button"
                  aria-label={`Delete portfolio ${name}`}
                  onClick={(event) => onDelete(id, event)}
                  className="cursor-pointer rounded p-1 text-muted-foreground hover:bg-destructive/15 hover:text-destructive"
                >
                  <Trash2 className="h-3.5 w-3.5" />
                </button>
              </Td>
            </Tr>
          );
        })}
        {portfolios.length === 0 ? (
          <Tr>
            <Td colSpan={14} className="text-center text-muted-foreground">
              No portfolios match the current search.
            </Td>
          </Tr>
        ) : null}
      </tbody>
    </Table>
  );
}
