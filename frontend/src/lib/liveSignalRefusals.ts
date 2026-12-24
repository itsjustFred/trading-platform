/**
 * Refused signals in the live viewer's signal log. A refusal has no order, so it
 * stays its own type: nothing that draws markers or counts fills can take one.
 */
import type { LiveSignalLog, LiveSignalRejection } from "../api/types.ts";

export type SignalLogEntry =
  | { kind: "signal"; key: string; time: number; signal: LiveSignalLog }
  | { kind: "refused"; key: string; time: number; refusal: LiveSignalRejection };

/** Signals and refusals in one list, newest first. */
export function signalLogEntries(
  signals: readonly LiveSignalLog[],
  refusals: readonly LiveSignalRejection[],
): SignalLogEntry[] {
  const entries: SignalLogEntry[] = [
    ...signals.map((signal) => ({
      kind: "signal" as const,
      key: `signal-${signal.signal_id}`,
      time: signal.signal_time,
      signal,
    })),
    ...refusals.map((refusal) => ({
      kind: "refused" as const,
      key: `refused-${refusal.id}`,
      time: refusal.time,
      refusal,
    })),
  ];
  return entries.sort((left, right) => right.time - left.time);
}

/** Refusals are counted apart; `undefined` (not loaded) is not zero. */
export function signalLogDescription(
  signalCount: number,
  refusals: readonly LiveSignalRejection[] | undefined,
  refusalLimit: number,
): string {
  const entries = `${signalCount} entries`;
  if (refusals === undefined) return entries;
  const newest = refusals.length >= refusalLimit ? "newest " : "";
  return `${entries} · ${newest}${refusals.length} refused`;
}

const STAGE_LABELS: Record<string, string> = {
  prepare: "entry, before submit",
  prepare_exit: "exit, before submit",
  submit: "entry, at submit",
  submit_exit: "exit, at submit",
};

export function refusalStageLabel(stage: string): string {
  return STAGE_LABELS[stage] ?? (stage || "stage unknown");
}
