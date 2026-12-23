import { Button } from "../../ui";

/** Previous / next pager for the backtests list. */
export function BacktestPager({
  page,
  pages,
  onPage,
}: Readonly<{ page: number; pages: number; onPage: (page: number) => void }>) {
  return (
    <div className="flex flex-wrap items-center justify-between gap-2">
      <span className="text-[11px] uppercase tracking-widest text-muted-foreground">
        Page {page} of {pages}
      </span>
      <div className="flex items-center gap-2">
        <Button variant="outline" disabled={page <= 1} onClick={() => onPage(page - 1)}>
          Previous
        </Button>
        <Button variant="outline" disabled={page >= pages} onClick={() => onPage(page + 1)}>
          Next
        </Button>
      </div>
    </div>
  );
}
