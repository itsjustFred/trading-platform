import { Pause, Play, SkipBack, SkipForward } from "lucide-react";

import { Button } from "../../ui";

interface TradeReplayControlsProps {
  position: string;
  canPrevious: boolean;
  canNext: boolean;
  isPlaying: boolean;
  onPrevious: () => void;
  onNext: () => void;
  onTogglePlay: () => void;
}

/** Previous / play / next through the backtest's trades. Keyboard shortcuts live in the page. */
export function TradeReplayControls({
  position,
  canPrevious,
  canNext,
  isPlaying,
  onPrevious,
  onNext,
  onTogglePlay,
}: Readonly<TradeReplayControlsProps>) {
  return (
    <div className="flex flex-wrap items-center justify-center gap-2 rounded-md border border-border bg-card px-3 py-1.5">
      <Button variant="outline" onClick={onPrevious} disabled={!canPrevious} icon={<SkipBack className="h-3.5 w-3.5" />}>
        Previous
      </Button>
      <Button variant={isPlaying ? "primary" : "outline"} onClick={onTogglePlay} icon={isPlaying ? <Pause className="h-3.5 w-3.5" /> : <Play className="h-3.5 w-3.5" />}>
        {isPlaying ? "Pause" : "Play"}
      </Button>
      <Button variant="outline" onClick={onNext} disabled={!canNext}>
        Next
        <SkipForward className="h-3.5 w-3.5" />
      </Button>
      <span className="ml-2 font-mono text-xs tabular-nums text-muted-foreground">{position}</span>
    </div>
  );
}
