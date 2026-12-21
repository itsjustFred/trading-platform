export type Tone = "success" | "danger" | "warning" | "info" | "neutral" | "violet";

const SUCCESS = new Set(["completed", "complete", "done", "active", "running", "success", "ok", "healthy", "live", "succeeded"]);
const DANGER = new Set(["failed", "error", "stopped", "halted", "dead", "crashed", "cancelled", "canceled", "rejected"]);
const WARNING = new Set(["queued", "pending", "paused", "draft", "degraded", "warn", "warning", "starting", "stale", "partial", "skipped", "manual_required"]);

/** Tone a free-form status string maps to; unknown statuses are neutral. */
export function statusTone(status: string): Tone {
  const key = status.trim().toLowerCase();
  if (SUCCESS.has(key)) return "success";
  if (DANGER.has(key)) return "danger";
  if (WARNING.has(key)) return "warning";
  return "neutral";
}


/** Text colour token for a value tone. Neutral stays the foreground colour. */
export const TONE_TEXT: Record<Tone, string> = {
  success: "text-success",
  danger: "text-destructive",
  warning: "text-warning",
  info: "text-primary",
  violet: "text-violet",
  neutral: "text-foreground",
};
