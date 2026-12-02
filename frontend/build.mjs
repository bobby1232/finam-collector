import { copyFile, mkdir } from "node:fs/promises";
import { fileURLToPath } from "node:url";
import { build } from "esbuild";

const root = new URL("./", import.meta.url);
const destination = new URL("../app/static/chart/", root);
await mkdir(destination, { recursive: true });
await build({
  absWorkingDir: fileURLToPath(root),
  entryPoints: ["src/main.ts"],
  outfile: fileURLToPath(new URL("chart.js", destination)),
  bundle: true,
  minify: true,
  target: "es2022",
  format: "esm",
  legalComments: "inline",
});
const assets = {
  "index.html": "index.html",
  "chart.css": "chart.css",
  "NOTICE": "NOTICE",
  "LICENSE": "node_modules/lightweight-charts/LICENSE",
  "LICENSE.fancy-canvas": "LICENSE.fancy-canvas",
};
await Promise.all(Object.entries(assets).map(([name, source]) =>
  copyFile(new URL(source, root), new URL(name, destination)),
));
