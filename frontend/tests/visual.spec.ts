import { expect, test } from "@playwright/test";
import { fixture } from "./support/market";

const viewports = [
  { width: 1920, height: 1080, device: "desktop-1920" },
  { width: 1440, height: 900, device: "desktop-1440" },
  { width: 768, height: 1024, device: "tablet" },
  { width: 390, height: 844, device: "mobile" },
];

for (const { width, height, device } of viewports) {
  test(`visual workspace layout · ${device}`, async ({ page }) => {
    await page.setViewportSize({ width, height });
    await fixture(page, { stream: true, count: 500 });
    await page.goto("/chart");
    await expect(page.locator("#status")).toHaveText("Данные получены");
    await expect(page.locator("#connection")).toHaveAttribute("data-state", "connected");
    await expect(page.locator("#collector-status")).toHaveAttribute("data-state", "ok");
    await page.locator("#ema").click();
    await page.mouse.move(2, 2);
    await page.evaluate(async () => {
      await document.fonts.ready;
      await new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)));
    });
    const plot = page.locator("#chart");
    await expect(plot.locator("canvas").first()).toBeVisible();
    const plotBox = (await plot.boundingBox())!;
    expect(plotBox.width).toBeGreaterThan(width * 0.85);
    expect(plotBox.height).toBeGreaterThan(Math.min(height * 0.42, 460));
    expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBe(width);
    const name = `${device}-${width}x${height}.png`;
    if (process.env.CHART_CAPTURE_DIR) {
      await page.screenshot({ path: `${process.env.CHART_CAPTURE_DIR}/${name}` });
    }
    await expect(page).toHaveScreenshot(name, {
      animations: "disabled", caret: "hide", maxDiffPixelRatio: 0.015,
    });
  });
}
