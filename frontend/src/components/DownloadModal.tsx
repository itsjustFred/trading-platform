import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import type { CSSProperties } from "react";
import { ArrowRight, Download, Loader2, RotateCcw } from "lucide-react";

import {
  downloadData,
  getDukascopyGenesis,
  getDukascopyInstruments,
} from "../api/client";
import type {
  DukascopyGenesisResponse,
  DukascopyInstrument,
} from "../api/types";
import { isTerminalTaskStatus } from "../lib/taskStatus";
import { LiveTerminal } from "./LiveTerminal";
import { Modal } from "./Modal";
import { renderTaskStatusIcon } from "./taskStatusIcon";
import { useToast } from "./toastContext";
import { useDebouncedValue } from "../hooks/useDebouncedValue";

const TIMEFRAME_OPTIONS = [
  "tick",
  "s1",
  "m1",
  "m5",
  "m15",
  "m30",
  "h1",
  "h4",
  "d1",
  "mn1",
];

// The Dukascopy pipeline serves every timeframe the feed provides: tick and
// 1-second bars come from the hourly tick feed, the rest are resampled from
// M1 (#488 scope extension).
const DUKASCOPY_TIMEFRAME_OPTIONS = [
  "tick",
  "s1",
  "m1",
  "m5",
  "m15",
  "m30",
  "h1",
  "h4",
  "d1",
  "w1",
  "mn1",
];
const DUKASCOPY_TIMEFRAME_SET = new Set(DUKASCOPY_TIMEFRAME_OPTIONS);

// Tick and 1-second scopes fetch hourly bi5 files; the pipeline refuses
// them without an explicit start date, so the dialog defaults one in
// (#488 review).
const TICK_SCOPE_TIMEFRAMES = new Set(["tick", "s1"]);
const TICK_SCOPE_LOOKBACK_DAYS = 7;

function defaultTickStartDate(endDate: string): string {
  const end = endDate
    ? new Date(`${endDate}T00:00:00Z`)
    : new Date();
  end.setUTCDate(end.getUTCDate() - TICK_SCOPE_LOOKBACK_DAYS);
  return end.toISOString().slice(0, 10);
}

// The genesis-coverage endpoint proxies an external provider; debounced so typing
// in the symbols field does not fire one request per keystroke.
const COVERAGE_DEBOUNCE_MS = 400;

// Fallback picker entries used until the full instrument registry loads;
// the live list comes from /api/data/dukascopy/instruments (~1600 entries).
const DUKASCOPY_INSTRUMENTS = [
  "EURUSD",
  "GBPUSD",
  "USDJPY",
  "USDCHF",
  "USDCAD",
  "AUDUSD",
  "XAUUSD",
  "XAGUSD",
  "NAS100",
  "SP500",
  "US30",
  "DAX",
  "EURO50",
  "FTSE100",
  "BRENT",
  "CRUDE",
  "US100",
  "USTEC",
  "US500",
  "USOIL",
  "UKOIL",
];

function normalizeGenesisTimeframe(timeframe: string): string {
  const normalized = timeframe.trim().toLowerCase();
  const aliases: Record<string, string> = {
    sec: "s1",
    "1m": "m1",
    "5m": "m5",
    "15m": "m15",
    "30m": "m30",
    "1h": "h1",
    "4h": "h4",
    "1d": "d1",
    "1w": "w1",
  };
  return aliases[normalized] ?? normalized;
}

type DukascopyCoverageMap = DukascopyGenesisResponse["coverage"];

const EMPTY_COVERAGE: DukascopyCoverageMap = {};

interface CoverageResult {
  key: string;
  coverage: DukascopyCoverageMap;
  loaded: boolean;
  error: string;
}

interface DukascopyTimeframeCoverageRow {
  timeframe: string;
  available: boolean;
  availableCount: number;
  symbolCount: number;
  start: string | null;
  missingSymbols: string[];
}

function formatMissingSymbols(symbols: string[]): string {
  if (symbols.length <= 3) {
    return symbols.join(", ");
  }
  return `${symbols.slice(0, 3).join(", ")} +${symbols.length - 3} more`;
}

function formatCoverageTimeframe(timeframe: string): string {
  const labels: Record<string, string> = {
    tick: "tick",
    s1: "1s",
    m1: "1m",
    m5: "5m",
    m15: "15m",
    m30: "30m",
    h1: "1h",
    h4: "4h",
    d1: "1d",
    mn1: "1mn",
  };
  return labels[timeframe] ?? timeframe;
}

interface DownloadModalProps {
  open: boolean;
  onClose: () => void;
  onTaskStarted?: (id: string) => void;
  onTaskFinished?: (status: "completed" | "failed", id: string) => void;
  defaultSource?: string;
  defaultSymbols?: string;
  defaultTimeframes?: string[];
}

interface DownloadFormSnapshot {
  source: string;
  symbols: string;
  selectedTimeframes: string[];
  startDate: string;
  dukascopyMinStart: string;
}

/** Returns the first validation error of the download form, or null when the form is valid. */
function validateDownloadForm(form: DownloadFormSnapshot): string | null {
  if (!form.symbols.trim() && form.source !== "dolthub") {
    return "Please enter at least one symbol or instrument.";
  }
  if (form.selectedTimeframes.length === 0 && form.source !== "dolthub") {
    return "Select at least one timeframe.";
  }
  if (
    form.source === "dukascopy" &&
    form.dukascopyMinStart &&
    form.startDate &&
    form.startDate < form.dukascopyMinStart
  ) {
    return `Explicit start date must be on or after ${form.dukascopyMinStart} for all selected instruments and timeframes with Dukascopy coverage.`;
  }
  if (
    form.source === "dukascopy" &&
    !form.startDate &&
    form.selectedTimeframes.some((tf) =>
      TICK_SCOPE_TIMEFRAMES.has(normalizeGenesisTimeframe(tf)),
    )
  ) {
    return "Tick and 1-second downloads require an explicit start date.";
  }
  return null;
}

interface DownloadSourceFieldsProps {
  source: string;
  symbols: string;
  onSourceChange: (value: string) => void;
  onSymbolsChange: (value: string) => void;
  inputStyle: CSSProperties;
  isDukascopy: boolean;
  symbolsPlaceholder: string;
  dukascopyInstruments: DukascopyInstrument[] | null;
  dukascopyRegistryFailed: boolean;
}

function DownloadSourceFields({
  source,
  symbols,
  onSourceChange,
  onSymbolsChange,
  inputStyle,
  isDukascopy,
  symbolsPlaceholder,
  dukascopyInstruments,
  dukascopyRegistryFailed,
}: Readonly<DownloadSourceFieldsProps>) {
  return (
    <div
      style={{
        display: "grid",
        gridTemplateColumns: "1.1fr 1fr",
        gap: "14px",
      }}
    >
      <div style={{ display: "grid", gap: "8px" }}>
        <label htmlFor="download-source" style={fieldLabelStyle}>
          Source
        </label>
        <select
          id="download-source"
          value={source}
          onChange={(e) => onSourceChange(e.target.value)}
          style={inputStyle}
        >
          <option value="dukascopy">Dukascopy</option>
          <option value="yfinance">Yahoo Finance</option>
          <option value="huggingface">HuggingFace (OHLCV-1m)</option>
          <option value="alpaca">Alpaca</option>
          <option value="dolthub">Dolthub (Update All)</option>
        </select>
      </div>
      <div style={{ display: "grid", gap: "8px" }}>
        <label htmlFor="download-symbols" style={fieldLabelStyle}>
          {isDukascopy ? "Instrument set" : "Symbols"}
        </label>
        <input
          id="download-symbols"
          value={symbols}
          onChange={(e) => onSymbolsChange(e.target.value)}
          list={isDukascopy ? "dukascopy-instruments" : undefined}
          placeholder={symbolsPlaceholder}
          style={inputStyle}
          disabled={source === "dolthub"}
        />
        {isDukascopy && (
          <datalist id="dukascopy-instruments">
            {dukascopyInstruments
              ? dukascopyInstruments.map((inst) => (
                  <option
                    key={inst.symbol}
                    value={inst.symbol}
                    label={`${inst.name} · ${inst.asset_class}`}
                  />
                ))
              : DUKASCOPY_INSTRUMENTS.map((inst) => (
                  <option key={inst} value={inst} />
                ))}
          </datalist>
        )}
        {isDukascopy && dukascopyInstruments === null && dukascopyRegistryFailed && (
          <span
            style={{
              fontSize: "0.72rem",
              color: "var(--color-text-muted)",
            }}
          >
            Instrument suggestions unavailable — type any Dukascopy symbol
            (e.g. EURUSD); the backend validates on submit.
          </span>
        )}
      </div>
    </div>
  );
}

interface DownloadDateFieldsProps {
  startDate: string;
  endDate: string;
  minStart: string | undefined;
  onStartDateChange: (value: string) => void;
  onEndDateChange: (value: string) => void;
  inputStyle: CSSProperties;
}

function DownloadDateFields({
  startDate,
  endDate,
  minStart,
  onStartDateChange,
  onEndDateChange,
  inputStyle,
}: Readonly<DownloadDateFieldsProps>) {
  return (
    <div
      style={{
        display: "grid",
        gridTemplateColumns: "1fr 1fr",
        gap: "14px",
      }}
    >
      <div style={{ display: "grid", gap: "8px" }}>
        <label htmlFor="download-start-date" style={fieldLabelStyle}>
          Start date
        </label>
        <input
          id="download-start-date"
          type="date"
          value={startDate}
          min={minStart}
          onChange={(e) => onStartDateChange(e.target.value)}
          style={inputStyle}
        />
      </div>
      <div style={{ display: "grid", gap: "8px" }}>
        <label htmlFor="download-end-date" style={fieldLabelStyle}>
          End date
        </label>
        <input
          id="download-end-date"
          type="date"
          value={endDate}
          onChange={(e) => onEndDateChange(e.target.value)}
          style={inputStyle}
        />
      </div>
    </div>
  );
}

function tfButtonStyle(active: boolean): CSSProperties {
  return {
    border: `1px solid ${active ? "rgba(96, 165, 250, 0.5)" : "rgba(148, 163, 184, 0.18)"}`,
    background: active
      ? "linear-gradient(135deg, rgba(59, 130, 246, 0.22), rgba(14, 165, 233, 0.08))"
      : "rgba(15, 23, 42, 0.56)",
    color: active ? "#dbeafe" : "var(--color-text-muted)",
    borderRadius: "999px",
    padding: "6px 11px",
    fontSize: "0.74rem",
    cursor: "pointer",
    fontWeight: 700,
    letterSpacing: "0.04em",
  };
}

interface DukascopyCoveragePanelProps {
  coverageRows: DukascopyTimeframeCoverageRow[];
  coverageBySymbol: Record<
    string,
    Record<string, { available?: boolean; start?: string | null }>
  >;
  symbols: string[];
  minStart: string;
  loaded: boolean;
  error: string;
}

const coverageBadgeStyle = (available: boolean): CSSProperties => ({
  display: "inline-flex",
  alignItems: "center",
  gap: "6px",
  padding: "6px 10px",
  borderRadius: "999px",
  border: `1px solid ${
    available ? "rgba(34, 197, 94, 0.28)" : "rgba(148, 163, 184, 0.18)"
  }`,
  background: available ? "rgba(34, 197, 94, 0.12)" : "rgba(15, 23, 42, 0.72)",
  color: available ? "#bbf7d0" : "var(--color-text-muted)",
  fontSize: "0.74rem",
  fontWeight: 700,
  whiteSpace: "nowrap",
});

function DukascopyCoveragePanel({
  coverageRows,
  coverageBySymbol,
  symbols,
  minStart,
  loaded,
  error,
}: Readonly<DukascopyCoveragePanelProps>) {
  if (!loaded) {
    return (
      <div
        style={{
          display: "inline-flex",
          alignItems: "center",
          gap: "8px",
          fontSize: "0.82rem",
          color: "var(--color-text-muted)",
        }}
      >
        <Loader2 size={14} className="animate-spin" />
        Loading timeframe coverage…
      </div>
    );
  }
  if (error) {
    return <div style={{ fontSize: "0.82rem", color: "#fca5a5" }}>{error}</div>;
  }
  if (coverageRows.length === 0) {
    return (
      <div
        style={{
          fontSize: "0.8rem",
          color: "var(--color-text-muted)",
        }}
      >
        Enter one or more instruments and select at least one timeframe to
        inspect coverage.
      </div>
    );
  }
  return (
    <>
      <div style={{ display: "grid", gap: "10px" }}>
        {coverageRows.map((row) => (
          <div
            key={row.timeframe}
            style={{
              padding: "12px",
              borderRadius: "14px",
              border: "1px solid rgba(148, 163, 184, 0.12)",
              background: "rgba(2, 6, 23, 0.32)",
              display: "grid",
              gap: "10px",
            }}
          >
            <div
              style={{
                display: "flex",
                justifyContent: "space-between",
                gap: "10px",
                alignItems: "center",
                flexWrap: "wrap",
              }}
            >
              <div
                style={{
                  display: "inline-flex",
                  alignItems: "center",
                  gap: "8px",
                  fontWeight: 800,
                  color: "#e2e8f0",
                }}
              >
                <span
                  style={{
                    ...coverageBadgeStyle(row.available),
                    textTransform: "uppercase",
                    letterSpacing: "0.08em",
                  }}
                >
                  {formatCoverageTimeframe(row.timeframe)}
                </span>
                <span style={{ fontSize: "0.8rem" }}>
                  {row.availableCount}/{row.symbolCount} available
                </span>
              </div>
              <div
                style={{
                  fontSize: "0.78rem",
                  color: "var(--color-text-muted)",
                }}
              >
                {row.start ? `Available since ${row.start}` : "Not found"}
              </div>
            </div>

            <div
              style={{
                display: "flex",
                flexWrap: "wrap",
                gap: "8px",
              }}
            >
              {symbols.map((symbol) => {
                const coverage = coverageBySymbol[symbol]?.[row.timeframe];
                const available = Boolean(
                  coverage?.available && coverage?.start,
                );
                return (
                  <span
                    key={`${symbol}-${row.timeframe}`}
                    style={coverageBadgeStyle(available)}
                  >
                    {symbol} · {available ? coverage?.start : "Not found"}
                  </span>
                );
              })}
            </div>

            {!row.available && row.missingSymbols.length > 0 && (
              <div
                style={{
                  fontSize: "0.74rem",
                  color: "var(--color-text-muted)",
                }}
                title={row.missingSymbols.join(", ")}
              >
                Missing: {formatMissingSymbols(row.missingSymbols)}
              </div>
            )}
          </div>
        ))}
      </div>
      {minStart ? (
        <div
          style={{
            fontSize: "0.78rem",
            color: "#bfdbfe",
          }}
        >
          Explicit Start Date must be on or after <strong>{minStart}</strong>{" "}
          for selected timeframe entries with known Dukascopy coverage.
        </div>
      ) : (
        <div
          style={{
            fontSize: "0.78rem",
            color: "var(--color-text-muted)",
          }}
        >
          No known Dukascopy start dates for the selected instrument/timeframe
          scope.
        </div>
      )}
    </>
  );
}

const fieldLabelStyle: CSSProperties = {
  fontSize: "0.76rem",
  letterSpacing: "0.08em",
  textTransform: "uppercase",
  color: "var(--color-text-muted)",
};

export function DownloadModal({
  open,
  onClose,
  onTaskStarted,
  onTaskFinished,
  defaultSource = "dukascopy",
  defaultSymbols = "",
  defaultTimeframes = ["d1"],
}: Readonly<DownloadModalProps>) {
  const { showToast } = useToast();
  const normalizedDefaultTimeframes = useMemo(
    () =>
      (defaultTimeframes.length > 0 ? defaultTimeframes : ["d1"]).map(
        normalizeGenesisTimeframe,
      ),
    [defaultTimeframes],
  );
  const [source, setSource] = useState(defaultSource);
  const [wasOpen, setWasOpen] = useState(open);
  const [symbols, setSymbols] = useState(defaultSymbols);
  const [selectedTimeframes, setSelectedTimeframes] = useState<string[]>(
    normalizedDefaultTimeframes,
  );
  const [startDate, setStartDate] = useState("");
  const [endDate, setEndDate] = useState("");
  const [error, setError] = useState("");
  const [jobId, setJobId] = useState<string | null>(null);
  const [jobStatus, setJobStatus] = useState("idle");
  // Job whose terminal status has already been reported upstream.
  // Job whose terminal status has already been reported upstream. A ref, not
  // state: the dedupe has to be exact at the instant the callback runs, and a
  // state copy read through the closure can still hold the previous value when
  // two status transitions land in one batch - which would report the same job
  // to the parent twice. Keeping it out of state also means a status line does
  // not re-render this modal; the callback's identity is held by useCallback.
  const notifiedJobIdRef = useRef<string | null>(null);
  // Coverage is stored per request key and read through the current key, so a
  // changed request drops the stale map without a state write in an effect.
  const [coverageResult, setCoverageResult] =
    useState<CoverageResult | null>(null);
  const [dukascopyInstruments, setDukascopyInstruments] = useState<
    DukascopyInstrument[] | null
  >(null);
  const [dukascopyRegistryFailed, setDukascopyRegistryFailed] = useState(false);

  // "jforex" was the retired spelling of the Dukascopy dataset; the backend
  // still accepts it as an alias, but the picker only offers "dukascopy".
  const isDukascopy = source === "dukascopy" || source === "jforex";
  const symbolsPlaceholder =
    source === "dolthub"
      ? "No symbol required"
      : isDukascopy
        ? "EURUSD, XAUUSD, US500"
        : "AAPL, MSFT";
  const isStreaming = jobId !== null;
  const parsedSymbols = useMemo(
    () =>
      symbols
        .split(",")
        .map((symbol) => symbol.trim().toUpperCase())
        .filter(Boolean),
    [symbols],
  );
  const requestedTimeframes = useMemo(() => {
    const ordered: string[] = [];
    const seen = new Set<string>();
    for (const timeframe of selectedTimeframes) {
      const normalized = normalizeGenesisTimeframe(timeframe);
      if (seen.has(normalized)) {
        continue;
      }
      seen.add(normalized);
      ordered.push(normalized);
    }
    return ordered;
  }, [selectedTimeframes]);
  const requestsTickScope =
    isDukascopy &&
    requestedTimeframes.some((tf) => TICK_SCOPE_TIMEFRAMES.has(tf));
  // Tick/s1 scopes require an explicit start date; default it to 7 days
  // before the end (or today when no end is set) so the field shows a
  // valid value instead of the provider's entire history (#488 review).
  // Render-time adjustment — the same pattern as the reopen reset below —
  // avoids a setState-in-effect cascade; it settles after one render
  // because `startDate` is then non-empty.
  if (requestsTickScope && !startDate) {
    setStartDate(defaultTickStartDate(endDate));
  }

  const debouncedCoverageSymbols = useDebouncedValue(parsedSymbols, COVERAGE_DEBOUNCE_MS);
  // The key names the debounced list, so it must be gated on that list too. The
  // debounce is seeded from the value at mount (empty while the modal is shut),
  // so on the first typed symbol `parsedSymbols` is already non-empty while
  // `debouncedCoverageSymbols` is still []: keying on the parsed list sent a
  // zero-symbol coverage request and filed its answer under a key that claimed
  // those symbols, then refetched once the debounce settled.
  const coverageRequestKey =
    open &&
    isDukascopy &&
    !isStreaming &&
    parsedSymbols.length > 0 &&
    debouncedCoverageSymbols.length > 0 &&
    requestedTimeframes.length > 0
      ? `${debouncedCoverageSymbols.join(",")}|${requestedTimeframes.join(",")}`
      : null;
  const coverageMatches = coverageResult !== null && coverageResult.key === coverageRequestKey;
  const dukascopyCoverage: DukascopyCoverageMap = coverageMatches
    ? coverageResult.coverage
    : EMPTY_COVERAGE;
  const dukascopyCoverageLoaded = coverageMatches && coverageResult.loaded;
  const dukascopyCoverageError = coverageMatches ? coverageResult.error : "";

  const dukascopyMinStart = useMemo(() => {
    if (parsedSymbols.length === 0 || requestedTimeframes.length === 0) {
      return "";
    }

    const knownDates: string[] = [];

    for (const symbol of parsedSymbols) {
      const symbolCoverage = dukascopyCoverage[symbol];
      if (!symbolCoverage) {
        continue;
      }

      for (const timeframe of requestedTimeframes) {
        const coverage = symbolCoverage[timeframe];
        if (!coverage?.available || !coverage.start) {
          continue;
        }
        knownDates.push(coverage.start);
      }
    }

    if (knownDates.length === 0) {
      return "";
    }
    return knownDates.reduce(
      (latest, current) => (current > latest ? current : latest),
      knownDates[0],
    );
  }, [dukascopyCoverage, parsedSymbols, requestedTimeframes]);

  const dukascopyTimeframeCoverage = useMemo<
    DukascopyTimeframeCoverageRow[]
  >(() => {
    if (
      !isDukascopy ||
      parsedSymbols.length === 0 ||
      requestedTimeframes.length === 0
    ) {
      return [];
    }

    return requestedTimeframes.map((timeframe) => {
      const entries = parsedSymbols.map((symbol) => {
        const coverage = dukascopyCoverage[symbol]?.[timeframe];
        return {
          symbol,
          available: Boolean(coverage?.available && coverage?.start),
          start: coverage?.start ?? null,
        };
      });

      const availableEntries = entries.filter((item) => item.available);
      const starts = availableEntries
        .map((item) => item.start)
        .filter((value): value is string => Boolean(value));
      const latestStart =
        starts.length > 0
          ? [...starts].sort((a, b) => a.localeCompare(b)).at(-1) ?? null
          : null;

      return {
        timeframe,
        available:
          entries.length > 0 && availableEntries.length === entries.length,
        availableCount: availableEntries.length,
        symbolCount: entries.length,
        start: latestStart,
        missingSymbols: entries
          .filter((item) => !item.available)
          .map((item) => item.symbol),
      };
    });
  }, [dukascopyCoverage, isDukascopy, parsedSymbols, requestedTimeframes]);

  // Reopening starts a fresh form; adjusting during render beats a
  // setState-in-effect cascade. `notifiedJobIdRef` is deliberately not cleared
  // here - writing a ref during render is unsafe, and it does not need clearing:
  // the dedupe compares it against the *current* job id, which is null until a
  // new job is queued and then a fresh id.
  if (wasOpen !== open) {
    setWasOpen(open);
    if (open) {
      // Retired "jforex" defaults open as the Dukascopy pipeline source.
      setSource(defaultSource === "jforex" ? "dukascopy" : defaultSource);
      setSymbols(defaultSymbols);
      setSelectedTimeframes(normalizedDefaultTimeframes);
      setStartDate("");
      setEndDate("");
      setError("");
      setJobId(null);
      setJobStatus("idle");
    }
  }

  // The full feed registry (~1600 instruments) backs the searchable symbol
  // field; fetched once per modal session, failures keep the fallback list.
  useEffect(() => {
    if (!open || !isDukascopy || dukascopyInstruments !== null) {
      return;
    }
    let cancelled = false;
    getDukascopyInstruments()
      .then((res) => {
        if (!cancelled) {
          setDukascopyInstruments(res.instruments || []);
        }
      })
      .catch(() => {
        // Keep the fallback list and say so; the backend still validates
        // on submit, but a silent 34-entry datalist looks like the whole
        // registry (#489 code review).
        if (!cancelled) {
          setDukascopyRegistryFailed(true);
        }
      });
    return () => {
      cancelled = true;
    };
  }, [open, isDukascopy, dukascopyInstruments]);

  useEffect(() => {
    if (coverageRequestKey === null) {
      return;
    }

    let cancelled = false;
    getDukascopyGenesis(debouncedCoverageSymbols, selectedTimeframes)
      .then((res) => {
        if (!cancelled) {
          setCoverageResult({
            key: coverageRequestKey,
            coverage: res.coverage || {},
            loaded: true,
            error: "",
          });
        }
      })
      .catch(() => {
        if (!cancelled) {
          setCoverageResult({
            key: coverageRequestKey,
            coverage: EMPTY_COVERAGE,
            loaded: true,
            error:
              "Could not load Dukascopy coverage right now. Start-date guardrails may be less strict.",
          });
        }
      });

    return () => {
      cancelled = true;
    };
  }, [coverageRequestKey, debouncedCoverageSymbols, selectedTimeframes]);

  // The task feed reports each status transition once, so the terminal status is
  // forwarded from the callback rather than mirrored by an effect. Every
  // terminal status closes the stream, but only a clean finish or a failure is
  // reported upstream, so a partial run is never counted as a failure.
  //
  // Memoised on the two values it reads, so a status line arriving does not hand
  // the terminal a new callback identity for a job that has not changed.
  const handleStatusChange = useCallback(
    (status: string) => {
      setJobStatus(status);
      if (
        !jobId ||
        notifiedJobIdRef.current === jobId ||
        !isTerminalTaskStatus(status)
      ) {
        return;
      }
      notifiedJobIdRef.current = jobId;
      if (status === "completed" || status === "failed") {
        onTaskFinished?.(status, jobId);
      }
    },
    [jobId, onTaskFinished],
  );

  const inputStyle: CSSProperties = {
    background: "rgba(15, 23, 42, 0.75)",
    border: "1px solid rgba(148, 163, 184, 0.18)",
    color: "var(--color-text)",
    padding: "11px 12px",
    borderRadius: "12px",
    width: "100%",
  };

  const toggleTimeframe = (tf: string) => {
    setSelectedTimeframes((prev) =>
      prev.includes(tf) ? prev.filter((x) => x !== tf) : [...prev, tf],
    );
  };

  const handleSourceChange = (value: string) => {
    setSource(value);
    if (value === "dukascopy") {
      // Defensive: the pipeline now serves the full timeframe set, but keep
      // selections inside its whitelist so a future option cannot slip a
      // 400 through from another source's picker.
      setSelectedTimeframes((prev) =>
        prev.filter((tf) =>
          DUKASCOPY_TIMEFRAME_SET.has(normalizeGenesisTimeframe(tf)),
        ),
      );
    }
  };

  const timeframeOptions = isDukascopy
    ? DUKASCOPY_TIMEFRAME_OPTIONS
    : TIMEFRAME_OPTIONS;

  const resetStream = () => {
    setJobId(null);
    setJobStatus("idle");
    notifiedJobIdRef.current = null;
    setError("");
  };

  const handleSubmit = async () => {
    setError("");
    const validationError = validateDownloadForm({
      source,
      symbols,
      selectedTimeframes,
      startDate,
      dukascopyMinStart,
    });
    if (validationError) {
      setError(validationError);
      return;
    }

    try {
      const res = await downloadData({
        source,
        symbols,
        timeframes: selectedTimeframes.join(","),
        start: startDate || undefined,
        end: endDate || undefined,
      });
      onTaskStarted?.(res.task_id);
      // Keep the dialog open on the task stream: the form promises inline
      // logs, so the started job's LiveTerminal stays visible until it
      // reaches a terminal status (#489).
      setJobId(res.task_id);
      setJobStatus("running");
      showToast(
        "Download started — tailing the task log below.",
        "success",
      );
    } catch (err: unknown) {
      setError(
        err instanceof Error && err.message
          ? err.message
          : "Failed to start download.",
      );
    }
  };

  const statusIcon = renderTaskStatusIcon(jobStatus);

  return (
    <Modal
      open={open}
      onClose={onClose}
      title="Download Data"
      width={isStreaming ? "860px" : "760px"}
    >
      <div style={{ display: "grid", gap: "18px" }}>
        {!isStreaming ? (
          <>
            <div
              style={{
                display: "grid",
                gap: "14px",
                padding: "18px",
                borderRadius: "18px",
                border: "1px solid rgba(96, 165, 250, 0.14)",
                background:
                  "linear-gradient(135deg, rgba(15, 23, 42, 0.86), rgba(17, 24, 39, 0.94))",
              }}
            >
              <div
                style={{
                  display: "flex",
                  justifyContent: "space-between",
                  gap: "12px",
                  alignItems: "center",
                }}
              >
                <div>
                  <div
                    style={{
                      fontSize: "0.75rem",
                      textTransform: "uppercase",
                      letterSpacing: "0.18em",
                      color: "#7dd3fc",
                    }}
                  >
                    Remote ingestion
                  </div>
                  <div style={{ fontSize: "1.18rem", fontWeight: 700 }}>
                    Queue a new market data import
                  </div>
                </div>
                <div
                  style={{
                    fontSize: "0.78rem",
                    color: "var(--color-text-muted)",
                    maxWidth: "220px",
                    textAlign: "right",
                  }}
                >
                  Pick a source, define the symbol scope, then stream the
                  backend logs inline.
                </div>
              </div>

              <DownloadSourceFields
                source={source}
                symbols={symbols}
                onSourceChange={handleSourceChange}
                onSymbolsChange={setSymbols}
                inputStyle={inputStyle}
                isDukascopy={isDukascopy}
                symbolsPlaceholder={symbolsPlaceholder}
                dukascopyInstruments={dukascopyInstruments}
                dukascopyRegistryFailed={dukascopyRegistryFailed}
              />

              {source !== "dolthub" && (
                <>
                  <div style={{ display: "grid", gap: "8px" }}>
                    <span
                      id="download-timeframes"
                      style={{
                        fontSize: "0.76rem",
                        letterSpacing: "0.08em",
                        textTransform: "uppercase",
                        color: "var(--color-text-muted)",
                      }}
                    >
                      Timeframes
                    </span>
                    <fieldset
                      aria-labelledby="download-timeframes"
                      style={{
                        display: "flex",
                        flexWrap: "wrap",
                        gap: "8px",
                        border: "none",
                        margin: 0,
                        padding: 0,
                      }}
                    >
                      {timeframeOptions.map((tf) => (
                        <button
                          key={tf}
                          type="button"
                          onClick={() => toggleTimeframe(tf)}
                          style={tfButtonStyle(selectedTimeframes.includes(tf))}
                        >
                          {tf}
                        </button>
                      ))}
                    </fieldset>
                  </div>

                  {isDukascopy && (
                    <div
                      style={{
                        fontSize: "0.8rem",
                        color: "var(--color-text-muted)",
                        lineHeight: 1.6,
                      }}
                    >
                      Dukascopy downloads run the in-repo pipeline: minute
                      data is fetched once and every selected timeframe is
                      published with both bid and ask sides. Tick and
                      1-second bars come from the hourly tick feed; 30-minute
                      and monthly bars are resampled like the rest.
                    </div>
                  )}

                  <DownloadDateFields
                    startDate={startDate}
                    endDate={endDate}
                    minStart={
                      isDukascopy && dukascopyMinStart
                        ? dukascopyMinStart
                        : undefined
                    }
                    onStartDateChange={setStartDate}
                    onEndDateChange={setEndDate}
                    inputStyle={inputStyle}
                  />
                </>
              )}
            </div>

            {isDukascopy &&
              parsedSymbols.length > 0 &&
              requestedTimeframes.length > 0 && (
                <div
                  style={{
                    display: "grid",
                    gap: "10px",
                    padding: "12px",
                    borderRadius: "14px",
                    background: "rgba(15, 23, 42, 0.56)",
                    border: "1px solid rgba(148, 163, 184, 0.16)",
                  }}
                >
                  <div style={fieldLabelStyle}>
                    Dukascopy coverage by timeframe
                  </div>
                  <DukascopyCoveragePanel
                    coverageRows={dukascopyTimeframeCoverage}
                    coverageBySymbol={dukascopyCoverage}
                    symbols={parsedSymbols}
                    minStart={dukascopyMinStart}
                    loaded={dukascopyCoverageLoaded}
                    error={dukascopyCoverageError}
                  />
                </div>
              )}
            {isDukascopy && !startDate && !requestsTickScope && (
              <div
                style={{
                  fontSize: "0.78rem",
                  color: "var(--color-text-muted)",
                }}
              >
                If Start Date is empty, the download will start from the
                earliest known date for each timeframe (or provider default when
                coverage is unknown).
              </div>
            )}
            {isDukascopy && requestsTickScope && (
              <div
                style={{
                  fontSize: "0.78rem",
                  color: "var(--color-text-muted)",
                }}
              >
                Tick and 1-second downloads require an explicit start date —
                the field is pre-filled with the last {TICK_SCOPE_LOOKBACK_DAYS}{" "}
                days; adjust it to widen or narrow the window.
              </div>
            )}
            {error && (
              <div style={{ color: "#fca5a5", fontSize: "0.82rem" }}>
                {error}
              </div>
            )}

            <div
              style={{
                display: "flex",
                justifyContent: "space-between",
                alignItems: "center",
                gap: "12px",
              }}
            >
              <div
                style={{ fontSize: "0.8rem", color: "var(--color-text-muted)" }}
              >
                Starting the job will hand it off to the global Task Manager.
              </div>
              <div style={{ display: "flex", gap: "10px" }}>
                <button
                  type="button"
                  onClick={onClose}
                  style={{
                    padding: "10px 14px",
                    borderRadius: "12px",
                    border: "1px solid var(--color-border)",
                    background: "transparent",
                    color: "var(--color-text)",
                    cursor: "pointer",
                  }}
                >
                  Cancel
                </button>
                <button
                  type="button"
                  onClick={handleSubmit}
                  style={{
                    display: "inline-flex",
                    alignItems: "center",
                    gap: "10px",
                    padding: "10px 16px",
                    borderRadius: "12px",
                    border: "none",
                    background: "linear-gradient(135deg, #2563eb, #0ea5e9)",
                    color: "#eff6ff",
                    cursor: "pointer",
                    fontWeight: 700,
                  }}
                >
                  <Download size={16} /> Start download
                </button>
              </div>
            </div>
          </>
        ) : (
          <>
            <div
              style={{
                display: "flex",
                justifyContent: "space-between",
                alignItems: "center",
                gap: "12px",
              }}
            >
              <div
                style={{ display: "flex", alignItems: "center", gap: "10px" }}
              >
                {statusIcon}
                <div>
                  <div
                    style={{
                      fontSize: "0.82rem",
                      textTransform: "uppercase",
                      letterSpacing: "0.16em",
                      color: "var(--color-text-muted)",
                    }}
                  >
                    Task stream
                  </div>
                  <div style={{ fontSize: "1.05rem", fontWeight: 700 }}>
                    Download task is {jobStatus}
                  </div>
                </div>
              </div>
              <div
                style={{
                  fontSize: "0.8rem",
                  color: "var(--color-text-muted)",
                  textAlign: "right",
                }}
              >
                Inputs are locked while the backend job is active.
              </div>
            </div>

            <LiveTerminal jobId={jobId} onStatusChange={handleStatusChange} />

            <div
              style={{
                display: "flex",
                justifyContent: "space-between",
                alignItems: "center",
                gap: "12px",
              }}
            >
              <div
                style={{ fontSize: "0.8rem", color: "var(--color-text-muted)" }}
              >
                You can keep this window open to tail the logs or close it and
                continue elsewhere.
              </div>
              <div style={{ display: "flex", gap: "10px" }}>
                {isTerminalTaskStatus(jobStatus) && (
                  <button
                    type="button"
                    onClick={resetStream}
                    style={{
                      display: "inline-flex",
                      alignItems: "center",
                      gap: "8px",
                      padding: "10px 14px",
                      borderRadius: "12px",
                      border: "1px solid var(--color-border)",
                      background: "transparent",
                      color: "var(--color-text)",
                      cursor: "pointer",
                    }}
                  >
                    <RotateCcw size={15} /> Queue another
                  </button>
                )}
                <button
                  type="button"
                  onClick={onClose}
                  style={{
                    display: "inline-flex",
                    alignItems: "center",
                    gap: "8px",
                    padding: "10px 14px",
                    borderRadius: "12px",
                    border: "none",
                    background:
                      "linear-gradient(135deg, rgba(37, 99, 235, 0.9), rgba(14, 165, 233, 0.9))",
                    color: "#eff6ff",
                    cursor: "pointer",
                    fontWeight: 700,
                  }}
                >
                  {isTerminalTaskStatus(jobStatus)
                    ? "Close terminal"
                    : "Hide terminal"}
                  <ArrowRight size={15} />
                </button>
              </div>
            </div>
          </>
        )}
      </div>
    </Modal>
  );
}
