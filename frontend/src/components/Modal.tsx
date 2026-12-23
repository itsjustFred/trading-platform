import { X } from "lucide-react";
import { useEffect } from "react";

/** Open modals, innermost last: Esc closes only the topmost one. */
const openModalStack: symbol[] = [];

interface ModalProps {
  open: boolean;
  onClose: () => void;
  title: string;
  children: React.ReactNode;
  width?: string;
  /** Optional one-line description under the title. */
  description?: React.ReactNode;
  /** Optional sticky footer (form actions). */
  footer?: React.ReactNode;
}

export function Modal({
  open,
  onClose,
  title,
  children,
  width = "640px",
  description,
  footer,
}: Readonly<ModalProps>) {
  useEffect(() => {
    if (!open) return undefined;
    const token = Symbol("modal");
    openModalStack.push(token);
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key !== "Escape" || event.defaultPrevented) return;
      if (openModalStack[openModalStack.length - 1] !== token) return;
      event.preventDefault();
      onClose();
    };
    document.addEventListener("keydown", onKeyDown);
    return () => {
      document.removeEventListener("keydown", onKeyDown);
      const index = openModalStack.indexOf(token);
      if (index >= 0) openModalStack.splice(index, 1);
    };
  }, [open, onClose]);

  if (!open) return null;

  return (
    <div className="fixed inset-0 z-50 flex items-center justify-center p-4">
      <button
        type="button"
        aria-label="Close dialog"
        className="absolute inset-0 cursor-default border-0 bg-black/70 p-0 backdrop-blur-[1px]"
        onClick={onClose}
      />
      {/* Native <dialog> (open, non-modal): the UA dialog role replaces the
          role="dialog" div SonarCloud S6819 flags; the classes reset the UA
          dialog styles (margin/padding/color). */}
      <dialog
        open
        aria-label={title}
        className="relative m-0 flex max-h-[90vh] max-w-[95vw] flex-col overflow-hidden rounded-lg border border-border bg-card p-0 text-foreground shadow-2xl"
        style={{ width }}
      >
        <div className="flex items-start justify-between gap-4 border-b border-border px-5 py-3.5">
          <div className="min-w-0">
            <h2 className="text-base font-semibold">{title}</h2>
            {description ? <p className="mt-0.5 text-xs text-muted-foreground">{description}</p> : null}
          </div>
          <button
            type="button"
            aria-label="Close"
            onClick={onClose}
            className="cursor-pointer rounded p-1 text-muted-foreground hover:bg-accent hover:text-foreground"
          >
            <X size={16} />
          </button>
        </div>
        <div className="min-h-0 flex-1 overflow-y-auto p-5">{children}</div>
        {footer ? (
          <div className="flex items-center justify-end gap-2 border-t border-border bg-background/40 px-5 py-3">
            {footer}
          </div>
        ) : null}
      </dialog>
    </div>
  );
}
