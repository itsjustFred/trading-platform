import { Download, RefreshCw } from "lucide-react";

import type { MissingOHLCVDetail } from "../../api/types";
import { Button, Notice } from "../../ui";
import { sourceButtonLabel } from "../../lib/tradeReplay";

interface MissingOhlcvPanelProps {
  missing: MissingOHLCVDetail;
  downloadStatus: string;
  downloadTaskId: string | null;
  downloadError: string;
  onDownload: () => void;
  onReload: () => void;
}

/**
 * The replay cannot draw without bars for this symbol. The download is offered,
 * never started: it runs only when the user presses the button.
 */
export function MissingOhlcvPanel({
  missing,
  downloadStatus,
  downloadTaskId,
  downloadError,
  onDownload,
  onReload,
}: Readonly<MissingOhlcvPanelProps>) {
  const alternatives = missing.alternative_sources?.length
    ? ` Alternatives: ${missing.alternative_sources.join(", ")}.`
    : "";
  const downloading = downloadStatus === "starting" || downloadStatus === "running";

  return (
    <div data-testid="missing-ohlcv" className="flex flex-col gap-3 p-6">
      <Notice tone="danger">
        <span className="font-medium">
          No OHLCV data for {missing.symbol} {missing.timeframe} in the store.
        </span>{" "}
        Suggested source: {missing.suggested_source}.{alternatives}
      </Notice>
      <div className="flex flex-wrap items-center gap-2">
        <Button
          variant="success"
          data-testid="missing-data-download-btn"
          onClick={onDownload}
          disabled={downloading}
          icon={<Download className="h-3.5 w-3.5" />}
        >
          {sourceButtonLabel(missing.suggested_source)}
        </Button>
        <Button variant="outline" data-testid="missing-data-reload-btn" onClick={onReload} icon={<RefreshCw className="h-3.5 w-3.5" />}>
          Reload replay
        </Button>
      </div>
      <div className="text-xs text-muted-foreground">
        {downloadTaskId
          ? `Download task ${downloadTaskId} status: ${downloadStatus}`
          : "No download is running. Press the button above to start one."}
      </div>
      {downloadError ? <div className="text-xs text-destructive">{downloadError}</div> : null}
    </div>
  );
}
