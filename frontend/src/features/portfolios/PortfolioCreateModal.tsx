import { useEffect, useMemo, useState } from "react";
import { X } from "lucide-react";

import type { BacktestMetadataItem, PortfolioDetail } from "../../api/types";
import { createPortfolio, getBacktestsAll } from "../../api/client";
import { Modal } from "../../components/Modal";
import {
  Button,
  ComingSoon,
  EmptyState,
  ErrorState,
  Field,
  FormSection,
  Input,
  Select,
  Spinner,
  Table,
  Td,
  Th,
  THead,
  Tr,
} from "../../ui";
import { describeError } from "../../lib/errorMessage";
import { listMetricsFor } from "../../lib/backtestListMetrics";
import { formatFixed, formatPercent, formatSignedPercent } from "../../lib/statFormat";
import {
  backtestFilterOptions,
  buildCreatePortfolioPayload,
  filterBacktests,
  type BacktestFilters,
  type CreatePortfolioErrors,
} from "../../lib/portfolioMath";

interface SelectedBacktest {
  backtest: BacktestMetadataItem;
  weight: string;
}

const EMPTY_FILTERS: BacktestFilters = {
  search: "",
  strategy: "",
  symbol: "",
  timeframe: "",
};

export function PortfolioCreateModal({
  open,
  onClose,
  onCreated,
}: Readonly<{
  open: boolean;
  onClose: () => void;
  onCreated: (created: PortfolioDetail | null) => void;
}>) {
  const [name, setName] = useState("");
  const [capital, setCapital] = useState("100000");
  const [backtests, setBacktests] = useState<BacktestMetadataItem[]>([]);
  const [loadingBacktests, setLoadingBacktests] = useState(false);
  const [backtestsError, setBacktestsError] = useState("");
  const [filters, setFilters] = useState<BacktestFilters>(EMPTY_FILTERS);
  const [selected, setSelected] = useState<SelectedBacktest[]>([]);
  const [errors, setErrors] = useState<CreatePortfolioErrors>({});
  const [submitError, setSubmitError] = useState("");
  const [submitting, setSubmitting] = useState(false);

  useEffect(() => {
    if (!open) return;
    let active = true;
    setLoadingBacktests(true);
    setBacktestsError("");
    getBacktestsAll()
      .then((rows) => {
        if (!active) return;
        setBacktests(Array.isArray(rows) ? rows : []);
      })
      .catch((error: unknown) => {
        if (!active) return;
        setBacktestsError(describeError(error, "Failed to load backtests"));
      })
      .finally(() => {
        if (active) setLoadingBacktests(false);
      });
    return () => {
      active = false;
    };
  }, [open]);

  const options = useMemo(() => backtestFilterOptions(backtests), [backtests]);
  const visibleBacktests = useMemo(
    () => filterBacktests(backtests, filters),
    [backtests, filters],
  );
  const selectedIds = useMemo(
    () => new Set(selected.map((row) => row.backtest.id)),
    [selected],
  );

  const resetForm = () => {
    setName("");
    setCapital("100000");
    setFilters(EMPTY_FILTERS);
    setSelected([]);
    setErrors({});
    setSubmitError("");
  };

  const handleClose = () => {
    if (submitting) return;
    resetForm();
    onClose();
  };

  const toggleBacktest = (backtest: BacktestMetadataItem, checked: boolean) => {
    setSelected((current) => {
      if (checked) {
        if (current.some((row) => row.backtest.id === backtest.id)) return current;
        return [...current, { backtest, weight: "1.0" }];
      }
      return current.filter((row) => row.backtest.id !== backtest.id);
    });
  };

  const setWeight = (id: string, weight: string) => {
    setSelected((current) =>
      current.map((row) =>
        row.backtest.id === id ? { ...row, weight } : row,
      ),
    );
  };

  const removeSelected = (id: string) => {
    setSelected((current) => current.filter((row) => row.backtest.id !== id));
  };

  const handleSubmit = async () => {
    if (submitting) return;
    setSubmitError("");
    const result = buildCreatePortfolioPayload({
      name,
      accountCapital: capital,
      selections: selected,
    });
    if (!result.ok) {
      setErrors(result.errors);
      return;
    }
    setErrors({});
    setSubmitting(true);
    try {
      const created = await createPortfolio(result.payload);
      resetForm();
      onCreated(created ?? null);
    } catch (error: unknown) {
      setSubmitError(describeError(error, "Failed to create portfolio"));
    } finally {
      setSubmitting(false);
    }
  };

  if (!open) return null;

  return (
    <Modal
      open={open}
      onClose={handleClose}
      title="New portfolio"
      description="Combine existing backtests into one weighted portfolio."
      width="980px"
      footer={
        <>
          <Button variant="outline" onClick={handleClose} disabled={submitting}>
            Cancel
          </Button>
          <Button onClick={() => void handleSubmit()} disabled={submitting}>
            {submitting ? "Creating…" : "Create portfolio"}
          </Button>
        </>
      }
    >
      <div className="flex flex-col gap-4">
        <div className="grid gap-3 md:grid-cols-[1fr_220px]">
          <Field label="Name" required error={errors.name}>
            {(id) => (
              <Input
                id={id}
                value={name}
                onChange={(event) => setName(event.target.value)}
                placeholder="Multi-strategy portfolio"
              />
            )}
          </Field>
          <Field
            label="Account capital ($)"
            required
            error={errors.accountCapital}
            help="Starting capital used to combine the component returns."
          >
            {(id) => (
              <Input
                id={id}
                type="number"
                min="0"
                step="1000"
                value={capital}
                onChange={(event) => setCapital(event.target.value)}
              />
            )}
          </Field>
        </div>

        <FormSection
          title="Add backtests"
          description="Pick existing backtests; each becomes a portfolio component."
        >
          <div className="grid gap-2 md:grid-cols-[1fr_repeat(3,minmax(0,160px))]">
            <Input
              value={filters.search ?? ""}
              onChange={(event) =>
                setFilters((current) => ({ ...current, search: event.target.value }))
              }
              placeholder="Search strategy, symbol, id…"
              aria-label="Search backtests"
            />
            <Select
              value={filters.strategy ?? ""}
              onChange={(event) =>
                setFilters((current) => ({ ...current, strategy: event.target.value }))
              }
              aria-label="Filter backtests by strategy"
            >
              <option value="">All strategies</option>
              {options.strategies.map((value) => (
                <option key={value} value={value}>
                  {value}
                </option>
              ))}
            </Select>
            <Select
              value={filters.symbol ?? ""}
              onChange={(event) =>
                setFilters((current) => ({ ...current, symbol: event.target.value }))
              }
              aria-label="Filter backtests by symbol"
            >
              <option value="">All symbols</option>
              {options.symbols.map((value) => (
                <option key={value} value={value}>
                  {value}
                </option>
              ))}
            </Select>
            <Select
              value={filters.timeframe ?? ""}
              onChange={(event) =>
                setFilters((current) => ({ ...current, timeframe: event.target.value }))
              }
              aria-label="Filter backtests by timeframe"
            >
              <option value="">All timeframes</option>
              {options.timeframes.map((value) => (
                <option key={value} value={value}>
                  {value}
                </option>
              ))}
            </Select>
          </div>

          {loadingBacktests ? (
            <Spinner label="Loading backtests…" />
          ) : backtestsError ? (
            <ErrorState error={backtestsError} />
          ) : visibleBacktests.length === 0 ? (
            <EmptyState
              title="No matching backtests"
              description={
                backtests.length === 0
                  ? "Run a backtest first, then add it here."
                  : "Adjust the filters above to find a backtest."
              }
            />
          ) : (
            <div className="max-h-64 overflow-y-auto rounded-md border border-border">
              <Table>
                <THead>
                  <tr>
                    <Th className="w-8" />
                    <Th>Strategy</Th>
                    <Th>Symbols</Th>
                    <Th>TF</Th>
                    <Th align="right">Sharpe</Th>
                    <Th align="right">Return</Th>
                    <Th align="right">Max DD</Th>
                    <Th align="right">Trades</Th>
                  </tr>
                </THead>
                <tbody>
                  {visibleBacktests.map((item) => {
                    const metrics = listMetricsFor(item);
                    return (
                      <Tr key={item.id}>
                        <Td>
                          <input
                            type="checkbox"
                            checked={selectedIds.has(item.id)}
                            onChange={(event) =>
                              toggleBacktest(item, event.target.checked)
                            }
                            aria-label={`Add backtest ${item.id}`}
                            className="h-3.5 w-3.5 cursor-pointer accent-[var(--color-primary)]"
                          />
                        </Td>
                        <Td>
                          <div className="flex flex-col">
                            <span className="font-medium">{item.strategy_name}</span>
                            <span className="max-w-56 truncate text-[10px] text-muted-foreground">
                              {item.id}
                            </span>
                          </div>
                        </Td>
                        <Td className="font-mono">{item.symbols.join(", ") || "—"}</Td>
                        <Td className="font-mono">{item.timeframe || "—"}</Td>
                        <Td align="right" mono>
                          {formatFixed(metrics.sharpe, 2)}
                        </Td>
                        <Td
                          align="right"
                          mono
                          className={
                            metrics.totalReturn == null
                              ? "text-muted-foreground"
                              : metrics.totalReturn >= 0
                                ? "text-success"
                                : "text-destructive"
                          }
                        >
                          {formatSignedPercent(metrics.totalReturn, 1)}
                        </Td>
                        <Td align="right" mono className="text-destructive">
                          {metrics.maxDrawdown == null
                            ? "—"
                            : formatPercent(-metrics.maxDrawdown, 1)}
                        </Td>
                        <Td align="right" mono>
                          {Number.isFinite(item.trade_count)
                            ? item.trade_count.toLocaleString("en-US")
                            : "—"}
                        </Td>
                      </Tr>
                    );
                  })}
                </tbody>
              </Table>
            </div>
          )}
        </FormSection>

        <FormSection
          title={`Selected components (${selected.length})`}
          description="Weight scales each component's contribution to the combined portfolio."
        >
          {errors.components ? (
            <p className="text-[11px] text-destructive">{errors.components}</p>
          ) : null}
          {selected.length === 0 ? (
            <p className="text-xs text-muted-foreground">
              No backtests selected yet.
            </p>
          ) : (
            <Table>
              <THead>
                <tr>
                  <Th>Strategy</Th>
                  <Th>Symbols</Th>
                  <Th>TF</Th>
                  <Th align="right">Weight</Th>
                  <Th className="w-8" />
                </tr>
              </THead>
              <tbody>
                {selected.map((row) => {
                  const item = row.backtest;
                  const weightError = errors.weights?.[item.id];
                  return (
                    <Tr key={item.id}>
                      <Td>
                        <span className="font-medium">{item.strategy_name}</span>
                        <span className="ml-2 text-[10px] text-muted-foreground">
                          {item.id}
                        </span>
                      </Td>
                      <Td className="font-mono">{item.symbols.join(", ") || "—"}</Td>
                      <Td className="font-mono">{item.timeframe || "—"}</Td>
                      <Td align="right">
                        <div className="flex flex-col items-end gap-0.5">
                          <Input
                            type="number"
                            min="0"
                            step="0.1"
                            value={row.weight}
                            onChange={(event) =>
                              setWeight(item.id, event.target.value)
                            }
                            aria-label={`Weight for ${item.strategy_name} ${item.id}`}
                            className="h-7 w-24 text-right font-mono"
                          />
                          {weightError ? (
                            <span className="text-[10px] text-destructive">
                              {weightError}
                            </span>
                          ) : null}
                        </div>
                      </Td>
                      <Td>
                        <button
                          type="button"
                          onClick={() => removeSelected(item.id)}
                          aria-label={`Remove ${item.id}`}
                          className="cursor-pointer rounded p-1 text-muted-foreground hover:bg-destructive/15 hover:text-destructive"
                        >
                          <X className="h-3.5 w-3.5" />
                        </button>
                      </Td>
                    </Tr>
                  );
                })}
              </tbody>
            </Table>
          )}
        </FormSection>

        {submitError ? <ErrorState title="Could not create portfolio" error={submitError} /> : null}

        <div className="flex flex-col gap-2">
          <ComingSoon
            compact
            title="Portfolio period (start/end)"
            description="The portfolio covers the full overlap of the selected backtests."
            needs="viewer/routers/portfolios.py::CreatePortfolioRequest (period fields)"
          />
          <ComingSoon
            compact
            title="Portfolio-level max daily / max overall drawdown"
            description="Drawdown limits currently apply per component only."
            needs="viewer/routers/portfolios.py::CreatePortfolioRequest (drawdown limits)"
          />
          <ComingSoon
            compact
            title="Run new backtests directly from this form"
            description="Only existing backtests can be combined for now."
            needs="viewer/routers/portfolios.py::CreatePortfolioRequest (backtest run fields)"
          />
        </div>
      </div>
    </Modal>
  );
}
