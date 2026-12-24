import type { LiveSignalLog, LiveSignalRejection } from "../../api/types";
import { describeError } from "../../lib/errorMessage";
import { signalLogEntries } from "../../lib/liveSignalRefusals";
import { EmptyState, Notice } from "../../ui";
import { LiveSignalLogTable } from "./LiveSignalLogTable";

/** The signal log with the refused signals in it. `refusals` is undefined until loaded. */
export function LiveSignalLogSection({
  signals,
  signalsFetching,
  refusals,
  refusalsError,
}: Readonly<{
  signals: LiveSignalLog[];
  signalsFetching: boolean;
  refusals: LiveSignalRejection[] | undefined;
  refusalsError: Error | null;
}>) {
  const entries = signalLogEntries(signals, refusals ?? []);
  const refusalsLoading = refusals === undefined && refusalsError === null;
  return (
    <>
      {refusalsError ? (
        <div role="alert" className="pb-3">
          <Notice tone="danger">
            Refused signals could not be {refusals === undefined ? "loaded" : "refreshed"}:{" "}
            {describeError(refusalsError, "request failed")}
          </Notice>
        </div>
      ) : null}
      {entries.length === 0 ? (
        <EmptyState
          title="No signal entries"
          description={
            refusalsLoading
              ? "Loading refused signals…"
              : refusalsError
                ? undefined
                : "No refused signals either."
          }
        />
      ) : (
        <>
          <LiveSignalLogTable entries={entries} loading={signalsFetching} />
          {refusalsLoading ? (
            <div className="pt-2 text-xs text-muted-foreground">Loading refused signals…</div>
          ) : null}
        </>
      )}
    </>
  );
}
