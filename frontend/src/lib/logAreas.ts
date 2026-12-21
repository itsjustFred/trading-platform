/**
 * Groups backend log files into the areas a trader thinks in. The mapping is
 * derived from the file stem (`live-runner.log` -> `live-runner`, rotated
 * `runner.log.1` -> `runner`), so a new `*.log` file lands in "Other" until it
 * is given a rule here.
 */

export const LOG_AREAS = [
  "Backtests",
  "Live",
  "Data",
  "Viewer/API",
  "Scheduler",
  "Other",
] as const;

export type LogArea = (typeof LOG_AREAS)[number];

/** Area filter value meaning "no area filter". */
export const ALL_AREAS = "All" as const;
export type LogAreaFilter = LogArea | typeof ALL_AREAS;

// A rule matches the start of the stem and must end at a separator or the end
// of the stem, so `runner` matches `runner.grid` but not `runners-audit`.
const AREA_RULES: ReadonlyArray<{ area: Exclude<LogArea, "Other">; pattern: RegExp }> = [
  { area: "Live", pattern: /^(live|risk|daemon|signal)([.\-_]|$)/ },
  { area: "Backtests", pattern: /^(runner|grid|matrix|backtest|optuna|optimi[sz]ation)([.\-_]|$)/ },
  { area: "Data", pattern: /^(data|dukascopy)([.\-_]|$)/ },
  { area: "Viewer/API", pattern: /^(viewer|api|uvicorn|fastapi)([.\-_]|$)/ },
  { area: "Scheduler", pattern: /^(scheduler|cron)([.\-_]|$)/ },
];

/** `live-runner.log.2` -> `live-runner`. */
export function logStem(fileName: string): string {
  return fileName.trim().toLowerCase().replace(/\.log(\.\d+)?$/, "");
}

export function logAreaOf(fileName: string): LogArea {
  const stem = logStem(fileName);
  const rule = AREA_RULES.find(({ pattern }) => pattern.test(stem));
  return rule ? rule.area : "Other";
}

/** Number of real log files in a list. The aggregate stream is not a file. */
export function countLogFiles(fileNames: readonly string[], aggregateName: string): number {
  return fileNames.filter((name) => name !== aggregateName).length;
}

/**
 * Keeps the files that belong to `area`. `aggregateName` (the backend's
 * `ALL_LOGS` pseudo-file) is not a real file, so it is only kept when no area
 * filter is active.
 */
export function filterLogFilesByArea(
  fileNames: readonly string[],
  area: LogAreaFilter,
  aggregateName: string,
): string[] {
  return fileNames.filter((name) => {
    if (name === aggregateName) return area === ALL_AREAS;
    return area === ALL_AREAS || logAreaOf(name) === area;
  });
}
