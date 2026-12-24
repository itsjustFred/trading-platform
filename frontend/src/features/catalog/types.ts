import type { DataSymbolEntry } from "../../api/types";
import type { ValidationState } from "../../lib/dataCatalog.ts";

/** Every stored timeframe of one instrument within one asset-class category. */
export interface SymbolGroup {
  symbol: string;
  entries: DataSymbolEntry[];
  totalSizeMb: number;
  /** Sum of stored rows, or null when no timeframe reports a row count. */
  totalRows: number | null;
  start: string | null;
  end: string | null;
  sources: string[];
  assetClasses: string[];
  validation: ValidationState;
  warningMessage: string | null;
}

/** One inventory table row: an instrument as listed under a category. */
export interface InventoryRow {
  /** `category|symbol`, stable across reloads, used as the selection key. */
  key: string;
  category: string;
  symbol: string;
  sources: string[];
  group: SymbolGroup;
}

/** One stored file, as shown in the symbol detail table. */
export interface SymbolTableRow {
  id: string;
  timeframe: string;
  start: string | null;
  end: string | null;
  size_mb: number;
  rows: number | null;
  assetClass: string;
  twoSided: boolean;
  validation: ValidationState;
  warningMessage: string | null;
  source: string;
  path: string;
  entry: DataSymbolEntry;
}
