import { useCallback, useMemo } from "react";
import { useSearchParams } from "react-router-dom";

import type { StrategyFilters, StrategySortKey } from "../../lib/strategyList";

export type StrategyView = "table" | "cards";

const SORT_KEYS: readonly StrategySortKey[] = ["name", "created", "backtests", "sharpe"];
const DEFAULT_DIRECTION: Record<StrategySortKey, "asc" | "desc"> = {
  name: "asc",
  created: "desc",
  backtests: "desc",
  sharpe: "desc",
};
const DEFAULT_SORT = "name_asc";

function readList(params: URLSearchParams, key: string): string[] {
  return (params.get(key) ?? "")
    .split(",")
    .map((value) => value.trim())
    .filter(Boolean);
}

function writeList(params: URLSearchParams, key: string, values: string[]): void {
  params.delete(key);
  if (values.length > 0) params.set(key, values.join(","));
}

/** Strategy list filters, sort and view, all kept in the URL search params. */
export function useStrategyListQuery() {
  const [searchParams, setSearchParams] = useSearchParams();

  const filters: StrategyFilters = useMemo(
    () => ({
      search: searchParams.get("q") ?? "",
      types: readList(searchParams, "type"),
      sources: readList(searchParams, "source"),
      assetClasses: readList(searchParams, "asset_class"),
      complexities: readList(searchParams, "complexity"),
      hasBacktests: searchParams.get("has_backtests") === "1",
    }),
    [searchParams],
  );

  const updateFilters = useCallback(
    (patch: Partial<StrategyFilters>) => {
      setSearchParams(
        (previous) => {
          const next = new URLSearchParams(previous);
          if ("search" in patch) {
            if (patch.search) next.set("q", patch.search);
            else next.delete("q");
          }
          if ("types" in patch) writeList(next, "type", patch.types ?? []);
          if ("sources" in patch) writeList(next, "source", patch.sources ?? []);
          if ("assetClasses" in patch) writeList(next, "asset_class", patch.assetClasses ?? []);
          if ("complexities" in patch) writeList(next, "complexity", patch.complexities ?? []);
          if ("hasBacktests" in patch) {
            if (patch.hasBacktests) next.set("has_backtests", "1");
            else next.delete("has_backtests");
          }
          return next;
        },
        { replace: true },
      );
    },
    [setSearchParams],
  );

  const toggleLabel = useCallback(
    (kind: "types" | "sources" | "assetClasses" | "complexities", value: string) => {
      setSearchParams(
        (previous) => {
          const next = new URLSearchParams(previous);
          const key =
            kind === "types"
              ? "type"
              : kind === "sources"
                ? "source"
                : kind === "assetClasses"
                  ? "asset_class"
                  : "complexity";
          const values = readList(previous, key);
          const nextValues = values.includes(value)
            ? values.filter((entry) => entry !== value)
            : [...values, value];
          writeList(next, key, nextValues);
          return next;
        },
        { replace: true },
      );
    },
    [setSearchParams],
  );

  const sortParam = searchParams.get("sort") ?? DEFAULT_SORT;
  const sortMatch = /^([a-z]+)_(asc|desc)$/.exec(sortParam);
  const sortKey: StrategySortKey =
    sortMatch && SORT_KEYS.includes(sortMatch[1] as StrategySortKey)
      ? (sortMatch[1] as StrategySortKey)
      : "name";
  const sortDirection: "asc" | "desc" = sortMatch?.[2] === "desc" ? "desc" : "asc";

  const toggleSort = useCallback(
    (key: StrategySortKey) => {
      setSearchParams(
        (previous) => {
          const next = new URLSearchParams(previous);
          const current = previous.get("sort") ?? DEFAULT_SORT;
          if (current.split("_")[0] === key) {
            const currentDirection = current.endsWith("_desc") ? "asc" : "desc";
            next.set("sort", `${key}_${currentDirection}`);
          } else {
            next.set("sort", `${key}_${DEFAULT_DIRECTION[key]}`);
          }
          return next;
        },
        { replace: true },
      );
    },
    [setSearchParams],
  );

  const view: StrategyView = searchParams.get("view") === "cards" ? "cards" : "table";
  const setView = useCallback(
    (next: StrategyView) => {
      setSearchParams(
        (previous) => {
          const nextParams = new URLSearchParams(previous);
          if (next === "table") nextParams.delete("view");
          else nextParams.set("view", next);
          return nextParams;
        },
        { replace: true },
      );
    },
    [setSearchParams],
  );

  const resetFilters = useCallback(() => {
    setSearchParams(
      (previous) => {
        const next = new URLSearchParams(previous);
        for (const key of [
          "q",
          "type",
          "source",
          "asset_class",
          "complexity",
          "has_backtests",
          "sort",
        ]) {
          next.delete(key);
        }
        return next;
      },
      { replace: true },
    );
  }, [setSearchParams]);

  const hasActiveFilters = Boolean(
    filters.search ||
      filters.types.length > 0 ||
      filters.sources.length > 0 ||
      filters.assetClasses.length > 0 ||
      filters.complexities.length > 0 ||
      filters.hasBacktests
  );

  return {
    filters,
    updateFilters,
    toggleLabel,
    sortKey,
    sortDirection,
    toggleSort,
    view,
    setView,
    resetFilters,
    hasActiveFilters,
  };
}