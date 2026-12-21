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
