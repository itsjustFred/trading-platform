import { useState, useEffect, useMemo, type CSSProperties } from "react";
import { Modal } from "./Modal";
import {
  getDataCheck,
  runBacktest,
} from "../api/client";
import { SymbolInput } from "./SymbolInput";
import { Play, Loader2, ChevronDown, ChevronRight } from "lucide-react";
import { useToast } from "./toastContext";
import { useStrategiesCache } from "./strategiesContext";
import { useStrategyDetail } from "../api/queries";
import { describeError } from "../lib/errorMessage";
import {
  activeRuleCount,
  buildBacktestRules,
  EMPTY_RULES_FORM,
  type BacktestRulesForm,
  type BrokerVolumeMode,
  withLossBreakerEnabled,
} from "../lib/backtestRules";
import { useDebouncedValue } from "../hooks/useDebouncedValue";

// Canonical timeframe order from smallest to largest (matches shared/constants.py)
const TIMEFRAME_ORDER = ["tick", "s1", "1m", "5m", "15m", "30m", "1h", "4h", "1d", "1w"] as const;
const ENGINE_BADGE_TONES: Record<string, CSSProperties> = {
  native: { color: "#86efac", backgroundColor: "rgba(20, 83, 45, 0.35)" },
  pynecore: { color: "#93c5fd", backgroundColor: "rgba(30, 64, 175, 0.35)" },
  lean: { color: "#c4b5fd", backgroundColor: "rgba(76, 29, 149, 0.35)" },
  vectorbt: { color: "#fcd34d", backgroundColor: "rgba(120, 53, 15, 0.35)" },
  default: { color: "#e2e8f0", backgroundColor: "rgba(51, 65, 85, 0.45)" },
};
const TIMEFRAME_LABELS: Record<string, string> = {
  tick: "Tick",
  s1: "1 Second",
  "1m": "1 Minute",
  "5m": "5 Minutes",
  "15m": "15 Minutes",
  "30m": "30 Minutes",
  "1h": "1 Hour",
  "4h": "4 Hours",
  "1d": "1 Day",
  "1w": "1 Week",
};
function getModelingTimeframes(mainTf: string): string[] {
  const idx = TIMEFRAME_ORDER.indexOf(mainTf as (typeof TIMEFRAME_ORDER)[number]);
  if (idx < 0) return [];
  // Include all timeframes <= mainTf (the main TF itself plus all smaller ones)
  return TIMEFRAME_ORDER.slice(0, idx + 1);
}

// Availability checks run one request per symbol; debounced so typing a symbol list
// does not fire N requests per keystroke.
const AVAILABILITY_CHECK_DEBOUNCE_MS = 400;

interface CreateBacktestModalProps {
  open: boolean;
  onClose: () => void;
  preselectedStrategy?: string;
  onTaskStarted?: (taskId: string) => void;
}

export function CreateBacktestModal({
  open,
  onClose,
  preselectedStrategy,
  onTaskStarted,
}: Readonly<CreateBacktestModalProps>) {
  const { showToast } = useToast();
  const { strategies, ensureLoaded } = useStrategiesCache();
  const [strategy, setStrategy] = useState("");
  const [engine, setEngine] = useState("native");
  const [symbols, setSymbols] = useState("AAPL");
  const [timeframe, setTimeframe] = useState("1d");
  const [start, setStart] = useState("");
  const [end, setEnd] = useState("");
  const [capital, setCapital] = useState("100000");
  const [riskPct, setRiskPct] = useState("");
  const [maxPositionPct, setMaxPositionPct] = useState("");
  const [maxLeverage, setMaxLeverage] = useState("1.0");
  const [modelingResolution, setModelingResolution] = useState<string>("1d");
  const [rulesForm, setRulesForm] = useState<BacktestRulesForm>(EMPTY_RULES_FORM);
  const [showAdditional, setShowAdditional] = useState(false);
  const [strategyParameters, setStrategyParameters] = useState<Record<string, string>>({});
  // Track original type to decide input type and payload conversion
  const [parameterTypes, setParameterTypes] = useState<Record<string, "number" | "string">>({});
  const [running, setRunning] = useState(false);
  const [error, setError] = useState("");
  const [checkingDataAvailability, setCheckingDataAvailability] = useState(false);
  const [dataAvailabilityWarning, setDataAvailabilityWarning] = useState("");
  const strategyDetailQuery = useStrategyDetail(strategy, { enabled: open && Boolean(strategy) });

  useEffect(() => {
    if (!open) return;
    void ensureLoaded();
  }, [open, ensureLoaded]);

  useEffect(() => {
    if (preselectedStrategy && strategies.length > 0) {
      const match = strategies.find((s) => s.name === preselectedStrategy);
      if (match) setStrategy(match.file || "");
    }
  }, [preselectedStrategy, strategies]);

  // Sync strategy parameters from query detail when strategy changes
  useEffect(() => {
    if (!strategy) {
      setStrategyParameters({});
      setParameterTypes({});
      return;
    }

    setStrategyParameters({});
    setParameterTypes({});
  }, [strategy]);

  useEffect(() => {
    const detail = strategyDetailQuery.data;
    if (!strategy || !detail) {
      return;
    }
    const values: Record<string, string> = {};
    const types: Record<string, "number" | "string"> = {};
    for (const [key, value] of Object.entries(detail.parameters || {})) {
      if (typeof value === "number" && Number.isFinite(value)) {
        values[key] = String(value);
        types[key] = "number";
      } else if (typeof value === "string") {
        values[key] = value;
        types[key] = "string";
      }
    }
    setStrategyParameters(values);
    setParameterTypes(types);
  }, [strategy, strategyDetailQuery.data]);

  // Auto-detect engine from selected strategy (no manual override)
  useEffect(() => {
    if (!strategy) return;
    const meta = strategies.find((item) => item.file === strategy);
    setEngine(meta?.engine === "pynecore" ? "pynecore" : "native");
  }, [strategy, strategies]);

  // Update modeling resolution default when main timeframe changes
  useEffect(() => {
    setModelingResolution(timeframe);
  }, [timeframe]);

  const modelingTimeframes = useMemo(() => getModelingTimeframes(timeframe), [timeframe]);
  const symbolList = useMemo(
    () =>
      symbols
        .split(",")
        .map((symbolValue) => symbolValue.trim().toUpperCase())
        .filter(Boolean),
    [symbols],
  );
  const debouncedAvailabilitySymbols = useDebouncedValue(
    symbolList,
    AVAILABILITY_CHECK_DEBOUNCE_MS,
  );

  useEffect(() => {
    if (!open) {
      setDataAvailabilityWarning("");
      setCheckingDataAvailability(false);
      return;
    }

    if (!debouncedAvailabilitySymbols.length || !timeframe) {
      setDataAvailabilityWarning("");
      setCheckingDataAvailability(false);
      return;
    }

    let cancelled = false;
    setCheckingDataAvailability(true);
    const runCheck = async () => {
      try {
        const results = await Promise.all(
          debouncedAvailabilitySymbols.map(async (symbolValue) => ({
            symbol: symbolValue,
            ...(await getDataCheck(symbolValue, timeframe, start, end)),
          })),
        );
        if (cancelled) {
          return;
        }
        const missingSymbols = results.filter((entry) => !entry.available).map((entry) => entry.symbol);
        if (missingSymbols.length > 0) {
          const preview = missingSymbols.slice(0, 3).join(", ");
          const suffix = missingSymbols.length > 3 ? `, +${missingSymbols.length - 3} more` : "";
          setDataAvailabilityWarning(
            `Data not available, will be downloaded (~2min) — ${preview}${suffix}`,
          );
        } else {
          setDataAvailabilityWarning("");
        }
      } catch {
        if (!cancelled) {
          setDataAvailabilityWarning("");
        }
      } finally {
        if (!cancelled) {
          setCheckingDataAvailability(false);
        }
      }
    };

    void runCheck();
    return () => {
      cancelled = true;
    };
  }, [open, debouncedAvailabilitySymbols, timeframe, start, end]);

  const handleRun = async () => {
    if (!strategy || symbolList.length === 0) {
      return;
    }
    setRunning(true);
    setError("");

    try {
      const parameterPayload: Record<string, number | string> = {};
      for (const [key, rawValue] of Object.entries(strategyParameters)) {
        if (parameterTypes[key] === "number") {
          const parsed = Number.parseFloat(rawValue);
          if (!Number.isFinite(parsed)) {
            setError(`Parameter '${key}' must be a valid number`);
            setRunning(false);
            return;
          }
          parameterPayload[key] = parsed;
        } else {
          parameterPayload[key] = rawValue;
        }
      }

      const leverageValue = Number.parseFloat(maxLeverage);
      if (!Number.isFinite(leverageValue) || leverageValue <= 0) {
        setError("Max leverage must be a positive number");
        setRunning(false);
        return;
      }

      let positionPctValue: number | undefined;
      if (maxPositionPct.trim() !== "") {
        positionPctValue = Number.parseFloat(maxPositionPct);
        if (!Number.isFinite(positionPctValue) || positionPctValue <= 0) {
          setError("Max position notional must be a positive number");
          setRunning(false);
          return;
        }
      }

      const parsedRules = buildBacktestRules(rulesForm);
      if (!parsedRules.ok) {
        setError(parsedRules.error);
        setRunning(false);
        return;
      }

      const res = await runBacktest({
        strategy,
        engine,
        symbols: symbolList,
        timeframe,
        start,
        end,
        capital: Number.parseFloat(capital),
        risk_per_trade_pct: riskPct ? Number.parseFloat(riskPct) / 100 : undefined,
        max_position_pct: positionPctValue,
        max_leverage: leverageValue,
        modeling_resolution: modelingResolution,
        parameters: parameterPayload,
        rules: parsedRules.rules,
      });
      const taskId = res.task_id || res.job_id;
      onTaskStarted?.(taskId);
      showToast("Backtest started. Check Task Manager in the top right.", "success");
      onClose();
    } catch (err: unknown) {
      setError(describeError(err, "Failed to start backtest"));
    } finally {
      setRunning(false);
    }
  };

  const parameterEntries = Object.entries(strategyParameters);

  const activeRules = activeRuleCount(rulesForm);
  const updateRules = (patch: Partial<BacktestRulesForm>) =>
    setRulesForm((current) => ({ ...current, ...patch }));
  const toggleLossBreaker = (enabled: boolean) =>
    setRulesForm((current) => withLossBreakerEnabled(current, enabled));
  const hintStyle: React.CSSProperties = {
    fontSize: "0.7rem",
    color: "var(--color-text-muted)",
    lineHeight: 1.4,
  };

  const inputStyle: React.CSSProperties = {
    background: "var(--color-surface2)",
    border: "1px solid var(--color-border)",
    color: "var(--color-text)",
    padding: "8px 10px",
    borderRadius: "4px",
    fontSize: "0.82rem",
    width: "100%",
    outline: "none",
  };

  const labelStyle: React.CSSProperties = {
    color: "var(--color-text-muted)",
    fontSize: "0.75rem",
    textTransform: "uppercase",
    letterSpacing: "0.5px",
    display: "block",
    marginBottom: "4px",
  };

  const engineBadgeStyle: CSSProperties = {
    display: "inline-block",
    padding: "4px 10px",
    borderRadius: "4px",
    fontSize: "0.78rem",
    fontWeight: 600,
    letterSpacing: "0.5px",
    ...ENGINE_BADGE_TONES[engine] ?? ENGINE_BADGE_TONES.default,
  };

  return (
    <Modal open={open} onClose={onClose} title="Create Backtest" width="560px">
      <div style={{ display: "flex", flexDirection: "column", gap: "14px" }}>
        {/* Strategy + Engine badge */}
        <div>
          <label style={labelStyle}>Strategy</label>
          <select
            value={strategy}
            onChange={(e) => setStrategy(e.target.value)}
            style={inputStyle}
          >
            <option value="">— Select strategy —</option>
            {strategies.map((s) => (
              <option key={s.file} value={s.file}>
                {s.name}
              </option>
            ))}
          </select>
          {strategy && (
            <div style={{ marginTop: "6px", display: "flex", alignItems: "center", gap: "6px" }}>
              <span style={{ ...labelStyle, marginBottom: 0 }}>Engine</span>
              <span style={engineBadgeStyle}>{engine}</span>
            </div>
          )}
        </div>

        {/* Symbols */}
        <div>
          <label style={labelStyle}>Symbols (comma-separated)</label>
          <SymbolInput
            value={symbols}
            onChange={setSymbols}
            placeholder="AAPL, MSFT"
            style={inputStyle}
          />
        </div>

        {/* Timeframe */}
        <div>
          <label style={labelStyle}>Timeframe</label>
          <select
            value={timeframe}
            onChange={(e) => setTimeframe(e.target.value)}
            style={inputStyle}
          >
            <option value="1m">1m</option>
            <option value="5m">5m</option>
            <option value="15m">15m</option>
            <option value="30m">30m</option>
            <option value="1h">1h</option>
            <option value="4h">4h</option>
            <option value="1d">1d</option>
          </select>
        </div>

        {/* Date range */}
        <div style={{ display: "flex", gap: "10px" }}>
          <div style={{ flex: 1 }}>
            <label style={labelStyle}>Start (optional)</label>
            <input
              type="date"
              value={start}
              onChange={(e) => setStart(e.target.value)}
              style={inputStyle}
            />
          </div>
          <div style={{ flex: 1 }}>
            <label style={labelStyle}>End (optional)</label>
            <input
              type="date"
              value={end}
              onChange={(e) => setEnd(e.target.value)}
              style={inputStyle}
            />
          </div>
        </div>
        <div
          style={{
            fontSize: "0.7rem",
            color: "var(--color-text-muted)",
            marginTop: "-8px",
          }}
        >
          Leave empty to use full available history
        </div>
        {checkingDataAvailability && (
          <div
            style={{
              fontSize: "0.74rem",
              color: "var(--color-text-muted)",
              marginTop: "-6px",
            }}
          >
            Checking data availability...
          </div>
        )}
        {dataAvailabilityWarning && (
          <div
            style={{
              padding: "8px 12px",
              borderRadius: "6px",
              background: "rgba(251, 191, 36, 0.12)",
              border: "1px solid rgba(251, 191, 36, 0.3)",
              color: "#fbbf24",
              fontSize: "0.78rem",
            }}
          >
            {dataAvailabilityWarning}
          </div>
        )}

        {/* Capital */}
        <div>
          <label style={labelStyle}>Initial Capital ($)</label>
          <input
            type="number"
            value={capital}
            onChange={(e) => setCapital(e.target.value)}
            style={inputStyle}
          />
        </div>

        {/* Risk Per Trade */}
        <div>
          <label style={labelStyle}>Risk Per Trade (%)</label>
          <input
            type="number"
            value={riskPct}
            onChange={(e) => setRiskPct(e.target.value)}
            placeholder="e.g. 1 for 1% — leave empty for all-in"
            step="0.1"
            min="0.1"
            max="100"
            style={inputStyle}
          />
          <div
            style={{
              fontSize: "0.7rem",
              color: "var(--color-text-muted)",
              marginTop: "2px",
            }}
          >
            Max loss per trade as % of equity. Empty = all-in sizing.
          </div>
        </div>

        {/* Max Position Notional (× equity) */}
        <div>
          <label style={labelStyle}>Max Position Notional (× equity)</label>
          <input
            type="number"
            value={maxPositionPct}
            onChange={(e) => setMaxPositionPct(e.target.value)}
            placeholder="e.g. 1 for 100% — leave empty for leverage bound"
            step="0.1"
            min="0.1"
            style={inputStyle}
          />
          <div
            style={{
              fontSize: "0.7rem",
              color: "var(--color-text-muted)",
              marginTop: "2px",
            }}
          >
            Per-position notional ceiling as a multiple of equity. Empty =
            bounded by max leverage.
          </div>
        </div>

        {/* Max Leverage + Modeling Resolution */}
        <div style={{ display: "flex", gap: "10px" }}>
          <div style={{ flex: 1 }}>
            <label style={labelStyle}>Max Leverage</label>
            <input
              type="number"
              value={maxLeverage}
              onChange={(e) => setMaxLeverage(e.target.value)}
              min="1"
              step="0.1"
              style={inputStyle}
            />
            <div
              style={{
                fontSize: "0.7rem",
                color: "var(--color-text-muted)",
                marginTop: "2px",
              }}
            >
              1.0 = no leverage. Higher values only raise the notional cap.
            </div>
          </div>
          <div style={{ flex: 1 }}>
            <label style={labelStyle}>Modeling Resolution</label>
            {modelingTimeframes.length > 0 ? (
              <select
                value={modelingResolution}
                onChange={(e) => setModelingResolution(e.target.value)}
                style={inputStyle}
              >
                {[...modelingTimeframes].reverse().map((tf) => (
                  <option key={tf} value={tf}>
                    {tf === timeframe
                      ? `${TIMEFRAME_LABELS[tf] ?? tf} (No Intrabar)`
                      : (TIMEFRAME_LABELS[tf] ?? tf)}
                  </option>
                ))}
              </select>
            ) : (
              <div
                style={{
                  ...inputStyle,
                  color: "var(--color-text-muted)",
                  fontStyle: "italic",
                  cursor: "not-allowed",
                }}
              >
                No finer resolution available
              </div>
            )}
            <div
              style={{
                fontSize: "0.7rem",
                color: "var(--color-text-muted)",
                marginTop: "2px",
              }}
            >
              Timeframe used for stop/TP precision (MT5-style modeling).
            </div>
          </div>
        </div>

        {/* Strategy Parameters */}
        {parameterEntries.length > 0 && (
          <div
            style={{
              display: "flex",
              flexDirection: "column",
              gap: "10px",
              padding: "12px",
              border: "1px solid var(--color-border)",
              borderRadius: "8px",
              background: "var(--color-surface2)",
            }}
          >
            <div style={{ ...labelStyle, marginBottom: "0" }}>Strategy Parameters</div>
            {parameterEntries.map(([key, value]) => (
              <div key={key}>
                <label style={labelStyle}>{key}</label>
                <input
                  type={parameterTypes[key] === "string" ? "text" : "number"}
                  value={value}
                  onChange={(e) =>
                    setStrategyParameters((current) => ({
                      ...current,
                      [key]: e.target.value,
                    }))
                  }
                  step={parameterTypes[key] === "string" ? undefined : "any"}
                  style={inputStyle}
                />
              </div>
            ))}
          </div>
        )}

        {/* Additional settings: the backtest rule set (#431). Blank = off. */}
        <div
          style={{
            border: "1px solid var(--color-border)",
            borderRadius: "8px",
            background: "var(--color-surface2)",
          }}
        >
          <button
            type="button"
            onClick={() => setShowAdditional((open) => !open)}
            aria-expanded={showAdditional}
            aria-controls="additional-settings"
            style={{
              display: "flex",
              alignItems: "center",
              gap: "6px",
              width: "100%",
              padding: "10px 12px",
              background: "none",
              border: "none",
              color: "var(--color-text)",
              cursor: "pointer",
              fontSize: "0.8rem",
              fontWeight: 600,
            }}
          >
            {showAdditional ? <ChevronDown size={14} /> : <ChevronRight size={14} />}
            Additional settings
            <span style={{ fontWeight: 400, color: "var(--color-text-muted)" }}>
              {activeRules === 0 ? "(all off)" : `(${activeRules} active)`}
            </span>
          </button>
          {showAdditional && (
            <div id="additional-settings" style={{ display: "flex", flexDirection: "column", gap: "12px", padding: "0 12px 12px" }}>
              <label style={{ ...labelStyle, display: "flex", alignItems: "center", gap: "8px", marginBottom: 0, cursor: "pointer" }}>
                <input
                  type="checkbox"
                  checked={rulesForm.lossBreakerEnabled}
                  onChange={(e) => toggleLossBreaker(e.target.checked)}
                />
                <span>Loss breaker</span>
              </label>
              <div style={hintStyle}>
                Daily loss limit: once equity is down this much from the start of the day, no new
                positions until the next day (UTC). Max drawdown: once equity is down this much from
                its peak, no new positions for the rest of the backtest. Open positions keep their
                stop loss and take profit and can still close; pending entry orders are cancelled.
              </div>
              <div style={{ display: "grid", gridTemplateColumns: "1fr 1fr", gap: "10px" }}>
                <div>
                  <label htmlFor="rules-daily-loss" style={labelStyle}>Daily loss limit (%)</label>
                  <input
                    type="number"
                    step="any"
                    min="0"
                    id="rules-daily-loss"
                    value={rulesForm.dailyLossPct}
                    onChange={(e) => updateRules({ dailyLossPct: e.target.value })}
                    disabled={!rulesForm.lossBreakerEnabled}
                    placeholder="empty = no daily limit"
                    style={inputStyle}
                  />
                </div>
                <div>
                  <label htmlFor="rules-max-drawdown" style={labelStyle}>Max drawdown (%)</label>
                  <input
                    type="number"
                    step="any"
                    min="0"
                    id="rules-max-drawdown"
                    value={rulesForm.maxDrawdownPct}
                    onChange={(e) => updateRules({ maxDrawdownPct: e.target.value })}
                    disabled={!rulesForm.lossBreakerEnabled}
                    placeholder="empty = no drawdown limit"
                    style={inputStyle}
                  />
                </div>
              </div>
              <label style={{ display: "flex", alignItems: "center", gap: "8px", fontSize: "0.8rem", color: "var(--color-text)" }}>
                <input
                  type="checkbox"
                  checked={rulesForm.flattenOnTrip}
                  onChange={(e) => updateRules({ flattenOnTrip: e.target.checked })}
                  disabled={!rulesForm.lossBreakerEnabled}
                />
                <span>Also close all open positions when a limit is hit</span>
              </label>
              <div style={hintStyle}>
                Like prop-firm accounts that force-close everything at their loss limit. Our live
                trading does not do this: there a hit limit only blocks new positions.
              </div>

              <div style={{ ...labelStyle, marginBottom: 0 }}>Broker minimum volume</div>
              <div style={hintStyle}>
                What happens when a computed position size is below the broker&apos;s minimum lot size.
                Empty min volume or step: taken from the strategy&apos;s lot settings, or the verified
                broker spec (EURUSD, USATECH.IDX, USA500.IDX on lot-sized runs); the backtest fails
                if neither exists.
              </div>
              <div style={{ display: "grid", gridTemplateColumns: "1fr 1fr 1fr", gap: "10px" }}>
                <div>
                  <label htmlFor="rules-volume-mode" style={labelStyle}>Below minimum</label>
                  <select
                    id="rules-volume-mode"
                    value={rulesForm.volumeMode}
                    onChange={(e) => updateRules({ volumeMode: e.target.value as BrokerVolumeMode })}
                    style={inputStyle}
                  >
                    <option value="">off</option>
                    <option value="refuse">skip trade (live)</option>
                    <option value="round_up">round up</option>
                  </select>
                </div>
                <div>
                  <label htmlFor="rules-min-volume" style={labelStyle}>Min volume</label>
                  <input
                    type="number"
                    step="any"
                    min="0"
                    id="rules-min-volume"
                    value={rulesForm.minVolume}
                    onChange={(e) => updateRules({ minVolume: e.target.value })}
                    disabled={rulesForm.volumeMode === ""}
                    placeholder="from strategy / spec"
                    style={inputStyle}
                  />
                </div>
                <div>
                  <label htmlFor="rules-volume-step" style={labelStyle}>Volume step</label>
                  <input
                    type="number"
                    step="any"
                    min="0"
                    id="rules-volume-step"
                    value={rulesForm.volumeStep}
                    onChange={(e) => updateRules({ volumeStep: e.target.value })}
                    disabled={rulesForm.volumeMode === ""}
                    placeholder="from strategy / spec"
                    style={inputStyle}
                  />
                </div>
              </div>
            </div>
          )}
        </div>

        {/* Error */}
        {error && (
          <div
            style={{
              padding: "8px 12px",
              borderRadius: "6px",
              background: "rgba(248,81,73,0.08)",
              color: "#f85149",
              fontSize: "0.8rem",
              whiteSpace: "pre-wrap",
              maxHeight: "120px",
              overflowY: "auto",
            }}
          >
            {error}
          </div>
        )}

        {/* Run button */}
        <button
          type="button"
          onClick={handleRun}
          disabled={running || !strategy || symbolList.length === 0}
          style={{
            display: "flex",
            alignItems: "center",
            justifyContent: "center",
            gap: "6px",
            background:
              running || !strategy || symbolList.length === 0 ? "#333" : "#58a6ff",
            color: "#fff",
            border: "none",
            borderRadius: "6px",
            padding: "10px",
            fontSize: "0.85rem",
            fontWeight: 600,
            cursor: running ? "wait" : "pointer",
          }}
        >
          {running ? (
            <Loader2 size={16} className="animate-spin" />
          ) : (
            <Play size={16} />
          )}
          {running ? "Starting..." : "Run Backtest"}
        </button>
      </div>
    </Modal>
  );
}
