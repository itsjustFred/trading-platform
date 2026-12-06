import type { ReactNode } from "react";

import { Modal } from "./Modal";

export interface DuplicateGroupEntry {
  key: string;
  text: ReactNode;
}

interface DuplicateGroupsModalProps {
  open: boolean;
  onClose: () => void;
  /** First step of the flow: run the dry run for this entity. */
  onStart: () => void;
  running: boolean;
  title: string;
  totalGroups: number;
  totalItems: number;
  /** "backtests" / "portfolios" - the noun in the summary line. */
  itemNoun: string;
  groups: DuplicateGroupEntry[];
  confirmLabel?: string;
}

/**
 * Summary of duplicate groups with the button that starts the dry-run →
 * confirm removal flow. Shared by the backtests and portfolios pages.
 */
export function DuplicateGroupsModal({
  open,
  onClose,
  onStart,
  running,
  title,
  totalGroups,
  totalItems,
  itemNoun,
  groups,
  confirmLabel = "Confirm Remove Duplicates",
}: Readonly<DuplicateGroupsModalProps>) {
  return (
    <Modal
      open={open}
      onClose={() => {
        if (running) return;
        onClose();
      }}
      title={title}
      width="520px"
    >
      <div style={{ display: "grid", gap: "14px" }}>
        <div
          style={{
            color: "var(--color-text-muted)",
            fontSize: "0.84rem",
            lineHeight: 1.45,
          }}
        >
          Found <b>{totalGroups}</b> duplicate group(s) across <b>{totalItems}</b>{" "}
          {itemNoun}.
        </div>
        {totalGroups > 0 ? (
          <div
            style={{
              maxHeight: "180px",
              overflowY: "auto",
              border: "1px solid var(--color-border)",
              borderRadius: "8px",
              padding: "8px 10px",
              fontSize: "0.76rem",
              color: "var(--color-text-muted)",
            }}
          >
            {groups.map((group) => (
              <div
                key={group.key}
                style={{
                  padding: "5px 0",
                  borderBottom: "1px solid rgba(255,255,255,0.06)",
                }}
              >
                {group.text}
              </div>
            ))}
          </div>
        ) : null}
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
            onClick={onStart}
            disabled={running || totalGroups === 0}
            style={{
              borderRadius: "8px",
              border: "1px solid rgba(248,113,113,0.4)",
              background: "rgba(127,29,29,0.24)",
              color: "#fecaca",
              padding: "8px 12px",
              cursor: running ? "not-allowed" : "pointer",
              opacity: running || totalGroups === 0 ? 0.6 : 1,
            }}
          >
            {running ? "Removing..." : confirmLabel}
          </button>
        </div>
      </div>
    </Modal>
  );
}
