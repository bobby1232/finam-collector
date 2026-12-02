import { defineConfig } from "@playwright/test";

const baseURL = "http://127.0.0.1:18770";
export default defineConfig({
  testDir: "./tests",
  updateSnapshots: "none",
  snapshotPathTemplate: "{testDir}/visual/snapshots/{platform}/{arg}{ext}",
  use: {
    baseURL,
    viewport: { width: 1440, height: 900 },
  },
  webServer: {
    command: `${process.env.CHART_PYTHON ?? "python"} -m uvicorn app.main:app --lifespan off --host 127.0.0.1 --port 18770`,
    cwd: "..",
    url: `${baseURL}/chart`,
  },
});
