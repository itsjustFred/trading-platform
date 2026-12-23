import { humanizeSource } from "./dataCatalog.ts";

/**
 * One row per (provider, instrument, timeframe) as the provider stores it.
 * Multi-source entries are flattened into one of these per source, each with
 * that source's own range, rows and size (#514).
 */
export interface DataSourceRow {
  provider: string;
  category: string;
  symbol: string;
  timeframe: string;
  start: string | null;
  end: string | null;
  rows: number | null;
  sizeMb: number;
}

export interface ProviderSummary {
  provider: string;
  label: string;
  symbols: number;
  files: number;
  sizeMb: number;
  start: string | null;
  end: string | null;
}

/** Providers that carry no real source name and so do not get a card. */
const NON_PROVIDER_NAMES = new Set(["", "mixed"]);

function earliest(current: string | null, next: string | null): string | null {
  if (!next) return current;
  if (!current) return next;
  return next < current ? next : current;
}

function latest(current: string | null, next: string | null): string | null {
  if (!next) return current;
  if (!current) return next;
  return next > current ? next : current;
}

/**
 * Per-provider totals for the overview cards. Sorted by size, largest first,
 * with provider name as the tie-break so the order is stable across reloads.
 */
export function summarizeProviders(rows: readonly DataSourceRow[]): ProviderSummary[] {
  const byProvider = new Map<
    string,
    { symbols: Set<string>; files: number; sizeMb: number; start: string | null; end: string | null }
  >();
  for (const row of rows) {
    const provider = row.provider.trim();
    if (NON_PROVIDER_NAMES.has(provider.toLowerCase())) continue;
    let bucket = byProvider.get(provider);
    if (!bucket) {
      bucket = { symbols: new Set(), files: 0, sizeMb: 0, start: null, end: null };
      byProvider.set(provider, bucket);
    }
    bucket.symbols.add(row.symbol);
    bucket.files += 1;
    bucket.sizeMb += Number.isFinite(row.sizeMb) ? row.sizeMb : 0;
    bucket.start = earliest(bucket.start, row.start);
    bucket.end = latest(bucket.end, row.end);
  }
  return [...byProvider.entries()]
    .map(([provider, bucket]) => ({
      provider,
      label: humanizeSource(provider),
      symbols: bucket.symbols.size,
      files: bucket.files,
      sizeMb: bucket.sizeMb,
      start: bucket.start,
      end: bucket.end,
    }))
    .sort((a, b) => b.sizeMb - a.sizeMb || a.provider.localeCompare(b.provider));
}

export interface InventoryFilter {
  /** Provider the instrument must be stored with; null means any. */
  provider: string | null;
  /** Free-text match against instrument and asset class; case-insensitive. */
  search: string;
}

export interface InventoryCandidate {
  symbol: string;
  category: string;
  sources: readonly string[];
}

/** Applies the provider and search filters, keeping the input order. */
export function filterInventory<T extends InventoryCandidate>(
  rows: readonly T[],
  filter: InventoryFilter,
): T[] {
  const needle = filter.search.trim().toLowerCase();
  return rows.filter((row) => {
    if (filter.provider && !row.sources.includes(filter.provider)) {
      return false;
    }
    if (!needle) return true;
    return (
      row.symbol.toLowerCase().includes(needle) || row.category.toLowerCase().includes(needle)
    );
  });
}
