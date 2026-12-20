import { useMemo, useState, type FormEvent } from "react";
import { useQuery } from "@tanstack/react-query";
import { useSearchParams } from "react-router-dom";
import {
  Plus,
  RefreshCw,
  Terminal,
  Trash2,
} from "lucide-react";

import { createService, deleteService, getLiveDashboard } from "../api/client";
import {
  useServiceLogs,
  useServices,
  useUpdateServiceStatus,
} from "../api/queries";
import type { Service, ServiceStatus } from "../api/types";
import { ConfirmDialog } from "../components/ConfirmDialog";
import { Modal } from "../components/Modal";
import { StatCard } from "../components/StatCard";
import { useToast } from "../components/toastContext";
import { describeError } from "../lib/errorMessage";
import { formatRelativeTime } from "../lib/taskView";
import {
  Badge,
  Button,
  ComingSoon,
  Card,
  CardBody,
  CardHeader,
  EmptyState,
  ErrorState,
  Field,
  FormSection,
  Input,
  KeyValueList,
  Notice,
  PageBody,
  PageHeader,
  Select,
  Skeleton,
  Spinner,
  Tabs,
  StatusBadge,
} from "../ui";

const SERVICE_STATUSES: ServiceStatus[] = ["running", "paused", "failed", "stopped"];

type ServiceTypeFilter = "all" | "scheduled_job" | "discord_bot";

function serviceTypeLabel(type: Service["type"]): string {
  return type === "discord_bot" ? "Discord bot" : "Scheduled job";
}

function ageLabel(seconds?: number | null): string {
  if (typeof seconds !== "number" || !Number.isFinite(seconds) || seconds < 0) {
    return "—";
  }
  return formatRelativeTime(new Date(Date.now() - seconds * 1000).toISOString());
}

function ServiceLogsDialog({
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

function ServiceCreateDialog({
  open,
  onClose,
  onCreated,
}: {
  open: boolean;
  onClose: () => void;
  onCreated: () => Promise<void>;
}) {
  const { showToast } = useToast();
  const [name, setName] = useState("");
  const [cron, setCron] = useState("0 0 * * 0");
  const [jobType, setJobType] = useState("weekly_data_refresh");
  const [submitting, setSubmitting] = useState(false);
  const [nameError, setNameError] = useState("");
  const [cronError, setCronError] = useState("");

  const reset = () => {
    setName("");
    setCron("0 0 * * 0");
    setJobType("weekly_data_refresh");
    setNameError("");
    setCronError("");
  };

  const handleSubmit = async (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    const trimmedName = name.trim();
    const trimmedCron = cron.trim();
    setNameError(trimmedName ? "" : "Name is required.");
    setCronError(trimmedCron ? "" : "Cron expression is required.");
    if (!trimmedName || !trimmedCron) return;

    setSubmitting(true);
    try {
      await createService({
        name: trimmedName,
        type: "scheduled_job",
        status: "stopped",
        config: { cron: trimmedCron, job_type: jobType.trim() || "scheduled_job" },
      });
      reset();
      onClose();
      await onCreated();
      showToast(`Scheduled job ${trimmedName} registered.`, "success");
    } catch (error) {
      showToast(describeError(error, "Could not create the scheduled job."), "error");
    } finally {
      setSubmitting(false);
    }
  };

  return (
    <Modal
      open={open}
      onClose={onClose}
      title="Add scheduled job"
      description="Register a recurring job in the services registry. This does not start a process."
      footer={
        <>
          <Button variant="outline" onClick={onClose} disabled={submitting}>
            Cancel
          </Button>
          <Button
            type="submit"
            form="service-create-form"
            disabled={submitting}
            icon={<Plus className="h-3.5 w-3.5" />}
          >
            {submitting ? "Creating…" : "Create job"}
          </Button>
        </>
      }
    >
      <form id="service-create-form" onSubmit={handleSubmit} className="flex flex-col gap-4">
        <FormSection title="Job" description="The registry stores the schedule; a supervisor is still required to run it.">
          <Field label="Name" required help="A short, unique label for this job." error={nameError}>
            {(id) => (
              <Input
                id={id}
                value={name}
                onChange={(event) => setName(event.target.value)}
                placeholder="weekly_data_refresh"
                autoComplete="off"
              />
            )}
          </Field>
          <Field
            label="Cron expression"
            required
            help="Standard five-field cron, e.g. 0 0 * * 0 for Sundays at midnight."
            error={cronError}
          >
            {(id) => (
              <Input
                id={id}
                value={cron}
                onChange={(event) => setCron(event.target.value)}
                spellCheck={false}
              />
            )}
          </Field>
          <Field
            label="Job type"
            help="Optional label stored in the service config (default: scheduled_job)."
          >
            {(id) => (
              <Input
                id={id}
                value={jobType}
                onChange={(event) => setJobType(event.target.value)}
                spellCheck={false}
              />
            )}
          </Field>
        </FormSection>
        <Notice tone="warning">
          Discord bots are retired and cannot be created. The API rejects
          type discord_bot because nothing runs them.
        </Notice>
      </form>
    </Modal>
  );
}

export function ServicesPage() {
  const { showToast } = useToast();
  const [searchParams, setSearchParams] = useSearchParams();
  const typeFilter = (searchParams.get("type") ?? "all") as ServiceTypeFilter;
  const servicesQuery = useServices();
  const statusMutation = useUpdateServiceStatus();
  const [addingOpen, setAddingOpen] = useState(false);
  const [logsService, setLogsService] = useState<Service | null>(null);
  const [deleteTarget, setDeleteTarget] = useState<Service | null>(null);
  const [deleting, setDeleting] = useState(false);

  const liveDashboard = useQuery({
    queryKey: ["live", "dashboard"],
    queryFn: getLiveDashboard,
    staleTime: 60_000,
    refetchInterval: 60_000,
    retry: 1,
  });
  const liveDashboardData = liveDashboard.data;

  const services = useMemo(() => servicesQuery.data ?? [], [servicesQuery.data]);

  const visibleServices = useMemo(() => {
    if (typeFilter === "all") return services;
    return services.filter((service) => service.type === typeFilter);
  }, [services, typeFilter]);

  const counts = useMemo(
    () => ({
      total: services.length,
      running: services.filter((service) => service.status === "running").length,
      paused: services.filter((service) => service.status === "paused").length,
      failed: services.filter((service) => service.status === "failed").length,
      stale: services.filter((service) => service.is_stale).length,
      retired: services.filter((service) => service.retired).length,
    }),
    [services],
  );

  const updateStatus = (service: Service, status: ServiceStatus) => {
    void statusMutation
      .mutateAsync({ serviceId: service.id, status })
      .then(() => {
        showToast(`${service.name} recorded as ${status}.`, "success");
      })
      .catch((error: unknown) => {
        showToast(
          describeError(error, "Could not update service status."),
          "error",
        );
      });
  };

  const confirmDelete = async () => {
    if (!deleteTarget) return;
    const target = deleteTarget;
    setDeleting(true);
    try {
      await deleteService(target.id);
      setDeleteTarget(null);
      await servicesQuery.refetch();
      showToast(`${target.name} deleted.`, "success");
    } catch (error) {
      showToast(describeError(error, "Could not delete the service."), "error");
    } finally {
      setDeleting(false);
    }
  };

  const changeFilter = (value: string) => {
    setSearchParams(
      (previous) => {
        const next = new URLSearchParams(previous);
        if (value === "all") next.delete("type");
        else next.set("type", value);
        return next;
      },
      { replace: true },
    );
  };

  return (
    <>
      <PageHeader
        title="Services"
        description="Scheduler and bot registry entries. Setting a status writes the registry row; it does not start or stop a process."
        actions={
          <>
            <Button
              variant="outline"
              size="sm"
              onClick={() => void servicesQuery.refetch()}
              disabled={servicesQuery.isFetching}
              icon={<RefreshCw className="h-3.5 w-3.5" />}
            >
              Refresh
            </Button>
            <Button
              size="sm"
              onClick={() => setAddingOpen(true)}
              icon={<Plus className="h-3.5 w-3.5" />}
            >
              Add scheduled job
            </Button>
          </>
        }
      >
        <Tabs<string>
          value={typeFilter}
          onChange={changeFilter}
          items={[
            { value: "all", label: "All", count: counts.total },
            {
              value: "scheduled_job",
              label: "Scheduled jobs",
              count: services.filter((service) => service.type === "scheduled_job").length,
            },
            {
              value: "discord_bot",
              label: "Discord bots (retired)",
              count: services.filter((service) => service.type === "discord_bot").length,
            },
          ]}
        />
      </PageHeader>

      <PageBody>
        <Notice tone="info">
          `/api/services` is a registry of status rows. A status change records
          the operator intent in that row; it does not start, stop or restart a
          process. Process control is not implemented on this backend.
        </Notice>

        <div className="grid grid-cols-2 gap-3 md:grid-cols-3 xl:grid-cols-6">
          <StatCard label="Registered" value={counts.total} format="number" />
          <StatCard label="Running" value={counts.running} format="number" />
          <StatCard label="Paused" value={counts.paused} format="number" />
          <StatCard label="Failed" value={counts.failed} format="number" />
          <StatCard label="Stale" value={counts.stale} format="number" />
          <StatCard label="Retired" value={counts.retired} format="number" />
        </div>

        <div className="grid gap-3 xl:grid-cols-2">
          <Card>
            <CardHeader
              title="Live runner"
              description="live dashboard"
              actions={
                liveDashboard.isSuccess ? (
                  <Badge tone="success">Live runner reachable</Badge>
                ) : liveDashboard.isError ? (
                  <Badge tone="warning">Heartbeat unknown</Badge>
                ) : (
                  <Badge tone="neutral">Checking…</Badge>
                )
              }
            />
            <CardBody>
              {liveDashboard.isLoading ? (
                <div className="flex flex-col gap-2">
                  <Skeleton className="h-4 w-1/3" />
                  <Skeleton className="h-4 w-1/2" />
                </div>
              ) : liveDashboard.isError ? (
                <ComingSoon
                  title="Live daemon heartbeat"
                  description="The live dashboard endpoint is unavailable, so daemon health cannot be confirmed."
                  needs="endpoint exposing daemon.heartbeat"
                  compact
                />
              ) : liveDashboardData ? (
                <div className="flex flex-col gap-2">
                  <div className="flex flex-wrap items-center gap-2">
                    <Badge tone="success">Live runner reachable</Badge>
                    <span className="text-xs text-muted-foreground">
                      Dashboard generated {formatRelativeTime(liveDashboardData.generated_at)}
                      {" · "}
                      {liveDashboardData.capital.active_account_count} active
                      account{liveDashboardData.capital.active_account_count === 1 ? "" : "s"}
                      {" · "}
                      {liveDashboardData.capital.active_strategy_count} active
                      strategy{liveDashboardData.capital.active_strategy_count === 1 ? "" : "s"}
                    </span>
                  </div>
                  <KeyValueList
                    columns={2}
                    items={[
                      {
                        label: "Generated at",
                        value: formatRelativeTime(liveDashboardData.generated_at),
                        title: liveDashboardData.generated_at,
                      },
                      {
                        label: "Accounts in payload",
                        value: liveDashboardData.accounts.length,
                      },
                      {
                        label: "Active strategies",
                        value: liveDashboardData.capital.active_strategy_count,
                      },
                      {
                        label: "Total equity",
                        value:
                          liveDashboardData.capital.total_equity == null
                            ? "—"
                            : liveDashboardData.capital.total_equity.toLocaleString(),
                      },
                    ]}
                  />
                  <p className="text-[11px] leading-snug text-muted-foreground">
                    This endpoint proves the live API responds. It is not a daemon
                    heartbeat; a heartbeat endpoint is still needed for liveness.
                  </p>
                </div>
              ) : (
                <Spinner label="Checking live runner…" />
              )}
            </CardBody>
          </Card>

          <Card>
            <CardHeader title="Process control" description="not implemented" />
            <CardBody>
              <ComingSoon
                title="Process control (start/stop/restart), CPU/memory, uptime"
                description="The services API is a registry of status rows; it cannot start, stop or restart a process or report resource use."
                needs="a supervisor API in the backend (e.g. systemd/supervisord bridge) — /api/services is a registry only"
              />
            </CardBody>
          </Card>
        </div>

        {servicesQuery.isLoading ? (
          <div className="grid gap-3 md:grid-cols-2 xl:grid-cols-3">
            {Array.from({ length: 3 }).map((_, index) => (
              <Card key={index}>
                <CardBody className="flex flex-col gap-2">
                  <Skeleton className="h-4 w-1/3" />
                  <Skeleton className="h-4 w-2/3" />
                  <Skeleton className="h-4 w-1/2" />
                </CardBody>
              </Card>
            ))}
          </div>
        ) : servicesQuery.isError ? (
          <ErrorState
            title="Could not load services"
            error={describeError(
              servicesQuery.error,
              "The services registry endpoint rejected the request.",
            )}
            action={
              <Button size="sm" onClick={() => void servicesQuery.refetch()}>
                Try again
              </Button>
            }
          />
        ) : visibleServices.length === 0 ? (
          <EmptyState
            title="No services to show"
            description="Register a scheduled job, or switch the filter to see retired Discord bot rows."
            action={
              <Button size="sm" onClick={() => setAddingOpen(true)} icon={<Plus className="h-3.5 w-3.5" />}>
                Add scheduled job
              </Button>
            }
          />
        ) : (
          <div className="grid gap-3 md:grid-cols-2 xl:grid-cols-3">
            {visibleServices.map((service) => (
              <ServiceCard
                key={service.id}
                service={service}
                pending={statusMutation.isPending}
                onStatus={updateStatus}
                onLogs={() => setLogsService(service)}
                onDelete={() => setDeleteTarget(service)}
              />
            ))}
          </div>
        )}
      </PageBody>

      <ServiceCreateDialog
        open={addingOpen}
        onClose={() => setAddingOpen(false)}
        onCreated={async () => {
          await servicesQuery.refetch();
        }}
      />

      {logsService ? (
        <ServiceLogsDialog
          service={logsService}
          onClose={() => setLogsService(null)}
        />
      ) : null}

      <ConfirmDialog
        open={Boolean(deleteTarget)}
        onClose={() => setDeleteTarget(null)}
        onConfirm={confirmDelete}
        title="Delete service"
        message={`Delete the registry entry for ${deleteTarget?.name ?? "this service"}? This does not stop any process.`}
        confirmLabel="Delete"
        busy={deleting}
        busyLabel="Deleting…"
      />
    </>
  );
}

function ServiceCard({
  service,
  pending,
  onStatus,
  onLogs,
  onDelete,
}: {
  service: Service;
  pending: boolean;
  onStatus: (service: Service, status: ServiceStatus) => void;
  onLogs: () => void;
  onDelete: () => void;
}) {
  return (
    <Card>
      <CardHeader
        title={service.name}
        description={serviceTypeLabel(service.type)}
        actions={
          <div className="flex flex-wrap justify-end gap-1">
            <StatusBadge status={service.status} />
            {service.retired ? <Badge tone="neutral">Retired</Badge> : null}
            {service.is_stale ? (
              <Badge tone="warning" title="No activity for over 120 seconds">
                Stale
              </Badge>
            ) : null}
          </div>
        }
      />
      <CardBody className="flex flex-col gap-3">
        <div className="flex flex-wrap items-center gap-2">
          <Badge>{serviceTypeLabel(service.type)}</Badge>
          <Badge tone="neutral">{service.status}</Badge>
          <Badge tone="neutral">{service.id.slice(0, 8)}</Badge>
        </div>

        <KeyValueList
          columns={2}
          items={[
            {
              label: "Last activity",
              value: formatRelativeTime(service.last_activity),
              title: service.last_activity ?? undefined,
            },
            {
              label: "Last attempt",
              value: formatRelativeTime(service.last_attempt_at),
              title: service.last_attempt_at ?? undefined,
            },
            {
              label: "Activity age",
              value: ageLabel(service.last_activity_age_seconds),
            },
            {
              label: "Attempt age",
              value: ageLabel(service.last_attempt_age_seconds),
            },
            {
              label: "Created",
              value: formatRelativeTime(service.created_at),
              title: service.created_at,
            },
          ]}
        />

        {service.is_stale ? (
          <Notice tone="warning">
            This registry entry has not updated in over 120 seconds. Staleness is
            a registry signal; it is not proof that the process is stopped.
          </Notice>
        ) : null}

        <details className="flex flex-col gap-2">
          <summary className="cursor-pointer text-xs font-medium text-muted-foreground hover:text-foreground">
            Config
          </summary>
          <pre className="max-h-48 overflow-auto rounded-md border border-border bg-muted/40 p-2 font-mono text-[11px] leading-relaxed">
            {JSON.stringify(service.config ?? {}, null, 2)}
          </pre>
        </details>

        <div className="flex flex-wrap items-center gap-2">
          <Button variant="outline" size="sm" onClick={onLogs} icon={<Terminal className="h-3.5 w-3.5" />}>
            Logs
          </Button>
          <Button
            variant="danger"
            size="sm"
            onClick={onDelete}
            disabled={pending}
            icon={<Trash2 className="h-3.5 w-3.5" />}
          >
            Delete
          </Button>
        </div>

        <Field
          label="Set recorded status"
          help="Changes the registry entry only; it does not start or stop the process."
        >
          {(id) => (
            <Select
              id={id}
              value={service.status}
              disabled={pending}
              onChange={(event) => onStatus(service, event.target.value as ServiceStatus)}
            >
              {SERVICE_STATUSES.map((status) => (
                <option key={status} value={status}>
                  {status}
                </option>
              ))}
            </Select>
          )}
        </Field>
      </CardBody>
    </Card>
  );
}