import { useMemo } from "react";
import { useParams, useSearchParams } from "react-router-dom";
import { ArrowLeft, Radio } from "lucide-react";

import { useLivePositions } from "../api/queries";
import { LiveTradesTable } from "../features/live/LiveTradesTable";
import { useLiveDeploymentStats } from "../features/live/useLiveDeploymentStats";
import { LiveDetailDeploymentsTab } from "../features/live-detail/LiveDetailDeploymentsTab";
import { LiveDetailKpis } from "../features/live-detail/LiveDetailKpis";
import { LiveDetailStatsTab } from "../features/live-detail/LiveDetailStatsTab";
import {
  useLiveAccountList,
  useLiveBalanceHistory,
  useLiveDeploymentList,
  useLiveDetailData,
} from "../features/live-detail/useLiveDetailData";
import { describeError } from "../lib/errorMessage";
import { isAccountNotFoundError, liveAccountLabel } from "../lib/liveAccount";
import { liveEquityCurves, type LiveBalancePoint } from "../lib/liveDetailEquity";
import {
  buildFallbackLiveDetailStats,
  needsBalanceHistory,
  normalizeLiveDetailStats,
} from "../lib/liveDetailStats";
import { parseLiveDetailTab, type LiveDetailTab } from "../lib/liveDetailTab";
import { toLiveFillRows } from "../lib/liveTradeRows";
import {
  ButtonLink,
  Card,
  CardBody,
  CardHeader,
  CHART_COLORS,
  EmptyState,
  EquityChart,
  ErrorState,
  PageBody,
  PageHeader,
  Spinner,
  Tabs,
  type TabItem,
} from "../ui";

const NO_BALANCES: LiveBalancePoint[] = [];

export function LiveDetailPage() {
  const { accountId: rawAccountId } = useParams<{ accountId: string }>();
  const accountId = decodeURIComponent(rawAccountId ?? "");
  const [searchParams, setSearchParams] = useSearchParams();
  const tab = parseLiveDetailTab(searchParams.get("tab"));

  const detailQuery = useLiveDetailData(accountId);
  const historyQuery = useLiveBalanceHistory(accountId);
  const accountsQuery = useLiveAccountList();
  const deploymentsQuery = useLiveDeploymentList();
  const positionsQuery = useLivePositions(accountId, { enabled: Boolean(accountId), retry: false });

  const data = detailQuery.data;
  const account = accountsQuery.data?.find((entry) => entry.id === accountId) ?? null;
  const accountDeployments = useMemo(
    () => (deploymentsQuery.data ?? []).filter((deployment) => deployment.account_id === accountId),
    [deploymentsQuery.data, accountId],
  );
  const statsOf = useLiveDeploymentStats(tab === "deployments" ? accountDeployments : []);
  const balances = historyQuery.data?.points;
  const curves = useMemo(() => liveEquityCurves(balances ?? NO_BALANCES), [balances]);
  const balanceOverlay = useMemo(
    () => [{ label: "Balance", data: curves.balance, color: CHART_COLORS.primary }],
    [curves.balance],
  );
  const fillRows = useMemo(
    () => toLiveFillRows(data?.trades ?? [], data?.pipValueRequired ?? true),
    [data?.trades, data?.pipValueRequired],
  );

  // The history is only needed when the server could not state a figure; the page waits for it
  // then, because figures from a missing history would be wrong.
  const statsNeedHistory = data !== undefined && needsBalanceHistory(data.stats);
  const statsBalances = statsNeedHistory ? balances : NO_BALANCES;
  const stats = useMemo(() => {
    if (!data || !statsBalances) return null;
    return data.stats
      ? normalizeLiveDetailStats(data.stats, statsBalances, data.trades)
      : buildFallbackLiveDetailStats(statsBalances, data.trades);
  }, [data, statsBalances]);

  const updateTab = (value: LiveDetailTab) => {
    setSearchParams(
      (current) => {
        const next = new URLSearchParams(current);
        next.set("tab", value);
        return next;
      },
      { replace: true },
    );
  };

  const title = account ? liveAccountLabel(account) : "Live account";
  const brokerLabel = account
    ? `${account.broker.toUpperCase()} · ${account.is_demo ? "Demo" : "Live"}`
    : null;
  const description = [brokerLabel, "Live equity and fills · refreshed every 30s"]
    .filter(Boolean)
    .join(" · ");

  const header = (
    <PageHeader
      title={title}
      description={description}
      actions={
        <>
          <ButtonLink to="/live" variant="outline" icon={<ArrowLeft className="h-3.5 w-3.5" />}>
            Back
          </ButtonLink>
          <ButtonLink
            to={`/live/${encodeURIComponent(accountId)}/viewer`}
            variant="primary"
            icon={<Radio className="h-3.5 w-3.5" />}
          >
            Viewer
          </ButtonLink>
        </>
      }
    />
  );

  if (!accountId) {
    return (
      <div className="flex min-h-full flex-col">
        <PageHeader title="Live account" actions={<ButtonLink to="/live" variant="outline">Back</ButtonLink>} />
        <PageBody>
          <ErrorState title="Missing account id" error="Open a live account from the Live hub." />
        </PageBody>
      </div>
    );
  }

  if (isAccountNotFoundError(positionsQuery.error)) {
    return (
      <div className="flex min-h-full flex-col">
        <PageHeader
          title="Account not found"
          description={accountId}
          actions={<ButtonLink to="/live" variant="outline" icon={<ArrowLeft className="h-3.5 w-3.5" />}>Back</ButtonLink>}
        />
        <PageBody>
          <EmptyState
            title="Account not found"
            description={`The backend does not know a live account with id "${accountId}". Pick an account from the Live hub.`}
          />
        </PageBody>
      </div>
    );
  }

  if (detailQuery.isPending || (statsNeedHistory && historyQuery.isPending)) {
    return (
      <div className="flex min-h-full flex-col">
        {header}
        <PageBody>
          <Spinner label="Loading live account…" />
        </PageBody>
      </div>
    );
  }

  if (detailQuery.isError || !data || !stats) {
    return (
      <div className="flex min-h-full flex-col">
        {header}
        <PageBody>
          <ErrorState
            title="Could not load live account"
            error={describeError(detailQuery.error ?? historyQuery.error, "Failed to load live account details")}
          />
        </PageBody>
      </div>
    );
  }

  const tabItems: TabItem<LiveDetailTab>[] = [
    { value: "trades", label: "Fills", count: data.trades.length },
    { value: "stats", label: "Stats" },
    { value: "deployments", label: "Deployments", count: accountDeployments.length },
  ];

  return (
    <div className="flex min-h-full flex-col">
      {header}

      <PageBody>
        <LiveDetailKpis
          stats={stats}
          openPositions={positionsQuery.data ? positionsQuery.data.positions.length : null}
        />

        <Card>
          <CardHeader title="Equity" description="balance snapshots" />
          <CardBody>
            {historyQuery.isPending ? (
              <Spinner label="Loading balance history…" />
            ) : historyQuery.isError ? (
              <ErrorState
                title="Could not load the balance history"
                error={describeError(historyQuery.error, "Failed to load the balance history")}
              />
            ) : curves.equity.length < 2 ? (
              <EmptyState title="No balance data yet" />
            ) : (
              <EquityChart data={curves.equity} overlays={balanceOverlay} showDrawdown={false} />
            )}
          </CardBody>
        </Card>

        <div>
          <Tabs<LiveDetailTab> items={tabItems} value={tab} onChange={updateTab} />
        </div>

        {tab === "trades" ? (
          <Card>
            <CardHeader title="Fills & slippage" description={`${data.trades.length} fills`} />
            {fillRows.length === 0 ? (
              <EmptyState title="No fills captured yet" />
            ) : (
              <div className="overflow-hidden">
                <LiveTradesTable fills={fillRows} />
              </div>
            )}
          </Card>
        ) : null}

        {tab === "stats" ? <LiveDetailStatsTab stats={stats} /> : null}

        {tab === "deployments" ? (
          <LiveDetailDeploymentsTab
            deployments={accountDeployments}
            statsOf={statsOf}
            fillDeploymentIds={data.deploymentIds}
            loading={deploymentsQuery.isPending}
            error={deploymentsQuery.isError ? deploymentsQuery.error : null}
          />
        ) : null}
      </PageBody>
    </div>
  );
}
