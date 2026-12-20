import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { ArrowRight, Download, Loader2, RotateCcw } from "lucide-react";

import { Button, Field, FormSection, Input, Notice, Select, cn } from "../ui";

import {
  downloadData,
  getDukascopyGenesis,
  getDukascopyInstruments,
} from "../api/client";
import type {
  DukascopyGenesisResponse,
  DukascopyInstrument,
} from "../api/types";
import { describeError } from "../lib/errorMessage";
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
  isDukascopy,
  symbolsPlaceholder,
  dukascopyInstruments,
  dukascopyRegistryFailed,
}: Readonly<DownloadSourceFieldsProps>) {
  return (
    <div className="grid gap-3 md:grid-cols-2">
      <Field label="Provider" help="Where the bars come from. Each provider keeps its own history depth.">
        {(id) => (
          <Select id={id} value={source} onChange={(event) => onSourceChange(event.target.value)}>
            <option value="dukascopy">Dukascopy</option>
            <option value="yfinance">Yahoo Finance</option>
            <option value="huggingface">HuggingFace (OHLCV-1m)</option>
            <option value="alpaca">Alpaca</option>
            <option value="dolthub">Dolthub (Update All)</option>
          </Select>
        )}
      </Field>
      <Field
        label={isDukascopy ? "Instrument set" : "Symbols"}
        help={
          source === "dolthub"
            ? "Dolthub always updates the full dataset; symbols are ignored."
            : "Comma-separated, e.g. EURUSD, XAUUSD."
        }
      >
        {(id) => (
          <>
            <Input
              id={id}
              value={symbols}
              onChange={(event) => onSymbolsChange(event.target.value)}
              list={isDukascopy ? "dukascopy-instruments" : undefined}
              placeholder={symbolsPlaceholder}
              disabled={source === "dolthub"}
            />
            {isDukascopy && (
              <datalist id="dukascopy-instruments">
                {dukascopyInstruments
                  ? dukascopyInstruments.map((inst) => (
                      <option key={inst.symbol} value={inst.symbol} label={`${inst.name} · ${inst.asset_class}`} />
                    ))
                  : DUKASCOPY_INSTRUMENTS.map((inst) => <option key={inst} value={inst} />)}
              </datalist>
            )}
          </>
        )}
      </Field>
      {isDukascopy && dukascopyInstruments === null && dukascopyRegistryFailed && (
        <Notice tone="warning" className="md:col-span-2">
          Instrument suggestions unavailable — type any Dukascopy symbol (e.g. EURUSD); the backend validates on
          submit.
        </Notice>
      )}
    </div>
  );
}

interface DownloadDateFieldsProps {
  startDate: string;
  endDate: string;
  minStart: string | undefined;
  onStartDateChange: (value: string) => void;
  onEndDateChange: (value: string) => void;
}

function DownloadDateFields({
  startDate,
  endDate,
  minStart,
  onStartDateChange,
  onEndDateChange,
}: Readonly<DownloadDateFieldsProps>) {
  return (
    <div className="grid gap-3 md:grid-cols-2">
      <Field
        label="Start date"
        help={
          minStart
            ? `On or after ${minStart}, the earliest Dukascopy coverage for the selection.`
            : "Empty = the earliest known date for each timeframe."
        }
      >
        {(id) => (
          <Input
            id={id}
            type="date"
            value={startDate}
            min={minStart}
            onChange={(event) => onStartDateChange(event.target.value)}
          />
        )}
      </Field>
      <Field label="End date">
        {(id) => (
          <Input id={id} type="date" value={endDate} onChange={(event) => onEndDateChange(event.target.value)} />
        )}
      </Field>
    </div>
  );
}

function tfButtonClass(active: boolean): string {
  return cn(
    "h-7 cursor-pointer rounded-full border px-3 font-mono text-xs font-semibold uppercase tracking-wider transition-colors",
    active
      ? "border-primary/50 bg-primary/15 text-primary"
      : "border-border text-muted-foreground hover:text-foreground",
  );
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

function coverageBadgeClass(available: boolean): string {
  return cn(
    "inline-flex items-center gap-1.5 whitespace-nowrap rounded-full border px-2.5 py-1 font-mono text-[11px] font-semibold",
    available ? "border-success/30 bg-success/15 text-success" : "border-border bg-background/60 text-muted-foreground",
  );
}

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
      <div className="inline-flex items-center gap-2 text-xs text-muted-foreground">
        <Loader2 className="h-3.5 w-3.5 animate-spin" />
        Loading timeframe coverage…
      </div>
    );
  }
  if (error) {
    return <div className="text-xs text-destructive">{error}</div>;
  }
  if (coverageRows.length === 0) {
    return (
      <div className="text-xs text-muted-foreground">
        Enter one or more instruments and select at least one timeframe to inspect coverage.
      </div>
    );
  }
  return (
    <div className="flex flex-col gap-3">
      {coverageRows.map((row) => (
        <div key={row.timeframe} className="flex flex-col gap-2 rounded-md border border-border bg-background/60 p-3">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <div className="flex items-center gap-2">
              <span className={cn(coverageBadgeClass(row.available), "uppercase tracking-wider")}>
                {formatCoverageTimeframe(row.timeframe)}
              </span>
              <span className="font-mono text-xs tabular-nums">
                {row.availableCount}/{row.symbolCount} available
              </span>
            </div>
            <div className="text-xs text-muted-foreground">
              {row.start ? `Available since ${row.start}` : "Not found"}
            </div>
          </div>
          <div className="flex flex-wrap gap-1.5">
            {symbols.map((symbol) => {
              const coverage = coverageBySymbol[symbol]?.[row.timeframe];
              const available = Boolean(coverage?.available && coverage?.start);
              return (
                <span key={`${symbol}-${row.timeframe}`} className={coverageBadgeClass(available)}>
                  {symbol} · {available ? coverage?.start : "Not found"}
                </span>
              );
            })}
          </div>
          {!row.available && row.missingSymbols.length > 0 && (
            <div className="text-[11px] text-muted-foreground" title={row.missingSymbols.join(", ")}>
              Missing: {formatMissingSymbols(row.missingSymbols)}
            </div>
          )}
        </div>
      ))}
      {minStart ? (
        <div className="text-xs text-primary">
          Explicit Start Date must be on or after <strong>{minStart}</strong> for selected timeframe entries with known
          Dukascopy coverage.
        </div>
      ) : (
        <div className="text-xs text-muted-foreground">
          No known Dukascopy start dates for the selected instrument/timeframe scope.
        </div>
      )}
    </div>
  );
}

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
      setError(describeError(err, "Failed to start download."));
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
      {!isStreaming ? (
        <div className="flex flex-col gap-4">
          <FormSection
            title="Scope"
            description="Pick a provider, the instruments and the timeframes to fetch."
          >
            <DownloadSourceFields
              source={source}
              symbols={symbols}
              onSourceChange={handleSourceChange}
              onSymbolsChange={setSymbols}
              isDukascopy={isDukascopy}
              symbolsPlaceholder={symbolsPlaceholder}
              dukascopyInstruments={dukascopyInstruments}
              dukascopyRegistryFailed={dukascopyRegistryFailed}
            />

            {source !== "dolthub" && (
              <>
                <div className="flex flex-col gap-1.5">
                  <span
                    id="download-timeframes"
                    className="text-[11px] font-medium uppercase tracking-wider text-muted-foreground"
                  >
                    Timeframes
                  </span>
                  <fieldset aria-labelledby="download-timeframes" className="m-0 flex flex-wrap gap-1.5 border-0 p-0">
                    {timeframeOptions.map((tf) => {
                      const active = selectedTimeframes.includes(tf);
                      return (
                        <button
                          key={tf}
                          type="button"
                          aria-pressed={active}
                          onClick={() => toggleTimeframe(tf)}
                          className={tfButtonClass(active)}
                        >
                          {tf}
                        </button>
                      );
                    })}
                  </fieldset>
                </div>

                {isDukascopy && (
                  <p className="text-xs leading-relaxed text-muted-foreground">
                    Dukascopy downloads run the in-repo pipeline: minute data is fetched once and every selected
                    timeframe is published with both bid and ask sides. Tick and 1-second bars come from the hourly
                    tick feed; 30-minute and monthly bars are resampled like the rest.
                  </p>
                )}

                <DownloadDateFields
                  startDate={startDate}
                  endDate={endDate}
                  minStart={isDukascopy && dukascopyMinStart ? dukascopyMinStart : undefined}
                  onStartDateChange={setStartDate}
                  onEndDateChange={setEndDate}
                />
              </>
            )}
          </FormSection>

          {isDukascopy && parsedSymbols.length > 0 && requestedTimeframes.length > 0 && (
            <FormSection title="Dukascopy coverage by timeframe">
              <DukascopyCoveragePanel
                coverageRows={dukascopyTimeframeCoverage}
                coverageBySymbol={dukascopyCoverage}
                symbols={parsedSymbols}
                minStart={dukascopyMinStart}
                loaded={dukascopyCoverageLoaded}
                error={dukascopyCoverageError}
              />
            </FormSection>
          )}

          {isDukascopy && !startDate && !requestsTickScope && (
            <p className="text-xs text-muted-foreground">
              If Start Date is empty, the download will start from the earliest known date for each timeframe (or
              provider default when coverage is unknown).
            </p>
          )}
          {isDukascopy && requestsTickScope && (
            <Notice tone="warning">
              Tick and 1-second downloads require an explicit start date — the field is pre-filled with the last{" "}
              {TICK_SCOPE_LOOKBACK_DAYS} days; adjust it to widen or narrow the window.
            </Notice>
          )}
          {error && <Notice tone="danger">{error}</Notice>}

          <div className="flex flex-wrap items-center justify-between gap-3 border-t border-border pt-4">
            <p className="text-xs text-muted-foreground">Starting the job hands it to the global Task Manager.</p>
            <div className="flex gap-2">
              <Button variant="outline" onClick={onClose}>
                Cancel
              </Button>
              <Button variant="primary" onClick={handleSubmit} icon={<Download className="h-3.5 w-3.5" />}>
                Start download
              </Button>
            </div>
          </div>
        </div>
      ) : (
        <div className="flex flex-col gap-4">
          <div className="flex flex-wrap items-center justify-between gap-3">
            <div className="flex items-center gap-2.5">
              {statusIcon}
              <div>
                <div className="text-[10px] uppercase tracking-widest text-muted-foreground">Task stream</div>
                <div className="text-sm font-semibold">Download task is {jobStatus}</div>
              </div>
            </div>
            <p className="text-xs text-muted-foreground">Inputs are locked while the backend job is active.</p>
          </div>

          <LiveTerminal jobId={jobId} onStatusChange={handleStatusChange} />

          <div className="flex flex-wrap items-center justify-between gap-3 border-t border-border pt-4">
            <p className="text-xs text-muted-foreground">
              You can keep this window open to tail the logs or close it and continue elsewhere.
            </p>
            <div className="flex gap-2">
              {isTerminalTaskStatus(jobStatus) && (
                <Button variant="outline" onClick={resetStream} icon={<RotateCcw className="h-3.5 w-3.5" />}>
                  Queue another
                </Button>
              )}
              <Button variant="primary" onClick={onClose}>
                {isTerminalTaskStatus(jobStatus) ? "Close terminal" : "Hide terminal"}
                <ArrowRight className="h-3.5 w-3.5" />
              </Button>
            </div>
          </div>
        </div>
      )}
    </Modal>
  );
}
