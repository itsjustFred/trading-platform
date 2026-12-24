/**
 * Whether a stored result was computed under the accounting the viewer runs
 * now (#887). An older result stays open, but is never shown as current.
 */
import type { AccountingVersionInfo } from "../api/types.ts";
import type { Tone } from "../ui/tone.ts";
import { countNoun } from "./countNoun.ts";

export interface AccountingMark {
  label: string;
  hint: string;
  tone: Tone;
}

type Accounting = AccountingVersionInfo | null | undefined;

/**
 * The mark for one result, or null when none is needed: the result is current,
 * or (`null`) there is no result. A payload without the field, or with a status
 * this build does not know, is unknown and never read as current.
 */
export function accountingMark(accounting: Accounting): AccountingMark | null {
  if (accounting === null || accounting?.status === "current") return null;
  if (accounting?.status === "older") {
    return {
      label: "older accounting version",
      hint: `Calculated under accounting version ${accounting.version}; the current one is ${accounting.current_version}. Re-run it before comparing it with newer results.`,
      tone: "warning",
    };
  }
  return {
    label: "unknown accounting version",
    hint: "No accounting version this viewer can place is recorded with this result, so its numbers may not be comparable with current ones.",
    tone: "neutral",
  };
}

/** The accounting to show for a roll-up of several results: older before unknown before current. */
export function leastCurrentAccounting(results: readonly Accounting[]): Accounting {
  // Filter first: a missing field (undefined) is a finding here, not "none found".
  const notCurrent = results.filter((item) => accountingMark(item) !== null);
  if (notCurrent.length === 0) return null;
  return notCurrent.find((item) => item?.status === "older") ?? notCurrent[0];
}

/** One sentence per kind of result that is not current; empty when all are. */
export function accountingSummary(results: readonly Accounting[]): string[] {
  const marks = results.map(accountingMark);
  const older = marks.filter((mark) => mark?.tone === "warning").length;
  const unknown = marks.filter((mark) => mark?.tone === "neutral").length;
  return [
    older > 0 ? `${countNoun(older, "result")} from an older accounting version` : "",
    unknown > 0 ? `${countNoun(unknown, "result")} with an unknown accounting version` : "",
  ].filter(Boolean);
}
