import { useCallback, useState } from "react";
import type { ReactNode } from "react";

import { describeError } from "../lib/errorMessage";
import type { MaintenanceDeletionNotice } from "../lib/maintenanceDeletion";
import { useToast } from "../components/toastContext";

/**
 * One row in the dry-run candidate list. Pages describe their own candidate
 * shape; the modal only needs an id, a primary line and an optional secondary.
 */
export interface DryRunCandidateRow {
  key: string;
  primary: ReactNode;
  secondary?: ReactNode;
}

interface UseDryRunConfirmOptions<TDryRun extends { candidate_ids: string[] }, TResult> {
  /** Phase 1: the dry-run call. Deletes nothing. */
  runDryRun: () => Promise<TDryRun>;
  /** Phase 2: the confirm call, given exactly the dry-run candidate ids. */
  runConfirm: (ids: string[]) => Promise<TResult>;
  /** Toast shown when the dry run finds nothing to delete. */
  emptyMessage: string;
  dryRunErrorFallback: string;
  confirmErrorFallback: string;
  /** Turns the confirm response into the toast notice. */
  formatResult: (result: TResult) => MaintenanceDeletionNotice;
  /** Maps the dry-run payload to the rows the confirm modal lists. */
  describeRows: (dryRun: TDryRun) => DryRunCandidateRow[];
  /** Called instead of opening the confirm modal when there are no candidates. */
  onEmpty?: () => void;
  /** Called when the dry run finds candidates and the confirm modal opens -
   * e.g. to close a summary modal the flow was launched from. */
  onCandidates?: () => void;
  /** Called after a successful confirm, with the confirm response. */
  onSuccess?: (result: TResult) => void | Promise<void>;
  /** Called when the operator cancels the confirm modal. */
  onCancel?: () => void;
}

/**
 * The two-phase dry-run → confirm maintenance flow shared by the backtests
 * and portfolios pages (deduplicate, remove-empty). Phase 1 fetches the exact
 * candidate list and deletes nothing; only phase 2, with the echoed ids,
 * deletes - the same contract the server enforces.
 */
export function useDryRunConfirm<
  TDryRun extends { candidate_ids: string[] },
  TResult,
>({
  runDryRun,
  runConfirm,
  emptyMessage,
  dryRunErrorFallback,
  confirmErrorFallback,
  formatResult,
  describeRows,
  onEmpty,
  onCandidates,
  onSuccess,
  onCancel,
}: UseDryRunConfirmOptions<TDryRun, TResult>) {
  const { showToast } = useToast();
  const [candidates, setCandidates] = useState<TDryRun | null>(null);
  const [confirmOpen, setConfirmOpen] = useState(false);
  const [running, setRunning] = useState(false);

  const start = useCallback(async () => {
    if (running) return;
    setRunning(true);
    try {
      const dryRun = await runDryRun();
      if (dryRun.candidate_ids.length === 0) {
        showToast(emptyMessage, "info");
        onEmpty?.();
        return;
      }
      setCandidates(dryRun);
      setConfirmOpen(true);
      onCandidates?.();
    } catch (error: unknown) {
      showToast(describeError(error, dryRunErrorFallback), "error");
    } finally {
      setRunning(false);
    }
  }, [
    running,
    runDryRun,
    emptyMessage,
    dryRunErrorFallback,
    onEmpty,
    onCandidates,
    showToast,
  ]);

  const confirm = useCallback(async () => {
    if (!candidates || running) return;
    const ids = candidates.candidate_ids;
    setRunning(true);
    try {
      const result = await runConfirm(ids);
      const notice = formatResult(result);
      showToast(notice.message, notice.tone);
      setConfirmOpen(false);
      setCandidates(null);
      try {
        await onSuccess?.(result);
      } catch {
        // A page refresh failure must not report the already-successful
        // delete as failed.
      }
    } catch (error: unknown) {
      showToast(describeError(error, confirmErrorFallback), "error");
    } finally {
      setRunning(false);
    }
  }, [
    candidates,
    running,
    runConfirm,
    formatResult,
    confirmErrorFallback,
    onSuccess,
    showToast,
  ]);

  const cancel = useCallback(() => {
    setConfirmOpen(false);
    setCandidates(null);
    onCancel?.();
  }, [onCancel]);

  return {
    candidates,
    candidateCount: candidates?.candidate_ids.length ?? 0,
    rows: candidates ? describeRows(candidates) : [],
    confirmOpen,
    running,
    start,
    confirm,
    cancel,
  };
}
