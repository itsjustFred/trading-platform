import { useEffect, useMemo, useState } from "react";
import { Link, useNavigate, useSearchParams } from "react-router-dom";
import { ArrowLeft } from "lucide-react";
import {
  Bar,
  BarChart,
  CartesianGrid,
  Legend,
  Line,
  LineChart,
  ResponsiveContainer,
  Tooltip,
  XAxis,
  YAxis,
} from "recharts";

import { compareBacktests } from "../api/client";
import type { BacktestCompareSide, BacktestsCompareResponse } from "../api/types";
import { formatUsd } from "../lib/statFormat";
import { describeError } from "../lib/errorMessage";
import {
  COMPARE_METRICS,
  COMPARE_SELECTION_ERROR,
  compareMetricRow,
  equityOverlayRows,
  formatCompareDelta,
  formatCompareValue,
  parseCompareIds,
  tradeDistributionRows,
} from "../lib/compareView";
import {
  Button,
  Card,
  CardBody,
  CardHeader,
  CHART_COLORS,
  ErrorState,
  Notice,
  PageBody,
  PageHeader,
  Spinner,
  Table,
  Td,
  Th,
  THead,
  Tr,
  TONE_TEXT,
} from "../ui";

/** Series colour and matching token classes, by side: first = primary, second = success. */
const SIDES = [
  { color: CHART_COLORS.primary, text: "text-primary", border: "border-primary" },
  { color: CHART_COLORS.success, text: "text-success", border: "border-success" },
] as const;

const GRID_STROKE = CHART_COLORS.grid;
const AXIS = { stroke: CHART_COLORS.text, tick: { fontSize: 11, fill: CHART_COLORS.text } };

function SideIdentity({ side, index }: Readonly<{ side: BacktestCompareSide; index: 0 | 1 }>) {
  const style = SIDES[index];
  return (
    <div className={`rounded-md border border-border border-l-2 bg-card p-3.5 ${style.border}`}>
      <div className={`text-sm font-semibold ${style.text}`}>{side.name || side.id}</div>
      <div className="mt-1 text-xs text-muted-foreground">
        {side.symbols.join(", ") || "No symbol"} · {side.timeframe || "—"} · {side.engine}
      </div>
    </div>
  );
}

function ComparisonTable({ data }: Readonly<{ data: BacktestsCompareResponse }>) {
  return (
    <Card>
      <CardHeader title="Side-by-side statistics" description="Delta = second − first" />
      <CardBody className="p-0">
        <Table>
          <THead>
            <Tr>
              <Th>Metric</Th>
              <Th align="right">{data.backtest1.name || data.backtest1.id}</Th>
              <Th align="right">{data.backtest2.name || data.backtest2.id}</Th>
              <Th align="right">Delta</Th>
            </Tr>
          </THead>
          <tbody>
            {COMPARE_METRICS.map((metric) => {
              const row = compareMetricRow(data.backtest1, data.backtest2, metric);
              return (
                <Tr key={metric.key}>
                  <Td>
                    {metric.label}
                    <span className="ml-2 text-[10px] uppercase tracking-wider text-muted-foreground">
                      {metric.better === "higher" ? "higher wins" : "lower wins"}
                    </span>
                  </Td>
                  <Td align="right" mono>
                    {formatCompareValue(row.left, metric)}
                  </Td>
                  <Td align="right" mono>
                    {formatCompareValue(row.right, metric)}
                  </Td>
                  <Td align="right" mono className={TONE_TEXT[row.tone]}>
                    {formatCompareDelta(row.delta, metric)}
                  </Td>
                </Tr>
              );
            })}
          </tbody>
        </Table>
      </CardBody>
    </Card>
  );
}

function ComparisonCharts({ data }: Readonly<{ data: BacktestsCompareResponse }>) {
  const equityRows = useMemo(
    () => equityOverlayRows(data.backtest1.equity_curve || [], data.backtest2.equity_curve || []),
    [data],
  );
  const distributionRows = useMemo(
    () => tradeDistributionRows(data.backtest1.trade_distribution, data.backtest2.trade_distribution),
    [data],
  );
  const names = [data.backtest1.name || data.backtest1.id, data.backtest2.name || data.backtest2.id] as const;

  return (
    <div className="grid grid-cols-1 gap-3 xl:grid-cols-2">
      <Card className="xl:col-span-2">
        <CardHeader title="Equity overlay" />
        <CardBody>
          <div className="h-[340px] w-full">
            <ResponsiveContainer width="100%" height="100%" minWidth={0} minHeight={1} initialDimension={{ width: 320, height: 240 }}>
              <LineChart data={equityRows}>
                <CartesianGrid strokeDasharray="3 3" stroke={GRID_STROKE} />
                <XAxis dataKey="label" minTickGap={30} {...AXIS} />
                <YAxis {...AXIS} domain={["auto", "auto"]} tickFormatter={(value: number) => formatUsd(value, 0)} width={80} />
                <Tooltip />
                <Legend itemSorter={null} />
                <Line type="monotone" dataKey="first" stroke={SIDES[0].color} dot={false} strokeWidth={2} name={names[0]} />
                <Line type="monotone" dataKey="second" stroke={SIDES[1].color} dot={false} strokeWidth={2} name={names[1]} />
              </LineChart>
            </ResponsiveContainer>
          </div>
        </CardBody>
      </Card>
      <Card className="xl:col-span-2">
        <CardHeader title="Trade distribution" />
        <CardBody>
          <div className="h-[280px] w-full">
            <ResponsiveContainer width="100%" height="100%" minWidth={0} minHeight={1} initialDimension={{ width: 320, height: 240 }}>
              <BarChart data={distributionRows}>
                <CartesianGrid strokeDasharray="3 3" stroke={GRID_STROKE} />
                <XAxis dataKey="name" {...AXIS} />
                <YAxis {...AXIS} />
                <Tooltip />
                <Legend itemSorter={null} />
                <Bar dataKey="first" fill={SIDES[0].color} name={names[0]} radius={[4, 4, 0, 0]} />
                <Bar dataKey="second" fill={SIDES[1].color} name={names[1]} radius={[4, 4, 0, 0]} />
              </BarChart>
            </ResponsiveContainer>
          </div>
        </CardBody>
      </Card>
    </div>
  );
}

export function ComparePage() {
  const [params] = useSearchParams();
  const navigate = useNavigate();
  // Results and failures are stored with the ids they belong to, so the
  // loading/error/data shown for the current selection is derived rather than
  // mirrored into state by the fetch effect.
  const [result, setResult] = useState<{ key: string; data: BacktestsCompareResponse } | null>(null);
  const [failure, setFailure] = useState<{ key: string; message: string } | null>(null);

  const idsKey = params.get("ids") || "";
  const ids = useMemo(() => parseCompareIds(idsKey), [idsKey]);
  const selectionValid = ids.length === 2;
  const data = result?.key === idsKey ? result.data : null;
  const fetchError = failure?.key === idsKey ? failure.message : "";
  const loading = selectionValid && data === null && fetchError === "";

  useEffect(() => {
    if (!selectionValid) {
      return;
    }
    let cancelled = false;
    compareBacktests(ids)
      .then((payload) => {
        if (cancelled) return;
        setResult({ key: idsKey, data: payload });
        setFailure(null);
      })
      .catch((error_: unknown) => {
        if (cancelled) return;
        setFailure({
          key: idsKey,
          message: describeError(error_, "Could not load comparison data"),
        });
      });
    return () => {
      cancelled = true;
    };
  }, [ids, idsKey, selectionValid]);

  const backButton = (
    <Button variant="ghost" size="sm" icon={<ArrowLeft className="h-3.5 w-3.5" />} onClick={() => navigate(-1)}>
      Back
    </Button>
  );

  return (
    <div className="flex min-h-full flex-col">
      <PageHeader
        title="Backtest comparison"
        description={ids.length > 0 ? ids.join(" vs ") : "Pick two backtests from the list to compare them."}
        breadcrumb={<Link to="/backtests" className="hover:text-foreground">Backtests</Link>}
        actions={backButton}
      />
      <PageBody>
        {!selectionValid ? <Notice tone="warning">{COMPARE_SELECTION_ERROR}</Notice> : null}
        {selectionValid && loading ? <Spinner label="Loading comparison…" /> : null}
        {selectionValid && fetchError ? (
          <ErrorState title="Could not load the comparison" error={fetchError} />
        ) : null}
        {data ? (
          <>
            <div className="grid grid-cols-1 gap-3 md:grid-cols-2">
              <SideIdentity side={data.backtest1} index={0} />
              <SideIdentity side={data.backtest2} index={1} />
            </div>
            <ComparisonTable data={data} />
            <ComparisonCharts data={data} />
          </>
        ) : null}
      </PageBody>
    </div>
  );
}
