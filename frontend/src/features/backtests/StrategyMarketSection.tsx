import type { ReactNode } from "react";

import type { StrategyMeta } from "../../api/types";
import { SymbolInput } from "../../components/SymbolInput";
import {
  BACKTEST_TIMEFRAMES,
  coverageWarning,
  parseSymbolList,
  TIMEFRAME_LABELS,
  toDateInput,
  type BacktestFormErrorMap,
  type BacktestFormState,
} from "../../lib/backtestForm";
import { Field, FormSection, Input, Notice, Select } from "../../ui";
import type { BacktestDataStatus } from "./useBacktestData";
import { StrategySelect } from "./StrategySelect";

const SYMBOL_INPUT_CLASS =
  "h-8 w-full rounded-md border border-border bg-input/60 px-2.5 text-sm text-foreground " +
  "placeholder:text-muted-foreground/70 focus:border-primary focus:outline-none";

export function StrategyMarketSection({
  form,
  errors,
  onChange,
  onEndChange,
  onStrategyChange,
  strategies,
  strategiesLoading,
  strategyHelp,
  data,
}: {
  form: BacktestFormState;
  errors: BacktestFormErrorMap;
  onChange: (patch: Partial<BacktestFormState>) => void;
  onEndChange: (value: string) => void;
  onStrategyChange: (value: string) => void;
  strategies: StrategyMeta[];
  strategiesLoading: boolean;
  strategyHelp?: ReactNode;
  data: BacktestDataStatus;
}) {
  const symbols = parseSymbolList(form.symbols);
  const primary = symbols[0] ?? "";
  const coverage = data.coverage;
  const coverageStart = coverage?.timeframeStart ?? null;
  const coverageEnd = coverage?.timeframeEnd ?? null;
  const rangeWarning =
    primary && form.timeframe
      ? coverageWarning(primary, form.timeframe, form.start, form.end, coverage)
      : null;

  return (
    <FormSection
      title="Strategy & market"
      description="What runs, on which symbols, and over which period."
    >
      <StrategySelect
        strategies={strategies}
        value={form.strategy}
        onChange={onStrategyChange}
        error={errors.strategy}
        help={strategyHelp}
        loading={strategiesLoading}
      />

      <Field
        label="Asset"
        required
        error={errors.symbols}
        help="One or more symbols from the data catalog, comma-separated. The first symbol sets the leverage default, coverage line and modeling default."
      >
        {(id) => (
          <SymbolInput
            id={id}
            value={form.symbols}
            onChange={(value) => onChange({ symbols: value })}
            placeholder="NAS100, AAPL"
            className={SYMBOL_INPUT_CLASS}
          />
        )}
      </Field>

      <div className="grid gap-3 sm:grid-cols-3">
        <Field label="Timeframe" required error={errors.timeframe} help="Bar size the strategy is evaluated on.">
          {(id) => (
            <Select
              id={id}
              value={form.timeframe}
              onChange={(event) => onChange({ timeframe: event.target.value })}
            >
              {BACKTEST_TIMEFRAMES.map((timeframe) => (
                <option key={timeframe} value={timeframe}>
                  {timeframe} — {TIMEFRAME_LABELS[timeframe]}
                </option>
              ))}
            </Select>
          )}
        </Field>

        <Field
          label="Period start"
          error={errors.start}
          help="First bar to include. Defaults to 2018-01-01; blank = earliest available."
        >
          {(id) => (
            <Input
              id={id}
              type="date"
              value={form.start}
              onChange={(event) => onChange({ start: event.target.value })}
            />
          )}
        </Field>

        <Field
          label="Period end"
          error={errors.end}
          help="Defaults to the latest available data for the symbol and timeframe. Blank = latest (backend default)."
        >
          {(id) => (
            <Input
              id={id}
              type="date"
              value={form.end}
              onChange={(event) => onEndChange(event.target.value)}
            />
          )}
        </Field>
      </div>

      <div className="flex flex-col gap-1.5">
        {primary && form.timeframe ? (
          <p className="text-[11px] text-muted-foreground">
            {coverage && coverageStart && coverageEnd ? (
              <>
                Data available from{" "}
                <span className="font-mono tabular-nums">{toDateInput(coverageStart)}</span> to{" "}
                <span className="font-mono tabular-nums">{toDateInput(coverageEnd)}</span> for{" "}
                <span className="font-medium text-foreground">
                  {primary} {form.timeframe}
                </span>
              </>
            ) : data.coverageLoading ? (
              "Checking data coverage…"
            ) : data.category ? (
              <>
                No {form.timeframe} data listed in the catalog for{" "}
                <span className="font-medium text-foreground">{primary}</span>
                {coverage && coverage.timeframes.length > 0
                  ? ` (available: ${coverage.timeframes.join(", ")})`
                  : ""}
                .
              </>
            ) : (
              "Data coverage unknown for this symbol."
            )}
          </p>
        ) : null}
        {data.checking ? (
          <p className="text-[11px] text-muted-foreground">Checking data availability…</p>
        ) : null}
        {rangeWarning ? <Notice tone="warning">{rangeWarning}</Notice> : null}
        {data.warning ? <Notice tone="warning">{data.warning}</Notice> : null}
        {data.checkError ? (
          <Notice tone="warning">Could not check data availability: {data.checkError}</Notice>
        ) : null}
      </div>
    </FormSection>
  );
}
