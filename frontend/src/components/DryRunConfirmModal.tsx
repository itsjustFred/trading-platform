import type { ReactNode } from "react";

import { Modal } from "./Modal";
import type { DryRunCandidateRow } from "../hooks/useDryRunConfirm";

interface DryRunConfirmModalProps {
  open: boolean;
  onClose: () => void;
  onConfirm: () => void;
  running: boolean;
  title: string;
  /** Lead-in shown above the list, e.g. "The following N … will be deleted:". */
  description: ReactNode;
  rows: DryRunCandidateRow[];
  confirmLabel?: string;
}

/**
 * Confirmation step of the two-phase maintenance flow: lists exactly the
 * candidates the dry run returned before the confirm call may delete them.
 */
export function DryRunConfirmModal({
  open,
  onClose,
  onConfirm,
  running,
  title,
  description,
  rows,
  confirmLabel = "Confirm Delete",
}: Readonly<DryRunConfirmModalProps>) {
  return (
    <Modal
      open={open}
      onClose={() => {
        if (running) return;
        onClose();
      }}
      title={title}
      width="600px"
    >
      <div style={{ display: "grid", gap: "14px" }}>
        <div
          style={{
            color: "var(--color-text-muted)",
            fontSize: "0.84rem",
            lineHeight: 1.45,
          }}
        >
          {description}
        </div>
        <div
          style={{
            maxHeight: "240px",
            overflowY: "auto",
            border: "1px solid var(--color-border)",
            borderRadius: "8px",
            padding: "8px 10px",
            fontSize: "0.76rem",
            color: "var(--color-text)",
          }}
        >
          {rows.map((row) => (
            <div
              key={row.key}
              style={{
                padding: "5px 0",
                borderBottom: "1px solid rgba(255,255,255,0.06)",
                display: "flex",
                justifyContent: "space-between",
                gap: "10px",
              }}
            >
              <span>{row.primary}</span>
              {row.secondary !== undefined ? (
                <span style={{ color: "var(--color-text-muted)" }}>
                  {row.secondary}
                </span>
              ) : null}
            </div>
          ))}
        </div>
        <div
          style={{ display: "flex", justifyContent: "flex-end", gap: "8px" }}
        >
          <button
            type="button"
            onClick={onClose}
            disabled={running}
            style={{
              borderRadius: "8px",
              border: "1px solid var(--color-border)",
              background: "transparent",
              color: "var(--color-text-muted)",
              padding: "8px 12px",
              cursor: running ? "not-allowed" : "pointer",
            }}
          >
            Cancel
          </button>
          <button
            type="button"
            onClick={onConfirm}
            disabled={running}
            style={{
              borderRadius: "8px",
              border: "1px solid rgba(248,113,113,0.4)",
              background: "rgba(127,29,29,0.24)",
              color: "#fecaca",
              padding: "8px 12px",
              cursor: running ? "not-allowed" : "pointer",
              opacity: running ? 0.6 : 1,
            }}
          >
            {running ? "Removing..." : confirmLabel}
          </button>
        </div>
      </div>
    </Modal>
  );
}
