import {
  ColorType, CrosshairMode, PriceScaleMode, TickMarkType, createChart, type IChartApi, type LogicalRange,
  type MouseEventParams, type Time, type UTCTimestamp,
} from "lightweight-charts";
import { barDateTime, palette, timezone, type EngineSettings } from "./appearance";
import type { Candle } from "./data";
import { IndicatorManager } from "./indicators";
import { SeriesManager } from "./series";
import { SessionBoundaries } from "./session-boundaries";
import type { ChartSettings, ChartType } from "./settings";

export { barDateTime } from "./appearance";
export type { EngineSettings, StudyId, StudySettings } from "./appearance";
export { STUDY_DEFAULTS } from "./indicators";
export const dateTime = barDateTime({});

export type InstrumentFormat = { tick_size?: number | null; price_precision?: number | null };
type Options = Readonly<ChartSettings & Partial<EngineSettings>>;
type Range = { from: number; to: number };
type ChartEvents = {
  crosshair: Candle | undefined;
  range: LogicalRange | null;
  logUnavailable: boolean;
};

const scaleModes = {
  normal: PriceScaleMode.Normal,
  log: PriceScaleMode.Logarithmic,
  percent: PriceScaleMode.Percentage,
  indexed: PriceScaleMode.IndexedTo100,
};

export class ChartEventBus extends EventTarget {
  emit<K extends keyof ChartEvents>(name: K, value: ChartEvents[K]): void {
    this.dispatchEvent(new CustomEvent(name, { detail: value }));
  }

  on<K extends keyof ChartEvents>(name: K, handler: (value: ChartEvents[K]) => void,
    signal: AbortSignal): void {
    this.addEventListener(name, event => handler((event as CustomEvent<ChartEvents[K]>).detail),
      { signal });
  }
}

export interface DrawingManager {
  attach(chart: IChartApi, events: ChartEventBus): () => void;
}

export interface ChartSyncManager {
  connect(chart: IChartApi, events: ChartEventBus): () => void;
}

export class ChartEngine {
  readonly events = new ChartEventBus();
  private readonly chart;
  private readonly indicators;
  private readonly sessions = new SessionBoundaries();
  private readonly disposePlugins: (() => void)[] = [];
  private series: SeriesManager;
  private settings: Options;
  private instrument: InstrumentFormat = {};
  private bars: Candle[] = [];
  private byTime = new Map<number, Candle>();
  private cursor?: { time: UTCTimestamp; price: number };
  private baseline?: number;
  private updating = false;
  private nonPositive = 0;
  private logUnavailable = false;
  private clockKey = "";

  constructor(container: HTMLElement, settings: Options,
    extensions: { drawings?: DrawingManager; sync?: ChartSyncManager } = {}) {
    this.settings = settings;
    this.chart = createChart(container, {
      autoSize: true,
      layout: { attributionLogo: false, panes: { enableResize: true } },
      rightPriceScale: { minimumWidth: 75 },
      timeScale: { rightOffsetPixels: 56, timeVisible: true,
        secondsVisible: false, shiftVisibleRangeOnNewBar: false },
      localization: { locale: "ru-RU" },
    });
    this.series = new SeriesManager(this.chart, settings.type);
    this.series.price.attachPrimitive(this.sessions);
    this.indicators = new IndicatorManager(this.chart);
    this.apply(settings);
    this.chart.subscribeCrosshairMove(this.handleCrosshair);
    this.chart.timeScale().subscribeVisibleLogicalRangeChange(this.handleRange);
    if (extensions.drawings) this.disposePlugins.push(extensions.drawings.attach(this.chart, this.events));
    if (extensions.sync) this.disposePlugins.push(extensions.sync.connect(this.chart, this.events));
  }

  private handleCrosshair = (event: MouseEventParams<Time>): void => {
    if (this.updating) return;
    const bar = typeof event.time === "number" ? this.byTime.get(event.time) : undefined;
    const price = event.point && (event.paneIndex ?? 0) === 0
      ? this.series.price.coordinateToPrice(event.point.y) : null;
    this.cursor = bar && price !== null ? { time: bar.time as UTCTimestamp, price } : undefined;
    this.events.emit("crosshair", bar);
  };

  private handleRange = (range: LogicalRange | null): void => {
    if (!this.updating) this.events.emit("range", range);
  };

  private applyClock(settings: Options): void {
    const intraday = /[mh]$/.test(settings.timeframe);
    const key = `${settings.timeZone}:${settings.timeFormat}:${settings.dateFormat}:${intraday}`;
    if (this.clockKey === key) return;
    this.clockKey = key;
    const zone = { timeZone: intraday ? timezone(settings) : "Europe/Moscow" };
    const clock = new Intl.DateTimeFormat("ru-RU", { ...zone, hour: "2-digit", minute: "2-digit",
      hour12: settings.timeFormat === "12h" });
    const dateTime = intraday ? barDateTime(settings) :
      new Intl.DateTimeFormat("ru-RU", { ...zone,
        dateStyle: settings.dateFormat === "numeric" ? "short" : "medium" });
    const day = new Intl.DateTimeFormat("ru-RU", { ...zone, day: "numeric",
      month: settings.dateFormat === "numeric" ? "2-digit" : "short" });
    const month = new Intl.DateTimeFormat("ru-RU", { ...zone, month: "short" });
    const year = new Intl.DateTimeFormat("ru-RU", { ...zone, year: "numeric" });
    this.chart.applyOptions({
      timeScale: { timeVisible: intraday, tickMarkMaxCharacterLength: 10, tickMarkFormatter: (time: Time, kind: TickMarkType) => {
        const date = Number(time) * 1000;
        switch (kind) {
          case TickMarkType.Year: return year.format(date);
          case TickMarkType.Month: return month.format(date);
          case TickMarkType.DayOfMonth: return day.format(date);
          default: return clock.format(date);
        }
      } },
      localization: { timeFormatter: (time: Time) => dateTime.format(Number(time) * 1000) },
    });
  }

  private applyScale(forceAuto = false): void {
    const mode = this.settings.priceScale ?? "normal";
    const blocked = mode === "log" && this.nonPositive > 0;
    this.chart.priceScale("right").applyOptions({
      mode: scaleModes[blocked ? "normal" : mode],
      invertScale: this.settings.invert ?? false,
      ...(forceAuto ? { autoScale: true } : {}),
    });
    if (blocked !== this.logUnavailable) {
      this.logUnavailable = blocked;
      this.events.emit("logUnavailable", blocked);
    }
  }

  setInstrument(instrument: InstrumentFormat): void {
    this.instrument = instrument;
    this.applyFormat();
  }

  private applyFormat(): void {
    const close = Math.abs(this.bars.at(-1)?.close ?? 0);
    const manual = this.settings.precision;
    const precision = manual ?? this.instrument.price_precision ?? (close >= 1000 ? 2 : close >= 1 ? 4 : 6);
    const step = this.instrument.tick_size;
    const minMove = manual == null && step && step > 0 ? step : 10 ** -precision;
    this.series.applyFormat(precision, minMove);
  }

  private writePrice(): void {
    this.applyFormat();
    this.series.setData(this.bars, this.baseline ?? 0);
  }

  private restoreCursor(): void {
    if (this.cursor && this.byTime.has(this.cursor.time)) {
      this.chart.setCrosshairPosition(this.cursor.price, this.cursor.time, this.series.price);
    }
  }

  setType(type: ChartType): void {
    if (type === this.series.type) return;
    const timeScale = this.chart.timeScale();
    const range = timeScale.getVisibleLogicalRange();
    const priceScale = this.chart.priceScale("right");
    const auto = priceScale.options().autoScale;
    const priceRange = auto ? null : priceScale.getVisibleRange();
    this.updating = true;
    try {
      const previous = this.series;
      previous.price.detachPrimitive(this.sessions);
      this.series = new SeriesManager(this.chart, type);
      this.series.price.attachPrimitive(this.sessions);
      this.series.apply(this.settings);
      this.writePrice();
      this.chart.removeSeries(previous.price);
      if (range) timeScale.setVisibleLogicalRange(range);
      if (priceRange) priceScale.setVisibleRange(priceRange);
      this.restoreCursor();
    } finally {
      this.updating = false;
    }
  }

  apply(settings: Options): void {
    const previous = this.settings;
    this.settings = settings;
    const colors = palette(settings);
    this.chart.applyOptions({
      layout: { background: { type: ColorType.Solid, color: colors.background },
        textColor: colors.text, fontSize: settings.fontSize ?? 12,
        fontFamily: settings.fontFamily || '"Instrument Sans", system-ui, sans-serif',
        panes: { separatorColor: colors.border, separatorHoverColor: colors.grid } },
      grid: { vertLines: { color: colors.grid, visible: settings.grid ?? true },
        horzLines: { color: colors.grid, visible: settings.grid ?? true } },
      rightPriceScale: { borderColor: colors.border },
      timeScale: { borderColor: colors.border },
      crosshair: { mode: settings.magnet ? CrosshairMode.Magnet : CrosshairMode.Normal,
        vertLine: { color: colors.crosshair, visible: settings.crosshairVisible ?? true,
          labelVisible: settings.crosshairVisible ?? true }, horzLine: { color: colors.crosshair, visible: settings.crosshairVisible ?? true,
          labelVisible: settings.crosshairVisible ?? true } },
    });
    this.sessions.apply(settings.grid !== false && /[mh]$/.test(settings.timeframe) ? colors.crosshair : "");
    this.applyClock(settings);
    this.applyScale();
    if (settings.autoScale !== previous.autoScale || this.bars.length === 0) {
      this.chart.priceScale("right").setAutoScale(settings.autoScale ?? true);
    }
    const range = this.logicalRange();
    this.indicators.apply(settings, this.bars);
    if (settings.type !== this.series.type) this.setType(settings.type);
    else if (this.series.apply(settings)) this.writePrice();
    this.applyFormat();
    if (range) this.setLogicalRange(range.from, range.to);
  }

  setBars(bars: Candle[], reset = false): void {
    const timeScale = this.chart.timeScale();
    const range = reset ? null : timeScale.getVisibleLogicalRange();
    // Keep an old visible bar fixed when loading earlier data, and follow the
    // latest bar only when the viewer is already at the right edge.
    const follow = range && range.to >= this.bars.length - 2;
    const anchorIndex = follow ? this.bars.length - 1 : Math.max(0, Math.floor(range?.from ?? 0));
    const anchor = range ? this.bars[anchorIndex] : undefined;
    const index = anchor ? bars.findIndex(bar => bar.time === anchor.time) : -1;
    const shift = index < 0 ? 0 : follow ? bars.length - this.bars.length : index - anchorIndex;
    this.bars = bars;
    this.byTime = new Map(bars.map(bar => [bar.time, bar]));
    this.nonPositive = 0;
    for (const bar of bars) if (bar.low <= 0) this.nonPositive++;
    this.applyScale(reset);
    if (reset) {
      this.cursor = undefined;
      this.baseline = bars[0]?.open;
      this.chart.clearCrosshairPosition();
    }
    this.baseline ??= bars[0]?.open;
    this.updating = true;
    try {
      this.writePrice();
      this.indicators.setData(bars);
      this.sessions.update(bars, 0);
      if (range) timeScale.setVisibleLogicalRange({ from: range.from + shift, to: range.to + shift });
      else this.latest();
      if (reset && this.settings.autoScale === false && bars.length) {
        this.chart.priceScale("right").setAutoScale(false);
      }
      this.restoreCursor();
    } finally {
      this.updating = false;
    }
  }

  updateBars(bars: Candle[], startIndex: number): void {
    const previousLast = this.bars.at(-1);
    // Catch-up after a long disconnect can replace a large suffix. Use bulk
    // loading for that operation, retaining the current timestamp anchor.
    if (!previousLast || startIndex < 0 || bars.length < this.bars.length || bars.length - startIndex > 80) {
      this.setBars(bars);
      return;
    }
    for (let index = startIndex; index < bars.length && bars[index].time < previousLast.time; index++) {
      // The library requires timestamps to exist anywhere on its time scale
      // before a historical update; gaps filled by backfill need a new scale.
      if (!this.byTime.has(bars[index].time)) {
        this.setBars(bars);
        return;
      }
    }
    const existing = this.bars;
    const timeScale = this.chart.timeScale();
    const range = timeScale.getVisibleLogicalRange();
    const appended = bars.length - existing.length;
    this.bars = bars;
    this.updating = true;
    try {
      for (let index = startIndex; index < existing.length; index++) {
        const bar = existing[index];
        this.byTime.delete(bar.time);
        if (bar.low <= 0) this.nonPositive--;
      }
      for (let index = startIndex; index < bars.length; index++) {
        const bar = bars[index];
        this.byTime.set(bar.time, bar);
        if (bar.low <= 0) this.nonPositive++;
      }
      if ((this.settings.priceScale === "log" && this.nonPositive > 0) !== this.logUnavailable) {
        this.applyScale();
      }
      this.applyFormat();
      this.series.update(bars, startIndex, previousLast.time);
      this.indicators.update(bars, startIndex, previousLast.time);
      this.sessions.update(bars, startIndex);
      if (range && appended) {
        const leftIndex = Math.max(0, Math.floor(range.from));
        let shift = 0;
        if (range.to >= existing.length - 2) {
          shift = appended;
        } else if (leftIndex >= startIndex && existing[leftIndex]) {
          const anchorTime = existing[leftIndex].time;
          const relativeIndex = bars.slice(startIndex).findIndex(bar => bar.time === anchorTime);
          if (relativeIndex !== -1) shift = startIndex + relativeIndex - leftIndex;
        }
        if (shift) timeScale.setVisibleLogicalRange({ from: range.from + shift, to: range.to + shift });
      }
      this.restoreCursor();
    } finally {
      this.updating = false;
    }
  }

  latest(): void {
    if (this.bars.length === 0) return;
    this.setLogicalRange(Math.max(-2, this.bars.length - 125), this.bars.length + 5);
  }

  fit(): void {
    this.chart.priceScale("right").setAutoScale(true);
    this.chart.timeScale().fitContent();
  }

  logicalRange(): Range | null {
    return this.chart.timeScale().getVisibleLogicalRange();
  }

  visibleRange(): Range | null {
    const range = this.chart.timeScale().getVisibleRange();
    return range && typeof range.from === "number" && typeof range.to === "number"
      ? { from: range.from, to: range.to } : null;
  }

  setLogicalRange(from: number, to: number): void {
    if (Number.isFinite(from) && Number.isFinite(to) && to > from) {
      this.chart.timeScale().setVisibleLogicalRange({ from, to });
    }
  }

  showRange(from: number, to: number): boolean {
    const first = this.bars[0];
    const last = this.bars.at(-1);
    if (!first || !last || to < first.time || from > last.time || from >= to) return false;
    this.chart.timeScale().setVisibleRange({ from: Math.max(first.time, from) as UTCTimestamp,
      to: Math.min(last.time, to) as UTCTimestamp });
    return true;
  }

  goTo(time: number): boolean {
    if (!this.bars.length || time < this.bars[0].time || time > this.bars.at(-1)!.time) return false;
    const scale = this.chart.timeScale();
    const index = scale.timeToIndex(time as UTCTimestamp, true);
    if (index === null) return false;
    const range = this.logicalRange();
    const half = range ? (range.to - range.from) / 2 : 65;
    this.setLogicalRange(index - half, index + half);
    return true;
  }

  pan(offsetBars: number): void {
    const range = this.logicalRange();
    if (range) this.setLogicalRange(range.from + offsetBars, range.to + offsetBars);
  }

  zoom(factor: number): void {
    const range = this.logicalRange();
    if (!range || factor <= 0) return;
    const center = (range.to + range.from) / 2;
    const half = Math.max(2, (range.to - range.from) * factor / 2);
    this.setLogicalRange(center - half, center + half);
  }

  screenshot(): HTMLCanvasElement {
    return this.chart.takeScreenshot(true);
  }

  paneHeights(): ReturnType<IndicatorManager["paneHeights"]> {
    return this.indicators.paneHeights();
  }

  destroy(): void {
    this.disposePlugins.forEach(dispose => dispose());
    this.chart.remove();
  }
}
