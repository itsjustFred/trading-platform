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
  MissingOHLCVDetail,
  Trade,
} from "../api/types";
import { TradingViewChart, type TradingViewChartIndicator } from "../components/TradingViewChart";
import { describeError } from "../lib/errorMessage";
import { indicatorFitsSymbol } from "../lib/indicatorLine";
import {
  buildRiskMathNarrative,
  flattenTradeMeta,
  indicatorIsPanel,
  isMissingOHLCVDetail,
  isTradeRiskMath,
  resolveRequestedTradeNr,
  sanitizeIndicatorPoints,
  sanitizeOHLCVBars,
} from "../lib/tradeReplay";
import { inferPriceDecimals, panelGroupKey, unanchoredFills, type ChartTrade } from "../lib/tradeReplayChart";
import { isTerminalTaskStatus } from "../lib/taskStatus";
import {
  Button,
  ButtonLink,
  Card,
  CardBody,
  EmptyState,
  ErrorState,
  PageBody,
  PageHeader,
  Notice,
  Spinner,
} from "../ui";
import { MissingOhlcvPanel } from "../features/trade-viewer/MissingOhlcvPanel";
import { TradeContextPanel } from "../features/trade-viewer/TradeContextPanel";
import { TradeList } from "../features/trade-viewer/TradeList";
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
  // The trade number in the URL, read when a backtest's replay (re)loads;
  // later selections of the same backtest never reload the replay.
  const urlNrRef = useRef(nr);
  urlNrRef.current = nr;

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
    const requested = Number.parseInt(urlNrRef.current || "1", 10);
    loadReplay(Number.isNaN(requested) ? undefined : requested);
  }, [id, loadReplay]);

  // An in-app link to another trade of the same backtest only moves the selection.
  useEffect(() => {
    const parsed = Number.parseInt(nr || "1", 10);
    if (!Number.isNaN(parsed)) {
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

  const chartIndicators = useMemo<TradingViewChartIndicator[]>(
    () =>
      (replay?.indicators || [])
        .filter((indicator) => Array.isArray(indicator.data))
        .filter((indicator) => indicatorFitsSymbol(indicator, currentSymbol, replay?.primary_symbol))
        .map((indicator) => ({
          name: indicator.name,
          color: indicator.style?.color || indicator.color || "#79c0ff",
          pane: indicatorIsPanel(indicator) ? ("panel" as const) : ("overlay" as const),
          autoDetected: indicator.auto_detected === true,
          lineStyle: indicator.style?.lineStyle ?? indicator.lineStyle,
          data: sanitizeIndicatorPoints(indicator.data, symbolTimeSet),
        }))
        .filter((indicator) => indicator.data.length > 0),
    [replay, symbolTimeSet, currentSymbol],
  );

  const panelCount = useMemo(
    () => new Set(chartIndicators.filter((indicator) => indicator.pane === "panel").map((i) => panelGroupKey(i.name))).size,
    [chartIndicators],
  );

  const chartTrades = useMemo<ChartTrade[]>(
    () =>
      symbolTrades.map((trade) => ({
        nr: trade.nr,
        symbol: trade.symbol,
        direction: trade.direction,
        entry_time: trade.entry_time,
        entry_price: trade.entry_price,
        exit_time: trade.exit_time,
        exit_price: trade.exit_price,
        exit_reason: trade.exit_reason,
        pnl: trade.pnl,
        r_multiple: trade.r_multiple,
        exits: (trade.exits || []).map((exit) => ({
          time: exit.time,
          price: exit.price,
          pnl: exit.pnl,
          reason: exit.reason,
        })),
        meta: trade.meta ?? null,
      })),
    [symbolTrades],
  );

  // Prices are quoted with the decimals the run's entry fills actually use (5 for EURUSD, 3 for gold).
  const priceDecimals = useMemo(() => {
    // Entries carry the quoted precision; exits add slippage digits that are not instrument ticks.
    const entries = symbolTrades.map((trade) => trade.entry_price);
    return inferPriceDecimals(entries.length > 0 ? entries : symbolOHLCV.slice(0, 400).map((bar) => bar.close));
  }, [symbolOHLCV, symbolTrades]);

  const detachedFills = useMemo(
    () => unanchoredFills(chartTrades, symbolOHLCV.map((bar) => bar.time)),
    [chartTrades, symbolOHLCV],
  );

  const chartHeight = useMemo(() => {
    if (isFullscreen) {
      return Math.max(560, Math.floor(window.innerHeight * 0.74));
    }
    return 520 + panelCount * 130;
  }, [isFullscreen, panelCount]);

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
    return flattenTradeMeta(meta as Record<string, unknown>, ["risk_math"]);
  }, [currentTrade]);

  const goToTradeNumber = useCallback(
    (tradeNr: number) => {
      if (!id) return;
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
        candles={symbolOHLCV}
        trades={chartTrades}
        indicators={chartIndicators}
        activeNr={currentTrade?.nr ?? null}
        symbol={displaySymbol}
        timeframe={displayTimeframe}
        priceDecimals={priceDecimals}
        height={chartHeight}
        dataTestId="trade-chart-canvas"
        isFullscreen={isFullscreen}
        onToggleFullscreen={toggleFullscreen}
        onSelectTrade={goToTradeNumber}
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
          <Card>
            <CardBody>
              <TradeSummaryCards trade={currentTrade} decimals={priceDecimals} />
            </CardBody>
          </Card>
        ) : null}

        {tradeNumbers.length ? (
          <TradeReplayControls
            position={`Trade ${tradePosition + 1} / ${tradeNumbers.length}`}
            canPrevious={tradePosition > 0}
            canNext={tradePosition >= 0 && tradePosition < tradeNumbers.length - 1}
            isPlaying={isPlaying}
            onPrevious={() => goToPreviousTrade()}
            onNext={() => goToNextTrade()}
            onTogglePlay={() => setIsPlaying((value) => !value)}
          />
        ) : null}

        {detachedFills > 0 ? (
          <Notice tone="warning">
            {detachedFills} fill{detachedFills === 1 ? "" : "s"} of this symbol fall between candles of the loaded
            series (a data gap); they are drawn on the nearest earlier candle.
          </Notice>
        ) : null}

        <div className="grid grid-cols-1 gap-3 xl:grid-cols-[minmax(0,1fr)_21rem]">
          <Card>
            <CardBody className="p-2">{chartBody}</CardBody>
          </Card>
          {symbolTrades.length > 0 ? (
            <TradeList
              trades={symbolTrades}
              activeNr={currentNr}
              decimals={priceDecimals}
              onSelect={goToTradeNumber}
              maxHeight={chartHeight + 44}
            />
          ) : null}
        </div>

        {currentTrade && hasContext ? (
          <TradeContextPanel
            riskMath={riskMath}
            riskMathNarrative={riskMathNarrative}
            riskMathEntries={riskMathEntries}
            contextEntries={tradeContextEntries}
          />
        ) : null}
      </PageBody>
    </div>
  );
}
