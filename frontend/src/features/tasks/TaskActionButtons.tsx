import { Pause, Play, RefreshCw, Square } from "lucide-react";

import type { DataTaskStatusResponse } from "../../api/types";
import { Button } from "../../ui";

export type TaskAction = "pause" | "resume" | "cancel" | "restart";

interface TaskActionButtonsProps {
  task: DataTaskStatusResponse;
  busy: boolean;
  onAction: (taskId: string, action: TaskAction) => void;
}

/** The four task controls the backend exposes; disabled flags come from it. */
export function TaskActionButtons({
  task,
  busy,
  onAction,
}: TaskActionButtonsProps) {
  const taskId = task.id ?? "";
  const run = (action: TaskAction) => {
    if (taskId) onAction(taskId, action);
  };

  return (
    <div
      className="flex flex-wrap justify-end gap-1"
      // Keep clicks and key presses on the buttons from toggling the task row.
      onClick={(event) => event.stopPropagation()}
      onKeyDown={(event) => event.stopPropagation()}
      role="group"
    >
      {task.can_pause ? (
        <Button
          variant="outline"
          size="sm"
          disabled={busy}
          onClick={() => run("pause")}
          icon={<Pause className="h-3.5 w-3.5" />}
        >
          Pause
        </Button>
      ) : null}
      {task.can_resume ? (
        <Button
          variant="outline"
          size="sm"
          disabled={busy}
          onClick={() => run("resume")}
          icon={<Play className="h-3.5 w-3.5" />}
        >
          Resume
        </Button>
      ) : null}
      {task.can_cancel ? (
        <Button
          variant="danger"
          size="sm"
          disabled={busy}
          onClick={() => run("cancel")}
          icon={<Square className="h-3.5 w-3.5" />}
        >
          Cancel
        </Button>
      ) : null}
      {task.can_restart ? (
        <Button
          variant="outline"
          size="sm"
          disabled={busy}
          onClick={() => run("restart")}
          icon={<RefreshCw className="h-3.5 w-3.5" />}
        >
          Restart
        </Button>
      ) : null}
    </div>
  );
}