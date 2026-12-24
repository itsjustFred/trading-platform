import { useEffect, useRef, useState, type ReactNode } from "react";
import { ChevronDown, Wrench } from "lucide-react";

import { getBacktestMatrixDailyEquityCsvUrl, getBacktestMatrixMatrixCsvUrl } from "../../api/client";
import { accountingSummary } from "../../lib/accountingVersion";
import { Button, cn } from "../../ui";
import { useBacktestMatrixSummary } from "./useBacktestListData";

const ITEM =
  "flex w-full items-center justify-between gap-2 rounded px-2 py-1.5 text-left text-xs hover:bg-accent disabled:cursor-not-allowed disabled:opacity-50";

function Section({ title, children }: Readonly<{ title: string; children: ReactNode }>) {
  return (
    <div className="flex flex-col gap-1 py-1">
      <span className="px-2 text-[10px] font-medium uppercase tracking-widest text-muted-foreground">{title}</span>
      {children}
    </div>
  );
}

/** Matrix summary text. Only the summary is fetched, and only while the menu is open. */
function MatrixSummary({ open }: Readonly<{ open: boolean }>) {
  const matrix = useBacktestMatrixSummary(open);
  if (matrix.isPending) {
    return <span className="px-2 text-xs text-muted-foreground">Loading matrix summary…</span>;
  }
  if (matrix.isError || !matrix.data) {
    return (
      <span className="px-2 text-xs text-muted-foreground">
        Matrix summary not available. Run <code>python -m runner.cli matrix</code> to generate it.
      </span>
    );
  }
  const { ok_cells: ok, requested_cells: requested, failed_cells: failed, runs = [] } = matrix.data;
  const accounting = accountingSummary(runs.map((run) => run.accounting));
  return (
    <span className="px-2 font-mono text-xs tabular-nums">
      {ok}/{requested} cells OK · {failed} failed
      {accounting.map((line) => (
        <span key={line} className="block text-warning">{line}</span>
      ))}
    </span>
  );
}

/**
 * The rarely used actions: the two-phase cleanup flows and the matrix CSV
 * downloads. Kept out of the header so the everyday actions stay visible.
 */
export function BacktestMaintenanceMenu({
  onRemoveDuplicates,
  onRemoveEmpty,
  duplicatesBusy,
  removeEmptyBusy,
}: Readonly<{
  onRemoveDuplicates: () => void;
  onRemoveEmpty: () => void;
  duplicatesBusy: boolean;
  removeEmptyBusy: boolean;
}>) {
  const [open, setOpen] = useState(false);
  const wrapperRef = useRef<HTMLDivElement>(null);

  useEffect(() => {
    if (!open) return;
    const onPointer = (event: MouseEvent) => {
      if (!wrapperRef.current?.contains(event.target as Node)) setOpen(false);
    };
    const onKey = (event: KeyboardEvent) => {
      if (event.key === "Escape") setOpen(false);
    };
    document.addEventListener("mousedown", onPointer);
    document.addEventListener("keydown", onKey);
    return () => {
      document.removeEventListener("mousedown", onPointer);
      document.removeEventListener("keydown", onKey);
    };
  }, [open]);

  const run = (action: () => void) => {
    setOpen(false);
    action();
  };

  return (
    <div ref={wrapperRef} className="relative">
      <Button
        variant="outline"
        aria-expanded={open}
        aria-haspopup="menu"
        onClick={() => setOpen((current) => !current)}
        icon={<Wrench className="h-3.5 w-3.5" />}
      >
        Maintenance
        <ChevronDown className="h-3.5 w-3.5" />
      </Button>
      {open ? (
        <div
          role="menu"
          className="absolute right-0 top-full z-30 mt-1 flex w-72 flex-col rounded-md border border-border bg-card p-1 shadow-lg"
        >
          <Section title="Clean up">
            <button
              type="button"
              role="menuitem"
              className={cn(ITEM, "text-destructive")}
              disabled={duplicatesBusy}
              onClick={() => run(onRemoveDuplicates)}
            >
              {duplicatesBusy ? "Checking duplicates…" : "Remove duplicates…"}
            </button>
            <button
              type="button"
              role="menuitem"
              className={cn(ITEM, "text-warning")}
              disabled={removeEmptyBusy}
              onClick={() => run(onRemoveEmpty)}
            >
              {removeEmptyBusy ? "Removing empty…" : "Remove empty backtests…"}
            </button>
          </Section>
          <Section title="Matrix">
            <MatrixSummary open={open} />
            <a role="menuitem" className={ITEM} href={getBacktestMatrixMatrixCsvUrl()} download onClick={() => setOpen(false)}>
              Download matrix CSV
            </a>
            <a role="menuitem" className={ITEM} href={getBacktestMatrixDailyEquityCsvUrl()} download onClick={() => setOpen(false)}>
              Download daily equity CSV
            </a>
          </Section>
        </div>
      ) : null}
    </div>
  );
}
