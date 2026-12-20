import { Fragment, useMemo, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useSearchParams } from "react-router-dom";
import {
  Database,
  FlaskConical,
  RefreshCw,
  Zap,
} from "lucide-react";

import {
  cancelDataTask,
  listTasks,
  pauseDataTask,
  restartDataTask,
  resumeDataTask,
} from "../api/client";
import type { DataTaskStatusResponse } from "../api/types";
import { TaskActionButtons, type TaskAction } from "../features/tasks/TaskActionButtons";
import { TaskLog } from "../features/tasks/TaskLog";
import { useToast } from "../components/toastContext";
import { describeRequestError } from "../lib/errorMessage";
import {
  isActiveTaskStatus,
  isFailedTaskStatus,
  isTerminalTaskStatus,
  normalizeTaskStatus,
} from "../lib/taskStatus";
import {
  backtestResultId,
  byNewest,
  formatDuration,
  formatRelativeTime,
  formatTimestamp,
  taskCategory,
  taskMessage,
  taskProgressPercent,
  taskTypeLabel,
} from "../lib/taskView";
import {
  Badge,
  Button,
  ButtonLink,
  Card,
  CardBody,
  CardHeader,
  EmptyState,
  ErrorState,
  Field,
  Input,
  PageBody,
  PageHeader,
  Select,
  Skeleton,
  Spinner,
  StatusBadge,
} from "../ui";
import { StatCard } from "../components/StatCard";

type TaskStatusFilter = "all" | "active" | "terminal" | "failed" | "other";
type TaskTypeFilter = "all" | ReturnType<typeof taskCategory>;

const STATUS_FILTERS: Array<{ value: TaskStatusFilter; label: string }> = [
  { value: "all", label: "All statuses" },
  { value: "active", label: "Active" },
  { value: "terminal", label: "Terminal" },
  { value: "failed", label: "Failed" },
  { value: "other", label: "Other" },
];

const TYPE_FILTERS: Array<{ value: TaskTypeFilter; label: string }> = [
  { value: "all", label: "All types" },
  { value: "backtest", label: "Backtest" },
  { value: "optimization", label: "Optimization" },
  { value: "download", label: "Data download" },
  { value: "resample", label: "Resample" },
];

function parseStatusFilter(value: string | null): TaskStatusFilter {
  return STATUS_FILTERS.some((option) => option.value === value)
    ? (value as TaskStatusFilter)
    : "all";
}

function parseTypeFilter(value: string | null): TaskTypeFilter {
  return TYPE_FILTERS.some((option) => option.value === value)
    ? (value as TaskTypeFilter)
    : "all";
}

function categoryIcon(category: ReturnType<typeof taskCategory>) {
  switch (category) {
    case "backtest":
      return <FlaskConical className="h-3.5 w-3.5" />;
    case "optimization":
      return <Zap className="h-3.5 w-3.5" />;
    case "resample":
      return <RefreshCw className="h-3.5 w-3.5" />;
    case "download":
      return <Database className="h-3.5 w-3.5" />;
  }
}

function updateSearchParam(
  key: "status" | "type" | "q",
  value: string,
) {
  return (previous: URLSearchParams) => {
    const next = new URLSearchParams(previous);
    if (!value || value === "all") next.delete(key);
    else next.set(key, value);
    return next;
  };
}

export function TaskHubPage() {
  const { showToast } = useToast();
  const queryClient = useQueryClient();
  const [searchParams, setSearchParams] = useSearchParams();
  const [expandedId, setExpandedId] = useState<string | null>(null);

  const statusFilter = parseStatusFilter(searchParams.get("status"));
  const typeFilter = parseTypeFilter(searchParams.get("type"));
  const query = searchParams.get("q") ?? "";

  const tasksQuery = useQuery({
    queryKey: ["tasks"],
    queryFn: listTasks,
    staleTime: 0,
    refetchInterval: 3_000,
  });
  const tasks = useMemo(
    () => tasksQuery.data?.tasks ?? [],
    [tasksQuery.data],
  );

  const taskMutation = useMutation({
    mutationFn: async ({
      taskId,
      action,
    }: {
      taskId: string;
      action: TaskAction;
    }) => {
      switch (action) {
        case "pause":
          return pauseDataTask(taskId);
        case "resume":
          return resumeDataTask(taskId);
        case "cancel":
          return cancelDataTask(taskId);
        case "restart":
          return restartDataTask(taskId);
      }
    },
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: ["tasks"] });
    },
    onError: (error: unknown) => {
      showToast(
        describeRequestError(error, "Task action failed."),
        "error",
      );
    },
  });

  const busyTaskId = taskMutation.isPending ? taskMutation.variables?.taskId : undefined;

  const summary = useMemo(() => {
    let running = 0;
    let queued = 0;
    let completed = 0;
    let failed = 0;
    let attention = 0;
    for (const task of tasks) {
      const status = normalizeTaskStatus(task.status);
      if (status === "queued") queued += 1;
      else if (isActiveTaskStatus(task.status)) running += 1;
      if (status === "completed") completed += 1;
      if (isFailedTaskStatus(status)) failed += 1;
      if (
        !isActiveTaskStatus(task.status) &&
        !isTerminalTaskStatus(task.status)
      ) {
        attention += 1;
      }
    }
    return { running, queued, completed, failed, attention };
  }, [tasks]);

  const filteredTasks = useMemo(() => {
    const needle = query.trim().toLowerCase();
    return tasks
      .filter((task) => {
        const status = normalizeTaskStatus(task.status);
        const statusMatches =
          statusFilter === "all" ||
          (statusFilter === "active" && isActiveTaskStatus(status)) ||
          (statusFilter === "terminal" && isTerminalTaskStatus(status)) ||
          (statusFilter === "failed" && isFailedTaskStatus(status)) ||
          (statusFilter === "other" &&
            !isActiveTaskStatus(status) &&
            !isTerminalTaskStatus(status));
        const typeMatches =
          typeFilter === "all" || taskCategory(task) === typeFilter;
        const queryMatches =
          !needle ||
          [task.name, task.description, task.id, task.status, task.progress_message].some(
            (value) => typeof value === "string" && value.toLowerCase().includes(needle),
          );
        return statusMatches && typeMatches && queryMatches;
      })
      .sort(byNewest);
  }, [tasks, statusFilter, typeFilter, query]);

  const changeFilter =
    (key: "status" | "type" | "q") => (value: string) =>
      setSearchParams(updateSearchParam(key, value), { replace: true });

  const clearFilters = () => setSearchParams({}, { replace: true });

  const toggleExpanded = (task: DataTaskStatusResponse) => {
    const taskId = task.id ?? "";
    setExpandedId((current) => (current === taskId ? null : taskId));
  };

  return (
    <>
      <PageHeader
        title="Task Hub"
        description="Background tasks with progress, logs and controls. The list polls /api/tasks and keeps finished tasks available for inspection."
        actions={
          <Button
            variant="outline"
            size="sm"
            onClick={() => void tasksQuery.refetch()}
            disabled={tasksQuery.isFetching}
            icon={<RefreshCw className="h-3.5 w-3.5" />}
          >
            {tasksQuery.isFetching ? "Refreshing…" : "Refresh"}
          </Button>
        }
      >
        <div className="grid gap-3 md:grid-cols-2 xl:grid-cols-4">
          <Field label="Search" help="Name, description, task id, status or progress message.">
            {(id) => (
              <Input
                id={id}
                value={query}
                onChange={(event) => changeFilter("q")(event.target.value)}
                placeholder="Search tasks…"
              />
            )}
          </Field>
          <Field label="Status" help="Active includes queued and running; terminal excludes failed-only filters.">
            {(id) => (
              <Select
                id={id}
                value={statusFilter}
                onChange={(event) => changeFilter("status")(event.target.value)}
              >
                {STATUS_FILTERS.map((option) => (
                  <option key={option.value} value={option.value}>
                    {option.label}
                  </option>
                ))}
              </Select>
            )}
          </Field>
          <Field label="Type" help="Task category, with the backend's kind/source fallback.">
            {(id) => (
              <Select
                id={id}
                value={typeFilter}
                onChange={(event) => changeFilter("type")(event.target.value)}
              >
                {TYPE_FILTERS.map((option) => (
                  <option key={option.value} value={option.value}>
                    {option.label}
                  </option>
                ))}
              </Select>
            )}
          </Field>
          <div className="flex items-end">
            <Button variant="outline" onClick={clearFilters}>
              Clear filters
            </Button>
          </div>
        </div>
      </PageHeader>

      <PageBody>
        <div className="grid grid-cols-2 gap-3 md:grid-cols-3 xl:grid-cols-6">
          <StatCard label="Running" value={summary.running} format="number" />
          <StatCard label="Queued" value={summary.queued} format="number" />
          <StatCard label="Completed" value={summary.completed} format="number" />
          <StatCard label="Failed" value={summary.failed} format="number" />
          <StatCard label="Needs attention" value={summary.attention} format="number" />
          <StatCard label="Loaded" value={tasks.length} format="number" />
        </div>

        {tasksQuery.isLoading ? (
          <Card>
            <CardBody>
              <Spinner label="Loading tasks…" />
            </CardBody>
          </Card>
        ) : tasksQuery.isError ? (
          <ErrorState
            title="Could not load tasks"
            error={describeRequestError(
              tasksQuery.error,
              "The task list endpoint rejected the request.",
            )}
            action={
              <Button size="sm" onClick={() => void tasksQuery.refetch()}>
                Try again
              </Button>
            }
          />
        ) : tasks.length === 0 ? (
          <EmptyState
            title="No background tasks"
            description="Backtests, optimizations and data jobs appear here while they are queued or running."
          />
        ) : filteredTasks.length === 0 ? (
          <EmptyState
            title="No tasks match these filters"
            description="Clear the filters to see every loaded task."
            action={
              <Button size="sm" variant="outline" onClick={clearFilters}>
                Clear filters
              </Button>
            }
          />
        ) : (
          <Card>
            <CardHeader
              title="Tasks"
              description={`${filteredTasks.length} of ${tasks.length} shown`}
            />
            <CardBody className="p-0">
              <div className="overflow-x-auto">
                <table className="w-full border-collapse text-xs">
                  <thead>
                    <tr className="border-b border-border bg-muted/40 text-left text-[10px] uppercase tracking-wider text-muted-foreground">
                      <th className="h-9 px-3 whitespace-nowrap">Task</th>
                      <th className="h-9 px-3 whitespace-nowrap">Type</th>
                      <th className="h-9 px-3 whitespace-nowrap">Status</th>
                      <th className="h-9 px-3 whitespace-nowrap">Progress</th>
                      <th className="h-9 px-3 whitespace-nowrap">Created</th>
                      <th className="h-9 px-3 whitespace-nowrap">Started</th>
                      <th className="h-9 px-3 whitespace-nowrap">Finished</th>
                      <th className="h-9 px-3 whitespace-nowrap">Duration</th>
                      <th className="h-9 px-3 text-right whitespace-nowrap">Actions</th>
                    </tr>
                  </thead>
                  <tbody>
                    {filteredTasks.map((task) => {
                      const taskId = task.id ?? "";
                      const expanded = expandedId === taskId;
                      const percent = taskProgressPercent(task);
                      const resultId = backtestResultId(task);
                      const key = taskId || `${task.name ?? "task"}-${task.created_at ?? "unknown"}`;
                      return (
                        <Fragment key={key}>
                          <tr
                            className="cursor-pointer border-b border-border/60 hover:bg-accent/40"
                            onClick={() => toggleExpanded(task)}
                          >
                            <td className="h-12 px-3 align-top">
                              <div className="flex min-w-[14rem] items-start gap-2">
                                <span className="mt-0.5 flex h-6 w-6 shrink-0 items-center justify-center rounded border border-border bg-muted/40">
                                  {categoryIcon(taskCategory(task))}
                                </span>
                                <div className="min-w-0">
                                  <button
                                    type="button"
                                    className="max-w-full truncate text-left font-medium hover:underline"
                                    aria-expanded={expanded}
                                    onClick={(event) => {
                                      event.stopPropagation();
                                      toggleExpanded(task);
                                    }}
                                  >
                                    {task.name || taskId || "Task"}
                                  </button>
                                  <div
                                    className="truncate text-[11px] text-muted-foreground"
                                    title={task.description || undefined}
                                  >
                                    {task.description || taskMessage(task)}
                                  </div>
                                  {resultId ? (
                                    <div className="mt-1">
                                      <ButtonLink
                                        variant="ghost"
                                        size="sm"
                                        to={`/backtests/${resultId}`}
                                        onClick={(event) => event.stopPropagation()}
                                      >
                                        Open result
                                      </ButtonLink>
                                    </div>
                                  ) : null}
                                </div>
                              </div>
                            </td>
                            <td className="h-12 px-3 align-top">
                              <Badge>{taskTypeLabel(task)}</Badge>
                            </td>
                            <td className="h-12 px-3 align-top">
                              <StatusBadge status={normalizeTaskStatus(task.status) || "unknown"} />
                            </td>
                            <td className="h-12 px-3 align-top">
                              {percent == null ? (
                                <span className="text-muted-foreground">—</span>
                              ) : (
                                <div className="flex min-w-[7rem] items-center gap-2">
                                  <div className="h-1.5 flex-1 overflow-hidden rounded-full bg-muted">
                                    <div
                                      className="h-full rounded-full bg-primary"
                                      style={{ width: `${percent}%` }}
                                    />
                                  </div>
                                  <span className="w-9 text-right font-mono text-[11px] tabular-nums">
                                    {Math.round(percent)}%
                                  </span>
                                </div>
                              )}
                            </td>
                            <td className="h-12 px-3 align-top font-mono text-[11px] tabular-nums">
                              {formatRelativeTime(task.created_at)}
                              <span className="block text-[10px] text-muted-foreground">
                                {formatTimestamp(task.created_at)}
                              </span>
                            </td>
                            <td className="h-12 px-3 align-top font-mono text-[11px] tabular-nums">
                              {formatRelativeTime(task.started_at)}
                              <span className="block text-[10px] text-muted-foreground">
                                {formatTimestamp(task.started_at)}
                              </span>
                            </td>
                            <td className="h-12 px-3 align-top font-mono text-[11px] tabular-nums">
                              {formatRelativeTime(task.completed_at || task.finished_at)}
                              <span className="block text-[10px] text-muted-foreground">
                                {formatTimestamp(task.completed_at || task.finished_at)}
                              </span>
                            </td>
                            <td className="h-12 px-3 align-top font-mono text-[11px] tabular-nums">
                              {formatDuration(task.duration_seconds ?? task.elapsed_seconds)}
                            </td>
                            <td className="h-12 px-3 align-top">
                              <TaskActionButtons
                                task={task}
                                busy={busyTaskId === taskId}
                                onAction={(id, action) =>
                                  taskMutation.mutate({ taskId: id, action })
                                }
                              />
                            </td>
                          </tr>
                          {expanded ? (
                            <tr className="border-b border-border/60 bg-muted/20">
                              <td colSpan={9} className="p-3">
                                <TaskLog task={task} expanded />
                              </td>
                            </tr>
                          ) : null}
                        </Fragment>
                      );
                    })}
                  </tbody>
                </table>
              </div>
            </CardBody>
          </Card>
        )}

        {tasksQuery.isFetching && !tasksQuery.isLoading ? (
          <div className="flex items-center gap-2 text-[11px] text-muted-foreground">
            <Skeleton className="h-3 w-24" />
            <span>Refreshing…</span>
          </div>
        ) : null}
      </PageBody>
    </>
  );
}