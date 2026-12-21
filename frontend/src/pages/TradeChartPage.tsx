import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { Link, useNavigate, useParams } from "react-router-dom";
import { ArrowLeft, Maximize2, Minimize2 } from "lucide-react";

import {
  ApiError,
  downloadData,
  getBacktestInfo,
  getBacktestReplay,
  getDataTask,
} from "../api/client";
import type {
  BacktestInfo,
  BacktestReplayResponse,
  IndicatorPoint,
  MissingOHLCVDetail,
  Trade,
} from "../api/types";
import { TradingViewChart } from "../components/TradingViewChart";
import { describeError } from "../lib/errorMessage";
import {
  buildRiskMathNarrative,
  indicatorIsPanel,
  isMissingOHLCVDetail,
  isTradeRiskMath,
  resolveRequestedTradeNr,
  sanitizeIndicatorPoints,
  sanitizeOHLCVBars,
} from "../lib/tradeReplay";
import { isTerminalTaskStatus } from "../lib/taskStatus";
import {
  Button,
  ButtonLink,
  Card,
  CardBody,
  CardHeader,
  EmptyState,
  ErrorState,
  PageBody,
  PageHeader,
  Spinner,
} from "../ui";
import { MissingOhlcvPanel } from "../features/trade-viewer/MissingOhlcvPanel";
import { TradeContextPanel } from "../features/trade-viewer/TradeContextPanel";
import { TradeReplayControls } from "../features/trade-viewer/TradeReplayControls";
import { TradeSummaryCards } from "../features/trade-viewer/TradeSummaryCards";

export function TradeChartPage() {
  const { id, nr } = useParams<{ id: string; nr: string }>();
  const navigate = useNavigate();

  const [info, setInfo] = useState<BacktestInfo | null>(null);
  const [replay, setReplay] = useState<BacktestReplayResponse | null>(null);
  const [trades, setTrades] = useState<Trade[]>([]);
  const [currentNr, setCurrentNr] = useState(Number.parseInt(nr || "1", 10));
  const [isLoading, setIsLoading] = useState(true);
  const [loadError, setLoadError] = useState("");
  // The replay endpoint answers 404 MISSING_OHLCV when the store has no bars for
  // the symbol. That is a state to explain and offer a download for, not an error.
  const [loadMissing, setLoadMissing] = useState<MissingOHLCVDetail | null>(null);
  const [isPlaying, setIsPlaying] = useState(false);
  const [isFullscreen, setIsFullscreen] = useState(false);

  const [downloadTaskId, setDownloadTaskId] = useState<string | null>(null);
  const [downloadStatus, setDownloadStatus] = useState<string>("idle");
  const [downloadError, setDownloadError] = useState<string>("");

  const currentNrRef = useRef(currentNr);
  const viewportRef = useRef<HTMLDivElement>(null);
  const shouldAutoFocusTradeRef = useRef(true);

  const loadReplay = useCallback(
    async (requestedNr?: number) => {
      if (!id) return;
      setIsLoading(true);
      setLoadError("");
      setLoadMissing(null);
      try {
        const [replayPayload, infoPayload] = await Promise.all([
          getBacktestReplay(id),
          getBacktestInfo(id),
        ]);
        setReplay(replayPayload);
        setTrades(replayPayload.trades || []);
        setInfo(infoPayload);
        const { nr: resolvedNr } = resolveRequestedTradeNr(
          replayPayload.trades || [],
          requestedNr,
          currentNrRef.current,
        );
        setCurrentNr(resolvedNr);
        if (resolvedNr !== requestedNr) {
          window.history.replaceState(
            window.history.state,
            "",
            `/backtests/${id}/trade/${resolvedNr}`,
          );
        }
      } catch (err: unknown) {
        setReplay(null);
        setTrades([]);
        if (err instanceof ApiError && isMissingOHLCVDetail(err.detail)) {
          setLoadMissing(err.detail);
        } else {
          setLoadError(describeError(err, "Could not load replay data"));
        }
      } finally {
        setIsLoading(false);
      }
    },
    [id],
  );

  useEffect(() => {
    const parsed = Number.parseInt(nr || "1", 10);
    shouldAutoFocusTradeRef.current = true;
    loadReplay(Number.isNaN(parsed) ? undefined : parsed);
  }, [id, nr, loadReplay]);

  useEffect(() => {
    const parsed = Number.parseInt(nr || "1", 10);
    if (!Number.isNaN(parsed)) {
      if (parsed !== currentNrRef.current) {
        shouldAutoFocusTradeRef.current = true;
      }
      setCurrentNr(parsed);
    }
  }, [nr]);

  useEffect(() => {
    currentNrRef.current = currentNr;
  }, [currentNr]);

  useEffect(() => {
    const onFullscreenChange = () => {
      setIsFullscreen(document.fullscreenElement === viewportRef.current);
    };
    document.addEventListener("fullscreenchange", onFullscreenChange);
    return () =>
      document.removeEventListener("fullscreenchange", onFullscreenChange);
  }, []);

  const tradeNumbers = useMemo(
    () => trades.map((trade) => trade.nr).sort((left, right) => left - right),
    [trades],
  );

  const currentTrade = useMemo(
    () => trades.find((trade) => trade.nr === currentNr) || null,
    [trades, currentNr],
  );

  const currentSymbol = currentTrade?.symbol || replay?.primary_symbol || "";

  const symbolTrades = useMemo(
    () => trades.filter((trade) => trade.symbol === currentSymbol),
    [trades, currentSymbol],
  );

  const rawSymbolOHLCV = useMemo(
    () => replay?.ohlcv_by_symbol?.[currentSymbol] || [],
    [replay, currentSymbol],
  );

  const symbolOHLCV = useMemo(
    () => sanitizeOHLCVBars(rawSymbolOHLCV),
    [rawSymbolOHLCV],
  );
  const symbolTimeSet = useMemo(
    () => new Set(symbolOHLCV.map((bar) => bar.time)),
    [symbolOHLCV],
  );

  // A replay can report the gap in its own payload, or the endpoint can refuse
  // outright; both leave the same "missing" state for the page to explain.
  const missingData = useMemo(
    () => replay?.missing_ohlcv?.[currentSymbol] ?? loadMissing ?? null,
    [replay, currentSymbol, loadMissing],
  );

  const sanitizedIndicators = useMemo(() => {
    return (replay?.indicators || [])
      .filter((indicator) => Array.isArray(indicator.data))
      .map((indicator) => ({
        ...indicator,
        data: sanitizeIndicatorPoints(indicator.data, symbolTimeSet),
      }))
      .filter((indicator) => indicator.data.length > 0);
  }, [replay, symbolTimeSet]);

  const chartIndicators = useMemo(
    () =>
      sanitizedIndicators.map((indicator) => ({
        name: indicator.name,
        data: indicator.data.map((point: IndicatorPoint) => ({
          time: point.time,
          value: point.value,
        })),
        color: indicator.style?.color || indicator.color,
        panel: indicatorIsPanel(indicator) ? "separate" : "main",
      })),
    [sanitizedIndicators],
  );

  const hasSeparateIndicators = useMemo(
    () => chartIndicators.some((indicator) => indicator.panel === "separate"),
    [chartIndicators],
  );

  const chartVolumeData = useMemo(
    () =>
      symbolOHLCV.map((bar) => ({
        time: bar.time,
        value: bar.volume || 0,
        color:
          bar.close >= bar.open
            ? "rgba(63,185,80,0.22)"
            : "rgba(248,81,73,0.22)",
      })),
    [symbolOHLCV],
  );

  const chartTrades = useMemo(
    () =>
      symbolTrades.map((trade) => ({
        id: trade.nr,
        nr: trade.nr,
        symbol: trade.symbol,
        direction: trade.direction,
        entry_time: trade.entry_time,
        entry_price: trade.entry_price,
        quantity: trade.quantity,
        position_size: trade.position_size,
        exit_reason: trade.exit_reason,
        exit_time: trade.exit_time,
        exit_price: trade.exit_price,
        exits: (trade.exits || []).map((exit) => ({
          time: exit.time,
          price: exit.price,
          pnl: exit.pnl,
          reason: exit.reason,
        })),
        pnl: trade.pnl,
      })),
    [symbolTrades],
  );

  const chartFocusTime = useMemo(() => {
    if (!currentTrade || !shouldAutoFocusTradeRef.current) {
      return null;
    }
    return currentTrade.entry_time;
  }, [currentTrade]);

  useEffect(() => {
    if (!currentTrade || !shouldAutoFocusTradeRef.current) {
      return;
    }
    const frame = window.requestAnimationFrame(() => {
      shouldAutoFocusTradeRef.current = false;
    });
    return () => window.cancelAnimationFrame(frame);
  }, [currentTrade]);

  const chartHeight = useMemo(() => {
    if (isFullscreen) {
      return Math.max(560, Math.floor(window.innerHeight * 0.74));
    }
    return hasSeparateIndicators ? 640 : 540;
  }, [isFullscreen, hasSeparateIndicators]);

  const riskMath = useMemo(() => {
    const candidate = currentTrade?.meta?.risk_math;
    return isTradeRiskMath(candidate) ? candidate : null;
  }, [currentTrade]);

  const riskMathEntries = useMemo(() => {
    if (!riskMath) {
      return [];
    }
    return Object.entries(riskMath)
      .filter(([, value]) => value !== undefined && value !== null)
      .sort(([left], [right]) => left.localeCompare(right));
  }, [riskMath]);

  const riskMathNarrative = useMemo(() => {
    if (!riskMath) {
      return "";
    }
    return buildRiskMathNarrative(riskMath);
  }, [riskMath]);

  const tradeContextEntries = useMemo(() => {
    const meta = currentTrade?.meta;
    if (!meta || typeof meta !== "object") {
      return [];
    }
    return Object.entries(meta as Record<string, unknown>)
      .filter(([key]) => key !== "risk_math")
      .filter(([, value]) => value !== undefined && value !== null)
      .sort(([left], [right]) => left.localeCompare(right));
  }, [currentTrade]);

  const goToTradeNumber = useCallback(
    (tradeNr: number) => {
      if (!id) return;
      shouldAutoFocusTradeRef.current = true;
      setCurrentNr(tradeNr);
      window.history.replaceState(
        window.history.state,
        "",
        `/backtests/${id}/trade/${tradeNr}`,
      );
    },
    [id],
  );

  const goToPreviousTrade = useCallback((): boolean => {
    const idx = tradeNumbers.indexOf(currentNr);
    if (idx <= 0) {
      return false;
    }
    goToTradeNumber(tradeNumbers[idx - 1]);
    return true;
  }, [tradeNumbers, currentNr, goToTradeNumber]);

  const goToNextTrade = useCallback((): boolean => {
    const idx = tradeNumbers.indexOf(currentNr);
    if (idx < 0 || idx >= tradeNumbers.length - 1) {
      return false;
    }
    goToTradeNumber(tradeNumbers[idx + 1]);
    return true;
  }, [tradeNumbers, currentNr, goToTradeNumber]);

  const toggleFullscreen = useCallback(async () => {
    const target = viewportRef.current;
    if (!target) return;

    if (document.fullscreenElement === target) {
      await document.exitFullscreen();
      return;
    }
    if (!document.fullscreenElement) {
      await target.requestFullscreen();
    }
  }, []);

  useEffect(() => {
    if (!isPlaying) return;
    const timer = window.setInterval(() => {
      const moved = goToNextTrade();
      if (!moved) {
        setIsPlaying(false);
      }
    }, 1300);
    return () => window.clearInterval(timer);
  }, [isPlaying, goToNextTrade]);

  useEffect(() => {
    const handler = (event: KeyboardEvent) => {
      const target = event.target as HTMLElement | null;
      const typing =
        target &&
        (target.tagName === "INPUT" ||
          target.tagName === "TEXTAREA" ||
          target.tagName === "SELECT" ||
          target.isContentEditable);
      if (typing) return;

      if (event.key === "ArrowLeft") {
        event.preventDefault();
        goToPreviousTrade();
        return;
      }
      if (event.key === "ArrowRight") {
        event.preventDefault();
        goToNextTrade();
        return;
      }
      if (event.code === "Space") {
        event.preventDefault();
        setIsPlaying((value) => !value);
        return;
      }
      if (event.key === "Escape") {
        setIsPlaying(false);
        if (document.fullscreenElement === viewportRef.current) {
          document.exitFullscreen().catch(() => undefined);
        } else if (id) {
          navigate(`/backtests/${id}`);
        }
      }
    };
    window.addEventListener("keydown", handler);
    return () => window.removeEventListener("keydown", handler);
  }, [goToPreviousTrade, goToNextTrade, id, navigate]);

  useEffect(() => {
    if (!downloadTaskId) return;
    if (isTerminalTaskStatus(downloadStatus)) return;

    const interval = window.setInterval(() => {
      getDataTask(downloadTaskId)
        .then((task) => {
          const status = (task.status || "running").toLowerCase();
          setDownloadStatus(status);
          if (status === "failed") {
            setDownloadError(task.log || "Download failed");
          }
        })
        .catch((err: unknown) => {
          setDownloadStatus("failed");
          setDownloadError(
            describeError(err, "Could not read download task status"),
          );
        });
    }, 1500);

    return () => window.clearInterval(interval);
  }, [downloadTaskId, downloadStatus]);

  useEffect(() => {
    if (downloadStatus !== "completed") return;
    setDownloadTaskId(null);
    setDownloadStatus("idle");
    loadReplay(currentNrRef.current);
  }, [downloadStatus, loadReplay]);

  // Only ever called from the button: the download is offered, never started on load.
  const triggerMissingDataDownload = async () => {
    if (!missingData) {
      return;
    }
    const request = missingData.download_request;
    const source =
      request?.source || missingData.suggested_source || "dukascopy";
    const symbols = request?.symbols || missingData.symbol;
    const timeframes = request?.timeframes || missingData.timeframe;
    const start = request?.start || info?.timeframe?.start || "";
    const end = request?.end || info?.timeframe?.end || "";

    setDownloadStatus("starting");
    setDownloadError("");
    try {
      const started = await downloadData({
        source,
        symbols,
        timeframes,
        start,
        end,
      });
      setDownloadTaskId(started.task_id);
      setDownloadStatus(started.status || "running");
    } catch (err) {
      setDownloadStatus("failed");
      setDownloadError(
        describeError(err, "Could not start download"),
      );
    }
  };

  const displaySymbol = currentSymbol || missingData?.symbol || "—";
  const displayTimeframe = replay?.timeframe || missingData?.timeframe || "—";
  const tradePosition = tradeNumbers.indexOf(currentNr);

  let chartBody: React.ReactElement;
  if (symbolOHLCV.length > 0) {
    chartBody = (
      <TradingViewChart
        ohlcData={symbolOHLCV}
        volumeData={chartVolumeData}
        trades={chartTrades}
        indicators={chartIndicators}
        height={chartHeight}
        dataTestId="trade-chart-canvas"
        activeTradeId={currentTrade?.nr ?? null}
        focusTradeTime={chartFocusTime}
        showToolbar
        isFullscreen={isFullscreen}
        onToggleFullscreen={toggleFullscreen}
      />
    );
  } else if (missingData) {
    chartBody = (
      <MissingOhlcvPanel
        missing={missingData}
        downloadStatus={downloadStatus}
        downloadTaskId={downloadTaskId}
        downloadError={downloadError}
        onDownload={triggerMissingDataDownload}
        onReload={() => loadReplay(currentNrRef.current)}
      />
    );
  } else {
    chartBody = (
      <EmptyState title="No OHLCV data available for this symbol" description="The replay returned no bars and no gap report." />
    );
  }

  const header = (
    <PageHeader
      title={`Trade ${currentNr}`}
      description={
        tradeNumbers.length > 0
          ? `Trade ${tradePosition + 1} of ${tradeNumbers.length} · ${displaySymbol} · ${displayTimeframe}`
          : `${displaySymbol} · ${displayTimeframe}`
      }
      breadcrumb={
        <Link to={`/backtests/${id}`} className="inline-flex items-center gap-1 hover:text-foreground">
          <ArrowLeft className="h-3 w-3" />
          Back to report
        </Link>
      }
      actions={
        <Button
          variant="outline"
          onClick={toggleFullscreen}
          icon={isFullscreen ? <Minimize2 className="h-3.5 w-3.5" /> : <Maximize2 className="h-3.5 w-3.5" />}
        >
          {isFullscreen ? "Exit fullscreen" : "Fullscreen"}
        </Button>
      }
    />
  );

  if (isLoading) {
    return (
      <div className="flex min-h-full flex-col">
        {header}
        <PageBody>
          <Spinner label="Loading the trade replay (this can take a while)…" />
        </PageBody>
      </div>
    );
  }

  if (loadError) {
    return (
      <div className="flex min-h-full flex-col">
        {header}
        <PageBody>
          <ErrorState
            title="Could not load the trade replay"
            error={loadError}
            action={<ButtonLink to={`/backtests/${id}`} variant="outline" size="sm">Back to report</ButtonLink>}
          />
        </PageBody>
      </div>
    );
  }

  const hasContext = Boolean(riskMath) || tradeContextEntries.length > 0;

  return (
    <div ref={viewportRef} className="flex min-h-full flex-col bg-background">
      {header}
      <PageBody>
        {currentTrade ? (
          <div className={hasContext ? "grid grid-cols-1 gap-3 xl:grid-cols-3" : "grid grid-cols-1 gap-3"}>
            <Card className={hasContext ? "xl:col-span-2" : undefined}>
              <CardHeader title="Trade" />
              <CardBody>
                <TradeSummaryCards trade={currentTrade} />
              </CardBody>
            </Card>
            {hasContext ? (
              <TradeContextPanel
                riskMath={riskMath}
                riskMathNarrative={riskMathNarrative}
                riskMathEntries={riskMathEntries}
                contextEntries={tradeContextEntries}
              />
            ) : null}
          </div>
        ) : null}

        <Card>
          <CardBody className="p-2">{chartBody}</CardBody>
        </Card>

        {tradeNumbers.length ? (
          <TradeReplayControls
            position={`${tradePosition + 1} / ${tradeNumbers.length}`}
            canPrevious={tradePosition > 0}
            canNext={tradePosition >= 0 && tradePosition < tradeNumbers.length - 1}
            isPlaying={isPlaying}
            onPrevious={() => goToPreviousTrade()}
            onNext={() => goToNextTrade()}
            onTogglePlay={() => setIsPlaying((value) => !value)}
          />
        ) : null}
      </PageBody>
    </div>
  );
}
