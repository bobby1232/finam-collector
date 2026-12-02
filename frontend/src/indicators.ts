import {
  HistogramSeries, LineSeries, LineStyle, type IChartApi, type IPaneApi, type ISeriesApi,
  type Time, type UTCTimestamp,
} from "lightweight-charts";
import { palette, withOpacity, type StudyId, type StudySettings } from "./appearance";
import { IndicatorCalculation, STUDY_IDS } from "./calculations";
import type { Candle } from "./data";
import type { ChartSettings } from "./settings";
import type { EngineSettings } from "./appearance";

type Options = ChartSettings & Partial<EngineSettings>;
type Study = {
  series: ISeriesApi<"Line">;
  calculation: IndicatorCalculation;
  height?: number;
};

export const STUDY_DEFAULTS: Record<StudyId, StudySettings> = {
  ema20: { enabled: false, color: "#e59845", width: 1 },
  ema50: { enabled: false, color: "#6d9ce5", width: 1 },
  ema200: { enabled: false, color: "#ac80e7", width: 1 },
  sma: { enabled: false, color: "#349981", width: 1 },
  rsi: { enabled: false, color: "#9b7ae3", width: 2, height: 115 },
  atr: { enabled: false, color: "#5c9ade", width: 2, height: 115 },
};

export class IndicatorManager {
  private volume?: ISeriesApi<"Histogram">;
  private volumeHeight?: number;
  private volumePane = false;
  private volumeColors = { up: "", down: "" };
  private readonly studies = new Map<StudyId, Study>();

  constructor(private readonly chart: IChartApi) {}

  apply(settings: Readonly<Options>, bars: readonly Candle[]): void {
    let reflow = false;
    const colors = palette(settings);
    const volumePane = settings.volumePane ?? false;
    const opacity = (settings.volumeOpacity ?? 32) / 100;
    const height = settings.volumeHeight ?? 20;
    const paneHeight = settings.volumePaneHeight ??
      (Math.round(this.chart.chartElement().clientHeight * height / 100) || 110);
    const up = withOpacity(colors.up, opacity);
    const down = withOpacity(colors.down, opacity);
    const recolor = this.volumeColors.up !== up || this.volumeColors.down !== down;
    this.volumeColors = { up, down };
    if (this.volume && (!settings.volume || this.volumePane !== volumePane)) {
      this.chart.removeSeries(this.volume);
      this.volume = undefined;
      this.volumeHeight = undefined;
      reflow = true;
    }
    this.volumePane = volumePane;
    if (settings.volume) {
      const first = !this.volume;
      this.volume ??= this.chart.addSeries(HistogramSeries, {
        priceScaleId: volumePane ? "right" : "volume", title: volumePane ? "Объём" : "",
        priceFormat: { type: "volume" }, priceLineVisible: false, lastValueVisible: volumePane,
      }, volumePane ? this.chart.panes().length : 0);
      if (first || recolor) this.volume.setData(bars.map(bar => this.volumePoint(bar)));
      const requestedHeight = volumePane ? paneHeight : height;
      if (this.volumeHeight !== requestedHeight) {
        this.volumeHeight = requestedHeight;
        this.volume.priceScale().applyOptions({ scaleMargins: {
          top: volumePane ? 0.1 : 1 - Math.min(60, Math.max(5, height)) / 100, bottom: 0,
        } });
        if (volumePane) reflow = true;
      }
    }

    this.chart.priceScale("right").applyOptions({
      scaleMargins: { top: 0.16, bottom: settings.volume && !volumePane
        ? Math.min(0.61, Math.max(0.1, height / 100 + 0.02)) : 0.1 },
    });

    for (const id of STUDY_IDS) {
      const options = settings.studies?.[id] ?? { ...STUDY_DEFAULTS[id],
        enabled: id === "ema20" && settings.ema };
      const prior = this.studies.get(id);
      if (!options.enabled) {
        if (prior) {
          this.chart.removeSeries(prior.series);
          this.studies.delete(id);
          if (id === "rsi" || id === "atr") reflow = true;
        }
        continue;
      }

      const panel = id === "rsi" || id === "atr";
      const study = prior ?? {
        calculation: new IndicatorCalculation(id),
        series: this.chart.addSeries(LineSeries, {
          title: id === "sma" ? "SMA 20" : id === "rsi" ? "RSI 14" : id === "atr" ? "ATR 14"
            : `EMA ${id.slice(3)}`,
          priceScaleId: "right", priceLineVisible: false, lastValueVisible: true,
          ...(id === "rsi" ? { autoscaleInfoProvider: () => ({ priceRange: {
            minValue: 0, maxValue: 100,
          } }) } : {}),
        }, panel ? this.chart.panes().length : 0),
        height: undefined,
      };
      this.studies.set(id, study);
      study.series.applyOptions({ color: options.color, lineWidth: options.width });
      const height = options.height ?? STUDY_DEFAULTS[id].height;
      if (panel && height !== undefined && study.height !== height) {
        study.height = height;
        reflow = true;
      }
      if (!prior) {
        this.writeStudy(study, bars);
        if (id === "rsi") {
          for (const price of [30, 70]) {
            study.series.createPriceLine({ price, color: "#8992a27a", lineWidth: 1,
              lineStyle: LineStyle.Dashed, axisLabelVisible: false });
          }
        }
      }
    }
    if (reflow) this.layoutPanes();
  }

  private layoutPanes(): void {
    const secondary: [IPaneApi<Time>, number][] = [];
    if (this.volume && this.volumePane) secondary.push([this.volume.getPane(), this.volumeHeight ?? 110]);
    for (const id of ["rsi", "atr"] as const) {
      const study = this.studies.get(id);
      if (study) secondary.push([study.series.getPane(), study.height ?? 115]);
    }
    // Pixel heights may be zero until the first paint. Use stretch factors so
    // opening multiple panes in one settings change still sizes all of them.
    const available = Math.max(240, this.chart.chartElement().clientHeight - 28 - secondary.length);
    const requested = secondary.reduce((total, [, height]) => total + height, 0);
    const budget = available * 0.72;
    const factor = requested > budget ? budget / requested : 1;
    this.chart.panes()[0].setStretchFactor(available - requested * factor);
    for (const [pane, height] of secondary) pane.setStretchFactor(height * factor);
  }

  private volumePoint(bar: Candle) {
    const time = bar.time as UTCTimestamp;
    return bar.volume === null ? { time } : {
      time, value: bar.volume, color: bar.close >= bar.open ? this.volumeColors.up : this.volumeColors.down,
    };
  }

  private writeStudy(study: Study, bars: readonly Candle[]): void {
    const values = study.calculation.update(bars, 0);
    study.series.setData(bars.map((bar, index) => this.studyPoint(bar, values[index])));
  }

  private studyPoint(bar: Candle, value: number | null) {
    const time = bar.time as UTCTimestamp;
    return value === null ? { time } : { time, value };
  }

  setData(bars: readonly Candle[]): void {
    this.volume?.setData(bars.map(bar => this.volumePoint(bar)));
    for (const study of this.studies.values()) this.writeStudy(study, bars);
  }

  update(bars: readonly Candle[], start: number, previousLast: number): void {
    if (this.volume) {
      for (let index = start; index < bars.length; index++) {
        const bar = bars[index];
        this.volume.update(this.volumePoint(bar), bar.time < previousLast);
      }
    }
    for (const { calculation, series } of this.studies.values()) {
      const values = calculation.update(bars, start);
      for (const [offset, value] of values.entries()) {
        const bar = bars[start + offset];
        series.update(this.studyPoint(bar, value), bar.time < previousLast);
      }
    }
  }

  paneHeights(): Partial<Record<"volume" | "rsi" | "atr", number>> {
    return {
      ...(this.volume && this.volumePane ? { volume: this.volume.getPane().getHeight() } : {}),
      ...Object.fromEntries((["rsi", "atr"] as const).flatMap(id => {
        const study = this.studies.get(id);
        return study ? [[id, study.series.getPane().getHeight()]] : [];
      })),
    };
  }
}
