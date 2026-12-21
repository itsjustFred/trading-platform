import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { useSearchParams } from "react-router-dom";

import { getLogContent, getLogs } from "../api/client";
import type { LogFile } from "../api/types";
import { useToast } from "../components/toastContext";
import { Button, Notice, PageBody, PageHeader } from "../ui";
import { useDebouncedValue } from "../hooks/useDebouncedValue";
import { ALL_AREAS, filterLogFilesByArea, type LogAreaFilter, LOG_AREAS } from "../lib/logAreas.ts";
import {
  DEFAULT_LOG_LEVELS,
  LOG_LEVELS,
  isPollingLog,
  parseLogLine,
  type LogLevel,
  type ParsedLogLine,
} from "../lib/logLines.ts";
import { LogFileList, type LogFileRow } from "../features/logging/LogFileList";
import { LogFilters, LINE_COUNT_OPTIONS } from "../features/logging/LogFilters";
import { LogViewer } from "../features/logging/LogViewer";

const ALL_LOGS = "ALL_LOGS";
const LOG_REFRESH_MS = 5000;
// Keeps keystrokes in the search box from refetching the whole tail each time.
const LOG_SEARCH_DEBOUNCE_MS = 300;
const DEFAULT_LINE_COUNT = 5000;

const parseArea = (raw: string | null): LogAreaFilter =>
  raw !== null && (LOG_AREAS as readonly string[]).includes(raw) ? (raw as LogAreaFilter) : ALL_AREAS;

const parseLevels = (raw: string | null): LogLevel[] => {
  if (raw === null) return [...DEFAULT_LOG_LEVELS];
  const requested = raw.split(",");
  return LOG_LEVELS.filter((level) => requested.includes(level));
};

const parseLineCount = (raw: string | null): number => {
  const value = Number(raw);
  return (LINE_COUNT_OPTIONS as readonly number[]).includes(value) ? value : DEFAULT_LINE_COUNT;
};

const parseList = (raw: string | null): string[] =>
  raw ? raw.split(",").filter((item) => item.length > 0) : [];

/**
 * Logs page. Filters (file, area, levels, search, lines, modules, polling) are
 * URL search params so a reload or a shared link keeps the view.
 */
export function LoggingPage() {
  const { showToast } = useToast();
  const [searchParams, setSearchParams] = useSearchParams();
  const [logFiles, setLogFiles] = useState<LogFileRow[]>([]);
  const [lines, setLines] = useState<string[]>([]);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [hasLoadedOnce, setHasLoadedOnce] = useState(false);
  const [autoRefresh, setAutoRefresh] = useState(true);
  const [autoScroll, setAutoScroll] = useState(true);
  const [expandedRows, setExpandedRows] = useState<Set<string>>(new Set());
  const tableContainerRef = useRef<HTMLDivElement>(null);

  const selectedFileParam = searchParams.get("file") ?? ALL_LOGS;
  const area = parseArea(searchParams.get("area"));
  const selectedLevels = parseLevels(searchParams.get("levels"));
  const search = searchParams.get("q") ?? "";
  const debouncedSearch = useDebouncedValue(search, LOG_SEARCH_DEBOUNCE_MS);
  const lineCount = parseLineCount(searchParams.get("lines"));
  const selectedModules = parseList(searchParams.get("modules"));
  const showPolling = searchParams.get("polling") === "show";

  /** Writes one or more params; `null` removes the param (back to its default). */
  const updateParams = useCallback(
    (patch: Record<string, string | null>) => {
      setSearchParams(
        (current) => {
          const next = new URLSearchParams(current);
          for (const [key, value] of Object.entries(patch)) {
            if (value === null) next.delete(key);
            else next.set(key, value);
          }
          return next;
        },
        { replace: true },
      );
    },
    [setSearchParams],
  );

  /** Clears the viewer so a changed file or level never shows stale lines. */
  const resetViewer = useCallback(() => {
    setLoadError(null);
    setHasLoadedOnce(false);
    setLines([]);
  }, []);

  useEffect(() => {
    getLogs()
      .then((files) => {
        const named = files.filter((entry) => entry.name !== ALL_LOGS);
        const totalBytes = named.reduce((sum, entry) => sum + entry.size_bytes, 0);
        const newest = named
          .map((entry) => entry.modified)
          .filter((value): value is string => value !== null)
          .sort((a, b) => a.localeCompare(b))
          .at(-1);
        const rows: LogFileRow[] = [
          { name: ALL_LOGS, sizeBytes: totalBytes, modified: newest ?? null },
          ...named.map((entry: LogFile) => ({
            name: entry.name,
            sizeBytes: entry.size_bytes,
            modified: entry.modified,
          })),
        ];
        setLogFiles(rows);
      })
      .catch(() => {
        setLogFiles([{ name: ALL_LOGS, sizeBytes: null, modified: null }]);
        showToast("Failed to list log files. Showing aggregate stream only.", "error");
        setHasLoadedOnce(true);
      });
  }, [showToast]);

  const fileNames = useMemo(() => logFiles.map((file) => file.name), [logFiles]);
  const visibleNames = useMemo(
    () => filterLogFilesByArea(fileNames, area, ALL_LOGS),
    [fileNames, area],
  );
  const fileCount = fileNames.filter((name) => name !== ALL_LOGS).length;
  const visibleFiles = useMemo(
    () => logFiles.filter((file) => visibleNames.includes(file.name)),
    [logFiles, visibleNames],
  );

  // Before the list loads we trust the URL; afterwards the selection must be
  // one of the files in the active area, or the first such file.
  const activeLogFile = useMemo(() => {
    if (fileNames.length === 0) return selectedFileParam;
    if (visibleNames.includes(selectedFileParam)) return selectedFileParam;
    return visibleNames[0] ?? "";
  }, [fileNames, visibleNames, selectedFileParam]);

  const levelParam = useMemo(() => {
    if (selectedLevels.length === LOG_LEVELS.length) return undefined;
    return selectedLevels.join(",");
  }, [selectedLevels]);

  useEffect(() => {
    let warned = false;
    if (!activeLogFile) return;
    let active = true;

    const loadLogs = () =>
      getLogContent(activeLogFile, lineCount, levelParam, debouncedSearch.trim() || undefined)
        .then((payload) => {
          if (!active) return;
          setLines(payload.lines ?? []);
          setLoadError(null);
          setHasLoadedOnce(true);
        })
        .catch(() => {
          if (!active) return;
          setLoadError("Failed to refresh log content.");
          setHasLoadedOnce(true);
          if (!warned) {
            showToast("Failed to refresh log content.", "error");
            warned = true;
          }
        });

    void loadLogs();
    if (!autoRefresh) {
      return () => {
        active = false;
      };
    }
    const interval = window.setInterval(() => {
      void loadLogs();
    }, LOG_REFRESH_MS);

    return () => {
      active = false;
      window.clearInterval(interval);
    };
  }, [activeLogFile, levelParam, debouncedSearch, lineCount, autoRefresh, showToast]);

  const parsedEntries = useMemo(() => lines.map(parseLogLine), [lines]);

  const moduleOptions = useMemo(
    () =>
      [...new Set(parsedEntries.map((entry) => entry.module).filter(Boolean))].sort((a, b) =>
        a.localeCompare(b),
      ),
    [parsedEntries],
  );

  const selectedModulesEffective = useMemo(
    () => selectedModules.filter((module) => moduleOptions.includes(module)),
    [moduleOptions, selectedModules],
  );

  const filteredEntries = useMemo(() => {
    const query = search.trim().toLowerCase();
    return parsedEntries.filter((entry: ParsedLogLine) => {
      if (!selectedLevels.includes(entry.level)) return false;
      if (selectedModulesEffective.length > 0 && !selectedModulesEffective.includes(entry.module)) {
        return false;
      }
      if (!showPolling && isPollingLog(entry)) return false;
      if (!query) return true;
      const serialized =
        `${entry.timestampLong} ${entry.level} ${entry.module} ${entry.func} ${entry.message} ${
          entry.data ? JSON.stringify(entry.data) : ""
        }`.toLowerCase();
      return serialized.includes(query);
    });
  }, [parsedEntries, search, selectedLevels, selectedModulesEffective, showPolling]);

  useEffect(() => {
    if (!autoScroll) return;
    const container = tableContainerRef.current;
    if (!container) return;
    container.scrollTop = container.scrollHeight;
  }, [autoScroll, filteredEntries]);

  const toggleExpanded = useCallback((rowId: string) => {
    setExpandedRows((current) => {
      const next = new Set(current);
      if (next.has(rowId)) next.delete(rowId);
      else next.add(rowId);
      return next;
    });
  }, []);

  const toggleLevel = (level: LogLevel) => {
    resetViewer();
    const next = selectedLevels.includes(level)
      ? selectedLevels.filter((item) => item !== level)
      : LOG_LEVELS.filter((item) => item === level || selectedLevels.includes(item));
    updateParams({ levels: next.join(",") });
  };

  const selectFile = (name: string) => {
    resetViewer();
    updateParams({ file: name === ALL_LOGS ? null : name });
  };

  const changeArea = (next: LogAreaFilter) => {
    resetViewer();
    updateParams({ area: next === ALL_AREAS ? null : next });
  };

  const changeLineCount = (next: number) => {
    resetViewer();
    updateParams({ lines: next === DEFAULT_LINE_COUNT ? null : String(next) });
  };

  const loading = !hasLoadedOnce && loadError == null;
  const activeLabel = activeLogFile === ALL_LOGS ? "All logs" : activeLogFile || "No file";

  return (
    <div className="flex h-screen min-h-0 flex-col">
      <PageHeader
        title="Logs"
        description={`${fileCount} files · ${lines.length.toLocaleString("en-US")} lines loaded`}
        actions={
          <>
            <Button
              variant={autoRefresh ? "outline" : "ghost"}
              onClick={() => setAutoRefresh((current) => !current)}
              aria-pressed={autoRefresh}
            >
              Auto-refresh {autoRefresh ? "on" : "off"}
            </Button>
            <Button
              variant={autoScroll ? "outline" : "ghost"}
              onClick={() => setAutoScroll((current) => !current)}
              aria-pressed={autoScroll}
            >
              Follow tail
            </Button>
            <Button
              variant="outline"
              onClick={() => {
                const container = tableContainerRef.current;
                if (container) container.scrollTop = container.scrollHeight;
              }}
            >
              Jump to end
            </Button>
          </>
        }
      >
        <LogFilters
          area={area}
          onAreaChange={changeArea}
          levels={selectedLevels}
          onLevelToggle={toggleLevel}
          search={search}
          onSearchChange={(value) => updateParams({ q: value === "" ? null : value })}
          lineCount={lineCount}
          onLineCountChange={changeLineCount}
          moduleOptions={moduleOptions}
          selectedModules={selectedModulesEffective}
          onModulesChange={(next) => updateParams({ modules: next.length ? next.join(",") : null })}
          showPolling={showPolling}
          onShowPollingChange={(show) => updateParams({ polling: show ? "show" : null })}
        />
      </PageHeader>

      <PageBody className="flex min-h-0 flex-1 flex-col">
        <div className="grid min-h-0 flex-1 gap-4 md:grid-cols-[240px_minmax(0,1fr)]">
          <LogFileList
            files={visibleFiles}
            activeFile={activeLogFile}
            aggregateName={ALL_LOGS}
            onSelect={selectFile}
          />

          <div className="flex min-h-0 min-w-0 flex-col gap-2">
            <div className="flex items-center justify-between gap-2 text-xs text-muted-foreground">
              <span className="truncate font-mono">{activeLabel}</span>
              <span className="tabular-nums">
                {filteredEntries.length.toLocaleString("en-US")} shown · {selectedLevels.length} levels
              </span>
            </div>
            {loadError ? <Notice tone="danger">{loadError}</Notice> : null}
            <LogViewer
              entries={filteredEntries}
              loading={loading}
              emptyText={activeLogFile === "" ? "No log files in this area." : "No matching log entries."}
              containerRef={tableContainerRef}
              expandedRows={expandedRows}
              onToggleExpanded={toggleExpanded}
            />
          </div>
        </div>
      </PageBody>
    </div>
  );
}
