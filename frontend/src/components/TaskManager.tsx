import { useEffect, useMemo, useState } from "react";
import { Link } from "react-router-dom";
import { Activity } from "lucide-react";

import { listDataTasks } from "../api/client";
import type { DataTaskListResponse } from "../api/types";
import { startPolling } from "../lib/poll";
import { isActiveTaskStatus } from "../lib/taskStatus";
import { totalTaskCount } from "../lib/taskView";

export function TaskManager({ collapsed = false }: { collapsed?: boolean } = {}) {
  const [payload, setPayload] = useState<DataTaskListResponse | null>(null);

  useEffect(() => {
    let active = true;

    const poll = async () => {
      try {
        // Only open tasks are listed here; the total comes from the counts.
        const next = await listDataTasks(0);
        if (!active) {
          return;
        }
        setPayload(next);
      } catch {
        if (!active) {
          return;
        }
      }
    };

    const stopPolling = startPolling(poll, 3000);

    return () => {
      active = false;
      stopPolling();
    };
  }, []);

  const activeTasks = useMemo(
    () => (payload?.tasks ?? []).filter((task) => isActiveTaskStatus(task.status)),
    [payload],
  );
  const runningCount = useMemo(
    () =>
      activeTasks.filter((task) =>
        ["queued", "starting", "running"].includes(
          String(task.status || "").toLowerCase(),
        ),
      ).length,
    [activeTasks],
  );
  const summaryLabel =
    payload === null ? "—" : `${runningCount} running · ${totalTaskCount(payload)} total`;

  return (
    <Link
      to="/tasks"
      title={`Tasks: ${summaryLabel}`}
      className={`flex items-center gap-2 rounded-md px-2 py-1.5 text-xs text-muted-foreground hover:bg-sidebar-accent hover:text-foreground ${
        collapsed ? "justify-center" : ""
      }`}
    >
      <span className="relative inline-flex">
        <Activity size={14} className={runningCount > 0 ? "text-primary" : undefined} />
        {runningCount > 0 ? (
          <span className="absolute -right-1 -top-1 h-1.5 w-1.5 rounded-full bg-primary" />
        ) : null}
      </span>
      {collapsed ? null : (
        <>
          <span>Tasks</span>
          <span className="ml-auto font-mono text-[10px]">{summaryLabel}</span>
        </>
      )}
    </Link>
  );
}
