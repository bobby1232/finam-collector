import type { Candle } from "./data";

export function download(blob: Blob, name: string): void {
  const url = URL.createObjectURL(blob);
  const link = document.createElement("a");
  link.href = url;
  link.download = name;
  link.click();
  window.setTimeout(() => URL.revokeObjectURL(url), 30_000);
}

export async function makePng(canvas: HTMLCanvasElement, label: string, attribution: string,
  light: boolean): Promise<Blob> {
  const result = document.createElement("canvas");
  const scale = Math.max(1, devicePixelRatio);
  const footer = 48 * scale;
  result.width = canvas.width;
  result.height = canvas.height + footer;
  const context = result.getContext("2d");
  if (!context) throw new Error("Canvas unavailable");
  context.drawImage(canvas, 0, 0);
  context.fillStyle = light ? "#f5f6fa" : "#1e222d";
  context.fillRect(0, canvas.height, canvas.width, footer);
  context.fillStyle = light ? "#263047" : "#d1d4dc";
  context.font = `${12 * scale}px system-ui`;
  context.fillText(label, 10 * scale, canvas.height + 18 * scale, canvas.width - 20 * scale);
  context.fillText(attribution, 10 * scale, canvas.height + 36 * scale, canvas.width - 20 * scale);
  return new Promise((resolve, reject) =>
    result.toBlob(blob => blob ? resolve(blob) : reject(new Error("PNG encoding failed")), "image/png"));
}

export function makeCsv(bars: Candle[]): Blob {
  const lines = ["time_utc,open,high,low,close,volume,trading_date,complete"];
  for (const bar of bars) {
    lines.push([new Date(bar.time * 1000).toISOString(), bar.open, bar.high, bar.low,
      bar.close, bar.volume ?? "", bar.trading_date ?? "", bar.complete ?? ""].join(","));
  }
  return new Blob([lines.join("\r\n") + "\r\n"], { type: "text/csv;charset=utf-8" });
}
