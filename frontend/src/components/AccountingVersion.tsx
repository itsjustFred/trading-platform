import type { AccountingVersionInfo } from "../api/types";
import { accountingMark, accountingSummary } from "../lib/accountingVersion";
import { Badge, Notice } from "../ui";

type Accounting = AccountingVersionInfo | null | undefined;

/** Marks one result that is not from the current accounting; renders nothing for a current one. */
export function AccountingBadge({ accounting, className }: Readonly<{ accounting: Accounting; className?: string }>) {
  const mark = accountingMark(accounting);
  if (!mark) return null;
  return (
    <Badge tone={mark.tone} title={mark.hint} className={className}>
      {mark.label}
    </Badge>
  );
}

/** Page-level explanation, shown while any of `results` is not from the current accounting. */
export function AccountingNotice({ results }: Readonly<{ results: readonly Accounting[] }>) {
  const summary = accountingSummary(results);
  if (summary.length === 0) return null;
  return (
    <div role="status">
      <Notice tone="warning">
        <span className="font-medium">{summary.join(", ")}.</span> Profit, Sharpe and the other statistics can
        differ from current results for the same run. Re-run them before comparing.
      </Notice>
    </div>
  );
}
