import type { LiveSignalLog, LiveSignalRejection } from "../../api/types";
import { refusalStageLabel, type SignalLogEntry } from "../../lib/liveSignalRefusals";
import { stringifyUnknownValue } from "../../lib/unknownValue";
import { StatusBadge, Table, Td, Th, THead, Tr, type Tone } from "../../ui";
import { formatLiveTime } from "../live/liveFormat";

/** Signals with their execution status, and refused signals. A broker close shows as "Broker". */
export function LiveSignalLogTable({
  entries,
  loading,
}: Readonly<{ entries: SignalLogEntry[]; loading: boolean }>) {
  return (
    <div className="flex flex-col">
      <div className="max-h-[350px] overflow-y-auto rounded-md border border-border">
        <Table>
          <THead>
            <tr>
              <Th>Time (UTC)</Th>
              <Th>Source</Th>
              <Th>Signal</Th>
              <Th>Symbol</Th>
              <Th>Status</Th>
              <Th>Message</Th>
            </tr>
          </THead>
          <tbody>
            {entries.map((entry) =>
              entry.kind === "refused" ? (
                <RefusedRow key={entry.key} refusal={entry.refusal} />
              ) : (
                <SignalRow key={entry.key} signal={entry.signal} />
              ),
            )}
          </tbody>
        </Table>
      </div>
      {loading ? <div className="pt-2 text-xs text-muted-foreground">Refreshing signal log…</div> : null}
    </div>
  );
}

function SignalRow({ signal }: Readonly<{ signal: LiveSignalLog }>) {
  return (
    <Tr>
      <Td className="font-mono tabular-nums text-muted-foreground">
        {formatLiveTime(signal.signal_timestamp)}
      </Td>
      <Td>{sourceLabel(signal.source)}</Td>
      <Td className="font-medium">{String(signal.action || "").toUpperCase()}</Td>
      <Td className="font-mono">{signal.symbol}</Td>
      <Td>
        <StatusBadge
          status={signal.status}
          tone={signalStatusTone(signal.status)}
          title={signal.status === "Waiting" ? "Waiting for the candle close" : undefined}
        />
        {signal.status === "Waiting" && signal.waiting_countdown_seconds != null ? (
          <span className="ml-1.5 font-mono text-[11px] text-muted-foreground">
            {formatCountdown(signal.waiting_countdown_seconds)}
          </span>
        ) : null}
      </Td>
      <Td className="whitespace-normal text-muted-foreground">
        {signal.raw_message ||
          stringifyUnknownValue(
            signal.signal_metadata?.discord_content ?? signal.signal_metadata?.source,
          ) ||
          "—"}
      </Td>
    </Tr>
  );
}

/** This attempt placed no order, so the row shows the reason instead of an order status. */
function RefusedRow({ refusal }: Readonly<{ refusal: LiveSignalRejection }>) {
  return (
    <Tr className="bg-destructive/5">
      <Td className="font-mono tabular-nums text-muted-foreground">
        {formatLiveTime(refusal.timestamp)}
      </Td>
      <Td className="text-muted-foreground">—</Td>
      <Td className="font-medium text-muted-foreground">{refusal.action.toUpperCase()}</Td>
      <Td className="font-mono">{refusal.symbol}</Td>
      <Td>
        <StatusBadge status="Refused" tone="danger" title="Refused: this attempt placed no order" />
      </Td>
      <Td className="py-1.5">
        {/* On the div: `Td` sets nowrap itself, and that wins over a class passed to it. */}
        <div className="break-words whitespace-normal">{refusal.reason || "No reason recorded"}</div>
        <div className="text-[11px] text-muted-foreground">
          {refusalStageLabel(refusal.stage)}
          {refusal.rule ? (
            <>
              {" · rule "}
              <span className="font-mono">{refusal.rule}</span>
            </>
          ) : null}
        </div>
      </Td>
    </Tr>
  );
}

function sourceLabel(source: string): string {
  if (source === "discord") return "Discord";
  if (source === "broker_close") return "Broker";
  return "Internal";
}

function signalStatusTone(status: string): Tone {
  const normalized = status.toLowerCase();
  if (normalized === "filled" || normalized === "executed") return "success";
  if (normalized === "failed") return "danger";
  if (normalized === "waiting") return "warning";
  return "neutral";
}

function formatCountdown(totalSeconds: number): string {
  const seconds = Math.max(0, Math.floor(totalSeconds));
  const mins = Math.floor(seconds / 60);
  const secs = seconds % 60;
  return `${String(mins).padStart(2, "0")}:${String(secs).padStart(2, "0")}`;
}
