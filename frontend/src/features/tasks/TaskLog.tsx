import { useQuery } from "@tanstack/react-query";

import { LiveTerminal } from "../../components/LiveTerminal";
import { getDataTask } from "../../api/client";
import type { DataTaskStatusResponse } from "../../api/types";
import { describeRequestError } from "../../lib/errorMessage";
import { isTerminalTaskStatus } from "../../lib/taskStatus";
import { Button, EmptyState, ErrorState, Spinner } from "../../ui";

/**
 * Task log for an expanded row.
 *
 * Active tasks stream their log over the existing `/ws/tasks/{job_id}` socket
 * through LiveTerminal. Finished tasks are fetched once with the serialized
 * task (`/api/data/tasks/{id}`), which includes the stored log; the list
 * endpoint deliberately truncates/omits it, so expansion fetches it.
 */
export function TaskLog({
  task,
  expanded,
}: {
  task: DataTaskStatusResponse;
  expanded: boolean;
}) {
  const taskId = task.id ?? "";
  const detail = useQuery({
    queryKey: ["task-detail", taskId],
    queryFn: () => getDataTask(taskId),
    enabled: expanded && Boolean(taskId) && isTerminalTaskStatus(task.status),
    staleTime: 30_000,
  });

  if (!expanded || !taskId) return null;

  if (!isTerminalTaskStatus(task.status)) {
    return <LiveTerminal jobId={taskId} emptyMessage="Waiting for task output..." />;
  }

  if (detail.isLoading) return <Spinner label="Loading log…" />;

  if (detail.isError) {
    return (
      <ErrorState
        title="Could not load task log"
        error={describeRequestError(
          detail.error,
          "The task log endpoint rejected the request.",
        )}
        action={
          <Button size="sm" onClick={() => void detail.refetch()}>
            Try again
          </Button>
        }
      />
    );
  }

  const log = detail.data?.log ?? "";
  const failure = detail.data?.error_message ?? detail.data?.error;

  return (
    <div className="flex flex-col gap-2">
      {failure ? <ErrorState title="Task reported a failure" error={failure} /> : null}
      {log.trim() ? (
        <pre className="max-h-[60vh] overflow-auto whitespace-pre-wrap break-words rounded-md border border-border bg-muted/40 p-3 font-mono text-[11px] leading-relaxed">
          {log}
        </pre>
      ) : (
        <EmptyState
          title="No log captured"
          description="This task finished before writing any log output."
        />
      )}
    </div>
  );
}