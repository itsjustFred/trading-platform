import { RefreshCw } from "lucide-react";

import { Modal } from "../../components/Modal";

import { useServiceLogs } from "../../api/queries";
import type { Service } from "../../api/types";
import { describeError } from "../../lib/errorMessage";
import {
  Badge,
  Button,
  EmptyState,
  ErrorState,
  Spinner,
} from "../../ui";

export function ServiceLogsDialog({
  service,
  onClose,
}: {
  service: Service;
  onClose: () => void;
}) {
  const logs = useServiceLogs(service.id, 300);

  return (
    <Modal
      open
      onClose={onClose}
      title={`Logs: ${service.name}`}
      description={`Registry entry ${service.id}`}
    >
      <div className="flex flex-col gap-3">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <Badge tone="neutral">
            {logs.data?.total_lines ?? logs.data?.lines.length ?? 0} log lines
          </Badge>
          <Button
            variant="outline"
            size="sm"
            onClick={() => void logs.refetch()}
            disabled={logs.isFetching}
            icon={<RefreshCw className="h-3.5 w-3.5" />}
          >
            {logs.isFetching ? "Refreshing…" : "Refresh"}
          </Button>
        </div>

        {logs.isLoading ? (
          <Spinner label="Loading logs…" />
        ) : logs.isError ? (
          <ErrorState
            title="Could not load service logs"
            error={describeError(logs.error, "The service log endpoint rejected the request.")}
            action={
              <Button size="sm" onClick={() => void logs.refetch()}>
                Try again
              </Button>
            }
          />
        ) : !logs.data?.lines.length ? (
          <EmptyState
            title="No log lines"
            description="This service has written no log output yet, or the log is empty."
          />
        ) : (
          <pre className="max-h-[60vh] overflow-auto whitespace-pre-wrap break-words rounded-md border border-border bg-muted/40 p-3 font-mono text-[11px] leading-relaxed">
            {logs.data.lines.join("\n")}
          </pre>
        )}
      </div>
    </Modal>
  );
}

