import { useEffect, useMemo, useState } from "react";
import { Link } from "react-router-dom";
import { Activity } from "lucide-react";

import { listDataTasks } from "../api/client";
import type { DataTaskStatusResponse } from "../api/types";
import { isActiveTaskStatus } from "../lib/taskStatus";

export function TaskManager({ collapsed = false }: { collapsed?: boolean } = {}) {
  const [tasks, setTasks] = useState<DataTaskStatusResponse[] | null>(null);

  useEffect(() => {
    let active = true;
    let intervalId = 0;

    const poll = async () => {
      try {
        const payload = await listDataTasks();
        if (!active) {
          return;
        }
        setTasks(payload.tasks || []);
      } catch {
        if (!active) {
          return;
        }
      }
    };

    void poll();
    intervalId = window.setInterval(() => {
      void poll();
    }, 3000);

    return () => {
      active = false;
      window.clearInterval(intervalId);
    };
  }, []);

  const activeTasks = useMemo(
    () => (tasks ?? []).filter((task) => isActiveTaskStatus(task.status)),
    [tasks],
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
  const summaryLabel = tasks === null ? "—" : `${runningCount} running · ${tasks.length} total`;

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
