import { expect, test } from "@playwright/test";
import { readFile } from "node:fs/promises";
import { heikinAshi } from "../src/series";
import { TYPES } from "../src/settings";
import { API_INTERVALS, bar, fixture } from "./support/market";

test("Heikin Ashi recursively transforms OHLC and preserves input", () => {
  const input = [
    { ...bar(0), open: 10, high: 15, low: 8, close: 13 },
    { ...bar(1), open: 15, high: 17, low: 14, close: 16 },
  ];
  const original = JSON.stringify(input);
  const result = heikinAshi(input);
  expect(result).toEqual([
    { time: input[0].time, open: 11.5, close: 11.5, high: 15, low: 8 },
    { time: input[1].time, open: 11.5, close: 15.5, high: 17, low: 11.5 },
  ]);
  expect(JSON.stringify(input)).toBe(original);
});

test("switches chart types and all supported timeframes without losing scale or settings", async ({ page }) => {
  const errors: string[] = [];
  page.on("pageerror", error => errors.push(error.message));
  const { requests } = await fixture(page, { stream: true, paging: false });
  await page.goto("/chart");
  await expect(page.locator("#status")).toHaveText("Данные получены");
  await expect(page.locator("#chart canvas").first()).toBeVisible();
  const plot = (await page.locator("#chart").boundingBox())!;
  const x = plot.x + plot.width * 0.62;
  const y = plot.y + plot.height * 0.48;
  await page.mouse.move(x, y);
  await page.mouse.wheel(0, -235);
  await page.mouse.move(x, y + 3);
  const hovered = await page.locator("#candle-time").textContent();
  const originalRequests = requests.length;
  for (const type of Object.keys(TYPES)) {
    await page.locator("#chart-type").selectOption(type);
    await expect(page.locator("#candle-time")).toHaveText(hovered!);
    await page.mouse.move(x, y + 4);
    await expect(page.locator("#candle-time")).toHaveText(hovered!);
    await page.mouse.move(x, y + 3);
  }
  expect(requests).toHaveLength(originalRequests);

  for (const interval of API_INTERVALS) {
    await page.locator("#timeframe-select").selectOption(interval);
    await expect(page.locator("#timeframe-select")).toHaveValue(interval);
    await expect(page.locator("#status")).toHaveText("Данные получены");
    // Selecting the already active interval can reuse loaded data.
    expect(requests.at(-1)?.searchParams.get("interval")).toBe(interval);
  }
  await page.locator("#chart-type").selectOption("heikin");
  await expect(page.locator("#synthetic")).toBeVisible();
  await expect(page.locator("#raw-caption")).toBeVisible();
  await page.locator("#ema").click();
  await page.reload();
  await expect(page.locator("#chart-type")).toHaveValue("heikin");
  await expect(page.locator("#ema")).toHaveAttribute("aria-pressed", "true");
  await expect(page.locator("#timeframe-select")).toHaveValue("1M");
  await expect(page.locator("#status")).toHaveText("Данные получены");
  await expect(page.getByRole("link", { name: "TradingView Lightweight Charts™" }))
    .toHaveAttribute("href", "https://www.tradingview.com/");
  expect((await page.request.get("/chart/assets/NOTICE")).status()).toBe(200);
  expect(errors).toEqual([]);
});

test("loads history, switches symbols, handles no data and retries HTTP on mobile", async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  const api = await fixture(page, { stream: true });
  await page.goto("/chart");
  await expect(page.locator("#source")).toContainText("200 свечей");
  expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBe(390);
  await page.getByRole("button", { name: "К последней →" }).click();
  await page.getByRole("button", { name: "Загрузить ещё" }).click();
  await expect(page.locator("#source")).toContainText("275 свечей");
  expect(api.requests.at(-1)?.searchParams.get("before")).not.toBeNull();
  await expect(page.getByRole("button", { name: "Загрузить ещё" })).toBeDisabled();

  await page.locator("#symbol").selectOption("OTHER@TEST");
  await page.locator("#symbol").selectOption("EMPTY@TEST");
  await expect(page.locator("#message")).toHaveText("Для инструмента пока нет свечей");
  await expect(page.locator("#close")).toBeHidden();

  api.fail();
  await page.locator("#symbol").selectOption("SI@CONT");
  await expect(page.locator("#status")).toHaveText("Ошибка обновления");
  api.recover();
  await page.getByRole("button", { name: "Повторить" }).click();
  await expect(page.locator("#status")).toHaveText("Данные получены");
});

test("applies ordered WebSocket updates, closes a candle and reconnects", async ({ page }) => {
  const api = await fixture(page, { stream: true, paging: false, currentCandle: true });
  await page.goto("/chart");
  await expect(page.locator("#source")).toContainText("200 свечей");
  await expect(page.locator("#connection")).toHaveAttribute("data-state", "connected");
  await expect(page.locator("#forming")).toBeVisible();
  const latest = bar(274, "15m");
  const change = { ...latest, close: 97234, high: 97300 };
  api.stream([change], 2);
  await expect(page.locator("#close")).toHaveText(/97\s*234/);
  await expect(page.locator("#forming")).toBeHidden();
  api.stream([{ ...latest, close: 12 }], 1);
  await page.waitForTimeout(100);
  await expect(page.locator("#close")).toHaveText(/97\s*234/);
  api.stream([change, change], 3);
  await expect(page.locator("#close")).toHaveText(/97\s*234/);
  await expect(page.locator("#source")).toContainText("200 свечей");

  await api.disconnect();
  await expect(page.locator("#connection")).toHaveAttribute("data-state", /reconnecting|disconnected/);
  await expect.poll(() => api.connections.length, { timeout: 15_000 }).toBe(2);
  await expect(page.locator("#connection")).toHaveAttribute("data-state", "connected");
  const next = { ...bar(275, "15m"), complete: false };
  api.stream([next, next]);
  await expect(page.locator("#source")).toContainText("201 свечей");
  await expect(page.locator("#forming")).toBeVisible();
});

test("falls back to fetching recent bars when WebSocket is unavailable", async ({ page }) => {
  const api = await fixture(page, { paging: false });
  await page.clock.install();
  await page.goto("/chart");
  await expect(page.locator("#source")).toContainText("200 свечей");
  await page.clock.fastForward(30_000);
  await expect(page.locator("#source")).toContainText("201 свечей");
  expect(api.requests.some(url => url.searchParams.has("since"))).toBe(true);
});

for (const followLatest of [undefined, true]) {
  test(`restores a wide live viewport and streams candles (${followLatest ? "saved follow mode" : "legacy settings"})`, async ({ page }) => {
    const market = await fixture(page, { stream: true, currentCandle: true });
    const point = (index: number) => bar(index, "15m");
    const end = followLatest ? 50 : 274;
    await page.addInitScript(viewport => {
      localStorage.setItem("finam.chart.v2", JSON.stringify({ viewport }));
    }, { symbol: "SI@CONT", timeframe: "15m", from: point(end - 249).time, to: point(end).time, followLatest });

    await page.goto("/chart");
    await expect(page.locator("#connection")).toHaveAttribute("data-state", "connected");
    await expect(page.locator("#status")).toHaveText("Данные получены");
    await expect(page.locator("#source")).toContainText("275 свечей");
    expect(market.requests.some(url => url.searchParams.has("before"))).toBe(true);
    expect(market.requests.some(url => url.searchParams.has("around"))).toBe(false);

    market.stream([{ ...point(274), close: 97234, high: 97300, complete: false }]);
    await expect(page.locator("#close")).toHaveText(/97\s*234/);
    market.stream([{ ...point(275), close: 97456, high: 97500, complete: false }]);
    await expect(page.locator("#source")).toContainText("276 свечей");
    await expect(page.locator("#close")).toHaveText(/97\s*456/);
  });
}

test("keeps a saved archive viewport until returning to the latest candle", async ({ page }) => {
  const market = await fixture(page, { stream: true });
  const history = Array.from({ length: 10 }, (_, index) => bar(index, "15m"));
  await page.addInitScript(viewport => {
    localStorage.setItem("finam.chart.v2", JSON.stringify({ viewport }));
  }, { symbol: "SI@CONT", timeframe: "15m", from: history[0].time, to: history[9].time, followLatest: false });
  await page.route("**/api/chart/candles?*", route => {
    if (!new URL(route.request().url()).searchParams.has("around")) return route.fallback();
    return route.fulfill({ json: { bars: history, next_before: null, server_time: bar(274, "15m").time } });
  });

  await page.goto("/chart");
  await expect(page.locator("#connection")).toHaveAttribute("data-state", "connected");
  await expect(page.locator("#status")).toHaveText("Архивный диапазон");
  market.stream([bar(275, "15m")]);
  await expect(page.locator("#source")).toContainText("10 свечей");
  await page.getByRole("button", { name: "К последней →" }).click();
  await expect(page.locator("#status")).toHaveText("Данные получены");
  market.stream([bar(275, "15m")]);
  await expect(page.locator("#source")).toContainText("201 свечей");
  await expect.poll(() => page.evaluate(() =>
    JSON.parse(localStorage.getItem("finam.chart.v2")!).viewport.followLatest,
  )).toBe(true);
});

test("persists light theme and RSI and exports PNG and visible OHLCV", async ({ page }) => {
  await fixture(page, { stream: true });
  await page.goto("/chart");
  await expect(page.locator("#status")).toHaveText("Данные получены");
  await page.locator("#settings").click();
  await page.locator("#theme").selectOption("light");
  await expect(page.locator("html")).toHaveAttribute("data-theme", "light");
  await page.locator("#close-settings").click();
  const rsi = page.locator("#study-rsi");
  const plotCanvases = page.locator("#chart canvas");
  const originalCanvasCount = await plotCanvases.count();
  await page.locator("#indicators").click();
  await rsi.check();
  await expect.poll(() => plotCanvases.count()).toBeGreaterThan(originalCanvasCount);
  await page.locator("#close-settings").click();
  await page.reload();
  await expect(page.locator("#status")).toHaveText("Данные получены");
  await page.locator("#settings").click();
  await expect(page.locator("#theme")).toHaveValue("light");
  await page.locator("#close-settings").click();
  await page.locator("#indicators").click();
  await expect(rsi).toBeChecked();
  await page.locator("#close-settings").click();
  const download = page.waitForEvent("download");
  await page.locator("#export-png").click();
  const png = await download;
  expect(png.suggestedFilename()).toMatch(/\.png$/i);
  expect(await png.failure()).toBeNull();
  const pngBytes = await readFile(await png.path());
  expect(pngBytes.subarray(0, 8).toString("hex")).toBe("89504e470d0a1a0a");

  await page.locator("#actions").click();
  const csvDownload = page.waitForEvent("download");
  await page.locator('#context-menu button[data-action="csv"]').click();
  const csv = await csvDownload;
  const lines = (await readFile(await csv.path(), "utf8")).trim().split("\r\n");
  expect(lines[0]).toBe("time_utc,open,high,low,close,volume,trading_date,complete");
  expect(lines.length).toBeGreaterThan(2);
  expect(lines.length).toBeLessThan(201);
});

test("shows stale instrument data independently of an active connection and collector degradation", async ({ page }) => {
  await fixture(page, { stream: true, degraded: true });
  await page.goto("/chart");
  await expect(page.locator("#connection")).toHaveAttribute("data-state", "connected");
  await expect(page.locator("#collector-status")).toHaveAttribute("data-state", "degraded");
  await expect(page.locator("#session-status")).toHaveText("Сессия открыта");
  await expect(page.locator("#freshness")).toContainText("Устаревшие данные");
});


test("fills a multi-page reconnect gap and keeps the loaded prefix", async ({ page }) => {
  const market = await fixture(page, { stream: true });
  const point = (index: number) => bar(index, "15m");
  await page.route("**/api/chart/candles?*", async route => {
    const before = new URL(route.request().url()).searchParams.get("before");
    const recent = before === String(point(775).time);
    if (!recent && before !== String(point(275).time)) return route.fallback();
    return route.fulfill({ json: {
      bars: Array.from({ length: recent ? 500 : 275 }, (_, i) => point((recent ? 275 : 0) + i)),
      next_before: recent ? point(275).time : null, server_time: point(899).time + 30,
    } });
  });
  await page.goto("/chart");
  await expect(page.locator("#source")).toContainText("200 свечей");
  await expect(page.locator("#connection")).toHaveAttribute("data-state", "connected");
  market.connections.at(-1)!.socket.send(JSON.stringify({
    type: "candles", sequence: 1, bars: Array.from({ length: 125 }, (_, i) => point(775 + i)),
    next_before: point(775).time, server_time: point(899).time + 30,
  }));
  await expect(page.locator("#source")).toContainText("825 свечей");
});
