import { memo, useEffect, useMemo, useRef, useState } from "react";
import { Link, useNavigate, useParams } from "react-router-dom";
import { ArrowLeft } from "lucide-react";
import {
  AreaSeries,
  ColorType,
  createChart,
  CrosshairMode,
  LineSeries,
} from "lightweight-charts";
import type { IChartApi, Time } from "lightweight-charts";

import {
  getLiveBalances,
  getLiveStats,
  getLiveTrades,
} from "../api/client";
import type {
  LiveBalanceRecord,
  LiveTradeSlippage,
} from "../api/types";
import { SignalReplayModal } from "../components/SignalReplayModal";
import { TradeTable, type TradeTableRow } from "../components/TradeTable";
import { describeError } from "../lib/errorMessage";
import {
  buildFallbackLiveDetailStats,
  normalizeLiveDetailStats,
  type LiveDetailStats,
} from "../lib/liveDetailStats";
import {
  metricValue,
  missingMetric,
  type MetricValue,
} from "../lib/metricValue";
import { MetricValueText } from "../components/MetricValueText";
import { stringifyUnknownValue } from "../lib/unknownValue";
import { formatPercent, formatSignedUsd, formatUsd } from "../lib/statFormat";
import {
  resolveTradePnl,
  signalPriceIsUsable,
  slippagePnl,
} from "../lib/livePositionMath";

const LIVE_DETAIL_POLL_MS = 30000;

export function LiveDetailPage() {
  const { accountId: rawAccountId } = useParams<{ accountId: string }>();
  const navigate = useNavigate();
  const accountId = decodeURIComponent(rawAccountId ?? "");

  const [balances, setBalances] = useState<LiveBalanceRecord[]>([]);
  const [trades, setTrades] = useState<LiveTradeSlippage[]>([]);
  const [pipValueRequired, setPipValueRequired] = useState(true);
  const [deploymentIds, setDeploymentIds] = useState<string[]>([]);
  const [stats, setStats] = useState<LiveDetailStats>({
    // Unknown until the payload lands: never a measured-looking 0 (G22).
    totalTrades: missingMetric("stats have not loaded yet"),
    winningTrades: missingMetric("stats have not loaded yet"),
    losingTrades: missingMetric("stats have not loaded yet"),
    winRate: missingMetric("stats have not loaded yet"),
    totalPnl: missingMetric("stats have not loaded yet"),
    netPnl: missingMetric("stats have not loaded yet"),
    maxDrawdown: missingMetric("stats have not loaded yet"),
    currentBalance: null,
    currentEquity: null,
  });
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");
  const [replayModalOpen, setReplayModalOpen] = useState(false);

  useEffect(() => {
    if (!accountId) {
      setError("Missing account id");
      setLoading(false);
      return;
    }

    let ignore = false;

    const load = async () => {
      try {
        const [balancesPayload, tradesPayload] = await Promise.all([
          getLiveBalances(accountId),
          getLiveTrades(accountId),
        ]);
        if (ignore) return;

        const sortedTrades = [...tradesPayload.trades].sort(
          (a, b) => b.execution_time - a.execution_time,
        );
        setBalances(balancesPayload.series);
        setTrades(sortedTrades);
        setPipValueRequired(tradesPayload.pip_value_required !== false);
        setDeploymentIds(tradesPayload.deployment_ids);

        try {
          const statsPayload = await getLiveStats(accountId);
          if (ignore) return;
          setStats(
            normalizeLiveDetailStats(
              statsPayload,
              balancesPayload.series,
              sortedTrades,
              tradesPayload.pip_value_required !== false,
            ),
          );
        } catch {
          if (ignore) return;
          setStats(
            buildFallbackLiveDetailStats(
              balancesPayload.series,
              sortedTrades,
              tradesPayload.pip_value_required !== false,
            ),
          );
        }

        setError("");
      } catch (error_: unknown) {
        if (ignore) return;
        const message =
          describeError(error_, "Failed to load live account details");
        setError(message);
      } finally {
        if (!ignore) {
          setLoading(false);
        }
      }
    };

    void load();
    const intervalId = window.setInterval(() => {
      void load();
    }, LIVE_DETAIL_POLL_MS);

    return () => {
      ignore = true;
      window.clearInterval(intervalId);
    };
  }, [accountId]);

  const equitySeries = useMemo(
    () =>
      balances
        .map((item) => ({
          time: item.time as Time,
          equity: asFiniteNumber(item.equity, 0),
          balance: asFiniteNumber(item.balance, 0),
        }))
        .filter((item) => Number.isFinite(item.time)),
    [balances],
  );

  const tradeRows = trades.map<TradeTableRow>((row, index) => {
    const metadata = row.signal_metadata as Record<string, unknown>;
    const metadataPnl = Number(metadata?.pnl ?? Number.NaN);
    const metadataPnlPct = Number(metadata?.pnl_pct ?? Number.NaN);
    const direction = String(row.action || "").toUpperCase();
    // An unknown price has no slippage: its PnL is unknown, not 0 (#124).
    const fallbackPnl = slippagePnl(row, pipValueRequired);
    // An unpriced or mispriced fill (null price, non-positive price, or a
    // verdict like sent_bad/absent) has no measurable PnL: signal metadata
    // must not resurrect a number for it (#124, G22). The entry leg gets the
    // same gate LiveViewer applies — a broker-side close stores
    // theoretical_price 0.0, which is not a price — and an unstated fill
    // size makes the P&L unknown the same way (G22).
    const sizeUsable =
      row.filled_qty !== null && Number.isFinite(row.filled_qty);
    const resolvedPnl =
      sizeUsable && signalPriceIsUsable(row.theoretical_price)
        ? resolveTradePnl(row, metadataPnl, fallbackPnl)
        : null;

    const durationFromMeta = stringifyUnknownMetadata(
      metadata?.duration ?? metadata?.holding_time ?? metadata?.bars_held,
    );

    return {
      id: row.execution_id || row.signal_id || `${row.symbol}-${row.execution_time}-${index}`,
      time: row.execution_timestamp || row.signal_timestamp || "",
      symbol: row.symbol,
      side: direction || "BUY",
      size: Number.isFinite(row.position_size) ? row.position_size : row.filled_qty,
      entryPrice: row.theoretical_price,
      exitPrice: row.actual_price,
      pnl: resolvedPnl,
      // A P&L the fill cannot measure has no measurable percent either.
      pnlPct:
        resolvedPnl !== null && Number.isFinite(metadataPnlPct)
          ? metadataPnlPct
          : null,
      exitReason:
        row.exit_reason ||
        stringifyUnknownMetadata(metadata?.exit_reason ?? metadata?.reason),
      duration: durationFromMeta || null,
    };
  });

  if (loading) {
    return (
      <div style={{ padding: "24px", color: "var(--color-text-muted)" }}>
        Loading live account details...
      </div>
    );
  }

  if (error) {
    return (
      <div style={{ padding: "24px", color: "var(--color-red)" }}>
        Error: {error}
      </div>
    );
  }

  return (
    <div style={{ padding: "24px" }}>
      <SignalReplayModal
        open={replayModalOpen}
        onClose={() => setReplayModalOpen(false)}
        defaultAccountId={accountId}
        onStarted={() => navigate("/backtests")}
      />

      <div
        style={{
          background:
            "linear-gradient(140deg, rgba(14, 165, 233, 0.14), rgba(59, 130, 246, 0.08) 45%, rgba(22, 27, 34, 0.95))",
          border: "1px solid rgba(59, 130, 246, 0.24)",
          borderRadius: "14px",
          padding: "20px",
          marginBottom: "18px",
        }}
      >
        <div
          style={{
            display: "flex",
            alignItems: "center",
            justifyContent: "space-between",
            gap: "12px",
            flexWrap: "wrap",
          }}
        >
            <div style={{ display: "flex", alignItems: "center", gap: "10px" }}>
              <Link
                to="/live"
              style={{
                border: "1px solid rgba(59, 130, 246, 0.3)",
                background: "rgba(59, 130, 246, 0.1)",
                color: "#bfdbfe",
                width: "34px",
                height: "34px",
                borderRadius: "10px",
                cursor: "pointer",
              }}
              title="Back to Live Hub"
            >
                <ArrowLeft size={16} />
              </Link>
              <button
                type="button"
                onClick={() => setReplayModalOpen(true)}
                style={{
                  border: "1px solid rgba(168, 85, 247, 0.45)",
                  background: "rgba(168, 85, 247, 0.16)",
                  color: "#e9d5ff",
                  height: "34px",
                  borderRadius: "10px",
                  cursor: "pointer",
                  padding: "0 12px",
                  fontSize: "0.8rem",
                  fontWeight: 600,
                }}
                title="Replay Discord signals as backtest"
              >
                Backtest Signals
              </button>
              <Link
                to={"/live/" + encodeURIComponent(accountId) + "/viewer"}
                style={{
                  border: "1px solid rgba(59, 130, 246, 0.38)",
                  background: "rgba(59, 130, 246, 0.14)",
                  color: "#bfdbfe",
                  height: "34px",
                  borderRadius: "10px",
                  cursor: "pointer",
                  padding: "0 12px",
                  fontSize: "0.8rem",
                  fontWeight: 600,
                  textDecoration: "none",
                  display: "inline-flex",
                  alignItems: "center",
                }}
                title="Open live viewer"
              >
                Open Live Viewer
              </Link>
              <div>
                <h1 style={{ margin: 0, fontSize: "1.4rem", fontWeight: 700 }}>
                  Live Account {accountId}
              </h1>
              <p
                style={{
                  margin: "3px 0 0",
                  color: "var(--color-text-muted)",
                  fontSize: "0.84rem",
                }}
              >
                Live equity performance and execution logs (auto-refresh 30s).
              </p>
            </div>
          </div>
          <div style={{ display: "flex", gap: "8px", flexWrap: "wrap" }}>
            {deploymentIds.map((deploymentId) => (
              <span
                key={deploymentId}
                style={{
                  border: "1px solid var(--color-border)",
                  borderRadius: "999px",
                  padding: "4px 10px",
                  fontSize: "0.73rem",
                  color: "var(--color-text-muted)",
                }}
              >
                {deploymentId}
              </span>
            ))}
          </div>
        </div>
      </div>

      <div
        style={{
          background: "var(--color-surface)",
          border: "1px solid var(--color-border)",
          borderRadius: "12px",
          padding: "18px",
          marginBottom: "16px",
        }}
      >
        <h2 style={{ margin: "0 0 12px", fontSize: "1rem", fontWeight: 600 }}>Equity Chart</h2>
        {equitySeries.length < 2 ? (
          <div style={{ color: "var(--color-text-muted)", padding: "42px 0", textAlign: "center" }}>
            No balance data yet.
          </div>
        ) : (
          <LiveEquityChart
            equitySeries={equitySeries.map((item) => ({ time: item.time, value: item.equity }))}
            balanceSeries={equitySeries.map((item) => ({ time: item.time, value: item.balance }))}
          />
        )}
      </div>

      <div
        style={{
          display: "grid",
          gridTemplateColumns: "repeat(auto-fit, minmax(170px, 1fr))",
          gap: "10px",
          marginBottom: "16px",
        }}
      >
        <MetricCard
          label="Total Trades"
          metric={stats.totalTrades}
          format={(v) => v.toLocaleString("en-US")}
        />
        <MetricCard
          label="Winning"
          metric={stats.winningTrades}
          format={(v) => v.toLocaleString("en-US")}
          valueColor="#86efac"
        />
        <MetricCard
          label="Losing"
          metric={stats.losingTrades}
          format={(v) => v.toLocaleString("en-US")}
          valueColor="#fecaca"
        />
        <MetricCard
          label="Win Rate"
          metric={stats.winRate}
          format={(v) => formatPercent(v)}
        />
        <MetricCard
          label="Total PnL (gross)"
          metric={stats.totalPnl}
          format={(v) => formatSignedUsd(v)}
          valueColor={pnlValueColor(stats.totalPnl.value)}
        />
        <MetricCard
          label="Net PnL"
          metric={stats.netPnl}
          format={(v) => formatSignedUsd(v)}
          valueColor={pnlValueColor(stats.netPnl.value)}
        />
        <MetricCard
          label="Current Balance"
          metric={
            stats.currentBalance === null
              ? missingMetric("no balance snapshots recorded yet")
              : metricValue(stats.currentBalance)
          }
          format={(v) => formatUsd(v)}
        />
        <MetricCard
          label="Current Equity"
          metric={
            stats.currentEquity === null
              ? missingMetric("no balance snapshots recorded yet")
              : metricValue(stats.currentEquity)
          }
          format={(v) => formatUsd(v)}
        />
        <MetricCard
          label="Max Drawdown"
          metric={stats.maxDrawdown}
          format={(v) => formatPercent(v)}
          valueColor="#fca5a5"
        />
      </div>

      <div
        style={{
          background: "var(--color-surface)",
          border: "1px solid var(--color-border)",
          borderRadius: "12px",
          padding: "18px",
        }}
      >
        <h2 style={{ margin: "0 0 12px", fontSize: "1rem", fontWeight: 600 }}>
          Trades & Slippage ({trades.length})
        </h2>
        {trades.length === 0 ? (
          <div style={{ color: "var(--color-text-muted)", padding: "42px 0", textAlign: "center" }}>
            No fills captured yet.
          </div>
        ) : (
          <TradeTable trades={tradeRows} />
        )}
      </div>
    </div>
  );
}

function LiveEquityChart({
  equitySeries,
  balanceSeries,
}: {
  equitySeries: Array<{ time: Time; value: number }>;
  balanceSeries: Array<{ time: Time; value: number }>;
}) {
  const containerRef = useRef<HTMLDivElement>(null);
  const chartRef = useRef<IChartApi | null>(null);

  useEffect(() => {
    if (!containerRef.current || equitySeries.length < 2) {
      return;
    }

    if (chartRef.current) {
      chartRef.current.remove();
      chartRef.current = null;
    }

    const container = containerRef.current;
    const locale =
      typeof navigator !== "undefined" && navigator.language
        && navigator.language !== "undefined"
        ? navigator.language
        : "en-US";
    const chart = createChart(container, {
      width: container.clientWidth || 1000,
      height: 360,
      localization: { locale },
      layout: {
        background: { type: ColorType.Solid, color: "#0d1117" },
        textColor: "#8b949e",
      },
      grid: {
        vertLines: { color: "#1c2128" },
        horzLines: { color: "#1c2128" },
      },
      crosshair: { mode: CrosshairMode.Normal },
      timeScale: { borderColor: "#30363d", timeVisible: true, secondsVisible: false },
      rightPriceScale: { borderColor: "#30363d" },
    });
    chartRef.current = chart;

    const start = equitySeries[0].value;
    const end = equitySeries.at(-1)?.value ?? start;
    const profit = end >= start;
    const lineColor = profit ? "#22c55e" : "#f87171";

    const equityChartSeries = chart.addSeries(AreaSeries, {
      lineColor,
      topColor: profit ? "rgba(34,197,94,0.24)" : "rgba(248,113,113,0.22)",
      bottomColor: "rgba(0,0,0,0)",
      lineWidth: 2,
      priceFormat: {
        type: "custom",
        formatter: (price: number) => formatUsd(price),
      },
      title: "Equity",
    });
    equityChartSeries.setData(equitySeries);

    if (balanceSeries.length > 0) {
      const balanceChartSeries = chart.addSeries(LineSeries, {
        color: "#38bdf8",
        lineWidth: 2,
        title: "Balance",
        priceFormat: {
          type: "custom",
          formatter: (price: number) => formatUsd(price),
        },
      });
      balanceChartSeries.setData(balanceSeries);
    }

    chart.timeScale().fitContent();

    const resizeObserver = new ResizeObserver(() => {
      if (container.clientWidth > 0) {
        chart.resize(container.clientWidth, 360);
      }
    });
    resizeObserver.observe(container);

    return () => {
      resizeObserver.disconnect();
      chart.remove();
      chartRef.current = null;
    };
  }, [equitySeries, balanceSeries]);

  return <div ref={containerRef} style={{ width: "100%", height: "360px" }} />;
}

const MetricCard = memo(function MetricCard({
  label,
  metric,
  format,
  valueColor,
}: {
  label: string;
  metric: MetricValue;
  format: (value: number) => string;
  valueColor?: string;
}) {
  return (
    <div
      style={{
        border: "1px solid var(--color-border)",
        borderRadius: "10px",
        padding: "10px",
        background: "rgba(13, 17, 23, 0.45)",
      }}
    >
      <div
        style={{
          fontSize: "0.76rem",
          textTransform: "uppercase",
          letterSpacing: "0.06em",
          color: "var(--color-text-muted)",
        }}
      >
        {label}
      </div>
      <MetricValueText
        metric={metric}
        format={format}
        style={{
          display: "block",
          marginTop: "6px",
          fontSize: "1.02rem",
          fontWeight: 600,
          color: valueColor ?? "#e2e8f0",
        }}
      />
    </div>
  );
});

/** Green/red for a measured PnL, neutral when it is unknown. */
function pnlValueColor(value: number | null): string | undefined {
  if (value == null) return undefined;
  return value >= 0 ? "#86efac" : "#fecaca";
}

function asFiniteNumber(value: unknown, fallback: number): number {
  const numeric = finiteOrNull(value);
  return numeric ?? fallback;
}

/** A finite number or null; unlike `asFiniteNumber` it never invents a fallback. */
function finiteOrNull(value: unknown): number | null {
  if (typeof value === "number") {
    return Number.isFinite(value) ? value : null;
  }
  if (typeof value === "string" && value.trim() !== "") {
    const numeric = Number(value);
    return Number.isFinite(numeric) ? numeric : null;
  }
  return null;
}

function stringifyUnknownMetadata(value: unknown): string {
  return stringifyUnknownValue(value).trim();
}

