import { Input, Select } from "../../ui";

export interface InventoryFiltersProps {
  search: string;
  onSearchChange: (search: string) => void;
  provider: string;
  providerOptions: readonly { value: string; label: string }[];
  onProviderChange: (provider: string) => void;
  assetClass: string;
  assetClassOptions: readonly string[];
  onAssetClassChange: (assetClass: string) => void;
}

/** Filters for the instrument inventory. Empty string means "all". */
export function InventoryFilters(props: Readonly<InventoryFiltersProps>) {
  return (
    <div className="flex flex-wrap items-center gap-3">
      <Input
        type="search"
        value={props.search}
        onChange={(event) => props.onSearchChange(event.target.value)}
        placeholder="Search instrument or asset class…"
        aria-label="Search instruments"
        className="w-72"
      />
      <label className="flex items-center gap-2 text-xs text-muted-foreground">
        Provider
        <Select
          value={props.provider}
          onChange={(event) => props.onProviderChange(event.target.value)}
          className="h-8 w-44"
        >
          <option value="">All providers</option>
          {props.providerOptions.map((option) => (
            <option key={option.value} value={option.value}>
              {option.label}
            </option>
          ))}
        </Select>
      </label>
      <label className="flex items-center gap-2 text-xs text-muted-foreground">
        Asset class
        <Select
          value={props.assetClass}
          onChange={(event) => props.onAssetClassChange(event.target.value)}
          className="h-8 w-44"
        >
          <option value="">All asset classes</option>
          {props.assetClassOptions.map((name) => (
            <option key={name} value={name}>
              {name}
            </option>
          ))}
        </Select>
      </label>
    </div>
  );
}
