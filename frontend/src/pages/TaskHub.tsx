import { Fragment, useMemo, useState } from "react";
import { keepPreviousData, useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useSearchParams } from "react-router-dom";
import {
  Database,
  FlaskConical,
  RefreshCw,
  Zap,
} from "lucide-react";

import {
  cancelDataTask,
  listDataTasks,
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
  taskStatusCounts,
  taskTypeLabel,
  totalTaskCount,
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
  Table,
  THead,
  Th,
  Tr,
  Td,
} from "../ui";
import { StatCard } from "../components/StatCard";

/** Finished tasks in the polled list; older ones load on request. */
const RECENT_FINISHED_TASKS = 50;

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
  const [showAll, setShowAll] = useState(false);
  const [expandedId, setExpandedId] = useState<string | null>(null);

  const statusFilter = parseStatusFilter(searchParams.get("status"));
  const typeFilter = parseTypeFilter(searchParams.get("type"));
  const query = searchParams.get("q") ?? "";

  // A search or filter that can match finished tasks has to see all of them.
  const listsFinished = statusFilter !== "active" && statusFilter !== "other";
  const isFiltered =
    statusFilter !== "all" || typeFilter !== "all" || query.trim() !== "";
  const finishedLimit =
    showAll || (listsFinished && isFiltered) ? undefined : RECENT_FINISHED_TASKS;

  const tasksQuery = useQuery({
    queryKey: ["tasks", finishedLimit ?? "all"],
    queryFn: () => listDataTasks(finishedLimit),
    placeholderData: keepPreviousData,
    staleTime: 0,
    refetchInterval: 3_000,
  });
  const loadingAll = tasksQuery.isPlaceholderData && finishedLimit === undefined;
  const tasks = useMemo(
    () => tasksQuery.data?.tasks ?? [],
    [tasksQuery.data],
  );

  const notLoaded = tasksQuery.data
    ? totalTaskCount(tasksQuery.data) - tasks.length
    : 0;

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
    const counts = tasksQuery.data ? taskStatusCounts(tasksQuery.data) : {};
    for (const [rawStatus, count] of Object.entries(counts)) {
      const status = normalizeTaskStatus(rawStatus);
      if (status === "queued") queued += count;
      else if (isActiveTaskStatus(status)) running += count;
      if (status === "completed") completed += count;
      if (isFailedTaskStatus(status)) failed += count;
      if (!isActiveTaskStatus(status) && !isTerminalTaskStatus(status)) {
        attention += count;
      }
    }
    return { running, queued, completed, failed, attention };
  }, [tasksQuery.data]);

  const filteredTasks = useMemo(() => {
    const needle = query.trim().toLowerCase();
    return tasks
      .filter((task) => {
        const status = normalizeTaskStatus(task.status);
        const statusMatches =
          statusFilter === "all" ||
          (statusFilter === "active" && isActiveTaskStatus(status)) ||
          (statusFilter === "terminal" && isTerminalTaskStatus(task.status)) ||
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
        description="Background tasks with progress, logs and controls. The list polls /api/data/tasks and keeps finished tasks available for inspection."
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
        ) : filteredTasks.length === 0 && loadingAll ? (
          <Card>
            <CardBody>
              <Spinner label="Loading all tasks…" />
            </CardBody>
          </Card>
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
            {listsFinished && notLoaded > 0 ? (
              <div className="flex flex-wrap items-center justify-between gap-2 border-b border-border px-4 py-2 text-xs text-muted-foreground">
                <span>
                  Showing the {RECENT_FINISHED_TASKS} most recent finished tasks.{" "}
                  {notLoaded === 1
                    ? "1 older one is not loaded."
                    : `${notLoaded} older ones are not loaded.`}
                </span>
                {loadingAll ? (
                  <Spinner label="Loading all tasks…" />
                ) : (
                  <Button variant="outline" size="sm" onClick={() => setShowAll(true)}>
                    Load all
                  </Button>
                )}
              </div>
            ) : null}
            <CardBody className="p-0">
              <Table className="[&_td]:px-2 [&_th]:px-2">
                <THead>
                  <tr className="border-b border-border bg-muted/40 text-left text-[10px] uppercase tracking-wider text-muted-foreground">
                    <Th>Task</Th>
                    <Th>Type</Th>
                    <Th>Status</Th>
                    <Th>Progress</Th>
                    <Th>Created</Th>
                    <Th>Started</Th>
                    <Th>Finished</Th>
                    <Th>Duration</Th>
                    <Th align="right">Actions</Th>
                  </tr>
                </THead>
                <tbody>
                  {filteredTasks.map((task) => {
                    const taskId = task.id ?? "";
                    const expanded = expandedId === taskId;
                    const percent = taskProgressPercent(task);
                    const resultId = backtestResultId(task);
                    const key = taskId || `${task.name ?? "task"}-${task.created_at ?? "unknown"}`;
                    return (
                      <Fragment key={key}>
                        <Tr
                          className="cursor-pointer"
                          onClick={() => toggleExpanded(task)}
                        >
                          <Td className="h-12 whitespace-normal align-top">
                            <div className="flex min-w-[14rem] max-w-[26rem] items-start gap-2">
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
                          </Td>
                          <Td className="h-12 align-top">
                            <Badge>{taskTypeLabel(task)}</Badge>
                          </Td>
                          <Td className="h-12 align-top">
                            <StatusBadge
                              status={normalizeTaskStatus(task.status) || "unknown"}
                            />
                          </Td>
                          <Td className="h-12 align-top">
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
                          </Td>
                          <Td className="h-12 align-top whitespace-nowrap font-mono text-[11px] tabular-nums" title={formatTimestamp(task.created_at)}>
                            {formatRelativeTime(task.created_at)}
                          </Td>
                          <Td className="h-12 align-top whitespace-nowrap font-mono text-[11px] tabular-nums" title={formatTimestamp(task.started_at)}>
                            {formatRelativeTime(task.started_at)}
                          </Td>
                          <Td className="h-12 align-top whitespace-nowrap font-mono text-[11px] tabular-nums" title={formatTimestamp(task.completed_at || task.finished_at)}>
                            {formatRelativeTime(task.completed_at || task.finished_at)}
                          </Td>
                          <Td className="h-12 align-top font-mono text-[11px] tabular-nums">
                            {formatDuration(task.duration_seconds ?? task.elapsed_seconds)}
                          </Td>
                          <Td className="h-12 align-top">
                            <TaskActionButtons
                              task={task}
                              busy={busyTaskId === taskId}
                              onAction={(id, action) =>
                                taskMutation.mutate({ taskId: id, action })
                              }
                            />
                          </Td>
                        </Tr>
                        {expanded ? (
                          <Tr className="border-b border-border/60 bg-muted/20">
                            <Td colSpan={9} className="p-3">
                              <TaskLog task={task} expanded />
                            </Td>
                          </Tr>
                        ) : null}
                      </Fragment>
                    );
                  })}
                </tbody>
              </Table>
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