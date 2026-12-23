import {
  Bar,
  BarChart,
  CartesianGrid,
  Legend,
  ResponsiveContainer,
  Tooltip as RechartsTooltip,
  XAxis,
  YAxis,
} from "recharts";

import type { PortfolioContribution } from "../../api/types";
import { CHART_COLORS } from "../../ui";
import { contributionChartData } from "../../lib/portfolioMath";

interface TooltipEntry {
  name?: string;
  value?: number | string | null;
}

function ContributionTooltip({
  active,
  payload,
  label,
}: {
  active?: boolean;
  payload?: readonly TooltipEntry[];
  label?: unknown;
}) {
  if (!active || !payload || payload.length === 0) return null;
  return (
    <div className="rounded-md border border-border bg-card px-3 py-2 text-xs shadow-lg">
      <div className="mb-1 font-medium">{String(label ?? "")}</div>
      {payload.map((entry, index) => (
        <div key={`${entry.name ?? "row"}-${index}`} className="flex justify-between gap-4">
          <span className="text-muted-foreground">{entry.name}</span>
          <span className="font-mono tabular-nums">
            {entry.value == null || !Number.isFinite(Number(entry.value))
              ? "—"
              : `${Number(entry.value).toFixed(2)}%`}
          </span>
        </div>
      ))}
    </div>
  );
}

export function PortfolioContributionChart({
  rows,
}: Readonly<{ rows: PortfolioContribution[] }>) {
  const data = contributionChartData(rows);
  return (
    <div className="h-72 w-full">
      <ResponsiveContainer width="100%" height="100%" minWidth={0} minHeight={1} initialDimension={{ width: 320, height: 240 }}>
        <BarChart data={data} margin={{ top: 8, right: 12, bottom: 4, left: 0 }}>
          <CartesianGrid strokeDasharray="3 3" stroke={CHART_COLORS.grid} />
          <XAxis dataKey="name" stroke={CHART_COLORS.text} tick={{ fill: CHART_COLORS.text, fontSize: 11 }} />
          <YAxis
            stroke={CHART_COLORS.text}
            tick={{ fill: CHART_COLORS.text, fontSize: 11 }}
            tickFormatter={(value: number) => `${value.toFixed(1)}%`}
          />
          <RechartsTooltip content={<ContributionTooltip />} />
          <Legend wrapperStyle={{ fontSize: 11 }} />
          <Bar dataKey="returnPct" name="Return contribution (%)" fill={CHART_COLORS.success} radius={[3, 3, 0, 0]} />
          <Bar dataKey="drawdownPct" name="Drawdown contribution (%)" fill={CHART_COLORS.danger} radius={[3, 3, 0, 0]} />
        </BarChart>
      </ResponsiveContainer>
    </div>
  );
}
