import type { DataTaskStatusResponse } from "../api/types";

/**
 * Task vocabulary shared by the Task Hub and its row/log rendering.
 *
 * The backend serialises a task with `category` (one of `backtest`,
 * `download`, `optimization`, `resample`) plus `kind`/`source` fallbacks.
 * Keeping the label, progress and duration helpers here means the table, the
 * expanded log and any future view agree on what a missing value looks like:
 * an unmeasured value is "—", never 0.
 */

export const TASK_CATEGORIES = [
  "backtest",
  "optimization",
  "download",
  "resample",
] as const;

export type TaskCategory = (typeof TASK_CATEGORIES)[number];

const KNOWN_CATEGORIES: ReadonlySet<string> = new Set(TASK_CATEGORIES);

function asString(value: unknown): string {
  return typeof value === "string" ? value.trim() : "";
}

export function isFiniteNumber(value: unknown): value is number {
  return typeof value === "number" && Number.isFinite(value);
}

/** Map the task's category/kind/source onto the backend's four categories. */
export function taskCategory(task: DataTaskStatusResponse): TaskCategory {
  const category = asString(task.category).toLowerCase();
  if (KNOWN_CATEGORIES.has(category)) return category as TaskCategory;

  const kind = asString(task.kind).toLowerCase();
  const source = asString(task.source).toLowerCase();
  if (kind === "backtest") return "backtest";
  if (kind === "optimization" || kind === "agent_conversion") return "optimization";
  if (source === "resample") return "resample";
  return "download";
}

export function taskTypeLabel(task: DataTaskStatusResponse): string {
  switch (taskCategory(task)) {
    case "backtest":
      return "Backtest";
    case "optimization":
      return "Optimization";
    case "resample":
      return "Resample";
    case "download":
      return "Data download";
  }
}

export function taskCategoryLabel(category: TaskCategory): string {
  switch (category) {
    case "backtest":
      return "Backtest";
    case "optimization":
      return "Optimization";
    case "resample":
      return "Resample";
    case "download":
      return "Data download";
  }
}

/**
 * Progress as 0..100, or null when the server never reported one. The old
 * page coerced a missing progress to 0, which reads as "just started" for a
 * task that may have lost its counter; callers render null as "—".
 */
export function taskProgressPercent(
  task: DataTaskStatusResponse,
): number | null {
  const primary = task.progress_percent;
  if (isFiniteNumber(primary)) {
    return Math.max(0, Math.min(100, primary));
  }
  const nested = task.progress?.percent;
  if (isFiniteNumber(nested)) {
    return Math.max(0, Math.min(100, nested));
  }
  return null;
}

export function taskMessage(task: DataTaskStatusResponse): string {
  return (
    asString(task.progress_message) ||
    asString(task.progress?.current) ||
    asString(task.description) ||
    "Waiting for task output..."
  );
}

export function taskErrorMessage(task: DataTaskStatusResponse): string {
  return asString(task.error_message) || asString(task.error);
}

/** Human duration from seconds. Missing/negative/non-finite is unknown. */
export function formatDuration(seconds?: number | null): string {
  if (seconds == null || !Number.isFinite(seconds) || seconds < 0) return "—";
  const total = Math.floor(seconds);
  const days = Math.floor(total / 86_400);
  const hours = Math.floor((total % 86_400) / 3_600);
  const minutes = Math.floor((total % 3_600) / 60);
  const rest = total % 60;
  if (days > 0) return `${days}d ${hours}h`;
  if (hours > 0) return `${hours}h ${minutes}m`;
  if (minutes > 0) return `${minutes}m ${rest}s`;
  return `${rest}s`;
}

/**
 * Relative timestamp for lists ("3 min ago"). Missing/invalid timestamps are
 * "—"; future timestamps collapse to "just now" rather than counting backwards.
 */
export function formatRelativeTime(value?: string | null): string {
  if (!value) return "—";
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return "—";
  const seconds = Math.floor((Date.now() - date.getTime()) / 1000);
  if (seconds < 10) return "just now";
  if (seconds < 60) return `${seconds} seconds ago`;
  const minutes = Math.floor(seconds / 60);
  if (minutes < 60) return `${minutes} min${minutes === 1 ? "" : "s"} ago`;
  const hours = Math.floor(minutes / 60);
  if (hours < 24) return `${hours} hour${hours === 1 ? "" : "s"} ago`;
  const days = Math.floor(hours / 24);
  if (days < 365) return `${days} day${days === 1 ? "" : "s"} ago`;
  const years = Math.floor(days / 365);
  return `${years} year${years === 1 ? "" : "s"} ago`;
}

/** Absolute timestamp for a tooltip/detail, or "—" when unusable. */
export function formatTimestamp(value?: string | null): string {
  if (!value) return "—";
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return "—";
  return date.toLocaleString();
}

export function byNewest(
  left: DataTaskStatusResponse,
  right: DataTaskStatusResponse,
): number {
  const stamp = (task: DataTaskStatusResponse): number =>
    Date.parse(
      task.completed_at ||
        task.finished_at ||
        task.updated_at ||
        task.created_at ||
        "",
    ) || 0;
  return stamp(right) - stamp(left);
}

/**
 * The id of the backtest result a completed backtest task produced, when the
 * payload carries one. The list endpoint does not always include the task
 * config, so every plausible key is checked; an absent id means "no link"
 * rather than a guessed one.
 */
export function backtestResultId(
  task: DataTaskStatusResponse,
): string | null {
  const record = task as unknown as Record<string, unknown>;
  const candidates: unknown[] = [
    record.backtest_id,
    record.result_id,
    record.resultBacktestId,
    record.result,
    record.config,
    record.config_json,
  ];
  for (const candidate of candidates) {
    if (typeof candidate === "string" && candidate.trim()) {
      return candidate.trim();
    }
    if (isFiniteNumber(candidate)) return String(candidate);
    if (candidate && typeof candidate === "object") {
      const nested = candidate as Record<string, unknown>;
      const nestedId = nested.backtest_id ?? nested.id ?? nested.result_id;
      if (typeof nestedId === "string" && nestedId.trim()) return nestedId.trim();
      if (isFiniteNumber(nestedId)) return String(nestedId);
    }
  }
  return null;
}