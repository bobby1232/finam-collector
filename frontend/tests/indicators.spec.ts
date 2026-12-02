import { spawnSync } from "node:child_process";
import { existsSync } from "node:fs";
import { fileURLToPath } from "node:url";
import { expect, test } from "@playwright/test";
import { IndicatorCalculation, STUDY_IDS } from "../src/calculations";
import type { Candle } from "../src/data";

const bars: Candle[] = Array.from({ length: 225 }, (_, index) => {
  const close = 200 + index / 8 + Math.sin(index / 5) * 29;
  const time = 1700000000 + index * 60;
  const stamp = new Date(time * 1000).toISOString();
  return { time, open: close - 1, high: close + 2.5, low: close - 3.2, close,
    volume: 5, minute_count: 1, source: "finam", last_minute: stamp, updated_at: stamp };
});

test("chart EMA, Wilder RSI and Wilder ATR match Collector analytics", () => {
  const command = process.env.CHART_PYTHON ?? "python";
  const [python, ...args] = existsSync(command) ? [command] : command.split(" ");
  const result = spawnSync(python, [...args, "-c", `
import json
import sys
from app.analysis import atr, ema_series, rsi_series

bars = json.load(sys.stdin)
close = [bar['close'] for bar in bars]
print(json.dumps({
    'ema20': ema_series(close, 20),
    'ema50': ema_series(close, 50),
    'ema200': ema_series(close, 200),
    'rsi': rsi_series(close, 14),
    'atr': [atr(bars[:i+1], 14) for i in range(len(bars))],
}))
`], { cwd: fileURLToPath(new URL("../../", import.meta.url)),
    encoding: "utf8", input: JSON.stringify(bars) });
  expect(result.status, result.stderr).toBe(0);
  const reference = JSON.parse(result.stdout) as Record<string, (number | null)[]>;
  for (const id of STUDY_IDS) {
    if (id === "sma") continue;
    const series = new IndicatorCalculation(id).update(bars, 0);
    for (const [index, value] of series.entries()) {
      if (reference[id][index] === null) expect(value).toBeNull();
      else expect(value).toBeCloseTo(reference[id][index]!, 9);
    }
  }
});

test("warm-up and revised live bars remain prefix-consistent for each study", () => {
  const cut = bars.length - 4;
  const replacement = { ...bars[cut], close: bars[cut].close + 1 };
  const changed = [...bars.slice(0, cut), replacement, ...bars.slice(cut + 1)];
  for (const id of STUDY_IDS) {
    const indicator = new IndicatorCalculation(id);
    const original = indicator.update(bars, 0);
    const tail = indicator.update(changed, cut);
    const full = new IndicatorCalculation(id).update(changed, 0);
    expect([...original.slice(0, cut), ...tail]).toEqual(full);
    expect(new IndicatorCalculation(id).update(bars.slice(0, 40), 0)).toEqual(full.slice(0, 40));
  }
  const sma = new IndicatorCalculation("sma").update(bars, 0);
  expect(sma.slice(0, 19)).toEqual(Array(19).fill(null));
  expect(sma[19]).toBeCloseTo(bars.slice(0, 20).reduce((sum, bar) => sum + bar.close, 0) / 20, 9);
});
