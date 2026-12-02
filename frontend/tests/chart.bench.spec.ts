import { expect, test } from "@playwright/test";
import { build } from "esbuild";
import { fileURLToPath } from "node:url";
import { fixture } from "./support/market";

const engineFixture = fileURLToPath(new URL("./support/renderer_bench.ts", import.meta.url));

test("measures cold open and cached interval switch", async ({ page }) => {
  const market = await fixture(page, { stream: true, count: 500, paging: false });
  const start = performance.now();
  await page.goto("/chart");
  await expect(page.locator("#source")).toContainText("500 свечей");
  const cold = performance.now() - start;

  const timeframes = page.locator("#timeframe-select");
  await timeframes.selectOption("5m");
  await expect(page.locator("#status")).toHaveText("Данные получены");
  const initialPages = () => market.requests.filter(url =>
    url.searchParams.get("interval") === "15m" && !url.searchParams.has("since"));
  expect(initialPages().map(url => url.searchParams.get("limit"))).toEqual(["500"]);
  const switchStart = performance.now();
  await timeframes.selectOption("15m");
  await expect(page.locator("#source")).toHaveText(/50[01] свечей/);
  const cached = performance.now() - switchStart;
  expect(initialPages()).toHaveLength(1);
  console.log(`WORKSPACE_BENCH ${JSON.stringify({ cold_load_ms: Math.round(cold), cached_switch_ms: Math.round(cached) })}`);
});

test("measures rendering and tail updates on 1k, 10k, 50k and 100k candles", async ({ page }) => {
  const result = await build({ entryPoints: [engineFixture], bundle: true, minify: true,
    define: { "process.env.NODE_ENV": JSON.stringify("production") },
    write: false, format: "esm", platform: "browser", target: "es2022" });
  await page.route("**/__chart_renderer_bench.js", route => route.fulfill({
    contentType: "text/javascript", body: result.outputFiles[0].text,
  }));
  await page.route("**/__chart_renderer_bench", route => route.fulfill({
    contentType: "text/html",
    body: '<!doctype html><meta charset="utf-8"><div id="chart" style="width: 1312px; height: 640px"></div>' +
      '<script type="module" src="/__chart_renderer_bench.js"></script>',
  }));
  await page.goto("/__chart_renderer_bench");
  const output = await page.evaluate(async () => {
    const run = (window as Window & { runChartBenchmark(): Promise<unknown> }).runChartBenchmark;
    return run();
  });
  expect(output).toEqual([
    expect.objectContaining({ candles: 1000, initial_paint_ms: expect.any(Number), update_p95_ms: expect.any(Number) }),
    expect.objectContaining({ candles: 10000, initial_paint_ms: expect.any(Number), update_p95_ms: expect.any(Number) }),
    expect.objectContaining({ candles: 50000, initial_paint_ms: expect.any(Number), update_p95_ms: expect.any(Number) }),
    expect.objectContaining({ candles: 100000, initial_paint_ms: expect.any(Number), update_p95_ms: expect.any(Number) }),
  ]);
  console.log(`RENDERER_BENCH ${JSON.stringify(output)}`);
});
