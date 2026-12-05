import { useEffect } from "react";

import { Modal } from "./Modal";

interface ConfirmDialogProps {
  open: boolean;
  /** Cancel path: Cancel button, Escape, and the modal overlay/X. */
  onClose: () => void;
  onConfirm: () => void;
  title: string;
  /** Simple text body; ignored when `children` is provided. */
  message?: string;
  children?: React.ReactNode;
  confirmLabel?: string;
  /** Disables both buttons and shows `busyLabel` on the confirm button. */
  busy?: boolean;
  busyLabel?: string;
}

const secondaryButtonStyle: React.CSSProperties = {
  border: "1px solid var(--color-border)",
  background: "rgba(148, 163, 184, 0.08)",
  color: "var(--color-text)",
  borderRadius: "10px",
  padding: "8px 12px",
  cursor: "pointer",
};

const dangerButtonStyle: React.CSSProperties = {
  border: "1px solid rgba(248, 113, 113, 0.55)",
  background: "rgba(248, 113, 113, 0.18)",
  color: "#fecaca",
  borderRadius: "10px",
  padding: "8px 12px",
  cursor: "pointer",
  fontWeight: 600,
};

/**
 * The one confirmation dialog for destructive actions (delete, purge,
 * flatten-adjacent operations). Built on the shared Modal so every confirm
 * looks and behaves the same; `window.confirm`/`window.alert` (and the
 * `globalThis.` spellings) are banned by ESLint.
 */
export function ConfirmDialog({
  open,
  onClose,
  onConfirm,
  title,
  message,
  children,
  confirmLabel = "Confirm",
  busy = false,
  busyLabel = "Working…",
}: Readonly<ConfirmDialogProps>) {
  useEffect(() => {
    if (!open || busy) {
      return;
    }
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === "Escape") {
        onClose();
      }
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [open, busy, onClose]);

  // The parent owns `open`; `busy` only disables the dialog's own close
  // affordances (X, overlay click, Escape) while the confirm is in flight.
  return (
    <Modal open={open} onClose={busy ? () => {} : onClose} title={title} width="480px">
      <div style={{ display: "grid", gap: "14px" }}>
        {children ?? (
          <p style={{ margin: 0, fontSize: "0.86rem", color: "var(--color-text)" }}>
            {message}
          </p>
        )}
        <div style={{ display: "flex", justifyContent: "flex-end", gap: "8px" }}>
          <button
            type="button"
            onClick={onClose}
            style={secondaryButtonStyle}
            disabled={busy}
          >
            Cancel
          </button>
          <button
            type="button"
            onClick={onConfirm}
            style={dangerButtonStyle}
            disabled={busy}
          >
            {busy ? busyLabel : confirmLabel}
          </button>
        </div>
      </div>
    </Modal>
  );
}
