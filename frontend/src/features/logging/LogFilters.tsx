import { MultiSelectDropdown } from "../../components/MultiSelectDropdown";
import { Input, Select, Tabs, cn } from "../../ui";
import { ALL_AREAS, LOG_AREAS, type LogAreaFilter } from "../../lib/logAreas.ts";
import { LOG_LEVELS, type LogLevel } from "../../lib/logLines.ts";

export const LINE_COUNT_OPTIONS = [500, 2000, 5000, 20000] as const;

const LEVEL_ACTIVE: Record<LogLevel, string> = {
  ERROR: "border-destructive/50 bg-destructive/15 text-destructive",
  WARNING: "border-warning/50 bg-warning/15 text-warning",
  INFO: "border-primary/50 bg-primary/15 text-primary",
  DEBUG: "border-muted-foreground/50 bg-muted text-foreground",
};

const AREA_ITEMS: { value: LogAreaFilter; label: string }[] = [
  { value: ALL_AREAS, label: "All" },
  ...LOG_AREAS.map((area) => ({ value: area, label: area })),
];

export interface LogFiltersProps {
  area: LogAreaFilter;
  onAreaChange: (area: LogAreaFilter) => void;
  levels: readonly LogLevel[];
  onLevelToggle: (level: LogLevel) => void;
  search: string;
  onSearchChange: (search: string) => void;
  lineCount: number;
  onLineCountChange: (lines: number) => void;
  moduleOptions: readonly string[];
  selectedModules: readonly string[];
  onModulesChange: (modules: string[]) => void;
  showPolling: boolean;
  onShowPollingChange: (show: boolean) => void;
}

/** Filter bar for the logs page; every value is owned by the page's URL state. */
export function LogFilters(props: Readonly<LogFiltersProps>) {
  return (
    <div className="flex flex-col gap-3">
      <div className="flex flex-wrap items-center gap-3">
        <Tabs
          items={AREA_ITEMS}
          value={props.area}
          onChange={props.onAreaChange}
          className="overflow-x-auto"
        />
        <div role="group" aria-label="Levels" className="flex items-center gap-1">
          {LOG_LEVELS.map((level) => {
            const active = props.levels.includes(level);
            return (
              <button
                key={level}
                type="button"
                aria-pressed={active}
                onClick={() => props.onLevelToggle(level)}
                className={cn(
                  "h-7 cursor-pointer rounded-md border px-2.5 font-mono text-[10px] font-semibold tracking-wider transition-colors",
                  active ? LEVEL_ACTIVE[level] : "border-border text-muted-foreground hover:text-foreground",
                )}
              >
                {level}
              </button>
            );
          })}
        </div>
      </div>
      <div className="flex flex-wrap items-center gap-3">
        <Input
          type="search"
          value={props.search}
          onChange={(event) => props.onSearchChange(event.target.value)}
          placeholder="Search message, module, data…"
          aria-label="Search logs"
          className="w-72"
        />
        <MultiSelectDropdown
          label="Module"
          options={props.moduleOptions.map((module) => ({ label: module, value: module }))}
          selected={[...props.selectedModules]}
          onChange={props.onModulesChange}
          searchable
          searchPlaceholder="Filter modules..."
          buttonWidth="200px"
        />
        <label className="flex items-center gap-2 text-xs text-muted-foreground">
          Lines
          <Select
            value={String(props.lineCount)}
            onChange={(event) => props.onLineCountChange(Number(event.target.value))}
            className="h-8 w-24"
          >
            {LINE_COUNT_OPTIONS.map((count) => (
              <option key={count} value={count}>
                {count.toLocaleString("en-US")}
              </option>
            ))}
          </Select>
        </label>
        <button
          type="button"
          aria-pressed={props.showPolling}
          onClick={() => props.onShowPollingChange(!props.showPolling)}
          className={cn(
            "h-8 cursor-pointer rounded-md border px-3 text-xs transition-colors",
            props.showPolling
              ? "border-primary/50 bg-primary/15 text-primary"
              : "border-border text-muted-foreground hover:text-foreground",
          )}
        >
          Show API polling
        </button>
      </div>
    </div>
  );
}
