/**
 * `YYYY-MM-DD HH:mm UTC` for an ISO timestamp. Times are shown in UTC so every
 * operator reads the same instant. A value that does not parse is returned as
 * received rather than dropped.
 */
export function formatUtcMinute(value: string): string {
  const parsed = Date.parse(value);
  if (!Number.isFinite(parsed)) return value;
  return `${new Date(parsed).toISOString().slice(0, 16).replace("T", " ")} UTC`;
}
