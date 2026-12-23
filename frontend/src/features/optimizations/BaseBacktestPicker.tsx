import { useMemo, useState } from "react";

import { useBacktestsAll } from "../../api/queries";
import type { BacktestInfo, BacktestMetadataItem } from "../../api/types";
import { describeError } from "../../lib/errorMessage";
import { formatMetricValue, metricValue } from "../../lib/metricValue";
import { filterBaseBacktests, shortPeriod } from "../../lib/optimizationBaseFilter";
import { formatFixed, formatUsd } from "../../lib/statFormat";
import {
  ButtonLink,
  cn,
  EmptyState,
  ErrorState,
  Field,
  Input,
  KeyValueList,
  Skeleton,
  Spinner,
} from "../../ui";
import { baseRunLink, useBaseBacktestInfo } from "./baseBacktest";

/** Rows shown at once; the filters narrow the rest. */
const MAX_VISIBLE_ROWS = 60;

interface BaseBacktestPickerProps {
  selectedId: string;
  onSelect: (id: string) => void;
  error?: string;
}

/**
 * Chooses the base run the optimization sweeps. The base supplies strategy,
 * symbol, timeframe, period and capital, so the picker also shows those read-only
 * once a run is selected.
 */
export function BaseBacktestPicker({ selectedId, onSelect, error }: Readonly<BaseBacktestPickerProps>) {
  const backtestsQuery = useBacktestsAll();
  const [strategy, setStrategy] = useState("");
  const [symbol, setSymbol] = useState("");
  const [timeframe, setTimeframe] = useState("");

  const runs = backtestsQuery.data;
  const matches = useMemo(
    () => (runs ? filterBaseBacktests(runs, { strategy, symbol, timeframe }) : []),
    [runs, strategy, symbol, timeframe],
  );
  const selectedInfo = useBaseBacktestInfo(selectedId);

  return (
    <div className="flex flex-col gap-3">
      <div className="grid gap-3 md:grid-cols-3">
        <Field label="Strategy">
          {(id) => (
            <Input id={id} value={strategy} onChange={(event) => setStrategy(event.target.value)} placeholder="Any strategy" />
          )}
        </Field>
        <Field label="Symbol">
          {(id) => (
            <Input id={id} value={symbol} onChange={(event) => setSymbol(event.target.value)} placeholder="Any symbol" />
          )}
        </Field>
        <Field label="Timeframe">
          {(id) => (
            <Input id={id} value={timeframe} onChange={(event) => setTimeframe(event.target.value)} placeholder="Any timeframe" />
          )}
        </Field>
      </div>

      {backtestsQuery.isPending ? (
        <Skeleton className="h-40 w-full" />
      ) : backtestsQuery.isError ? (
        <ErrorState error={describeError(backtestsQuery.error, "Could not load backtests.")} />
      ) : matches.length === 0 ? (
        <EmptyState
          title="No backtest matches these filters"
          description="Clear a filter, or run a base backtest first."
        />
      ) : (
        <div className="flex max-h-72 flex-col overflow-y-auto rounded-md border border-border">
          {matches.slice(0, MAX_VISIBLE_ROWS).map((item) => (
            <BaseRunRow
              key={item.id}
              item={item}
              selected={item.id === selectedId}
              onSelect={() => onSelect(item.id)}
            />
          ))}
          {matches.length > MAX_VISIBLE_ROWS ? (
            <p className="px-3 py-2 text-[11px] text-muted-foreground">
              Showing the newest {MAX_VISIBLE_ROWS} of {matches.length}. Narrow the filters to see more.
            </p>
          ) : null}
        </div>
      )}

      {error ? <p className="text-[11px] text-destructive">{error}</p> : null}

      <p className="text-[11px] text-muted-foreground">
        No suitable run?{" "}
        <ButtonLink to={baseRunLink(selectedInfo.data?.strategy_slug)} variant="ghost" size="sm" className="text-primary">
          Run a base backtest first
        </ButtonLink>
      </p>

      {selectedId ? <BaseRunDetails info={selectedInfo.data} pending={selectedInfo.isPending} error={selectedInfo.error} /> : null}
    </div>
  );
}

function BaseRunRow({
  item,
  selected,
  onSelect,
}: Readonly<{ item: BacktestMetadataItem; selected: boolean; onSelect: () => void }>) {
  const sharpe = formatMetricValue(metricValue(item.sharpe_ratio), (value) => formatFixed(value, 2));
  return (
    <button
      type="button"
      aria-pressed={selected}
      onClick={onSelect}
      className={cn(
        "grid gap-2 border-b border-border/60 px-3 py-2 text-left text-xs last:border-0 md:grid-cols-[minmax(0,2fr)_minmax(0,1.2fr)_auto_minmax(0,1.6fr)_auto]",
        "hover:bg-accent/40",
        selected && "bg-primary/15",
      )}
    >
      <span className="truncate font-medium text-foreground">{item.strategy_name}</span>
      <span className="truncate font-mono text-muted-foreground">{item.symbols.join(", ") || "—"}</span>
      <span className="font-mono text-muted-foreground">{item.timeframe || "—"}</span>
      <span className="font-mono text-[11px] text-muted-foreground">{shortPeriod(item.start_date, item.end_date)}</span>
      <span className="text-right font-mono tabular-nums">
        <span className="text-[10px] uppercase tracking-wider text-muted-foreground">Sharpe </span>
        {sharpe}
      </span>
    </button>
  );
}

function BaseRunDetails({
  info,
  pending,
  error,
}: Readonly<{ info: BacktestInfo | undefined; pending: boolean; error: unknown }>) {
  if (pending) {
    return <Spinner label="Loading the base run…" />;
  }
  if (error) {
    return <ErrorState title="Could not load the base run" error={describeError(error, "Unknown error.")} />;
  }
  if (!info) {
    return null;
  }
  return (
    <div className="rounded-md border border-border bg-background/40 p-3">
      <KeyValueList
        columns={3}
        items={[
          { label: "Strategy", value: info.strategy_display_name || info.strategy },
          { label: "Symbols", value: info.symbols.join(", ") || "—" },
          { label: "Timeframe", value: info.data_timeframe || info.timeframes.join(", ") || "—" },
          { label: "Period", value: shortPeriod(info.timeframe.start, info.timeframe.end) },
          { label: "Initial capital", value: formatUsd(info.initial_capital, 0) },
          { label: "Base run", value: <span className="font-mono">{info.id}</span> },
        ]}
      />
    </div>
  );
}
