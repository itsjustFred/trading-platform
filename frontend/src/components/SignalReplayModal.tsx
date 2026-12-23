import { useEffect, useState } from "react";

import { getSignalProcessors, runBacktestSignals } from "../api/client";
import type {
  LiveAccount,
  SignalProcessorOption,
} from "../api/types";
import { SignalFeesFields } from "../features/signals/SignalFeesFields";
import { describeError } from "../lib/errorMessage";
import { buildSignalFees, EMPTY_SIGNAL_FEES, type SignalFeesForm } from "../lib/signalFees";
import { liveAccountOptionLabel } from "../lib/liveAccount";
import { Modal } from "./Modal";
import { useToast } from "./toastContext";

export const SIGNAL_REPLAY_TIMEFRAMES = [
  "1m",
  "5m",
  "15m",
  "30m",
  "1h",
  "4h",
  "1d",
] as const;

export interface SignalReplayFormState {
  account_id: string;
  start_date: string;
  end_date: string;
  timeframe: string;
  signal_processor: string;
  auto_download: boolean;
}

function defaultReplayForm(accountId = ""): SignalReplayFormState {
  const today = new Date();
  const endDate = today.toISOString().slice(0, 10);
  const startDate = new Date(
    today.getTime() - 30 * 24 * 60 * 60 * 1000,
  ).toISOString().slice(0, 10);
  return {
    account_id: accountId,
    start_date: startDate,
    end_date: endDate,
    timeframe: "1h",
    signal_processor: "",
    auto_download: true,
  };
}

const fieldLabelStyle: React.CSSProperties = {
  display: "grid",
  gap: "6px",
  fontSize: "0.82rem",
  color: "var(--color-text-muted)",
};

const fieldInputStyle: React.CSSProperties = {
  width: "100%",
  borderRadius: "10px",
  border: "1px solid var(--color-border)",
  background: "rgba(2, 6, 23, 0.42)",
  color: "var(--color-text)",
  padding: "10px 12px",
  fontSize: "0.87rem",
  outline: "none",
};

const secondaryButtonStyle: React.CSSProperties = {
  border: "1px solid var(--color-border)",
  background: "rgba(148, 163, 184, 0.08)",
  color: "var(--color-text)",
  borderRadius: "10px",
  padding: "8px 12px",
  cursor: "pointer",
};

const primaryButtonStyle: React.CSSProperties = {
  border: "1px solid rgba(88, 166, 255, 0.45)",
  background: "rgba(88, 166, 255, 0.16)",
  color: "#dbeafe",
  borderRadius: "10px",
  padding: "8px 12px",
  cursor: "pointer",
  fontWeight: 600,
};

interface SignalReplayModalProps {
  open: boolean;
  onClose: () => void;
  /**
   * When provided, the modal shows an account `<select>` built from this
   * list. When omitted, the replay runs against `defaultAccountId`.
   */
  accounts?: LiveAccount[];
  defaultAccountId?: string;
  /** Timeframe options; defaults to the standard replay set. */
  timeframes?: readonly string[];
  /** Called with the started task id after a successful submit. */
  onStarted?: (taskId: string) => void;
}

/**
 * The "Backtest Signals" replay dialog shared by the live hub and the live
 * detail page: picks an account (when the caller offers a choice), a date
 * range, an optional signal processor, timeframe and auto-download, then
 * posts to /backtests/run-signals.
 */
export function SignalReplayModal({
  open,
  onClose,
  accounts,
  defaultAccountId = "",
  timeframes = SIGNAL_REPLAY_TIMEFRAMES,
  onStarted,
}: Readonly<SignalReplayModalProps>) {
  const { showToast } = useToast();
  const [form, setForm] = useState<SignalReplayFormState>(() =>
    defaultReplayForm(defaultAccountId),
  );
  const [isStarting, setIsStarting] = useState(false);
  const [processors, setProcessors] = useState<SignalProcessorOption[]>([]);
  const [processorsLoading, setProcessorsLoading] = useState(false);
  const [fees, setFees] = useState<SignalFeesForm>(EMPTY_SIGNAL_FEES);

  // Reset the form and fetch the processor registry each time the modal
  // opens: a processor advertised meanwhile must not be missed, and a stale
  // date range must not leak into the next replay.
  useEffect(() => {
    if (!open) return;
    setForm(defaultReplayForm(defaultAccountId));
    setFees(EMPTY_SIGNAL_FEES);
    setProcessorsLoading(true);
    getSignalProcessors()
      .then((payload) => setProcessors(payload))
      .catch(() => {
        setProcessors([]);
        showToast("Could not load signal processors.", "warning");
      })
      .finally(() => setProcessorsLoading(false));
  }, [open, defaultAccountId, showToast]);

  const setField = <K extends keyof SignalReplayFormState>(
    key: K,
    value: SignalReplayFormState[K],
  ) => {
    setForm((current) => ({ ...current, [key]: value }));
  };

  const handleSubmit = async (event: React.SubmitEvent<HTMLFormElement>) => {
    event.preventDefault();
    const accountId = form.account_id.trim();
    if (!accountId) {
      showToast("Please select an account for replay.", "warning");
      return;
    }
    if (!form.start_date || !form.end_date) {
      showToast("Please choose a start and end date.", "warning");
      return;
    }
    if (form.start_date > form.end_date) {
      showToast("Start date must be before end date.", "warning");
      return;
    }
    const feeResult = buildSignalFees(fees);
    if (!feeResult.ok) {
      showToast(feeResult.error, "warning");
      return;
    }

    setIsStarting(true);
    try {
      const response = await runBacktestSignals({
        signal_source: "discord",
        signal_processor: form.signal_processor || undefined,
        account_id: accountId,
        start_date: form.start_date,
        end_date: form.end_date,
        timeframe: form.timeframe || "1h",
        auto_download: form.auto_download,
        ...feeResult.fees,
      });
      const taskId = response.task_id || response.job_id;
      showToast(`Signal replay started (task ${taskId}).`, "success");
      onClose();
      onStarted?.(taskId);
    } catch (error_: unknown) {
      showToast(describeError(error_, "Failed to start signal replay"), "error");
    } finally {
      setIsStarting(false);
    }
  };

  return (
    <Modal open={open} onClose={onClose} title="Backtest Signals" width="520px">
      <form onSubmit={handleSubmit} style={{ display: "grid", gap: "12px" }}>
        {accounts ? (
          <label style={fieldLabelStyle}>
            Account{" "}
            <select
              value={form.account_id}
              onChange={(event) => setField("account_id", event.target.value)}
              style={fieldInputStyle}
              required
            >
              {accounts.map((account) => (
                <option key={account.id} value={account.id}>
                  {liveAccountOptionLabel(account)}
                </option>
              ))}
            </select>
          </label>
        ) : null}

        <div
          style={{
            display: "grid",
            gridTemplateColumns: "repeat(2, minmax(0, 1fr))",
            gap: "10px",
          }}
        >
          <label style={fieldLabelStyle}>
            Start Date{" "}
            <input
              type="date"
              value={form.start_date}
              onChange={(event) => setField("start_date", event.target.value)}
              style={fieldInputStyle}
              required
            />
          </label>
          <label style={fieldLabelStyle}>
            End Date{" "}
            <input
              type="date"
              value={form.end_date}
              onChange={(event) => setField("end_date", event.target.value)}
              style={fieldInputStyle}
              required
            />
          </label>
        </div>

        <label style={fieldLabelStyle}>
          Signal Processor (optional){" "}
          <select
            value={form.signal_processor}
            onChange={(event) =>
              setField("signal_processor", event.target.value)
            }
            style={fieldInputStyle}
          >
            <option value="">
              {processorsLoading
                ? "Loading processors..."
                : "No processor override"}
            </option>
            {processors.map((option) => (
              <option key={option.id} value={option.id}>
                {option.label}
              </option>
            ))}
          </select>
        </label>

        <label style={fieldLabelStyle}>
          Replay Timeframe{" "}
          <select
            value={form.timeframe}
            onChange={(event) => setField("timeframe", event.target.value)}
            style={fieldInputStyle}
          >
            {timeframes.map((tf) => (
              <option key={tf} value={tf}>
                {tf}
              </option>
            ))}
          </select>
        </label>

        <SignalFeesFields value={fees} onChange={setFees} />

        <label
          style={{
            ...fieldLabelStyle,
            display: "flex",
            justifyContent: "space-between",
            alignItems: "center",
          }}
        >
          Auto-download missing OHLCV{" "}
          <input
            type="checkbox"
            checked={form.auto_download}
            onChange={(event) => setField("auto_download", event.target.checked)}
          />
        </label>

        <div
          style={{
            display: "flex",
            justifyContent: "flex-end",
            gap: "8px",
            marginTop: "4px",
          }}
        >
          <button
            type="button"
            onClick={onClose}
            style={secondaryButtonStyle}
            disabled={isStarting}
          >
            Cancel
          </button>
          <button type="submit" style={primaryButtonStyle} disabled={isStarting}>
            {isStarting ? "Starting..." : "Start Replay"}
          </button>
        </div>
      </form>
    </Modal>
  );
}
