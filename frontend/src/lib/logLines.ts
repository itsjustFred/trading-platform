import { stringifyUnknownValue } from "./unknownValue.ts";

/**
 * Parsing for the log viewer. Backend lines are either JSON objects (structured
 * logger) or plain text (uvicorn, tracebacks, legacy loggers); both are reduced
 * to the same row shape. Pure: no React, no fetching.
 */

export const LOG_LEVELS = ["ERROR", "WARNING", "INFO", "DEBUG"] as const;
export type LogLevel = (typeof LOG_LEVELS)[number];

/** Levels shown until the user switches others on (DEBUG is noisy). */
export const DEFAULT_LOG_LEVELS: readonly LogLevel[] = ["ERROR", "WARNING", "INFO"];

export interface ParsedLogLine {
  raw: string;
  timestampShort: string;
  timestampLong: string;
  level: LogLevel;
  module: string;
  func: string;
  message: string;
  data: Record<string, unknown> | null;
  isJson: boolean;
}

const POLLING_PATHS = new Set([
  "/api/tasks",
  "/api/data/tasks",
  "/api/live/accounts",
  "/api/live/deployments",
]);
const POLLING_PREFIXES = [
  "/api/tasks/",
  "/api/data/tasks/",
  "/api/live/balances/",
  "/api/live/stats/",
  "/api/live/deployment-stats/",
  "/api/live/trades/",
];
const CANONICAL_TIMESTAMP_RE =
  /^(\d{4}-\d{2}-\d{2}) (\d{2}:\d{2}:\d{2})(\.\d+)?( [Zz]|[+-]\d{2}:\d{2})?$/;
const TIMESTAMP_RE = /(\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}:\d{2})/;
const LOG_LEVEL_RE = /\b(ERROR|WARNING|WARN|INFO|DEBUG)\b/i;
const MODULE_FUNC_RE = /\b([A-Za-z_][\w.-]*)\.([A-Za-z_][\w<>-]*)\b/;
const TRACEBACK_FILE_RE = /File "(.*)\/(\w+)\.py", line \d+, in ([\w<>-]+)/;
const UVICORN_PREFIX_RE = /^\s*(INFO|ERROR|WARNING|DEBUG)\s*:\s*/i;

export function normalizeLevel(raw: string | undefined): LogLevel {
  const normalized = String(raw ?? "").toUpperCase();
  if (normalized.includes("ERROR")) return "ERROR";
  if (normalized.includes("WARN")) return "WARNING";
  if (normalized.includes("DEBUG")) return "DEBUG";
  return "INFO";
}

export function parseTimestamp(input: unknown): { short: string; long: string } {
  const raw = stringifyUnknownValue(input).trim();
  if (!raw) {
    return { short: "--:--:--", long: "Unknown timestamp" };
  }
  // Normalise common ISO variants so the canonical pattern stays simple:
  // "T" separator -> space, compact "+HHMM" zone -> "+HH:MM", bare
  // UTC suffix (Z/z) -> " Z" so the canonical pattern keeps matching.
  const normalized = raw
    .replace("T", " ")
    .replace(/([+-]\d{2})(\d{2})$/, "$1:$2")
    .replace(/ ?[Zz]$/, " Z");
  const canonicalMatch = CANONICAL_TIMESTAMP_RE.exec(normalized);
  if (canonicalMatch) {
    const datePart = canonicalMatch[1];
    const timePart = canonicalMatch[2];
    const millis = canonicalMatch[3] ?? "";
    const zone = canonicalMatch[4] ?? "";
    let long = `${datePart} ${timePart}${millis}`;
    if (zone) {
      long = `${long} ${zone}`;
    }
    return {
      short: timePart,
      long: long.trim(),
    };
  }

  const date = new Date(raw);
  if (!Number.isNaN(date.getTime())) {
    const short = date.toLocaleTimeString("en-GB", { hour12: false });
    const long = `${date.getFullYear()}-${String(date.getMonth() + 1).padStart(2, "0")}-${String(
      date.getDate(),
    ).padStart(2, "0")} ${String(date.getHours()).padStart(2, "0")}:${String(
      date.getMinutes(),
    ).padStart(2, "0")}:${String(date.getSeconds()).padStart(2, "0")}`;
    return { short, long };
  }
  return { short: raw.slice(0, 8), long: raw };
}

function tryParseJson(line: string): Record<string, unknown> | null {
  try {
    const parsed = JSON.parse(line) as unknown;
    if (typeof parsed === "object" && parsed !== null) {
      return parsed as Record<string, unknown>;
    }
    return null;
  } catch {
    return null;
  }
}

function parsePlainLine(line: string): ParsedLogLine {
  const timestampMatch = TIMESTAMP_RE.exec(line);
  const levelMatch = LOG_LEVEL_RE.exec(line);
  const moduleFuncMatch = MODULE_FUNC_RE.exec(line);
  const tracebackMatch = TRACEBACK_FILE_RE.exec(line);
  const uvicornPrefixMatch = UVICORN_PREFIX_RE.exec(line);
  const level = normalizeLevel(levelMatch?.[1] ?? line);
  const timestamp = parseTimestamp(timestampMatch?.[1] ?? "");
  const moduleName = (
    tracebackMatch?.[2] ||
    moduleFuncMatch?.[1] ||
    (uvicornPrefixMatch ? "uvicorn" : "app")
  ).trim();
  const funcName = (tracebackMatch?.[3] || moduleFuncMatch?.[2] || "—").trim();
  const uvicornPrefixLength = uvicornPrefixMatch?.[0].length ?? 0;
  const message =
    (uvicornPrefixLength > 0 ? line.slice(uvicornPrefixLength) : line).trim() ||
    line;
  return {
    raw: line,
    timestampShort: timestamp.short,
    timestampLong: timestamp.long,
    level,
    module: moduleName || "app",
    func: funcName || "—",
    message,
    data: null,
    isJson: false,
  };
}

export function parseLogLine(line: string): ParsedLogLine {
  const json = tryParseJson(line);
  if (!json) {
    return parsePlainLine(line);
  }

  const ts = parseTimestamp(json.timestamp);
  const level = normalizeLevel(stringifyUnknownValue(json.level));
  const moduleName = stringifyUnknownValue(json.module) || "app";
  const func = stringifyUnknownValue(json.function ?? json.func) || "—";
  const message = stringifyUnknownValue(json.message ?? line);
  const data =
    typeof json.data === "object" && json.data !== null
      ? (json.data as Record<string, unknown>)
      : null;

  return {
    raw: line,
    timestampShort: ts.short,
    timestampLong: ts.long,
    level,
    module: moduleName,
    func,
    message,
    data,
    isJson: true,
  };
}

/** True for access-log lines of the dashboard's own polling requests. */
export function isPollingLog(entry: ParsedLogLine): boolean {
  const plainMessage = entry.message || "";
  if (
    plainMessage.includes("GET /api/data/tasks") ||
    plainMessage.includes('"GET /api/data/tasks')
  ) {
    return true;
  }
  if (!entry.isJson) {
    return entry.message.includes("GET /api/data/tasks");
  }
  const maybePath = typeof entry.data?.path === "string" ? entry.data.path : "";
  const path = String(maybePath || "").split("?", 1)[0];
  if (!path) return false;
  if (path.includes("/api/data/tasks")) return true;
  if (POLLING_PATHS.has(path)) return true;
  return POLLING_PREFIXES.some((prefix) => path.startsWith(prefix));
}

/** Human file size: "512 B", "3.4 KB", "1.2 MB", "—" when unknown. */
export function formatLogSize(bytes: number | null | undefined): string {
  if (bytes == null || !Number.isFinite(bytes) || bytes < 0) return "—";
  if (bytes < 1024) return `${Math.round(bytes)} B`;
  const units = ["KB", "MB", "GB"];
  let value = bytes / 1024;
  let unit = 0;
  while (value >= 1024 && unit < units.length - 1) {
    value /= 1024;
    unit += 1;
  }
  return `${value.toFixed(value < 10 ? 1 : 0)} ${units[unit]}`;
}

/** "2026-12-20 14:03" in local time, "—" when missing or unparseable. */
export function formatLogModified(iso: string | null | undefined): string {
  if (!iso) return "—";
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) return "—";
  const pad = (n: number) => String(n).padStart(2, "0");
  return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())} ${pad(date.getHours())}:${pad(date.getMinutes())}`;
}
