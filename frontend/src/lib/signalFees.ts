/**
 * Fee declaration for the signal-replay endpoints (`/api/backtests/run-signals`
 * and `/api/backtests/run-from-signals`). The backend refuses a replay that
 * declares no costs (400, #84 fail-closed), so the form must make the user
 * choose: a fee rate (% of notional per side), a flat fee per trade, or a
 * conscious zero-cost run (`fees_zero`). Nothing is guessed.
 */

export type SignalFeesMode = "" | "custom" | "zero";

export interface SignalFeesForm {
  mode: SignalFeesMode;
  /** Percent of notional per side, e.g. "0.01" for 1 bp. */
  ratePct: string;
  /** Account currency per trade. */
  flat: string;
}

export const EMPTY_SIGNAL_FEES: SignalFeesForm = { mode: "", ratePct: "", flat: "" };

export interface SignalFeesPayload {
  fee_rate?: number;
  fee_flat_per_trade?: number;
  fees_zero?: true;
}

export type SignalFeesResult =
  | { ok: true; fees: SignalFeesPayload }
  | { ok: false; error: string };

function parseNonNegative(text: string): number | null {
  const normalized = text.trim().replace(",", ".");
  if (normalized === "") return null;
  const value = Number(normalized);
  return Number.isFinite(value) && value >= 0 ? value : Number.NaN;
}

export function buildSignalFees(form: SignalFeesForm): SignalFeesResult {
  if (form.mode === "zero") return { ok: true, fees: { fees_zero: true } };
  if (form.mode !== "custom") {
    return { ok: false, error: "Declare the trading costs: a fee rate, a flat fee, or zero fees." };
  }
  const rate = parseNonNegative(form.ratePct);
  const flat = parseNonNegative(form.flat);
  if (Number.isNaN(rate)) return { ok: false, error: "Fee rate must be a number of 0 or more." };
  if (Number.isNaN(flat)) return { ok: false, error: "Flat fee must be a number of 0 or more." };
  if (rate === null && flat === null) {
    return { ok: false, error: "Declare the trading costs: enter a fee rate or a flat fee per trade." };
  }
  const fees: SignalFeesPayload = {};
  if (rate !== null) fees.fee_rate = rate / 100;
  if (flat !== null) fees.fee_flat_per_trade = flat;
  return { ok: true, fees };
}
