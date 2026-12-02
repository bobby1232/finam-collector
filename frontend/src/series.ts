import {
  AreaSeries, BarSeries, BaselineSeries, CandlestickSeries, LineSeries, LineType,
  type CandlestickData, type IChartApi, type ISeriesApi, type SeriesType, type UTCTimestamp,
} from "lightweight-charts";
import type { Candle } from "./data";
import type { ChartType } from "./settings";
import { palette, withOpacity, type EngineSettings } from "./appearance";

type PriceSeries = ISeriesApi<SeriesType>;
type HeikinCandle = CandlestickData<UTCTimestamp>;

function heikin(bar: Candle, previous?: HeikinCandle): HeikinCandle {
  const open = previous ? (previous.open + previous.close) / 2 : (bar.open + bar.close) / 2;
  const close = (bar.open + bar.high + bar.low + bar.close) / 4;
  return { time: bar.time as UTCTimestamp, open, close,
    high: Math.max(bar.high, open, close), low: Math.min(bar.low, open, close) };
}

export function heikinAshi(bars: readonly Candle[]): HeikinCandle[] {
  let previous: HeikinCandle | undefined;
  return bars.map(bar => previous = heikin(bar, previous));
}

export class SeriesManager {
  readonly price: PriceSeries;
  private colors = palette({});
  private transformed: HeikinCandle[] = [];
  private format?: { precision: number; minMove: number };
  private baseline?: number;

  constructor(chart: IChartApi, readonly type: ChartType) {
    // All supported definitions share the time scale; each conversion below
    // produces the data shape expected by the corresponding definition.
    switch (type) {
      case "candlestick":
      case "hollow":
      case "heikin":
        this.price = chart.addSeries(CandlestickSeries);
        break;
      case "bars":
        this.price = chart.addSeries(BarSeries);
        break;
      case "area":
        this.price = chart.addSeries(AreaSeries, { lineWidth: 2 });
        break;
      case "baseline":
        this.price = chart.addSeries(BaselineSeries, { lineWidth: 2 });
        break;
      case "line":
      case "step":
        this.price = chart.addSeries(LineSeries, { lineWidth: 2,
          lineType: type === "step" ? LineType.WithSteps : LineType.Simple });
        break;
    }
  }

  apply(settings: Partial<EngineSettings>): boolean {
    const colors = palette(settings);
    const changed = this.colors.up !== colors.up || this.colors.down !== colors.down ||
      this.colors.borderUp !== colors.borderUp || this.colors.borderDown !== colors.borderDown ||
      this.colors.wickUp !== colors.wickUp || this.colors.wickDown !== colors.wickDown;
    this.colors = colors;
    this.price.applyOptions({ lastValueVisible: settings.lastPrice ?? true,
      priceLineVisible: settings.lastPrice ?? true });

    switch (this.type) {
      case "candlestick":
      case "hollow":
      case "heikin":
        (this.price as ISeriesApi<"Candlestick">).applyOptions({
          upColor: colors.up, downColor: colors.down,
          borderUpColor: colors.borderUp, borderDownColor: colors.borderDown,
          wickUpColor: colors.wickUp, wickDownColor: colors.wickDown,
          borderVisible: settings.borders ?? true, wickVisible: settings.wicks ?? true,
        });
        break;
      case "bars":
        (this.price as ISeriesApi<"Bar">).applyOptions({ upColor: colors.up, downColor: colors.down });
        break;
      case "area":
        (this.price as ISeriesApi<"Area">).applyOptions({ lineColor: colors.accent,
          topColor: withOpacity(colors.accent, 0.32), bottomColor: withOpacity(colors.accent, 0.018) });
        break;
      case "baseline":
        (this.price as ISeriesApi<"Baseline">).applyOptions({
          topLineColor: colors.up, bottomLineColor: colors.down,
          topFillColor1: withOpacity(colors.up, 0.28), topFillColor2: withOpacity(colors.up, 0.03),
          bottomFillColor1: withOpacity(colors.down, 0.03), bottomFillColor2: withOpacity(colors.down, 0.28),
        });
        break;
      default:
        (this.price as ISeriesApi<"Line">).applyOptions({ color: colors.accent });
    }
    return this.type === "hollow" && changed;
  }

  applyFormat(precision: number, minMove: number): void {
    if (this.format?.precision === precision && this.format.minMove === minMove) return;
    this.format = { precision, minMove };
    this.price.applyOptions({ priceFormat: { type: "price", precision, minMove } });
  }

  setData(bars: readonly Candle[], baseline: number): void {
    this.transformed = [];
    if (this.type === "baseline" && this.baseline !== baseline) {
      this.baseline = baseline;
      (this.price as ISeriesApi<"Baseline">).applyOptions({ baseValue: { type: "price", price: baseline } });
    }
    this.price.setData(bars.map((bar, index) => this.render(bar, bars[index - 1], index)));
  }

  update(bars: readonly Candle[], start: number, previousLast: number): void {
    if (this.type === "heikin") this.transformed.length = start;
    for (let index = start; index < bars.length; index++) {
      const bar = bars[index];
      this.price.update(this.render(bar, bars[index - 1], index), bar.time < previousLast);
    }
  }

  private render(bar: Candle, prior: Candle | undefined, index: number) {
    const time = bar.time as UTCTimestamp;
    const { open, high, low, close } = bar;
    switch (this.type) {
      case "heikin": {
        const value = heikin(bar, this.transformed[index - 1]);
        this.transformed.push(value);
        return value;
      }
      case "hollow": {
        const up = close >= (prior?.close ?? open);
        return { time, open, high, low, close,
          color: close >= open ? "transparent" : up ? this.colors.up : this.colors.down,
          borderColor: up ? this.colors.borderUp : this.colors.borderDown,
          wickColor: up ? this.colors.wickUp : this.colors.wickDown,
        };
      }
      case "candlestick":
      case "bars":
        return { time, open, high, low, close };
      default:
        return { time, value: close };
    }
  }
}
