import { Badge, Card, CardBody, CardHeader, EmptyState, Spinner, StatusBadge, Table, Td, Th, THead, Tr, Notice } from "../../ui";
import type { LiveDeploymentConfig } from "../../api/types";
import { describeError } from "../../lib/errorMessage";
import type { DeploymentStatsLookup } from "../../lib/liveDeploymentStats";
import { DeploymentStatsCells, DeploymentStatsHeaders } from "../live/DeploymentStatsCells";

/**
 * Deployments trading this account. Ids seen in the fills but absent from the
 * deployment list are still listed, with an unknown status.
 */
export function LiveDetailDeploymentsTab({
  deployments,
  statsOf,
  fillDeploymentIds,
  loading,
  error,
}: Readonly<{
  deployments: LiveDeploymentConfig[];
  statsOf: DeploymentStatsLookup;
  fillDeploymentIds: string[];
  loading: boolean;
  error: unknown;
}>) {
  const knownIds = new Set(deployments.map((deployment) => deployment.id));
  const orphanIds = fillDeploymentIds.filter((id) => !knownIds.has(id));
  return (
    <Card>
      <CardHeader title="Deployments" description={`${deployments.length} on this account`} />
      <CardBody className="flex flex-col gap-3 p-0">
        {error ? (
          <div className="p-4">
            <Notice tone="danger">
              Could not load deployments: {describeError(error, "unknown error")}
            </Notice>
          </div>
        ) : null}
        {loading && deployments.length === 0 ? <Spinner label="Loading deployments…" /> : null}
        {!loading && deployments.length === 0 && orphanIds.length === 0 ? (
          <EmptyState title="No deployments on this account" description="Deploy a strategy to this account from the Live hub." />
        ) : null}
        {deployments.length > 0 || orphanIds.length > 0 ? (
          <Table>
            <THead>
              <tr>
                <Th>Deployment</Th>
                <Th>Strategy</Th>
                <Th>Symbols</Th>
                <Th>Timeframe</Th>
                <Th>Status</Th>
                <DeploymentStatsHeaders />
                <Th>Flags</Th>
              </tr>
            </THead>
            <tbody>
              {deployments.map((deployment) => (
                <Tr key={deployment.id}>
                  <Td className="font-mono text-muted-foreground">{deployment.id}</Td>
                  <Td className="font-medium">{deployment.strategy_name || "—"}</Td>
                  <Td className="font-mono">{deployment.symbols.join(", ") || "—"}</Td>
                  <Td className="font-mono">{deployment.timeframe || "—"}</Td>
                  <Td>
                    <StatusBadge status={deployment.status} />
                  </Td>
                  <DeploymentStatsCells state={statsOf(deployment)} />
                  <Td>
                    <div className="flex flex-wrap gap-1">
                      {deployment.exposure_may_be_open ? <Badge tone="warning">exposure may be open</Badge> : null}
                      {deployment.entries_halted ? <Badge tone="warning">entries halted</Badge> : null}
                    </div>
                  </Td>
                </Tr>
              ))}
              {orphanIds.map((id) => (
                <Tr key={id}>
                  <Td className="font-mono text-muted-foreground">{id}</Td>
                  <Td colSpan={7} className="text-muted-foreground">
                    Traded on this account, not in the deployment list
                  </Td>
                  <Td>
                    <Badge>unknown</Badge>
                  </Td>
                </Tr>
              ))}
            </tbody>
          </Table>
        ) : null}
      </CardBody>
    </Card>
  );
}
