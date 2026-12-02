import type {
  IChartApi, IPrimitivePaneRenderer, IPrimitivePaneView, ISeriesPrimitive,
  SeriesAttachedParameter, Time, UTCTimestamp,
} from "lightweight-charts";
import type { Candle } from "./data";

type Boundary = { index: number; time: number };

export class SessionBoundaries implements ISeriesPrimitive<Time> {
  private boundaries: Boundary[] = [];
  private chart?: IChartApi;
  private repaint?: () => void;
  private color = "";

  private readonly renderer: IPrimitivePaneRenderer = { draw: target => this.draw(target) };
  private readonly views: readonly IPrimitivePaneView[] = [{
    zOrder: () => "bottom",
    renderer: () => this.renderer,
  }];

  attached({ chart, requestUpdate }: SeriesAttachedParameter<Time>): void {
    this.chart = chart;
    this.repaint = requestUpdate;
  }

  detached(): void {
    this.chart = undefined;
    this.repaint = undefined;
  }

  paneViews(): readonly IPrimitivePaneView[] { return this.views; }

  apply(color: string): void {
    if (this.color === color) return;
    this.color = color;
    this.repaint?.();
  }

  update(bars: readonly Candle[], start: number): void {
    if (start === 0) this.boundaries = [];
    while ((this.boundaries.at(-1)?.index ?? -1) >= start) this.boundaries.pop();
    for (let index = Math.max(start, 1); index < bars.length; index++) {
      const current = bars[index];
      const previous = bars[index - 1];
      if (current.trading_date && previous.trading_date && current.trading_date !== previous.trading_date) {
        this.boundaries.push({ index, time: current.time });
      }
    }
  }

  private draw(target: Parameters<IPrimitivePaneRenderer["draw"]>[0]): void {
    if (!this.color || !this.boundaries.length) return;
    const timeScale = this.chart?.timeScale();
    const range = timeScale?.getVisibleRange();
    if (!timeScale || !range || typeof range.from !== "number" || typeof range.to !== "number") return;
    const from = range.from;
    const to = range.to;
    let left = 0;
    let right = this.boundaries.length;
    while (left < right) {
      const middle = Math.floor((left + right) / 2);
      if (this.boundaries[middle].time < from) left = middle + 1;
      else right = middle;
    }
    target.useMediaCoordinateSpace(({ context, mediaSize }) => {
      context.save();
      context.strokeStyle = this.color;
      context.setLineDash([3, 5]);
      context.beginPath();
      for (let index = left; index < this.boundaries.length && this.boundaries[index].time <= to; index++) {
        const coordinate = timeScale.timeToCoordinate(this.boundaries[index].time as UTCTimestamp);
        if (coordinate === null) continue;
        const x = Math.round(coordinate) + 0.5;
        context.moveTo(x, 0);
        context.lineTo(x, mediaSize.height);
      }
      context.stroke();
      context.restore();
    });
  }
}
