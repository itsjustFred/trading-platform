import { useMemo, useState, type FormEvent } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { useNavigate } from "react-router-dom";
import { Loader2 } from "lucide-react";

import type { LiveDeploymentCreateRequest } from "../../api/types";
import { createLiveDeployment, getLiveAccounts, getSignalProcessors } from "../../api/client";
import { useStrategies } from "../../api/queries";
import { ConfirmDialog } from "../../components/ConfirmDialog";
import { SymbolInput } from "../../components/SymbolInput";
import { useToast } from "../../components/toastContext";
import {
  EMPTY_DEPLOYMENT_SETTINGS_FORM,
  describeDeploymentSubmitError,
  willTradeAutomatically,
} from "../../lib/deploymentSettings";
import { liveAccountOptionLabel } from "../../lib/liveAccount";
import {
  buildCreateDeploymentRequest,
  DEFAULT_LIVE_TIMEFRAME,
  LIVE_TIMEFRAMES,
  type NewDeploymentErrors,
  type NewDeploymentForm,
} from "../../lib/liveDeploymentRequest";
import {
  Button,
  ButtonLink,
  Field,
  FormSection,
  Notice,
  PageBody,
  Select,
  Spinner,
} from "../../ui";
import { RiskSettingsSection } from "./RiskSettingsSection";

const FORM_ID = "new-deployment-form";

/**
 * The New deployment form (`/live/new`): what to run, where, and the structured
 * risk settings. It builds the create body with `buildCreateDeploymentRequest`,
 * so the page never sends a field the user did not fill.
 */
export function NewDeploymentForm({ initialAccountId = "" }: { initialAccountId?: string }) {
  const navigate = useNavigate();
  const queryClient = useQueryClient();
  const { showToast } = useToast();
  const strategiesQuery = useStrategies();
  const accountsQuery = useQuery({
    queryKey: ["live-accounts"],
    queryFn: getLiveAccounts,
  });
  const processorsQuery = useQuery({
    queryKey: ["signal-processors"],
    queryFn: getSignalProcessors,
    staleTime: 60_000,
    retry: false,
  });

  const [form, setForm] = useState<NewDeploymentForm>(() => ({
    strategyFile: "",
    accountId: initialAccountId,
    symbols: "",
    timeframe: DEFAULT_LIVE_TIMEFRAME,
    signalProcessor: "",
    risk: EMPTY_DEPLOYMENT_SETTINGS_FORM,
  }));
  const [errors, setErrors] = useState<NewDeploymentErrors>({});
  const [submitError, setSubmitError] = useState<string | null>(null);
  const [submitting, setSubmitting] = useState(false);
  const [pendingRealMoney, setPendingRealMoney] = useState<LiveDeploymentCreateRequest | null>(null);

  const strategies = useMemo(() => strategiesQuery.data ?? [], [strategiesQuery.data]);
  const accounts = useMemo(() => accountsQuery.data ?? [], [accountsQuery.data]);
  const processors = processorsQuery.data ?? [];
  const selectedAccount = accounts.find((account) => account.id === form.accountId);
  const realMoney = selectedAccount ? !selectedAccount.is_demo : false;

  const autoTrading = willTradeAutomatically(form.risk);

  const update = (patch: Partial<NewDeploymentForm>) => setForm((current) => ({ ...current, ...patch }));

  const handleSubmit = async (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    setSubmitError(null);
    const built = buildCreateDeploymentRequest(form);
    if (!built.ok) {
      setErrors(built.errors);
      return;
    }
    setErrors({});
    // A real-money deployment starts ACTIVE and can trade on the next signal,
    // so it needs an explicit second confirmation.
    if (realMoney) {
      setPendingRealMoney(built.request);
      return;
    }
    await submitRequest(built.request);
  };

  const submitRequest = async (request: LiveDeploymentCreateRequest) => {
    setSubmitting(true);
    try {
      await createLiveDeployment(request);
      await queryClient.invalidateQueries({ queryKey: ["live-accounts"] });
      showToast(`Created deployment for ${request.strategy_name}.`, "success");
      setPendingRealMoney(null);
      navigate("/live");
    } catch (error: unknown) {
      setPendingRealMoney(null);
      setSubmitError(describeDeploymentSubmitError(error, "Failed to create deployment"));
    } finally {
      setSubmitting(false);
    }
  };

  if (accountsQuery.isPending || strategiesQuery.isPending) {
    return (
      <PageBody>
        <Spinner label="Loading accounts and strategies…" />
      </PageBody>
    );
  }

  return (
    <form id={FORM_ID} onSubmit={handleSubmit} noValidate className="flex flex-1 flex-col">
      <PageBody className="pb-24">
        {accountsQuery.isError && (
          <Notice tone="warning">Could not load broker accounts. Reload the page to try again.</Notice>
        )}
        {accounts.length === 0 && !accountsQuery.isError && (
          <Notice tone="warning">No broker accounts are discovered yet, so a deployment cannot be created.</Notice>
        )}

        <FormSection title="Strategy and account">
          <div className="grid gap-3 md:grid-cols-2">
            <Field label="Strategy" required error={errors.strategy}>
              {(id) => (
                <Select
                  id={id}
                  value={form.strategyFile}
                  onChange={(event) => update({ strategyFile: event.target.value })}
                >
                  <option value="">{strategiesQuery.isError ? "Strategies unavailable" : "Select a strategy"}</option>
                  {strategies.map((strategy) => (
                    <option key={strategy.file} value={strategy.file}>
                      {strategy.name}
                    </option>
                  ))}
                </Select>
              )}
            </Field>

            <Field
              label="Account"
              required
              error={errors.account}
              help={
                selectedAccount
                  ? realMoney
                    ? "Real-money account: this deployment trades real money."
                    : "Demo account."
                  : "The broker and account name are shown; the account id is not."
              }
            >
              {(id) => (
                <Select
                  id={id}
                  value={form.accountId}
                  onChange={(event) => update({ accountId: event.target.value })}
                >
                  <option value="">Select an account</option>
                  {accounts.map((account) => (
                    <option key={account.id} value={account.id}>
                      {liveAccountOptionLabel(account)}
                    </option>
                  ))}
                </Select>
              )}
            </Field>

            <Field
              label="Symbols"
              required
              error={errors.symbols}
              help="Comma-separated. Signals for other symbols are ignored."
              className="md:col-span-2"
            >
              {(id) => (
                <SymbolInput
                  id={id}
                  value={form.symbols}
                  onChange={(value) => update({ symbols: value })}
                  placeholder="EURUSD, GBPUSD"
                />
              )}
            </Field>

            <Field label="Timeframe" required error={errors.timeframe}>
              {(id) => (
                <Select id={id} value={form.timeframe} onChange={(event) => update({ timeframe: event.target.value })}>
                  {LIVE_TIMEFRAMES.map((timeframe) => (
                    <option key={timeframe} value={timeframe}>
                      {timeframe}
                    </option>
                  ))}
                </Select>
              )}
            </Field>

            <Field
              label="Signal processor"
              help={
                processorsQuery.isError
                  ? "Signal processors could not be loaded; the default is used."
                  : "Optional. Leave on default unless the strategy needs a specific processor."
              }
            >
              {(id) => (
                <Select
                  id={id}
                  value={form.signalProcessor}
                  onChange={(event) => update({ signalProcessor: event.target.value })}
                  disabled={processorsQuery.isPending}
                >
                  <option value="">Default</option>
                  {processors.map((processor) => (
                    <option key={processor.id} value={processor.id}>
                      {processor.label}
                    </option>
                  ))}
                </Select>
              )}
            </Field>
          </div>
        </FormSection>

        <div className="flex flex-col gap-2">
          <h2 className="text-xs font-semibold uppercase tracking-widest text-foreground">Risk settings</h2>
          <p className="text-xs text-muted-foreground">
            Every field is optional. Empty fields use the backend default, shown as the placeholder.
          </p>
        </div>
        <RiskSettingsSection
          form={form.risk}
          errors={errors.risk}
          onChange={(risk) => update({ risk })}
        />
      </PageBody>

      <div className="sticky bottom-0 z-20 mt-auto border-t border-border bg-card/95 px-6 py-3 backdrop-blur">
        {submitError && (
          <Notice tone="danger" className="mb-2">
            {submitError}
          </Notice>
        )}
        <div className="flex flex-wrap items-center justify-between gap-3">
          <p className="text-xs text-muted-foreground">
            {autoTrading
              ? "The deployment is created ACTIVE and can trade on the next signal. The backend checks the account and settings first."
              : "Automatic trading is off: the deployment is created ACTIVE but will not trade until it is enabled."}
          </p>
          <div className="flex items-center gap-2">
            <ButtonLink to="/live" variant="ghost">
              Cancel
            </ButtonLink>
            <Button type="submit" form={FORM_ID} variant="primary" disabled={submitting || accounts.length === 0}>
              {submitting ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : null}
              {submitting ? "Deploying…" : "Deploy"}
            </Button>
          </div>
        </div>
      </div>
      <ConfirmDialog
        open={pendingRealMoney !== null}
        onClose={() => setPendingRealMoney(null)}
        onConfirm={() => {
          if (pendingRealMoney) void submitRequest(pendingRealMoney);
        }}
        title="Deploy on a real-money account?"
        message={`${selectedAccount?.name ?? "This account"} trades real money. ${autoTrading ? "The deployment starts ACTIVE and can open positions on the next signal." : "The deployment starts ACTIVE, but automatic trading is off."}`}
        confirmLabel="Deploy with real money"
        busy={submitting}
        busyLabel="Deploying…"
      />
    </form>
  );
}
