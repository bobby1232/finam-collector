// The warm-up and recurrence match app/analysis.py: SMA-seeded EMA, followed by
// Wilder smoothing for RSI and ATR. Every sample uses only that or earlier bars.
import type { Candle } from "./data";
import type { StudyId } from "./appearance";

export const STUDY_IDS: StudyId[] = ["ema20", "ema50", "ema200", "sma", "rsi", "atr"];
const periods = { ema20: 20, ema50: 50, ema200: 200, sma: 20, rsi: 14, atr: 14 };

type Accumulator = { average: number; loss?: number };

export class IndicatorCalculation {
  private states: Accumulator[] = [];

  constructor(readonly id: StudyId) {}

  update(bars: readonly Candle[], start: number): (number | null)[] {
    const period = periods[this.id];
    this.states.length = start;
    const values: (number | null)[] = [];
    for (let index = start; index < bars.length; index++) {
      const current = bars[index];
      const prior = this.states[index - 1];
      let state: Accumulator;
      let value: number | null;
      if (this.id === "rsi" || this.id === "atr") {
        const previous = bars[index - 1];
        const change = previous ? current.close - previous.close : 0;
        const loss = this.id === "rsi" ? Math.max(-change, 0) : 0;
        const sample = this.id === "rsi"
          ? Math.max(change, 0)
          : previous ? Math.max(current.high - current.low, Math.abs(current.high - previous.close),
            Math.abs(current.low - previous.close)) : 0;
        const weight = index <= period ? 1 : (period - 1) / period;
        state = {
          average: (prior?.average ?? 0) * weight + sample / period,
          loss: (prior?.loss ?? 0) * weight + loss / period,
        };
        value = index < period ? null : this.id === "atr" ? state.average
          : state.loss === 0 ? 100 : 100 - 100 / (1 + state.average / state.loss!);
      } else {
        const warmup = index < period;
        const alpha = 2 / (period + 1);
        const average = prior?.average ?? 0;
        state = { average: warmup ? average + current.close / period
          : this.id === "sma" ? average + (current.close - bars[index - period].close) / period
            : current.close * alpha + average * (1 - alpha) };
        value = index < period - 1 ? null : state.average;
      }
      this.states.push(state);
      values.push(value);
    }
    return values;
  }
}
