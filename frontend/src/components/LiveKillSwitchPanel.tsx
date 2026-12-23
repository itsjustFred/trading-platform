import { useState } from "react";
import { ChevronDown, OctagonX } from "lucide-react";

import { haltLiveKillSwitch, resumeLiveKillSwitch } from "../api/client";
import { describeError } from "../lib/errorMessage";
import { liveAccountOptionLabel } from "../lib/liveAccount";
import { formatUtcMinute } from "../lib/utcTime";
import type {
  LiveAccount,
  LiveKillSwitchHaltDetail,
  LiveKillSwitchMode,
  LiveKillSwitchState,
} from "../api/types";
import { Modal } from "./Modal";
import { cn } from "../ui/cn";
import { useToast } from "./toastContext";

/**
 * The operator-facing kill switch (#300). It renders the state
 * `GET /api/live/kill-switch` reports - the same state the daemon enforces -
 * and drives the halt/resume endpoints #316 shipped. There is no frontend-only
 * semantics here: `readable: false` is shown as the fail-closed condition it
 * is, never as "nothing halted", and every money-moving action goes through
 * the confirmation dialog because the server demands the echoed scope anyway.
 */

type PendingKillSwitchAction =
  | { kind: "halt"; scope: string; mode: LiveKillSwitchMode }
  | { kind: "resume"; scope: string };

const HALT_MODES: ReadonlyArray<{
  mode: LiveKillSwitchMode;
  label: string;
  title: string;
}> = [
  {
    mode: "entries",
    label: "Halt entries",
    title: "Refuse new entries only. Working orders and open positions are left alone. Requires confirmation.",
  },
  {
    mode: "orders",
    label: "Halt + orders",
    title: "Refuse new entries and cancel every working order. Open positions are left alone. Requires confirmation.",
  },
  {
    mode: "flatten",
    label: "Halt + flatten",
    title: "Refuse new entries, cancel working orders, close every open position and sweep orphaned protections. Moves money at the broker. Requires confirmation.",
  },
];

function haltDetailFor(
  state: LiveKillSwitchState,
  scope: string,
): LiveKillSwitchHaltDetail | undefined {
  return state.halt_details.find((detail) => detail.scope === scope);
}

function formatReadTime(iso: string): string {
  const date = new Date(iso);
  return Number.isNaN(date.getTime()) ? iso : date.toLocaleTimeString();
}

function describeHalt(detail: LiveKillSwitchHaltDetail | undefined, mode: string): string {
  const parts = [`HALTED · ${mode}`];
  if (detail?.halted_by && detail.halted_by !== "unknown") {
    parts.push(`by ${detail.halted_by}`);
  }
  if (detail?.halted_at) {
    parts.push(`at ${formatUtcMinute(detail.halted_at)}`);
  }
  if (detail?.reason) {
    parts.push(`— ${detail.reason}`);
  }
  return parts.join(" ");
}

function unlistedHaltedScopes(
  state: LiveKillSwitchState,
  accounts: LiveAccount[],
): Array<{ scope: string; label: string; isGlobal: boolean }> {
  // A halt on a scope the account list does not name - a filtered list, a
  // failed accounts fetch, a deleted account's leftover row - is still
  // enforced by the daemon, so the panel must show it rather than
  // under-report what is halted.
  const listed = new Set<string>([
    state.global_scope,
    ...accounts.map((account) => account.id),
  ]);
  const seen = new Set<string>();
  const rows: Array<{ scope: string; label: string; isGlobal: boolean }> = [];
  for (const halt of state.halts) {
    if (listed.has(halt.scope) || seen.has(halt.scope)) {
      continue;
    }
    seen.add(halt.scope);
    rows.push({
      scope: halt.scope,
      label: `unknown account ${halt.scope}`,
      isGlobal: false,
    });
  }
  return rows;
}

// A standing halt can be escalated in place to a stricter mode; the server
// refuses a weaker one. `entries` is the weakest mode, so nothing sits below
// it; `flatten` is the strongest, so nothing sits above it.
const STRICTER_HALT_MODES: Record<string, LiveKillSwitchMode[]> = {
  entries: ["orders", "flatten"],
  orders: ["flatten"],
  flatten: [],
};

const ALL_HALT_MODES: LiveKillSwitchMode[] = HALT_MODES.map(({ mode }) => mode);

function haltModesForScope(ownMode: string | null): LiveKillSwitchMode[] {
  if (ownMode === null) {
    // Not halted on this scope: every mode is available, including on an
    // unreadable state - halting is always safe, and fail-closed operators
    // must be able to halt even when the state cannot be read.
    return ALL_HALT_MODES;
  }
  // Halted: only the stricter modes, which the server accepts as an
  // in-place escalation. An unrecognised stored mode falls back to the full
  // set and lets the server refuse what it must.
  return STRICTER_HALT_MODES[ownMode] ?? ALL_HALT_MODES;
}

function rowStatusText(
  state: LiveKillSwitchState,
  ownMode: string | null,
  coveredByGlobal: boolean,
  detail: LiveKillSwitchHaltDetail | undefined,
  stale: boolean,
): string {
  const prefix = stale ? "last known: " : "";
  if (ownMode) {
    return `${prefix}${describeHalt(detail, ownMode)}`;
  }
  if (!state.readable) {
    return "Halt state unreadable - the daemon refuses entries (fail closed)";
  }
  if (coveredByGlobal) {
    return `${prefix}Covered by the global halt`;
  }
  return `${prefix}Trading allowed`;
}

/** What the folded account rows have in common; they carry no halt of their own. */
function foldedStatusText(state: LiveKillSwitchState, stale: boolean): string {
  if (!state.readable) return "halt state unreadable";
  const prefix = stale ? "last known: " : "";
  return `${prefix}${state.global_halted ? "covered by the global halt" : "trading allowed"}`;
}

export function LiveKillSwitchPanel({
  state,
  loadError,
  stale = false,
  staleSince = null,
  accounts,
  onStateChange,
}: {
  state: LiveKillSwitchState | null;
  loadError?: string;
  stale?: boolean;
  staleSince?: string | null;
  accounts: LiveAccount[];
  onStateChange: (state: LiveKillSwitchState) => void;
}) {
  const { showToast } = useToast();
  const [pending, setPending] = useState<PendingKillSwitchAction | null>(null);
  const [reason, setReason] = useState("");
  const [busy, setBusy] = useState(false);
  const [expanded, setExpanded] = useState(false);

  const scopes: Array<{ scope: string; label: string; isGlobal: boolean }> = state
    ? [
        { scope: state.global_scope, label: "All accounts (global)", isGlobal: true },
        ...accounts.map((account) => ({
          scope: account.id,
          label: liveAccountOptionLabel(account),
          isGlobal: false,
        })),
        ...unlistedHaltedScopes(state, accounts),
      ]
    : [];

  const haltModeFor = (scope: string): string | null =>
    state?.halts.find((halt) => halt.scope === scope)?.mode ?? null;

  // Accounts without a halt of their own fold into one line. The global row and
  // every halted scope always stay visible, so folding can never hide a halt.
  const foldable = scopes.filter(({ scope, isGlobal }) => !isGlobal && haltModeFor(scope) === null);
  const canFold = foldable.length > 1;
  const visibleScopes =
    canFold && !expanded ? scopes.filter((entry) => !foldable.includes(entry)) : scopes;

  // Every action is confirmed first: an accidental click on an unconfirmed
  // "Halt entries" was observed to halt a whole backend. The dialog is also the
  // UI's half of the server's confirmed_scope requirement.
  const requestHalt = (scope: string, mode: LiveKillSwitchMode) => {
    setReason("");
    setPending({ kind: "halt", scope, mode });
  };

  const requestResume = (scope: string) => {
    setReason("");
    setPending({ kind: "resume", scope });
  };

  const runHalt = async (
    scope: string,
    mode: LiveKillSwitchMode,
    confirmedScope: string | undefined,
    reasonText: string,
  ) => {
    setBusy(true);
    try {
      const result = await haltLiveKillSwitch(scope, mode, {
        confirmedScope,
        reason: reasonText.trim(),
      });
      onStateChange(result.state);
      const label = scopes.find((entry) => entry.scope === scope)?.label ?? scope;
      showToast(`Kill switch halt written for ${label} (${mode}).`, "success");
      setPending(null);
    } catch (error_: unknown) {
      const message = describeError(
        error_,
        "Failed to write the kill switch halt",
      );
      showToast(message, "error");
    } finally {
      setBusy(false);
    }
  };

  const runResume = async (scope: string) => {
    setBusy(true);
    try {
      const result = await resumeLiveKillSwitch(scope, scope);
      onStateChange(result.state);
      const label = scopes.find((entry) => entry.scope === scope)?.label ?? scope;
      showToast(
        result.lifted
          ? `Kill switch halt lifted for ${label}.`
          : `No kill switch halt was in force for ${label}.`,
        "success",
      );
      setPending(null);
    } catch (error_: unknown) {
      const message = describeError(
        error_,
        "Failed to lift the kill switch halt",
      );
      showToast(message, "error");
    } finally {
      setBusy(false);
    }
  };

  const confirmPending = () => {
    if (!pending || busy) {
      return;
    }
    if (pending.kind === "halt") {
      void runHalt(pending.scope, pending.mode, pending.scope, reason);
    } else {
      void runResume(pending.scope);
    }
  };

  const pendingLabel = pending
    ? scopes.find((entry) => entry.scope === pending.scope)?.label ?? pending.scope
    : "";

  return (
    <div className="mb-4 grid gap-2.5 rounded-md border border-destructive/30 bg-destructive/5 px-4 py-3.5">
      <div className="flex flex-wrap items-center justify-between gap-2.5">
        <div className="flex items-center gap-2">
          <OctagonX className="h-4 w-4 text-destructive" aria-hidden="true" />
          <strong className="text-sm">Kill Switch</strong>
          {state && !state.readable && (
            <span className={CHIP_WARNING} title={state.unreadable_reason ?? undefined}>
              STATE UNREADABLE - FAIL CLOSED
            </span>
          )}
          {state?.readable && state.global_halted && (
            <span className={CHIP_DANGER}>GLOBAL HALT IN FORCE</span>
          )}
          {state && stale && (
            <span
              className={CHIP_CAUTION}
              title="A refresh failed; this is the last state the server confirmed."
            >
              STATE STALE{staleSince ? ` - last read ${formatReadTime(staleSince)}` : ""}
            </span>
          )}
        </div>
        {loadError && <span className="text-xs text-destructive">{loadError}</span>}
      </div>

      {state && !state.readable && (
        <div className="text-xs text-destructive">
          The halt state could not be read
          {state.unreadable_reason ? `: ${state.unreadable_reason}` : ""}. The daemon
          treats this as halted and refuses new entries. Halt controls stay
          available - halting is always safe - but Resume is hidden until the
          state reads cleanly.
        </div>
      )}

      {!state && !loadError && (
        <div className="text-xs text-muted-foreground">Loading kill-switch state…</div>
      )}

      {state &&
        visibleScopes.map(({ scope, label, isGlobal }) => {
          const ownMode = haltModeFor(scope);
          const detail = haltDetailFor(state, scope);
          const coveredByGlobal =
            !isGlobal && ownMode === null && state.readable && state.global_halted;
          const haltModes = haltModesForScope(ownMode);
          const showResume = ownMode !== null && state.readable;
          const controlsDisabled = busy;
          const statusTone = ownMode
            ? "text-destructive"
            : coveredByGlobal
              ? "text-warning"
              : "text-muted-foreground";
          return (
            <div
              key={scope}
              data-kill-switch-scope={scope}
              className="flex flex-wrap items-center justify-between gap-2.5 border-t border-border/60 pt-2"
            >
              <div className="min-w-[220px] text-sm">
                <div className="font-semibold">{label}</div>
                <div className={`mt-0.5 text-xs ${statusTone}`}>
                  {rowStatusText(state, ownMode, coveredByGlobal, detail, stale)}
                </div>
              </div>
              <div className="flex items-center gap-1.5">
                {showResume && (
                  <button
                    type="button"
                    onClick={() => requestResume(scope)}
                    className={BTN_RESUME}
                    disabled={controlsDisabled || stale}
                    title="Lift the halt on this scope. Re-enables trading; requires confirmation. Disabled while the state is stale."
                  >
                    Resume
                  </button>
                )}
                {haltModes.map((mode) => {
                  const { label: modeLabel, title } =
                    HALT_MODES.find((entry) => entry.mode === mode) ?? HALT_MODES[0];
                  return (
                    <button
                      key={mode}
                      type="button"
                      onClick={() => requestHalt(scope, mode)}
                      className={mode === "flatten" ? BTN_FLATTEN : BTN_HALT}
                      disabled={controlsDisabled}
                      title={
                        ownMode
                          ? `${title} Escalates the standing '${ownMode}' halt in place.`
                          : title
                      }
                    >
                      {modeLabel}
                    </button>
                  );
                })}
              </div>
            </div>
          );
        })}

      {state && canFold && (
        <button
          type="button"
          aria-expanded={expanded}
          onClick={() => setExpanded((value) => !value)}
          className="flex cursor-pointer items-center gap-1.5 border-t border-border/60 pt-2 text-left text-xs text-muted-foreground hover:text-foreground"
        >
          <ChevronDown className={cn("h-3.5 w-3.5 transition-transform", expanded && "rotate-180")} aria-hidden="true" />
          {expanded
            ? "Hide accounts without a halt"
            : `Show ${foldable.length} accounts · ${foldedStatusText(state, stale)}`}
        </button>
      )}

      <Modal
        open={pending !== null}
        onClose={() => {
          if (!busy) {
            setPending(null);
            setReason("");
          }
        }}
        title={pendingTitle(pending)}
        width="520px"
      >
        {pending && (
          <div className="grid gap-3">
            <p className="m-0 text-sm text-foreground">
              {pendingDescription(pending, pendingLabel)}
            </p>
            {pending.kind === "halt" && (
              <label className="grid gap-1.5 text-xs text-muted-foreground">
                Reason (optional){" "}
                <input
                  type="text"
                  value={reason}
                  onChange={(event) => setReason(event.target.value)}
                  className={DIALOG_INPUT}
                  placeholder="e.g. incident 42, broker discrepancy"
                />
              </label>
            )}
            <div className="flex justify-end gap-2">
              <button
                type="button"
                onClick={() => {
                  setPending(null);
                  setReason("");
                }}
                className={BTN_DIALOG_SECONDARY}
                disabled={busy}
              >
                Cancel
              </button>
              <button
                type="button"
                onClick={confirmPending}
                className={
                  pending.kind === "halt" && pending.mode === "flatten"
                    ? BTN_DIALOG_FLATTEN
                    : BTN_DIALOG_DANGER
                }
                disabled={busy}
              >
                {busy
                  ? "Working…"
                  : pending.kind === "resume"
                    ? "Resume trading"
                    : pending.mode === "flatten"
                      ? "Flatten and halt"
                      : "Confirm halt"}
              </button>
            </div>
          </div>
        )}
      </Modal>
    </div>
  );
}

function pendingTitle(pending: PendingKillSwitchAction | null): string {
  if (!pending) {
    return "";
  }
  if (pending.kind === "resume") {
    return "Resume trading?";
  }
  if (pending.mode === "entries") return "Halt new entries?";
  return pending.mode === "flatten" ? "Flatten and halt?" : "Halt entries and cancel orders?";
}

function pendingDescription(
  pending: PendingKillSwitchAction,
  scopeLabel: string,
): string {
  if (pending.kind === "resume") {
    return (
      `This lifts the kill switch on ${scopeLabel}. The daemon may trade this ` +
      `scope again on its next tick. The confirmation echoes the scope so a ` +
      `similar-looking row cannot be resumed by mistake.`
    );
  }
  const consequence =
    pending.mode === "flatten"
      ? " It also cancels every working order, closes every open position and sweeps the protections the flatten orphaned - this moves money at the broker."
      : pending.mode === "orders"
        ? " It also cancels every working order on this scope; open positions are left alone."
        : " Working orders and open positions are left alone.";
  // The global row's label already names its scope ("All accounts (global)").
  const target = scopeLabel.includes(`(${pending.scope})`)
    ? scopeLabel
    : `${scopeLabel} (${pending.scope})`;
  return (
    `Halt ${target} in '${pending.mode}' mode.${consequence} The halt is ` +
    `persisted and the daemon enforces it on every tick, across restarts.`
  );
}

const CHIP_BASE =
  "rounded-full border px-2 py-0.5 text-[11px] tracking-wider whitespace-nowrap";
const CHIP_WARNING = `${CHIP_BASE} border-warning/50 bg-warning/15 text-warning`;
const CHIP_DANGER = `${CHIP_BASE} border-destructive/50 bg-destructive/15 text-destructive`;
const CHIP_CAUTION = `${CHIP_BASE} border-warning/50 bg-warning/15 text-warning`;

const BTN_BASE =
  "rounded-md border px-2.5 py-1 text-xs cursor-pointer disabled:cursor-not-allowed disabled:opacity-50";
const BTN_HALT = `${BTN_BASE} border-destructive/35 bg-destructive/10 text-destructive`;
const BTN_FLATTEN = `${BTN_BASE} border-destructive/60 bg-destructive/20 font-semibold text-destructive`;
const BTN_RESUME = `${BTN_BASE} border-warning/45 bg-warning/15 text-warning`;

const DIALOG_INPUT =
  "w-full rounded-md border border-border bg-input/60 px-3 py-2 text-sm text-foreground placeholder:text-muted-foreground/70 focus:border-primary focus:outline-none";
const BTN_DIALOG_SECONDARY =
  "rounded-md border border-border bg-muted/40 px-3 py-2 text-sm text-foreground cursor-pointer disabled:cursor-not-allowed disabled:opacity-50";
const BTN_DIALOG_DANGER =
  "rounded-md border border-destructive/55 bg-destructive/20 px-3 py-2 text-sm font-semibold text-destructive cursor-pointer disabled:cursor-not-allowed disabled:opacity-50";
const BTN_DIALOG_FLATTEN =
  "rounded-md border border-destructive/70 bg-destructive/30 px-3 py-2 text-sm font-semibold text-destructive cursor-pointer disabled:cursor-not-allowed disabled:opacity-50";
