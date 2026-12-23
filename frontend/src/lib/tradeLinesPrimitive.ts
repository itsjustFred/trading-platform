import type {
  IPrimitivePaneRenderer,
  ISeriesPrimitive,
  SeriesAttachedParameter,
  Time,
  UTCTimestamp,
} from "lightweight-charts";

import type { TradeLine } from "./tradeReplayChart";

const LINE_WIDTH = 2;
const SELECTED_LINE_WIDTH = 3;
const UNSELECTED_ALPHA = 0.85;

type PaneTarget = Parameters<IPrimitivePaneRenderer["draw"]>[0];

/**
 * Draws one entry-to-exit line per trade in a single canvas pass. A chart
 * series per trade gets slow on runs with thousands of trades, which is why
 * the lines used to disappear there.
 */
export class TradeLinesPrimitive implements ISeriesPrimitive<Time> {
  private attachedTo: SeriesAttachedParameter<Time> | null = null;
  private lines: readonly TradeLine[] = [];
  private activeNr: number | null = null;
  private readonly views = [
    { zOrder: () => "top" as const, renderer: () => ({ draw: (target: PaneTarget) => this.draw(target) }) },
  ];

  attached(param: SeriesAttachedParameter<Time>) {
    this.attachedTo = param;
  }

  detached() {
    this.attachedTo = null;
  }

  paneViews() {
    return this.views;
  }

  update(lines: readonly TradeLine[], activeNr: number | null) {
    // The selected trade is painted last, so no other line covers it.
    this.lines = [...lines].sort((a, b) => Number(a.nr === activeNr) - Number(b.nr === activeNr));
    this.activeNr = activeNr;
    this.attachedTo?.requestUpdate();
  }

  private draw(target: PaneTarget) {
    const param = this.attachedTo;
    if (!param) return;
    const timeScale = param.chart.timeScale();
    target.useBitmapCoordinateSpace(({ context, bitmapSize, horizontalPixelRatio, verticalPixelRatio }) => {
      context.save();
      context.lineCap = "round";
      for (const line of this.lines) {
        const x1 = timeScale.timeToCoordinate(line.from.time as UTCTimestamp);
        const x2 = timeScale.timeToCoordinate(line.to.time as UTCTimestamp);
        const y1 = param.series.priceToCoordinate(line.from.value);
        const y2 = param.series.priceToCoordinate(line.to.value);
        if (x1 === null || x2 === null || y1 === null || y2 === null) continue;
        if (x2 < 0 || x1 * horizontalPixelRatio > bitmapSize.width) continue;
        const selected = line.nr === this.activeNr;
        context.globalAlpha = selected ? 1 : UNSELECTED_ALPHA;
        context.strokeStyle = line.color;
        context.lineWidth = (selected ? SELECTED_LINE_WIDTH : LINE_WIDTH) * verticalPixelRatio;
        context.beginPath();
        context.moveTo(x1 * horizontalPixelRatio, y1 * verticalPixelRatio);
        context.lineTo(x2 * horizontalPixelRatio, y2 * verticalPixelRatio);
        context.stroke();
      }
      context.restore();
    });
  }
}
