import { useEffect, useState } from "react";
import { Link } from "react-router-dom";
import { Activity } from "lucide-react";

import { getDataTaskCounts } from "../api/client";
import type { DataTaskListResponse } from "../api/types";
import { startPolling } from "../lib/poll";
import { runningTaskCount, totalTaskCount } from "../lib/taskView";

export function TaskManager({ collapsed = false }: { collapsed?: boolean } = {}) {
  const [payload, setPayload] = useState<DataTaskListResponse | null>(null);

  useEffect(() => {
    let active = true;

    const poll = async () => {
      try {
        // Every page polls this, so it must not carry the task list.
        const next = await getDataTaskCounts();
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

  const runningCount = payload === null ? 0 : runningTaskCount(payload);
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
