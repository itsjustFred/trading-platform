import type { LiveAccount } from "../api/types";

/**
 * Display name for a live account: the configured name when present, else a
 * broker/demo descriptor. Shared by the kill-switch panel and the live hub so
 * the same account never gets two different labels on two screens.
 */
export function liveAccountLabel(account: LiveAccount): string {
  const resolved = account.name.trim();
  if (resolved) {
    return resolved;
  }
  return `${account.broker} ${account.is_demo ? "Demo" : "Live"}`;
}

/** Option text for account `<select>`s: label plus broker and environment. */
export function liveAccountOptionLabel(account: LiveAccount): string {
  return `${liveAccountLabel(account)} · ${account.broker} · ${account.is_demo ? "Demo" : "Live"}`;
}

/** True when an API error is the backend's 404 for an account id it does not know. */
export function isAccountNotFoundError(error: unknown): boolean {
  return (
    typeof error === "object" &&
    error !== null &&
    (error as { status?: unknown }).status === 404
  );
}

/**
 * Whether `GET /api/live/positions/{id}` can answer for this account. The
 * backend reads positions from Alpaca only and refuses every other broker with
 * a 400, so the Live Hub shows "—" for those instead of asking.
 */
export function accountReportsOpenPositions(account: LiveAccount): boolean {
  return account.broker.trim().toLowerCase() === "alpaca";
}

/**
 * Why an account's realized P&L from the backend cannot be shown, or null when
 * it can. The backend multiplies price moves by the raw fill quantity, which is
 * account currency only for Alpaca shares; for cTrader it misses the symbol's
 * point value and is wrong by orders of magnitude (#784).
 */
export function unpricedPnlReason(account: LiveAccount | null): string | null {
  if (account === null) return "the account's broker is not known yet";
  return account.broker.trim().toLowerCase() === "alpaca"
    ? null
    : "the backend does not apply this broker's contract size yet (#784)";
}
