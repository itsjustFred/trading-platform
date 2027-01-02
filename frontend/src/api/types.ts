export type StrategyParameterValue = number | string | boolean | null;

/**
 * Free-form tag bag a strategy file declares. The keys the UI reads are typed;
 * anything else is allowed but must be narrowed before use.
 */
export interface StrategyTags {
  type?: string[];
  source?: string;
  asset_class?: string[];
  complexity?: string;
  link?: string;
  [key: string]: unknown;
}

export interface StrategyMeta {
  slug: string;
  name: string;
  version: string;
  file: string;
  created_at: string;
  source_url: string;
  notes: string;
  tags: StrategyTags;
  type: string[];
  source: string;
  asset_class: string[];
  complexity: string;
  engine: string;
  parameters: Record<string, StrategyParameterValue>;
  backtest_count: number;
  best_sharpe: number | null;
  equity_preview?: number[];
}

export interface StrategyDetail extends StrategyMeta {
  link: string;
  documentation_markdown: string;
  backtests: BacktestSummary[];
  portfolios: PortfolioRef[];
}

export interface RunBacktestRequest {
  strategy: string;
  engine: string;
  symbols: string[];
  timeframe: string;
  start: string;
  end: string;
  capital: number;
  risk_per_trade_pct?: number;
  max_position_pct?: number;
  max_leverage?: number;
  modeling_resolution?: string;
  parameters?: Record<string, number | string | boolean>;
  /** Explicit cost declarations (#635), shaped like the job spec's cost
   * fields. Omit for today's behaviour; declaring the same cost in
   * `parameters` too is refused with a 422. */
  fees?: "zero" | { rate?: number; flat_per_trade?: number };
  slippage?: "none" | "zero" | "spread" | "bps" | "auto";
  slippage_bps?: number;
  slippage_default_bps?: number;
  /** Backtest rule set (#431), e.g. `{"broker_volume": {"mode": "refuse"}}`
   * or `{"loss_breaker": {}}`. Omit (or `{}`) for a rule-free run; an unknown
   * rule or field is refused with a 422. */
  rules?: Record<string, unknown>;
  /** Equity points saved; omit for one per UTC day. */
  equity_resolution?: "daily" | "full";
  /** Save indicator series; omit to drop them. */
  keep_indicators?: boolean;
}

export interface RunBacktestResponse {
  task_id?: string;
  job_id: string;
  status: string;
}

export interface RunBacktestStatusResponse {
  status: string;
  result: unknown;
  error: unknown;
}

export interface BacktestSummary {
  id: string;
  title: string;
  notes: string;
  strategy_slug: string;
  engine: string;
  symbols: string[];
  timeframes: string[];
  backtest_start: string;
  backtest_end: string;
  trade_count: number;
  total_pnl: number;
  win_rate: number;
  created_at: string;
  /** Id of the run in `/api/backtests/all`; null when that list lacks it. `id` is the artifact name. */
  run_id?: string | null;
  sharpe_ratio?: number | null;
  psr?: number | null;
  p_value?: number | null;
  total_return?: number | null;
  max_drawdown?: number | null;
}

export interface BacktestMeta {
  id: string;
  created_at: string;
  engine: string;
  strategies: string[];
  backtest_start: string;
  backtest_end: string;
  duration_days: number;
  total_bars: number;
  initial_capital: number;
  currency: string;
  data: {
    timeframes: string[];
    symbols: string[];
    universe: string;
    source: string;
  };
  parameters: Record<string, StrategyParameterValue>;
  tags: string[];
  notes: string;
}

export interface Trade {
  nr: number;
  symbol: string;
  direction: string;
  entry_time: number;
  entry_time_iso?: string;
  entry_price: number;
  exit_time: number;
  exit_time_iso?: string;
  exit_price: number;
  quantity: number;
  position_size?: number | null;
  risk_amount?: number | null;
  risk_percent?: number | null;
  exit_reason?: string | null;
  pnl: number;
  gross_pnl?: number | null;
  net_pnl?: number | null;
  fees?: number | null;
  pnl_pct: number;
  duration: string;
  bars_held?: number;
  holding_bars?: number;
  r_multiple?: number | null;
  exits?: TradeExitView[];
  meta?: TradeMeta;
}

export interface TradeExitView {
  time: number;
  time_iso?: string;
  price: number;
  quantity: number;
  pnl?: number;
  reason?: string;
}

export interface TradeRiskMath {
  sizing_mode?: string;
  equity_at_entry?: number | null;
  risk_target_usd?: number | null;
  entry_price?: number | null;
  sl_price?: number | null;
  stop_distance?: number | null;
  position_size?: number | null;
  required_notional?: number | null;
  final_notional?: number | null;
  max_position_notional?: number | null;
  max_leverage_notional?: number | null;
  max_position_pct?: number | null;
  max_leverage?: number | null;
  capped_by_max_position?: boolean;
  capped_by_max_leverage?: boolean;
  [key: string]: unknown;
}

export interface TradeMeta {
  risk_math?: TradeRiskMath;
  [key: string]: unknown;
}

export interface MissingOHLCVDetail {
  code: "MISSING_OHLCV";
  message: string;
  symbol: string;
  timeframe: string;
  category?: string;
  suggested_source: string;
  alternative_sources?: string[];
  download_request?: {
    source: string;
    symbols: string;
    timeframes: string;
    start?: string;
    end?: string;
  };
}

export interface DataCheckResponse {
  available: boolean;
  missing_range: {
    start: string;
    end: string;
  } | null;
}

export interface IndicatorPoint {
  time: number;
  value: number | null;
  /** 1 (up) / -1 (down), only on a line that switches sides (Supertrend). */
  direction?: 1 | -1;
}

export interface IndicatorStyle {
  color?: string;
  lineStyle?: number;
  width?: number;
  pane?: string;
  /** Symbol a recorded series was computed on. */
  symbol?: string;
}

export interface IndicatorSeriesView {
  name: string;
  type: string;
  data: IndicatorPoint[];
  style?: IndicatorStyle;
  color?: string;
  lineStyle?: number;
  pane?: string;
  /** True when the viewer derived the series from the strategy source, not recorded by the run. */
  auto_detected?: boolean;
}

export interface BacktestInfo {
  id: string;
  title: string;
  notes: string;
  strategy: string;
  strategy_slug: string;
  strategy_display_name: string;
  strategy_file: string;
  engine: string;
  symbols: string[];
  timeframe: {
    start: string;
    end: string;
  };
  data_timeframe: string;
  timeframes: string[];
  initial_capital: number;
  created_at: string;
  trade_count: number;
  parameters: Record<string, StrategyParameterValue>;
  /** Risk settings recorded by the run (used to prefill `?from=<backtest_id>`). */
  risk_config?: {
    risk_per_trade_pct?: number | null;
    max_position_exposure_pct?: number | null;
    max_leverage?: number | null;
    modeling_resolution?: string | null;
  };
  /**
   * The run's rule set as configured (`meta.data.rules_config`, or rebuilt from a
   * legacy run's resolved `meta.data.rules`); `{}` = no rules.
   */
  rules?: Record<string, unknown>;
  /** True when the run had rules that could not be rebuilt for a re-run. */
  rules_unrecoverable?: boolean;
  /** True when `rules` was rebuilt from a legacy run's resolved values (approximate). */
  rules_rebuilt?: boolean;
  /**
   * Set when the saved equity curve holds one point per day; the metrics were
   * computed from every bar. Absent or null: the curve is as the run made it.
   */
  equity_storage?: { resolution: "daily"; original_points?: number } | null;
  /** Resolved slippage models per symbol (`meta.data.slippage`). */
  slippage?: Record<string, unknown>;
  has_equity_curve: boolean;
  has_indicators: boolean;
}

export interface OptimizationParameterRange {
  type: "int" | "float" | "categorical";
  min?: number;
  max?: number;
  step?: number;
  choices?: Array<number | string | boolean>;
}

/**
 * Every objective spelling `runner/optimizer.py::TARGET_METRIC_ALIASES` accepts.
 * `p_value` is the only minimise-direction metric.
 */
export type OptimizationTargetMetric =
  | "sharpe"
  | "sharpe_ratio"
  | "sortino"
  | "sortino_ratio"
  | "calmar"
  | "calmar_ratio"
  | "net_profit"
  | "total_pnl"
  | "cagr"
  | "win_rate"
  | "profit_factor"
  | "psr"
  | "p_value"
  | "total_return";

/** Optional tuning knobs of `OptimizationConfig`; omitted keys use the backend default. */
export interface OptimizationTuningFields {
  risk_adjust_objective?: boolean;
  min_trades_for_full_credit?: number;
  drawdown_penalty_weight?: number;
  embargo_days?: number;
  embargo_pct?: number;
  walk_forward_splits?: number;
  test_top_fraction?: number;
  max_train_validation_degradation?: number;
  min_deflated_sharpe?: number;
  min_oos_daily_observations?: number;
  /** Backtests at the same time; the backend lowers it to what the machine has room for. */
  max_workers?: number;
}

export interface OptimizationRunRequest extends OptimizationTuningFields {
  base_backtest_id: string;
  target_metric: OptimizationTargetMetric;
  n_trials: number;
  /** Fractions in [0, 1]; the three split fields sum to 1. */
  train_split_pct: number;
  validation_split_pct?: number;
  test_split_pct?: number;
  parameter_ranges: Record<string, OptimizationParameterRange>;
  optimization_mode?:
    | "parameter"
    | "risk_parity_universe"
    | "risk_parity_covariance";
  symbol_universes?: string[][];
}

export interface OptimizationRunResponse {
  task_id?: string;
  job_id: string;
  status: string;
}

export interface OptimizationPeriod {
  start: string;
  end: string;
}

// Three-way split types (issue #164)
export interface ThreeWaySplitSegments {
  train: OptimizationPeriod;
  validation: OptimizationPeriod;
  test: OptimizationPeriod;
  embargo_train_val: OptimizationPeriod;
  embargo_val_test: OptimizationPeriod;
}

export interface ThreeWayWinnerMetrics {
  trial_number: number;
  train_metrics: OptimizationStatMap;
  validation_metrics: OptimizationStatMap;
  test_metrics: OptimizationStatMap;
}

export interface ThreeWaySelection {
  winner_trial_number: number;
  score_source: string;
  target_metric: string;
  study_direction: string;
  top_fraction: number;
  top_set_size: number;
  n_selectable_trials: number;
  n_unselectable_trials: number;
  tie_break: string;
  ranked_top_set: Array<{
    rank: number;
    trial_number: number;
    validation_score: number;
    validation_metric_value: number;
    params: Record<string, StrategyParameterValue>;
    is_winner: boolean;
  }>;
}

export interface ThreeWayTestDistribution {
  count: number;
  share_profitable: number;
  median_target_metric: number;
  target_metric: string;
  spearman_validation_to_test: number;
  /** One row per trial in the validation top set, ranked by test (`runner/optimizer.py`). */
  ranked_by_test: Array<{
    number: number;
    validation_rank: number;
    test_rank: number;
    test_metric_value: number | null;
  }>;
  note: string;
}

export interface ThreeWayOverfittingCheck {
  value: number | null;
  threshold: number;
  passed: boolean;
  computable: boolean;
}

export interface ThreeWayOverfitting {
  passed: boolean;
  checks: {
    degradation: ThreeWayOverfittingCheck;
    deflated_sharpe: ThreeWayOverfittingCheck;
  };
  thresholds: {
    max_train_validation_degradation: number;
    min_deflated_sharpe: number;
  };
  reasons: string[];
  degradation: number | null;
  deflated_sharpe: number | null;
  metric: string;
  train_metric_value: number;
  validation_metric_value: number;
  n_selectable_trials: number;
  var_sharpe_per_obs: number;
  note: string;
}

export interface ThreeWayPayload {
  segments: ThreeWaySplitSegments;
  winner: ThreeWayWinnerMetrics;
  selection: ThreeWaySelection;
  test_distribution: ThreeWayTestDistribution;
  overfitting: ThreeWayOverfitting;
}

export interface OptimizationTrial {
  number: number;
  state: string;
  value: number | null;
  params: Record<string, StrategyParameterValue>;
  effective_parameters: Record<string, StrategyParameterValue>;
  symbols?: string[];
  trade_count: number;
  penalty_applied: boolean;
  raw_metric_value?: number | null;
  train_stats: OptimizationStatMap;
}

export type OptimizationStatValue = number | string | boolean | null;
export type OptimizationStatMap = Record<string, OptimizationStatValue>;
export type OptimizationOosStatus =
  | "available"
  | "insufficient_oos_bars"
  | "insufficient_overlap"
  | "no_oos_requested"
  | "unavailable";

export interface OptimizationOosComparison {
  metric_key: string;
  in_sample_value: number | null;
  compatible: boolean;
}

export interface OptimizationSummary {
  id: string;
  filename: string;
  created_at: string;
  base_backtest_id: string;
  target_metric: string;
  n_trials: number;
  train_split_pct: number;
  best_value: number | null;
  best_metric_key?: string | null;
  best_raw_value?: number | null;
  best_value_is_risk_adjusted?: boolean;
  oos_comparison?: OptimizationOosComparison | null;
  best_params: Record<string, StrategyParameterValue>;
  effective_best_parameters: Record<string, StrategyParameterValue>;
  symbols?: string[];
  best_symbols?: string[];
  optimization_mode?: string;
  symbol_universes?: string[][];
  train_period: OptimizationPeriod;
  test_period: OptimizationPeriod;
  train_stats: OptimizationStatMap;
  test_stats: OptimizationStatMap;
  oos_status?: OptimizationOosStatus | null;
  // Three-way split keys (issue #164)
  validation_split_pct?: number;
  test_split_pct?: number;
  validation_period?: OptimizationPeriod;
  validation_stats?: OptimizationStatMap;
  final_test_period?: OptimizationPeriod;
  final_test_stats?: OptimizationStatMap;
  three_way?: ThreeWayPayload;
}

export interface OptimizationDetail {
  id: string;
  file: string;
  created_at: string;
  engine: string;
  base_backtest_id: string;
  strategy: {
    identifier: string;
    slug: string;
    path: string;
  };
  symbols: string[];
  best_symbols?: string[];
  timeframe: string;
  target_metric: string;
  n_trials: number;
  train_split_pct: number;
  optimization_mode?: string;
  parameter_ranges: Record<string, OptimizationParameterRange>;
  symbol_universes?: string[][];
  base_parameters: Record<string, StrategyParameterValue>;
  best_params: Record<string, StrategyParameterValue>;
  effective_best_parameters: Record<string, StrategyParameterValue>;
  best_value: number | null;
  best_metric_key?: string | null;
  best_raw_value?: number | null;
  best_value_is_risk_adjusted?: boolean;
  oos_comparison?: OptimizationOosComparison | null;
  train_period: OptimizationPeriod;
  test_period: OptimizationPeriod;
  train_stats: OptimizationStatMap;
  test_stats: OptimizationStatMap;
  oos_status?: OptimizationOosStatus | null;
  top_trials: OptimizationTrial[];
  // Three-way split keys (issue #164)
  validation_split_pct?: number;
  test_split_pct?: number;
  validation_period?: OptimizationPeriod;
  validation_stats?: OptimizationStatMap;
  final_test_period?: OptimizationPeriod;
  final_test_stats?: OptimizationStatMap;
  three_way?: ThreeWayPayload;
  /** Out-of-sample stats that too few days make unreliable (#695). Absent on older results. */
  oos_short_sample_metrics?: string[];
}

export interface RejectedSignalEntry {
  time?: string;
  symbol?: string;
  reason?: string;
}

export interface RejectedSignalsStat {
  count: number;
  entries?: RejectedSignalEntry[];
}

export interface BacktestStats {
  // null when the producer could not measure the figure (named in the stats'
  // undefined_metrics); the card renders an em dash instead of a measured 0.
  net_profit: number | null;
  net_profit_pct: number | null;
  // null when the return series was too short to compute the metric; the card
  // renders an em dash instead of grading it.
  cagr: number | null;
  sharpe: number | null;
  sortino: number | null;
  max_drawdown_pct: number | null;
  max_drawdown_duration: string;
  // null when no trades exist or the producer recorded it unmeasured; the
  // card renders an em dash, never a coerced 0%.
  win_rate: number | null;
  // null when the run has trades but no losers (or the producer recorded it
  // unmeasured); the card renders an em dash, never a red "0.00".
  profit_factor: number | null;
  total_trades: number;
  avg_trade_pnl: number | null;
  total_return: number | null;
  avg_win: number;
  avg_loss: number;
  // null on a no-trade run: there is no measured extreme or expectancy (G22).
  best_trade: number | null;
  worst_trade: number | null;
  avg_bars_held: number;
  calmar: number | null;
  expectancy: number | null;
  psr?: number | null;
  p_value?: number | null;
  // #132: equity reached zero; return ratios above are null by definition.
  ruined?: boolean;
  ruin_time?: string | null;
  /** Why each unmeasured figure is missing, keyed by payload field name. */
  missing_reasons?: Record<string, string>;
  /** #801: entries skipped because their sizing stop equalled the entry price. */
  rejected_signals?: RejectedSignalsStat | null;
  [key: string]: unknown;
}

export interface CapmScatterPoint {
  x: number;
  y: number;
}

export interface CapmRegressionLine {
  slope: number;
  intercept: number;
}

export interface BacktestCapmResponse {
  alpha: number | null;
  beta: number | null;
  r_squared: number | null;
  p_value: number | null;
  scatter_data: CapmScatterPoint[];
  regression_line: CapmRegressionLine | null;
  benchmark_symbol: string;
}

export interface EquityPoint {
  time: number;
  equity: number;
}

export interface BenchmarkResponse {
  symbol: string;
  timeframe: string;
  equity: Record<string, number>[];
}

export interface LiveAccount {
  id: string;
  name: string;
  broker: "alpaca" | "ctrader";
  balance: number;
  is_demo: boolean;
  broker_login?: string;
  login?: string;
  ctid?: string;
}

export type LiveDeploymentStatus = "ACTIVE" | "PAUSED" | "STOPPED";
export type LiveSignalSource = "internal" | "discord";
export type ServiceType = "discord_bot" | "scheduled_job" | "trading_daemon";
export type ServiceStatus = "running" | "paused" | "failed" | "stopped";
export type VerificationEvidenceStatus =
  | "success"
  | "failed"
  | "partial"
  | "skipped";

export interface Service {
  id: string;
  name: string;
  type: ServiceType;
  status: ServiceStatus;
  config: Record<string, unknown>;
  last_activity?: string | null;
  /**
   * When anyone last *tried* this service, which is a different question from
   * `last_activity`. A service that has failed keeps re-reading as failed long
   * after its listener is gone, so "when did it last do anything?" cannot answer
   * "is it still trying?". Mirrors `shared.models.Service`.
   */
  last_attempt_at?: string | null;
  /** Seconds since `last_activity`; null when unknown. */
  last_activity_age_seconds?: number | null;
  /** Seconds since `last_attempt_at`; null when unknown. */
  last_attempt_age_seconds?: number | null;
  /** True when `last_activity` is missing or older than the registry's 120s stale threshold. */
  is_stale?: boolean;
  /** discord_bot rows are retired: Discord signal ingestion was removed. */
  retired?: boolean;
  created_at: string;
}

export interface VerificationEvidenceRecord {
  id: string;
  run_id: string;
  component: string;
  flow_name: string;
  category: string;
  status: VerificationEvidenceStatus;
  started_at: string;
  finished_at: string;
  duration_seconds?: number | null;
  git_sha: string;
  environment: string;
  mode: string;
  metadata: Record<string, unknown>;
  error_summary?: string | null;
  evidence_ref?: string | null;
  manual_validation_required: boolean;
  source: string;
  created_at: string;
  updated_at: string;
}

export interface VerificationEvidenceSummary {
  component: string;
  flow_name: string;
  category: string;
  run_count: number;
  success_count: number;
  failed_count: number;
  partial_count: number;
  skipped_count: number;
  last_status: VerificationEvidenceStatus;
  last_run_at: string;
  last_success_at: string;
  last_error: string;
  latest_git_sha: string;
  latest_environment: string;
  latest_mode: string;
  manual_validation_required: boolean;
}

export interface VerificationEvidenceCreateRequest {
  component: string;
  flow_name: string;
  category: string;
  status: VerificationEvidenceStatus;
  started_at?: string;
  finished_at?: string;
  duration_seconds?: number;
  git_sha?: string;
  environment?: string;
  mode?: string;
  metadata?: Record<string, unknown>;
  error_summary?: string;
  evidence_ref?: string;
  manual_validation_required?: boolean;
  source?: string;
  run_id?: string;
}

export interface SignalProcessorOption {
  id: string;
  label: string;
  description: string;
}

export interface LiveDeploymentConfig {
  id: string;
  strategy_name: string;
  account_id: string;
  symbols: string[];
  timeframe: string;
  status: LiveDeploymentStatus;
  /**
   * When the daemon last completed a *complete* cancel-and-flatten sweep for a
   * STOPPED deployment. `null` while STOPPED means the stop is still only a
   * request: exposure may be open at the broker.
   */
  stopped_enforced_at?: string | null;
  /**
   * `status === "STOPPED"` with no enforcement stamp. The status alone is not a
   * fact about exposure, so the UI must not present this deployment as stopped.
   */
  exposure_may_be_open?: boolean;
  /** Broker reconciliation is refusing new entries while exits continue. */
  entries_halted?: boolean;
  entries_halted_at?: string | null;
  entries_halted_by?: string | null;
  /**
   * Unresolved broker order id conflicts for this deployment (#126). `null` when
   * the response did not read the conflict ledger, `[]` when it read none.
   */
  broker_order_conflicts?: Record<string, unknown>[] | null;
  broker_order_conflicts_truncated?: boolean;
  /** Not ACTIVE and carrying a broker order id conflict: the pause is not the operator's. */
  halted_for_broker_order_conflict?: boolean;
  signal_source_type?: LiveSignalSource;
  signal_source_id?: string | null;
  symbol_filter?: string[];
  signal_source: LiveSignalSource;
  signal_config: Record<string, unknown>;
  settings: Record<string, unknown>;
}

export interface LiveDeploymentStatusUpdateResponse extends LiveDeploymentConfig {
  /**
   * Only present on a status change that is not ACTIVE. `DRAINED` means every
   * submission lease held when the status changed was released before its TTL.
   * `IN_FLIGHT` means a dispatcher still held one, `INDETERMINATE` means a lease
   * expired without being released so whether the order reached the broker is
   * unknown. A non-`DRAINED` outcome is still a *successful* status change - the
   * pause is in effect and blocks further orders - and must never be shown to
   * the operator as a failed pause.
   */
  submission_drain_outcome?: "DRAINED" | "IN_FLIGHT" | "INDETERMINATE";
  submission_drain_complete?: boolean;
  in_flight_submissions?: number;
  expired_unreleased_submissions?: number;
  status_change_applied?: boolean;
  warning?: string;
}

/**
 * The answer to a DELETE.
 *
 * Deleting an ACTIVE deployment drains its submission leases first, and the drain
 * can end without a clean verdict. The row is gone either way, so the only way the
 * operator can learn that an order may still reach the broker is this payload -
 * dropping it and reporting a bare "deleted" hides exactly the case that matters.
 */
export interface LiveDeploymentDeleteResponse {
  status: string;
  id: string;
  submission_drain_outcome?: "DRAINED" | "IN_FLIGHT" | "INDETERMINATE";
  submission_drain_complete?: boolean;
  in_flight_submissions?: number;
  expired_unreleased_submissions?: number;
  warning?: string;
}

/**
 * The kill-switch modes, least restrictive first - the same ranking
 * `live_runner.kill_switch.KillSwitchMode` declares and the database stores.
 * `entries` refuses new entries only; `orders` also cancels working orders;
 * `flatten` also closes positions and sweeps the protections it orphaned.
 */
export type LiveKillSwitchMode = "entries" | "orders" | "flatten";

export interface LiveKillSwitchHalt {
  scope: string;
  mode: string;
}

export interface LiveKillSwitchHaltDetail {
  scope: string;
  mode: string;
  halted_at?: string | null;
  halted_by: string;
  reason: string;
  history_available: boolean;
}

/**
 * `GET /api/live/kill-switch` as the daemon enforces it. `readable: false` is
 * the fail-closed case - the state could not be read, so entries are refused
 * anyway - and must never be rendered like "nothing is halted".
 */
export interface LiveKillSwitchState {
  readable: boolean;
  unreadable_reason?: string | null;
  global_scope: string;
  modes: string[];
  halts: LiveKillSwitchHalt[];
  halted_accounts: string[];
  global_halted: boolean;
  halt_details: LiveKillSwitchHaltDetail[];
}

export interface LiveKillSwitchHaltResponse {
  halted: boolean;
  scope: string;
  mode: string;
  halted_at?: string | null;
  halted_by?: string;
  reason?: string;
  /** The combined state after the write, read back by the server. */
  state: LiveKillSwitchState;
}

export interface LiveKillSwitchResumeResponse {
  halted: boolean;
  lifted: boolean;
  scope: string;
  state: LiveKillSwitchState;
}

export interface LiveDeploymentCreateRequest {
  strategy_name?: string;
  account_id: string;
  symbols: string[];
  timeframe: string;
  signal_source_type?: LiveSignalSource;
  signal_source_id?: string;
  symbol_filter?: string[];
  signal_source?: LiveSignalSource;
  signal_config?: Record<string, unknown>;
  settings?: Record<string, unknown>;
}

export interface LiveBalanceRecord {
  id: string;
  account_id: string;
  timestamp: string;
  time: number;
  balance: number;
  equity: number;
}

export interface LiveEquitySeriesPoint {
  time: number;
  equity: number;
  balance?: number;
  value?: number;
}

export interface LiveAccountStats {
  account_id: string;
  /** The four win/loss fields are null, like `total_pnl`, when `pnl_complete` is false. */
  total_trades: number | null;
  winning_trades: number | null;
  losing_trades: number | null;
  win_rate: number | null;
  /** null when a fill's price is unknown: realized PnL is then incomplete, not smaller. */
  total_pnl: number | null;
  pnl_complete?: boolean;
  price_unknown_count?: number;
  /**
   * #784: false when a closing fill has no stored pip_value on a broker whose
   * qty unit is not account currency per 1.0 price move (cTrader). The money
   * figures are then unknown, not wrong; win/loss counts still report.
   */
  pip_value_complete?: boolean;
  pip_value_missing_count?: number;
  total_commission?: number | null;
  commission_unknown_count?: number;
  commission_corrupt_count?: number;
  net_pnl?: number | null;
  net_pnl_complete?: boolean;
  /** Why each null stat is missing, keyed by payload field name (G22). */
  missing_reasons?: Record<string, string>;
  /** null when no balance snapshots exist yet — never a measured 0 (G22). */
  current_balance: number | null;
  current_equity: number | null;
  max_drawdown: number | null;
  max_drawdown_pct: number | null;
}

/** Realized figures and last signal of one deployment; null is unknown, never 0. */
export interface LiveDeploymentStats {
  deployment_id: string;
  total_trades: number | null;
  winning_trades: number | null;
  losing_trades: number | null;
  /** Percent points. */
  win_rate: number | null;
  /** Gross, like the account's `total_pnl`: fees are not attributed. */
  total_pnl: number | null;
  /** Newest signal of the strategy, refused ones included; null when there is none. */
  last_signal_at: string | null;
  last_signal_refused: boolean | null;
  /** Why each null field is missing, keyed by payload field name. */
  missing_reasons: Record<string, string>;
}

export interface LiveDeploymentStatsResponse {
  account_id: string;
  deployments: LiveDeploymentStats[];
  /** Closes in the account's figures that belong to no listed deployment. */
  unattributed: {
    shared_position_closes: number;
    unlisted_deployment_closes: number;
  };
}

export interface LiveTradeSlippage {
  signal_id: string;
  execution_id: string;
  deployment_id: string;
  account_id: string;
  symbol: string;
  action: string;
  /** null: the signal price was not stated or is not usable (G22). */
  theoretical_price: number | null;
  /** null: the fill's price is unknown (not stated, or not derivable); never a fill at 0. */
  actual_price: number | null;
  /** observed | derived | sent_bad | absent | derived_unavailable; null for legacy rows. */
  actual_price_observed?: string | null;
  slippage: number | null;
  slippage_bps: number | null;
  /** #134 slippage decomposition; each is null when its inputs are missing. */
  signal_delay_bps?: number | null;
  execution_slippage_bps?: number | null;
  spread_bps?: number | null;
  /** true: the signal carried no usable quote snapshot - metrics are null, not zero. */
  quote_snapshot_missing?: boolean;
  quote_bid?: number | null;
  quote_ask?: number | null;
  quote_price?: number | null;
  quote_time?: string | null;
  quote_source?: string | null;
  order_type?: string | null;
  requested_qty?: number | null;
  producer_at?: string | null;
  message_received_at?: string | null;
  order_submitted_at?: string | null;
  broker_ack_at?: string | null;
  /** null: the filled size was not stated or is not usable (G22). */
  filled_qty: number | null;
  /**
   * #784: account-currency value of one filled_qty unit per 1.0 price move.
   * null on rows written before the column existed or when the best-effort
   * lookup failed; on a pip-value-required account that makes money unknown.
   */
  pip_value?: number | null;
  /** null: the fee is not known yet (Alpaca posts crypto fees end of day); not a zero fee. */
  commission: number | null;
  /**
   * #799: realized PnL of the round trip this fill closed, computed once on
   * the server (broker-side closes included). null on an opening fill or when
   * the figure is unknown (see `realized_pnl_missing_reason`); 0 only for a
   * measured breakeven close.
   */
  realized_pnl?: number | null;
  /** Why `realized_pnl` is unknown: missing fill price, missing pip value,
   *  or a fill the ledger cannot match to the position it moved. */
  realized_pnl_missing_reason?: "price" | "pip_value" | "position" | null;
  /** Sign of the closed round trip; kept when only the money scale is unknown. */
  realized_outcome?: "win" | "loss" | "breakeven" | null;
  position_size?: number | null;
  risk_amount?: number | null;
  risk_percent?: number | null;
  exit_reason?: string | null;
  signal_timestamp: string;
  signal_time: number;
  execution_timestamp: string;
  execution_time: number;
  broker_order_id: string;
  signal_metadata: Record<string, unknown>;
}

export interface LiveBalancesResponse {
  account_id: string;
  series: LiveBalanceRecord[];
}

/** Balance snapshots as columns, oldest first. */
export interface LiveBalanceCurveResponse {
  account_id: string;
  /** False: the whole history. True: only the snapshots after the cursor that was sent. */
  continues: boolean;
  cursor: string | null;
  /** Unix seconds. */
  time: number[];
  balance: Array<number | null>;
  equity: Array<number | null>;
}

export interface LiveTradesResponse {
  account_id: string;
  deployment_ids: string[];
  trades: LiveTradeSlippage[];
  /**
   * #784: true when the account's broker qty unit is not account currency per
   * 1.0 price move (cTrader) or the broker is unknown, so a fill without
   * `pip_value` has unknown money. Only an explicit false skips it.
   */
  pip_value_required?: boolean;
}

export interface LiveDashboardAccount extends LiveAccount {
  /** null when no usable balance snapshot exists — unknown, not $0 (G22). */
  current_equity: number | null;
  current_balance: number | null;
  /** `null` when a fill price was unusable: the figure is unknown, not zero. */
  total_trades: number | null;
  total_pnl: number | null;
}

export interface LiveDashboardStrategy extends LiveDeploymentConfig {
  /** null when the account's equity (or the fleet total) is unknown (G22). */
  capital_allocation: number | null;
  account_equity: number | null;
}

export interface LiveDashboardResponse {
  generated_at: string;
  accounts: LiveDashboardAccount[];
  active_strategies: LiveDashboardStrategy[];
  capital: {
    /** null when any account's equity is unknown — the sum would understate (G22). */
    total_equity: number | null;
    active_account_count: number;
    active_strategy_count: number;
  };
  recent_fills: LiveTradeSlippage[];
}

export interface LiveQuoteBar {
  symbol: string;
  timestamp: string;
  time: number;
  open: number;
  high: number;
  low: number;
  close: number;
  volume: number;
}

export type LiveQuote = LiveQuoteBar;

export interface LiveQuoteResponse {
  symbol: string;
  latest: LiveQuoteBar | null;
  bars: LiveQuoteBar[];
  /** `stored`: no live bars, the server fell back to its OHLCV files. */
  source: "live_stream" | "stored";
  timeframe: string;
  /** Open time of the newest bar, ISO. */
  last_bar_at: string;
  /** The newest bar is old for its timeframe; also true while the market is closed. */
  stale: boolean;
}

export interface LivePosition {
  symbol: string;
  /** null: the broker did not state a usable size/price (G22). */
  qty: number | null;
  entry_price: number | null;
  current_price: number | null;
  /** null: the broker did not state an unrealized P&L, or it was non-finite; not a measured zero. */
  unrealized_pnl: number | null;
}

export interface LivePositionsResponse {
  account_id: string;
  positions: LivePosition[];
}

export type LiveSignalStatus =
  | "Pending"
  | "Waiting"
  | "Executed"
  | "Filled"
  | "Failed";

export interface LiveSignalLog {
  signal_id: string;
  deployment_id: string;
  symbol: string;
  action: string;
  status: LiveSignalStatus;
  source: string;
  signal_timestamp: string;
  signal_time: number;
  execution_timestamp: string;
  execution_time: number;
  theoretical_price: number;
  actual_price: number | null;
  filled_qty: number | null;
  commission: number | null;
  broker_order_id: string | null;
  signal_metadata: Record<string, unknown>;
  raw_message: string | null;
  waiting_for_candle_close: boolean;
  waiting_countdown_seconds: number | null;
}

export interface LiveSignalLogResponse {
  account_id: string;
  deployment_ids: string[];
  signals: LiveSignalLog[];
}

/**
 * One refused attempt to submit a signal. It placed no order, so it is never a
 * `LiveSignalLog`; an earlier delivery of the same signal may still have one.
 */
export interface LiveSignalRejection {
  id: string;
  signal_id: string;
  deployment_id: string;
  account_id: string | null;
  symbol: string;
  action: string;
  /** Where it was refused: `prepare`, `prepare_exit`, `submit` or `submit_exit`. */
  stage: string;
  /** Rule name of the entry deviation gate; null when something else refused. */
  rule: string | null;
  reason: string;
  timestamp: string;
  time: number;
}

export interface LiveSignalRejectionsResponse {
  rejections: LiveSignalRejection[];
}

export interface BacktestListItem {
  id: string;
  title?: string;
  notes?: string;
  strategy: string;
  strategy_slug?: string;
  strategy_display_name?: string;
  strategy_file?: string;
  engine: string;
  symbols: string[];
  timeframes: string[];
  trade_count: number;
  start: string;
  end: string;
  created_at?: string;
  sharpe?: number | null;
  sharpe_ratio?: number | null;
  cagr?: number | null;
  max_drawdown_pct?: number | null;
  net_profit?: number | null;
  net_profit_pct?: number | null;
  psr?: number | null;
  p_value?: number | null;
  win_rate?: number | null;
  /** #132: the run's equity hit zero, so its return metrics are undefined. */
  ruined?: boolean;
  equity_mini?: number[];
}

export interface BacktestMetadataItem {
  id: string;
  strategy_name: string;
  strategy_slug?: string;
  symbols: string[];
  timeframe: string;
  total_return: number | null;
  sharpe_ratio: number | null;
  psr: number | null;
  p_value: number | null;
  cagr: number | null;
  max_drawdown: number | null;
  trade_count: number;
  win_rate: number | null;
  /** #132: the run's equity hit zero, so its return metrics are undefined. */
  ruined?: boolean;
  start_date: string;
  end_date: string;
  created_at: string;
  tags?: string[];
  equity_preview?: number[];
}

export type BacktestsSortField =
  | "created_at"
  | "strategy_name"
  | "symbol"
  | "timeframe"
  | "trade_count"
  | "total_return"
  | "sharpe_ratio"
  | "cagr"
  | "psr"
  | "p_value"
  | "max_drawdown"
  | "win_rate";

export interface BacktestsQueryParams {
  page?: number;
  per_page?: number;
  sort?: BacktestsSortField;
  order?: "asc" | "desc";
  name?: string;
  strategy?: string;
  symbol?: string;
  timeframe?: string;
  search?: string;
  total_return_min?: number;
  total_return_max?: number;
  sharpe_min?: number;
  sharpe_max?: number;
  psr_min?: number;
  psr_max?: number;
  p_value_min?: number;
  p_value_max?: number;
  cagr_min?: number;
  cagr_max?: number;
  win_rate_min?: number;
  win_rate_max?: number;
  drawdown_min?: number;
  drawdown_max?: number;
  max_drawdown_min?: number;
  max_drawdown_max?: number;
}

export interface BacktestsListResponse {
  items: BacktestListItem[];
  page: number;
  per_page: number;
  total: number;
  pages: number;
  sort: string;
  order: string;
}

export interface BacktestMatrixStrategyOverview {
  strategy: string;
  strategy_name?: string;
  ok_cells: number;
  failed_cells: number;
  skipped_existing_cells: number;
  total_trades: number;
  total_pnl: number;
  avg_sharpe?: number | null;
  best_sharpe?: number | null;
  best_net_profit_pct?: number | null;
  best_symbol?: string | null;
  best_timeframe?: string | null;
  best_run_id?: string | null;
}

/** Whether a result was computed under the accounting the viewer runs now (#887). */
export interface AccountingVersionInfo {
  /** "unknown": no readable version, or one newer than the viewer knows. */
  status: "current" | "older" | "unknown";
  version: number | null;
  current_version: number;
}

export interface BacktestMatrixRun {
  strategy: string;
  strategy_name?: string;
  symbol: string;
  timeframe: string;
  run_id?: string;
  status: string;
  total_trades?: number;
  total_pnl?: number;
  net_profit_pct?: number;
  sharpe?: number | null;
  cagr?: number | null;
  max_drawdown_pct?: number | null;
  win_rate?: number | null;
  daily_return_count?: number;
  output?: string;
  error?: string;
  /** null: the cell has no result. */
  accounting: AccountingVersionInfo | null;
}

export interface BacktestMatrixSummary {
  started_at?: string;
  completed_at?: string;
  strategies: string[];
  strategy_names?: string[];
  symbols: string[];
  timeframes: string[];
  start: string;
  end: string;
  engine: string;
  capital: number;
  requested_cells: number;
  ok_cells: number;
  failed_cells: number;
  skipped_existing_cells: number;
  daily_equity_rows: number;
  matrix_csv?: string;
  daily_equity_csv?: string;
  strategy_overview?: BacktestMatrixStrategyOverview[];
  runs?: BacktestMatrixRun[];
}

export interface MatrixGridRow {
  strategy: string;
  status: string;
  symbol: string;
  timeframe: string;
  run_id: string;
  backtest_id?: string | null;
  backtest_url?: string | null;
  trades_url?: string | null;
  trade_data_available?: boolean | null;
  trades?: Trade[];
  trade_sample_count?: number;
  output?: string | null;
  started_at?: string | null;
  finished_at?: string | null;
  duration_minutes?: number | null;
  total_trades: number;
  /** Entries refused because their stop equalled the entry price (#801); null = unknown. */
  rejected_signals?: number | null;
  total_pnl?: number | null;
  net_profit_pct?: number | null;
  sharpe?: number | null;
  cagr?: number | null;
  max_drawdown_pct?: number | null;
  win_rate?: number | null;
  psr?: number | null;
  daily_return_count?: number | null;
  returncode?: number | null;
  matrix_csv?: string | null;
  /** null: the row has no result. */
  accounting: AccountingVersionInfo | null;
}

export interface MatrixGridBlockedStrategy {
  strategy: string;
  status: string;
  ok?: number | null;
  failed?: number | null;
  requested?: number | null;
  trades?: number | null;
  blocked_reason?: string | null;
  updated_at?: string | null;
}

export interface MatrixGridStrategySummary {
  strategy: string;
  status: string;
  ok: number;
  failed: number;
  skipped_existing: number;
  requested: number;
  trades: number;
  count: number;
  total_trades: number;
  total_pnl?: number | null;
  avg_sharpe?: number | null;
  best_sharpe?: number | null;
  best_sharpe_combo?: { symbol: string; timeframe: string } | null;
  avg_cagr?: number | null;
  best_cagr?: number | null;
  best_cagr_combo?: { symbol: string; timeframe: string } | null;
  avg_psr?: number | null;
  best_psr?: number | null;
  best_psr_combo?: { symbol: string; timeframe: string } | null;
  avg_max_drawdown_pct?: number | null;
  worst_max_drawdown_pct?: number | null;
  worst_drawdown_combo?: { symbol: string; timeframe: string } | null;
  avg_net_profit_pct?: number | null;
  best_net_profit_pct?: number | null;
  best_profit_combo?: { symbol: string; timeframe: string } | null;
  completed_at?: string | null;
  updated_at?: string | null;
  matrix_csv?: string | null;
}

export interface MatrixGridOverview {
  generated_at: string;
  source: string;
  api_source?: string;
  selected_strategy?: string | null;
  report_started_at?: string | null;
  report_updated_at?: string | null;
  counts: {
    strategies_done: number;
    strategies_blocked: number;
    rows: number;
    ok_rows: number;
    failed_rows: number;
    symbols: string[];
  };
  strategy_summaries: MatrixGridStrategySummary[];
  blocked_strategies: MatrixGridBlockedStrategy[];
  rows: MatrixGridRow[];
}

export interface MaintenanceDeleteItem {
  id: string;
  status: "deleted" | "not_found" | "failed" | "cleanup_pending" | "skipped";
  database: string;
  artifact: string;
  error?: string;
  journal_pending?: boolean;
  /** Set on `skipped` items of a two-phase bulk delete: why the confirmed id
   * was not deleted (e.g. `no_longer_empty`, `now_kept_entry`, `no_longer_duplicate`, `not_found`, `recheck_failed`). */
  reason?: string;
}

/** Display info of one backtest a two-phase bulk delete would remove. */
export interface BacktestBulkDeleteCandidate {
  id: string;
  display_name: string;
  strategy_name: string;
  symbols: string[];
  timeframe: string;
  trade_count: number;
  created_at: string;
}

/** Display info of one portfolio a two-phase bulk delete would remove. */
export interface PortfolioBulkDeleteCandidate {
  id: string;
  name: string;
  component_count: number;
  created_at: string;
}

/** Fields every deduplicate dry-run candidate carries on top of its display info. */
export interface DuplicateCandidateInfo {
  status: "candidate";
  fingerprint: string;
  kept_id: string;
  is_kept: boolean;
}

/** Request body of the two-phase bulk-delete endpoints. */
export type BulkDeleteDryRunRequest = { dry_run: true };
export type BulkDeleteConfirmRequest = { dry_run: false; ids: string[] };

export interface BacktestsBulkDeleteResponse {
  deleted: number;
  items: MaintenanceDeleteItem[];
}

export interface BacktestsRemoveEmptyDryRunResponse {
  dry_run: true;
  candidates: BacktestBulkDeleteCandidate[];
  candidate_ids: string[];
}

export interface BacktestsRemoveEmptyConfirmResponse {
  dry_run: false;
  deleted: number;
  skipped: number;
  failed: number;
  removed_ids: string[];
  items: MaintenanceDeleteItem[];
}

export type BacktestsRemoveEmptyResponse =
  | BacktestsRemoveEmptyDryRunResponse
  | BacktestsRemoveEmptyConfirmResponse;

export interface PortfoliosBulkDeleteResponse {
  deleted: number;
  items: MaintenanceDeleteItem[];
}

export interface BacktestDuplicateGroup {
  fingerprint: string;
  strategy_name: string;
  symbols: string[];
  timeframe: string;
  start_date: string;
  end_date: string;
  engine: string;
  backtests: Array<{
    id: string;
    created_at: string;
  }>;
}

export interface BacktestsDuplicatesResponse {
  groups: BacktestDuplicateGroup[];
  total_groups: number;
  total_backtests: number;
}

export interface BacktestsDeduplicateDryRunResponse {
  dry_run: true;
  deleted_ids: string[];
  kept_ids: string[];
  candidate_ids: string[];
  skipped_ids: string[];
  groups_affected: number;
  items: Array<BacktestBulkDeleteCandidate & DuplicateCandidateInfo>;
}

export interface BacktestsDeduplicateConfirmResponse {
  dry_run: false;
  deleted_ids: string[];
  kept_ids: string[];
  candidate_ids: string[];
  skipped_ids: string[];
  groups_affected: number;
  items: MaintenanceDeleteItem[];
}

export type BacktestsDeduplicateResponse =
  | BacktestsDeduplicateDryRunResponse
  | BacktestsDeduplicateConfirmResponse;

export interface PortfolioDuplicateGroup {
  fingerprint: string;
  name: string;
  account_capital: number;
  component_count: number;
  portfolios: Array<{
    id: string;
    name: string;
    created_at: string;
  }>;
}

export interface PortfoliosDuplicatesResponse {
  groups: PortfolioDuplicateGroup[];
  total_groups: number;
  total_portfolios: number;
}

export interface PortfoliosDeduplicateDryRunResponse {
  dry_run: true;
  deleted_ids: string[];
  kept_ids: string[];
  candidate_ids: string[];
  skipped_ids: string[];
  groups_affected: number;
  items: Array<PortfolioBulkDeleteCandidate & DuplicateCandidateInfo>;
}

export interface PortfoliosDeduplicateConfirmResponse {
  dry_run: false;
  deleted_ids: string[];
  kept_ids: string[];
  candidate_ids: string[];
  skipped_ids: string[];
  groups_affected: number;
  items: MaintenanceDeleteItem[];
}

export type PortfoliosDeduplicateResponse =
  | PortfoliosDeduplicateDryRunResponse
  | PortfoliosDeduplicateConfirmResponse;

export interface PortfoliosRemoveEmptyDryRunResponse {
  dry_run: true;
  candidates: PortfolioBulkDeleteCandidate[];
  candidate_ids: string[];
}

export interface PortfoliosRemoveEmptyConfirmResponse {
  dry_run: false;
  deleted: number;
  skipped: number;
  failed: number;
  removed_ids: string[];
  items: MaintenanceDeleteItem[];
  remaining: number;
}

export type PortfoliosRemoveEmptyResponse =
  | PortfoliosRemoveEmptyDryRunResponse
  | PortfoliosRemoveEmptyConfirmResponse;

export interface TradeDetail extends Trade {
  ohlcv: OHLCVBar[];
}

export interface ChartMarkerDrawing {
  type: "marker";
  time: number;
  position?: string;
  shape?: string;
  color?: string;
  text?: string;
  symbol?: string;
}export interface ChartLineDrawing {
  type: "line";
  start_time: number;
  end_time: number;
  start_value?: number;
  end_value?: number;
  val1?: number;
  val2?: number;
  color?: string;
  symbol?: string;
  title?: string;
  lineWidth?: number;
  lineStyle?: number | "solid" | "dashed" | "dotted";
}

export interface ChartLineWithBreaksDrawing {
  type: "line_with_breaks";
  data: Array<{
    time: number;
    value: number | null;
    color?: string;
  }>;
  color?: string;
  symbol?: string;
  title?: string;
  lineWidth?: number;
  lineStyle?: number | "solid" | "dashed" | "dotted";
  start_time?: number;
  end_time?: number;
}

export interface ChartBoxDrawing {
  type: "box";
  start_time: number;
  end_time: number;
  low: number;
  high: number;
  color?: string;
  border_color?: string;
  symbol?: string;
}

export type TradeDrawing =
  | ChartMarkerDrawing
  | ChartLineDrawing
  | ChartLineWithBreaksDrawing
  | ChartBoxDrawing;

export interface TradeChartResponse {
  trade: Trade;
  ohlcv: OHLCVBar[];
  symbol: string;
  timeframe: string;
  indicators: IndicatorSeriesView[];
  drawings: TradeDrawing[];
  total_trades: number;
}

export interface BacktestReplayResponse {
  trades: Trade[];
  ohlcv_by_symbol: Record<string, OHLCVBar[]>;
  timeframe: string;
  symbols: string[];
  primary_symbol: string;
  indicators: IndicatorSeriesView[];
  drawings: TradeDrawing[];
  missing_ohlcv: Record<string, MissingOHLCVDetail>;
  total_trades: number;
}

export interface OHLCVBar {
  time: number;
  open: number;
  high: number;
  low: number;
  close: number;
  volume: number;
}

export interface PortfolioRef {
  id: string;
  name: string;
}

export interface PortfolioComponent {
  component_id: string;
  strategy_name: string;
  symbol: string;
  timeframe: string;
  weight: number;
  risk_config: Record<string, unknown>;
  settings: Record<string, unknown>;
  backtest_id?: string | null;
  return_contribution?: number;
  return_contribution_pct?: number;
  drawdown_contribution?: number;
  drawdown_contribution_pct?: number;
  trade_count?: number;
  win_rate?: number;
  wins?: number;
  /**
   * Correlation of this component's daily returns to the combined portfolio
   * (`viewer/routers/portfolios.py::_component_correlations_to_portfolio`).
   * null/absent = unknown (flat stream, or a portfolio created before it was stored).
   */
  correlation_to_portfolio?: number | null;
}

export interface PortfolioSummary {
  id: string;
  name: string;
  account_capital: number;
  strategy_count: number;
  sharpe: number | null;
  sharpe_ratio?: number | null;
  total_return?: number | null;
  cagr: number | null;
  max_drawdown?: number | null;
  max_drawdown_pct?: number | null;
  win_rate?: number | null;
  trade_count?: number;
  net_profit: number | null;
  net_profit_pct?: number | null;
  psr?: number | null;
  p_value?: number | null;
  equity_mini?: number[];
  created_at: string;
}

export type PortfoliosSortField =
  | "created_at"
  | "total_return"
  | "sharpe_ratio"
  | "psr"
  | "p_value"
  | "cagr"
  | "max_drawdown"
  | "win_rate"
  | "trade_count";

export interface PortfoliosQueryParams {
  name?: string;
  sort?: PortfoliosSortField;
  order?: "asc" | "desc";
}

export interface PortfolioDetail {
  id: string;
  name: string;
  created_at: string;
  account_capital: number;
  components: PortfolioComponent[];
  strategies: PortfolioStrategy[];
  /**
   * Mirrors `shared.models.PortfolioStats`. The nullable members are nullable
   * *upstream*, not optionally: the backend emits `null` for a statistic it could
   * not compute, and `isUnavailableStatValue` in `lib/statFormat.ts` exists to
   * render that as unavailable rather than as zero. Declaring them `number` while
   * the code checks them for null is a type lie that `tsc` cannot catch in the
   * other direction - it rejects the correct handling and permits arithmetic on
   * a null at runtime.
   */
  combined_stats: {
    sharpe: number | null;
    sortino?: number | null;
    cagr: number | null;
    total_return?: number;
    max_drawdown_duration?: number;
    win_rate?: number;
    profit_factor?: number | null;
    calmar?: number | null;
    max_drawdown: number | null;
    /** What `max_drawdown` was measured on; absent on portfolios saved before it was recorded. */
    max_drawdown_basis?: PortfolioDrawdownBasis;
    net_profit: number;
    psr?: number | null;
    p_value?: number | null;
    correlation_matrix: Record<string, Record<string, number>>;
  };
  combined_equity: { time: string; equity: number }[];
  strategy_contributions: {
    strategy_name: string;
    pnl_contribution: number;
    pnl_contribution_pct: number;
  }[];
  component_contributions: PortfolioContribution[];
  trades: PortfolioTrade[];
}

/** viewer/routers/portfolios.py::_apply_bar_drawdown */
export interface PortfolioDrawdownBasis {
  basis: "bars" | "daily";
  /** Component id to the reason why it could not be measured on bars. */
  reasons: Record<string, string>;
  daily_max_drawdown?: number;
}

export interface PortfolioStrategy {
  backtest_id: string;
  strategy_name: string;
  risk_per_trade_pct: number;
  max_positions: number;
}

export interface PortfolioTrade {
  id?: string;
  nr?: number;
  component_id?: string;
  time: string;
  date?: string;
  entry_time?: number;
  entry_time_iso?: string;
  exit_time?: number;
  exit_time_iso?: string;
  entry_price?: number;
  exit_price?: number;
  quantity?: number;
  position_size?: number;
  size?: number;
  pnl_pct?: number;
  exit_reason?: string;
  duration?: string;
  timeframe?: string;
  strategy_name?: string;
  strategy_label?: string;
  backtest_id?: string;
  pnl: number;
  strategy: string;
  symbol: string;
  direction: string;
}

export interface PortfolioContribution {
  group: "component" | "strategy" | "symbol" | "timeframe";
  group_value: string;
  component_id?: string;
  component_ids: string[];
  strategy_name: string;
  symbol: string;
  timeframe: string;
  weight: number;
  return_contribution: number;
  return_contribution_pct: number;
  drawdown_contribution: number;
  drawdown_contribution_pct: number;
  trade_count: number;
  win_rate: number | null;
  wins: number;
  sharpe_ratio?: number | null;
  psr?: number | null;
  p_value?: number | null;
  max_drawdown?: number | null;
  cagr?: number | null;
  total_return?: number | null;
  pnl_total: number;
  pnl_contribution: number;
  pnl_contribution_pct: number;
}

export interface LogFile {
  name: string;
  size_bytes: number;
  modified: string | null;
}

export interface LogContent {
  name: string;
  lines: string[];
  total_lines: number;
}

export interface DukascopyGenesisResponse {
  source: string;
  coverage: Record<
    string,
    Record<
      string,
      {
        available: boolean;
        start: string | null;
      }
    >
  >;
}

export interface DukascopyInstrument {
  symbol: string;
  name: string;
  asset_class: string;
  start_tick: string | null;
}

export interface DukascopyInstrumentsResponse {
  source: string;
  instruments: DukascopyInstrument[];
}

export interface DataCategorySummary {
  name: string;
  symbol_count: number;
  file_count: number;
  total_size_mb: number;
  start?: string | null;
  end?: string | null;
}

/** Per-source breakdown of a (possibly merged) symbol+timeframe entry (#514). */
export interface DataSourceDetail {
  source: string;
  path: string;
  files?: string[];
  file_count?: number;
  rows?: number | null;
  start?: string | null;
  end?: string | null;
  size_mb?: number;
  asset_class?: string;
}

export interface DataSymbolEntry {
  symbol: string;
  timeframe: string;
  path: string;
  size_mb: number;
  start?: string | null;
  end?: string | null;
  source: string;
  /** Every manifest source backing this (symbol, timeframe) group. */
  sources?: string[];
  /** Per-source range/rows/path breakdown for multi-source entries. */
  source_details?: DataSourceDetail[];
  /** Parquet column names, e.g. bid_open/ask_open for two-sided Dukascopy files. */
  columns?: string[];
  asset_class?: string;
  asset_classes?: string[];
  row_count?: number;
  files?: string[];
  file_count?: number;
  segments?: Array<Record<string, unknown>>;
  repo?: boolean;
  last_updated?: string | null;
  validation?: {
    status?: string;
  };
  error?: string | null;
  warning_message?: string | null;
  validation_message?: string | null;
}

export interface DataOverviewResponse {
  categories: DataCategorySummary[];
}

export interface DataCategoryResponse {
  symbols: DataSymbolEntry[];
}

export interface DataDownloadRequest {
  source: string;
  symbols: string;
  timeframes: string;
  start?: string;
  end?: string;
  // New preferred field describing which side(s) to download from the provider
  offer_side?: "bid" | "ask" | "both";
  // Legacy compatibility: keep price_type but allow 'both' for consistency
  price_type?: "bid" | "ask" | "both";
  merge_tick?: boolean;
  merge_s1?: boolean;
  batch_size?: number;
  pause_ms?: number;
}

export interface DataResampleRequest {
  source_path: string;
  target_timeframes: string;
}

export interface DataHarvestRequest {
  source: string;
  symbol: string;
  asset_class?: string;
  start?: string;
}

export interface DataTaskProgress {
  completed: number;
  failed: number;
  total: number;
  percent: number;
  current: string;
}

export interface DataTaskStatusResponse {
  id?: string;
  name?: string;
  description?: string;
  kind?: string;
  category?: "backtest" | "optimization" | "download" | "resample";
  source?: string;
  status: string;
  created_at?: string;
  updated_at?: string;
  started_at?: string;
  finished_at?: string;
  completed_at?: string;
  progress_percent?: number | null;
  progress_message?: string;
  elapsed_seconds?: number | null;
  eta_seconds?: number | null;
  duration_seconds?: number | null;
  error?: string | null;
  error_message?: string | null;
  provider?: string | null;
  model?: string | null;
  log?: string;
  progress?: DataTaskProgress;
  can_pause?: boolean;
  can_resume?: boolean;
  can_cancel?: boolean;
  can_restart?: boolean;
}

export interface DataTaskListResponse {
  tasks: DataTaskStatusResponse[];
  /** Tasks per status before `finished_limit`; absent on an older backend. */
  status_counts?: Record<string, number>;
}

export interface DataTaskLogsResponse {
  logs: string;
  status: string;
}

export interface DataTaskStartResponse {
  task_id: string;
  job_id?: string;
  status: string;
}

export interface DataTaskDeleteResponse {
  task_id: string;
  status: string;
}

export interface DataCacheInvalidationResponse {
  status: string;
  removed_entries: number;
  reason: string;
  include_validation: boolean | null;
  cache_stats: Record<string, unknown>;
}

export type AgentModelId =
  | "moonshotai/kimi-k2.5"
  | "meta/llama-3.3-70b-instruct"
  | "deepseek-ai/deepseek-v3.2"
  | "qwen/qwen2.5-coder-32b-instruct";

export type AgentProviderId = "nim" | "copilot_sdk";

export interface AgentConvertRequest {
  code: string;
  strategy_name?: string;
  provider?: AgentProviderId;
  model?: string;
}

export interface BacktestCompareStats {
  // null means the producer could not compute the metric; it must render as
  // unavailable, never as a measured zero.
  total_return: number | null;
  net_profit: number | null;
  sharpe_ratio: number | null;
  psr: number | null;
  p_value: number | null;
  cagr: number | null;
  max_drawdown: number | null;
  win_rate: number | null;
  trade_count: number;
}

export interface BacktestCompareSide {
  id: string;
  name: string;
  strategy_name: string;
  engine: string;
  symbols: string[];
  timeframe: string;
  accounting: AccountingVersionInfo;
  stats: BacktestCompareStats;
  equity_curve: EquityPoint[];
  trade_distribution: {
    total_trades: number;
    winning_trades: number;
    losing_trades: number;
  };
}

export interface BacktestsCompareResponse {
  ids: string[];
  backtest1: BacktestCompareSide;
  backtest2: BacktestCompareSide;
  comparison: {
    // null when either side is unavailable: an unknown value has no delta.
    delta_return: number | null;
    delta_net_profit: number | null;
    delta_sharpe: number | null;
    delta_psr: number | null;
    delta_p_value: number | null;
    delta_cagr: number | null;
    delta_max_drawdown: number | null;
    delta_win_rate: number | null;
    delta_trade_count: number;
  };
}
