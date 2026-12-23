import { Notice } from "../ui";

const MAX_LISTED_ENTRIES = 10;

interface RejectedSignalRow {
  time: string;
  symbol: string;
}

interface ParsedRejectedSignals {
  count: number;
  rows: RejectedSignalRow[];
}

function asRecord(value: unknown): Record<string, unknown> | null {
  return typeof value === "object" && value !== null && !Array.isArray(value)
    ? (value as Record<string, unknown>)
    : null;
}

/**
 * Parse the backend's nested ``rejected_signals`` stats value defensively.
 *
 * Only a positive integer ``count`` shows the notice. A missing or malformed
 * value returns null; malformed entries are skipped rather than throwing.
 */
function parseRejectedSignals(value: unknown): ParsedRejectedSignals | null {
  const record = asRecord(value);
  if (!record) return null;
  const count = record.count;
  if (typeof count !== "number" || !Number.isInteger(count) || count <= 0) {
    return null;
  }
  const entries = Array.isArray(record.entries) ? record.entries : [];
  const rows: RejectedSignalRow[] = [];
  for (const entry of entries) {
    if (rows.length >= MAX_LISTED_ENTRIES) break;
    const row = asRecord(entry);
    if (!row) continue;
    const time = typeof row.time === "string" ? row.time : "";
    const symbol = typeof row.symbol === "string" ? row.symbol : "";
    if (!time && !symbol) continue;
    rows.push({ time, symbol });
  }
  return { count, rows };
}

interface RejectedSignalsNoticeProps {
  rejectedSignals?: unknown;
}

export function RejectedSignalsNotice({ rejectedSignals }: RejectedSignalsNoticeProps) {
  const parsed = parseRejectedSignals(rejectedSignals);
  if (!parsed) return null;

  const { count, rows } = parsed;
  const message =
    count === 1
      ? "1 entry was skipped: its stop equals the entry price."
      : `${count} entries were skipped: their stop equals the entry price.`;
  const remaining = count - rows.length;

  if (rows.length === 0) {
    return (
      <div role="status" data-testid="rejected-signals-notice">
        <Notice tone="warning">{message}</Notice>
      </div>
    );
  }

  return (
    <div role="status" data-testid="rejected-signals-notice">
      <Notice tone="warning">
        <details>
          <summary className="cursor-pointer">{message}</summary>
          <ul className="mt-2 list-disc pl-5 font-mono text-xs text-foreground">
            {rows.map((row, index) => (
              <li key={`${row.time}-${row.symbol}-${index}`}>
                {row.symbol ? `${row.symbol} ` : ""}
                {row.time}
              </li>
            ))}
            {remaining > 0 && <li>and {remaining} more</li>}
          </ul>
        </details>
      </Notice>
    </div>
  );
}
