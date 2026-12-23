import { Card, cn } from "../../ui";
import { formatDateLabel, formatSizeMB } from "../../lib/dataCatalog.ts";
import type { ProviderSummary } from "../../lib/dataInventory.ts";

/**
 * One card per provider. Clicking a card filters the inventory to that
 * provider; clicking the active card clears the filter.
 */
export function ProviderCards({
  providers,
  activeProvider,
  onSelect,
}: Readonly<{
  providers: readonly ProviderSummary[];
  activeProvider: string | null;
  onSelect: (provider: string | null) => void;
}>) {
  return (
    <div className="grid gap-3 md:grid-cols-2 xl:grid-cols-3">
      {providers.map((provider) => {
        const active = provider.provider === activeProvider;
        return (
          <button
            key={provider.provider}
            type="button"
            aria-pressed={active}
            onClick={() => onSelect(active ? null : provider.provider)}
            className="cursor-pointer text-left"
          >
            <Card
              className={cn(
                "flex flex-col gap-2 p-4 transition-colors hover:bg-accent/40",
                active && "border-primary/60 bg-primary/10",
              )}
            >
              <div className="flex items-center justify-between gap-2">
                <span className="text-[10px] font-semibold uppercase tracking-widest text-muted-foreground">
                  {provider.label}
                </span>
                <span className="font-mono text-[11px] tabular-nums text-muted-foreground">
                  {formatSizeMB(provider.sizeMb)}
                </span>
              </div>
              <div className="grid grid-cols-2 gap-2">
                <div>
                  <div className="font-mono text-lg font-semibold tabular-nums">
                    {provider.symbols.toLocaleString("en-US")}
                  </div>
                  <div className="text-[10px] uppercase tracking-wider text-muted-foreground">Instruments</div>
                </div>
                <div>
                  <div className="font-mono text-lg font-semibold tabular-nums">
                    {provider.files.toLocaleString("en-US")}
                  </div>
                  <div className="text-[10px] uppercase tracking-wider text-muted-foreground">Files</div>
                </div>
              </div>
              <div className="font-mono text-[11px] tabular-nums text-muted-foreground">
                {formatDateLabel(provider.start)} → {formatDateLabel(provider.end)}
              </div>
            </Card>
          </button>
        );
      })}
    </div>
  );
}
