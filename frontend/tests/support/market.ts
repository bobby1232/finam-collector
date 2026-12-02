import type { Page, WebSocketRoute } from "@playwright/test";
import type { Candle } from "../../src/data";

export const START = Date.parse("2024-01-02T21:00:00Z") / 1000;
export const API_INTERVALS = ["1m", "3m", "5m", "15m", "30m", "45m", "1h", "2h", "4h", "1D", "1W", "1M"];

export function fixtureTime(index: number, interval: string): number {
  const count = Number.parseInt(interval);
  switch (interval.at(-1)) {
    case "m": return START + index * 60 * count;
    case "h": return START + index * 3600 * count;
    case "D": return START + index * 86_400;
    case "W": return Date.parse("2023-12-31T21:00:00Z") / 1000 + index * 604_800;
    case "M": return Date.UTC(1970, index) / 1000 - 10_800;
    default: throw new Error(`Fixture interval ${interval} is unsupported`);
  }
}

export function bar(index: number, interval = "1m"): Candle {
  const close = Math.round(96250 + Math.sin(index / 8) * 239 + index * 1.7 + Math.sin(index * 9) * 44);
  const open = close + Math.round(Math.sin(index * 1.5) * 72);
  const time = fixtureTime(index, interval);
  const stamp = new Date(time * 1000).toISOString();
  return { time, open, close, low: Math.min(open, close) - 20, high: Math.max(open, close) + 35,
    source: "finam", volume: index % 20 ? Math.round(10 + (Math.sin(index) + 1) * 500) : null,
    minute_count: 1, last_minute: stamp, updated_at: stamp, complete: true,
    end_time: fixtureTime(index + 1, interval), trading_date: new Date((time + 10_800) * 1000).toISOString().slice(0, 10),
  } as Candle;
}

const symbols = [
  ["SI@CONT", "Si · непрерывный фьючерс"],
  ["EMPTY@TEST", "Без истории"],
  ["OTHER@TEST", "Другой инструмент"],
];

export interface MarketFixture {
  requests: URL[];
  connections: { socket: WebSocketRoute; sequence: number }[];
  disconnect(): Promise<void>;
  stream(bars: Candle[], sequence?: number): void;
  fail(): void;
  recover(): void;
}

export async function fixture(page: Page, options: { stream?: boolean; paging?: boolean; count?: number; degraded?: boolean; currentCandle?: boolean } = {}): Promise<MarketFixture> {
  const requests: URL[] = [];
  const connections: MarketFixture["connections"] = [];
  let failed = false;
  let streaming = options.stream ?? false;
  const end = 75 + (options.count ?? 200);
  const age = options.degraded ? 1200 : 30;
  await page.route("**/api/chart/instruments", route => route.fulfill({ json: {
    instruments: symbols.map(([symbol, displayName]) => ({
      symbol, display_name: displayName, exchange: "MOEX", instrument_type: "future", currency: "RUB",
      tick_size: 1, price_precision: 0, trading_session: { timezone: "Europe/Moscow" },
      available_timeframes: API_INTERVALS, earliest_available_candle: symbol === "EMPTY@TEST" ? null : START,
      latest_available_candle: symbol === "EMPTY@TEST" ? null : START + (end - 1) * 900,
      data_source: "finam", data_freshness_seconds: age, active_contract: null,
    })),
  } }));
  await page.route("**/api/chart/market-status?*", route => route.fulfill({ json: {
    symbol: new URL(route.request().url()).searchParams.get("symbol"),
    collector_status: options.degraded ? "degraded" : "ok", session_status: "open",
    server_time: fixtureTime(end - 1, "15m") + age,
    latest_available_candle: START + (end - 1) * 900, data_source: "finam", data_freshness_seconds: age, poll_seconds: 30,
  } }));
  await page.route("**/api/chart/candles?*", async route => {
    const url = new URL(route.request().url());
    requests.push(url);
    const interval = url.searchParams.get("interval") ?? "15m";
    const before = url.searchParams.get("before");
    const since = url.searchParams.get("since");
    if (failed) return route.fulfill({ status: 503 });
    const symbol = url.searchParams.get("symbol");
    if (symbol === "OTHER@TEST") await new Promise(resolve => setTimeout(resolve, 350));
    const bars = symbol === "EMPTY@TEST" ? [] : Array.from(
      { length: before ? 75 : since ? 4 : end - 75 },
      (_, i) => {
        const index = i + (before ? 0 : since ? end - 3 : 75);
        const point = bar(index, interval);
        return options.currentCandle && index === end - 1 ? { ...point, complete: false } : point;
      },
    );
    return route.fulfill({ json: {
      bars, server_time: (bars.at(-1)?.time ?? fixtureTime(end - 1, interval)) + age,
      next_before: options.paging !== false && !before && !since && bars.length ? bars[0].time : null,
    } });
  });
  await page.routeWebSocket("**/ws/market-data?*", socket => {
    if (!streaming) return socket.close({ code: 1011, reason: "Fixture WebSocket unavailable" });
    connections.push({ socket, sequence: 0 });
    const interval = new URL(socket.url()).searchParams.get("interval") ?? "15m";
    socket.send(JSON.stringify({ type: "heartbeat", server_time: fixtureTime(end - 1, interval) + age }));
  });
  return {
    requests,
    connections,
    disconnect: async () => {
      const current = connections.at(-1);
      if (current) await current.socket.close({ code: 1011, reason: "Fixture upstream suspended" });
    },
    stream: (bars, sequence) => {
      const current = connections.at(-1);
      if (!current) throw new Error("No browser WebSocket connected");
      if (sequence === undefined) sequence = ++current.sequence;
      current.socket.send(JSON.stringify({
        type: "candles", bars, next_before: null, server_time: (bars.at(-1)?.time ?? START) + age, sequence,
      }));
    },
    fail: () => { failed = true; streaming = false; },
    recover: () => { failed = false; streaming = true; },
  };
}
