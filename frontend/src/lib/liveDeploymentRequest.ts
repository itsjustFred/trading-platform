import type { LiveDeploymentCreateRequest } from "../api/types.ts";
import {
  buildDeploymentSettings,
  parseSymbolList,
  type DeploymentSettingsErrors,
  type DeploymentSettingsForm,
} from "./deploymentSettings.ts";

/**
 * The New deployment form's non-risk fields plus the structured risk settings,
 * turned into the `POST /api/live/deployments` body. Validation happens here, so
 * the page only renders the errors it is given.
 */

export const LIVE_TIMEFRAMES = [
  "tick",
  "1s",
  "5s",
  "15s",
  "30s",
  "1m",
  "5m",
  "15m",
  "30m",
  "1h",
  "4h",
  "1d",
] as const;

export const DEFAULT_LIVE_TIMEFRAME = "1h";

export type NewDeploymentForm = {
  /** The strategy's file name, which is what the backend stores as `strategy_name`. */
  strategyFile: string;
  accountId: string;
  /** Comma-separated symbols, as typed. */
  symbols: string;
  timeframe: string;
  /** Empty = no signal processor (the backend default). */
  signalProcessor: string;
  risk: DeploymentSettingsForm;
};

export type NewDeploymentErrors = {
  strategy?: string;
  account?: string;
  symbols?: string;
  timeframe?: string;
  risk?: DeploymentSettingsErrors;
};

export type BuildNewDeploymentResult =
  | { ok: true; request: LiveDeploymentCreateRequest; symbols: string[] }
  | { ok: false; errors: NewDeploymentErrors };

export function buildCreateDeploymentRequest(form: NewDeploymentForm): BuildNewDeploymentResult {
  const errors: NewDeploymentErrors = {};
  const strategy = form.strategyFile.trim();
  const accountId = form.accountId.trim();
  const timeframe = form.timeframe.trim();
  const symbols = parseSymbolList(form.symbols);

  if (!strategy) {
    errors.strategy = "Choose a strategy.";
  }
  if (!accountId) {
    errors.account = "Choose an account.";
  }
  if (symbols.length === 0) {
    errors.symbols = "Enter at least one symbol.";
  }
  if (!timeframe) {
    errors.timeframe = "Choose a timeframe.";
  }

  const risk = buildDeploymentSettings(form.risk);
  if (!risk.ok) {
    errors.risk = risk.errors;
  }
  if (!risk.ok || Object.keys(errors).length > 0) {
    return { ok: false, errors };
  }

  const processor = form.signalProcessor.trim();
  return {
    ok: true,
    symbols,
    request: {
      strategy_name: strategy,
      account_id: accountId,
      symbols,
      timeframe,
      signal_source_type: "internal",
      signal_source: "internal",
      symbol_filter: symbols,
      signal_config: processor ? { signal_processor: processor } : {},
      settings: risk.settings,
    },
  };
}
