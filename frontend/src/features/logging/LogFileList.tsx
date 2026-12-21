import { Card, CardBody, CardHeader, Badge, cn } from "../../ui";
import { countLogFiles, logAreaOf } from "../../lib/logAreas.ts";
import { formatLogModified, formatLogSize } from "../../lib/logLines.ts";

export interface LogFileRow {
  name: string;
  sizeBytes: number | null;
  modified: string | null;
}

/** Left pane: every log file the backend lists, with size and last write. */
export function LogFileList({
  files,
  activeFile,
  aggregateName,
  onSelect,
}: Readonly<{
  files: readonly LogFileRow[];
  activeFile: string;
  aggregateName: string;
  onSelect: (name: string) => void;
}>) {
  return (
    <Card className="flex min-h-0 flex-col overflow-hidden">
      <CardHeader
        title="Files"
        description={`${countLogFiles(files.map((file) => file.name), aggregateName)}`}
      />
      <CardBody className="min-h-0 flex-1 overflow-y-auto p-1">
        {files.length === 0 ? (
          <p className="p-3 text-xs text-muted-foreground">No log files in this area.</p>
        ) : (
          <ul className="flex flex-col gap-px">
            {files.map((file) => {
              const active = file.name === activeFile;
              const isAggregate = file.name === aggregateName;
              return (
                <li key={file.name}>
                  <button
                    type="button"
                    aria-current={active ? "true" : undefined}
                    onClick={() => onSelect(file.name)}
                    className={cn(
                      "flex w-full cursor-pointer flex-col gap-1 rounded px-3 py-2 text-left transition-colors hover:bg-accent/60",
                      active && "bg-accent text-foreground",
                    )}
                  >
                    <span className="flex items-center justify-between gap-2">
                      <span className="truncate font-mono text-xs">
                        {isAggregate ? "All logs" : file.name}
                      </span>
                      {isAggregate ? null : (
                        <Badge tone="neutral">{logAreaOf(file.name)}</Badge>
                      )}
                    </span>
                    <span className="flex items-center justify-between font-mono text-[10px] tabular-nums text-muted-foreground">
                      <span>{formatLogSize(file.sizeBytes)}</span>
                      <span>{formatLogModified(file.modified)}</span>
                    </span>
                  </button>
                </li>
              );
            })}
          </ul>
        )}
      </CardBody>
    </Card>
  );
}
