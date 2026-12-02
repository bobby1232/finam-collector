import { reconcileCandles, type Candle } from "../../src/data";
import { ChartEngine } from "../../src/engine";
import { ChartSettingsStore } from "../../src/settings";
import { bar } from "./market";

const sizes = [1_000, 10_000, 50_000, 100_000];
const paint = () => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)));

async function runChartBenchmark() {
  const container = document.getElementById("chart")!;
  const settings = new ChartSettingsStore().value;
  const output = [];
  for (const candles of sizes) {
    // Candle generation simulates already decoded historical data.
    let bars = Array.from({ length: candles }, (_, index) => bar(index));
    const app = new ChartEngine(container, settings);
    let start = performance.now();
    app.setBars(bars, true);
    await paint();
    const initialPaint = performance.now() - start;
    if (!app.visibleRange() || !container.querySelector("canvas")) throw new Error("Chart failed to render");
    const updates = [];
    for (let index = 0; index < 20; index += 1) {
      const latest = bars.at(-1)!;
      const message = JSON.stringify([{ ...latest, close: latest.open + index }]);
      start = performance.now();
      const changed = reconcileCandles(bars, JSON.parse(message) as Candle[]);
      app.updateBars(changed.bars, changed.start);
      bars = changed.bars;
      await paint();
      updates.push(performance.now() - start);
    }
    const millis = (value: number) => Math.round(value * 10) / 10;
    updates.sort((a, b) => a - b);
    output.push({ candles, initial_paint_ms: millis(initialPaint), update_p95_ms: millis(updates[18]) });
    app.destroy();
    if (container.querySelector("canvas")) throw new Error("Chart leaked a canvas after destroy");
  }
  return output;
}

Object.assign(window, { runChartBenchmark });
