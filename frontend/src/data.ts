export const INTERVALS = ["1m", "3m", "5m", "15m", "30m", "45m", "1h", "2h", "4h", "1D", "1W", "1M"] as const;
export type Timeframe = typeof INTERVALS[number];

export class TimeframeManager {
  static options = INTERVALS;

  static accepts(value: unknown): value is Timeframe {
    return INTERVALS.some(interval => interval === value);
  }

  static seconds(interval: Timeframe): number {
    const unit = { m: 60, h: 3600, D: 86400, W: 604800, M: 2678400 };
    return Number.parseInt(interval) * unit[interval.at(-1) as keyof typeof unit];
  }
}

export interface Instrument {
  symbol: string;
  display_name: string;
  exchange: string | null;
  instrument_type: string | null;
  currency: string | null;
  tick_size: number | null;
  price_precision: number | null;
  trading_session: { timezone?: string; [key: string]: unknown } | string | null;
  available_timeframes: Timeframe[];
  earliest_available_candle: string | number | null;
  latest_available_candle: string | number | null;
  data_source: string | null;
  data_freshness_seconds: number | null;
  active_contract?: string | null;
}
export interface MarketStatus {
  collector_status: string;
  session_status: string;
  data_freshness_seconds?: number | null;
  poll_seconds?: number;
  stale_after_seconds?: number;
}

export type Candle = Readonly<{
  time: number;
  open: number;
  high: number;
  low: number;
  close: number;
  volume: number | null;
  source: string;
  minute_count: number;
  last_minute: string;
  updated_at: string;
  complete?: boolean;
  trading_date?: string | null;
  contract?: string | null;
  contract_count?: number;
}>;

export interface CandlePage {
  bars: Candle[];
  next_before: number | null;
  server_time: number;
}

type Cursor = { before?: number; since?: number; around?: number };
export type Connection = "connecting" | "connected" | "reconnecting" | "disconnected";
type StreamEvent = ({ type: "candles"; sequence?: number } & CandlePage) | { type: "heartbeat" | "error"; server_time?: number };
type CacheEntry = { page: CandlePage; time: number };

export class ChartDataProvider {
  private readonly cache = new Map<string, CacheEntry>();

  private async get<T>(path: string, signal: AbortSignal): Promise<T> {
    const response = await fetch(path, {
      signal: AbortSignal.any([signal, AbortSignal.timeout(12_000)]),
      cache: "no-store",
    });
    if (!response.ok) throw new Error(`HTTP ${response.status}`);
    return response.json();
  }

  async instruments(signal: AbortSignal): Promise<Instrument[]> {
    const { instruments } = await this.get<{ instruments: Instrument[] }>(
      "/api/chart/instruments", signal);
    return instruments;
  }

  marketStatus(symbol: string, signal: AbortSignal): Promise<MarketStatus> {
    const query = new URLSearchParams({ symbol });
    return this.get<MarketStatus>(`/api/chart/market-status?${query}`, signal);
  }

  private key(symbol: string, interval: Timeframe, cursor: Cursor): string {
    return JSON.stringify([symbol, interval, cursor.before, cursor.around]);
  }

  peek(symbol: string, interval: Timeframe): CandlePage | undefined {
    return this.cache.get(this.key(symbol, interval, {}))?.page;
  }

  async candles(symbol: string, interval: Timeframe, signal: AbortSignal,
    cursor: Cursor = {}, refresh = false): Promise<CandlePage> {
    const query = new URLSearchParams({ symbol, interval, limit: "500" });
    for (const [name, value] of Object.entries(cursor)) {
      if (value !== undefined) query.set(name, String(value));
    }
    const key = this.key(symbol, interval, cursor);
    const cached = cursor.since === undefined ? this.cache.get(key) : undefined;
    if (!refresh && cached && Date.now() - cached.time < 60_000) return cached.page;
    const page = await this.get<CandlePage>(`/api/chart/candles?${query}`, signal);
    if (cursor.since === undefined && !signal.aborted) {
      this.cache.delete(key);
      this.cache.set(key, { page, time: Date.now() });
      while (this.cache.size > 24) this.cache.delete(this.cache.keys().next().value!);
    }
    return page;
  }
}

export class MarketStream {
  constructor(
    private readonly symbol: string,
    private readonly interval: Timeframe,
    private readonly cursor: () => number | undefined,
    private readonly onData: (page: CandlePage) => void,
    private readonly onConnection: (state: Connection) => void,
    private readonly onHeartbeat: (serverTime?: number) => void,
    private readonly onReconnect: () => void,
  ) {}

  start(signal: AbortSignal): void {
    let socket: WebSocket | undefined;
    let timer: number | undefined;
    let timeout: number | undefined;
    let attempts = 0;
    let stopped = false;

    const clear = () => {
      window.clearTimeout(timer);
      window.clearTimeout(timeout);
    };
    const retry = () => {
      clear();
      if (stopped) return;
      this.onConnection(navigator.onLine && attempts < 4 ? "reconnecting" : "disconnected");
      if (navigator.onLine) {
        this.onReconnect();
        const delay = Math.min(30_000, 750 * 2 ** Math.min(attempts++, 6));
        timer = window.setTimeout(connect, delay + Math.random() * 300);
      }
    };
    const connect = () => {
      if (stopped || !navigator.onLine || socket) return;
      clear();
      const url = new URL("/ws/market-data", location.href);
      url.protocol = location.protocol === "https:" ? "wss:" : "ws:";
      url.searchParams.set("symbol", this.symbol);
      url.searchParams.set("interval", this.interval);
      const since = this.cursor();
      if (since !== undefined) url.searchParams.set("since", String(since));
      let current: WebSocket;
      try {
        current = new WebSocket(url);
      } catch {
        retry();
        return;
      }
      socket = current;
      let lastSequence = -1;
      const arm = () => {
        window.clearTimeout(timeout);
        timeout = window.setTimeout(() => current.close(), 45_000);
      };
      arm();
      current.onmessage = event => {
        if (stopped || socket !== current) return;
        let message: StreamEvent;
        try {
          message = JSON.parse(event.data);
        } catch {
          current.close();
          return;
        }
        if (message.type === "error") {
          current.close();
          return;
        }
        if (message.type !== "heartbeat" && message.type !== "candles") return;
        arm();
        attempts = 0;
        this.onConnection("connected");
        if (message.type === "candles") {
          if (message.sequence !== undefined) {
            if (message.sequence <= lastSequence) return;
            lastSequence = message.sequence;
          }
          this.onData(message);
        } else this.onHeartbeat(message.server_time);
      };
      current.onerror = () => current.close();
      current.onclose = () => {
        if (socket !== current) return;
        socket = undefined;
        retry();
      };
    };
    const offline = () => {
      clear();
      const current = socket;
      socket = undefined;
      current?.close();
      this.onConnection("disconnected");
    };
    signal.addEventListener("abort", () => {
      stopped = true;
      clear();
      const current = socket;
      socket = undefined;
      current?.close();
    }, { once: true });
    window.addEventListener("offline", offline, { signal });
    window.addEventListener("online", connect, { signal });
    if (!navigator.onLine) offline();
    else connect();
  }
}

export function lowerBound(bars: readonly Candle[], time: number): number {
  let lo = 0;
  let hi = bars.length;
  while (lo < hi) {
    const middle = (lo + hi) >>> 1;
    if (bars[middle].time < time) lo = middle + 1;
    else hi = middle;
  }
  return lo;
}

export function reconcileCandles(current: Candle[], received: Candle[]): {
  bars: Candle[]; start: number; duplicates: number;
} {
  const valid = received.filter(bar => [bar.time, bar.open, bar.high, bar.low, bar.close]
    .every(Number.isFinite));
  const incoming = [...valid].sort((a, b) => a.time - b.time);
  let result: Candle[] | undefined;
  let start = current.length;
  let duplicates = 0;
  for (const bar of incoming) {
    const bars = result ?? current;
    const i = lowerBound(bars, bar.time);
    const previous = bars[i]?.time === bar.time ? bars[i] : undefined;
    if (previous) {
      const newer = Date.parse(bar.updated_at) - Date.parse(previous.updated_at);
      if (newer < 0 || (newer === 0 && previous.complete && !bar.complete) ||
        (previous.open === bar.open && previous.high === bar.high && previous.low === bar.low &&
          previous.close === bar.close && previous.volume === bar.volume &&
          previous.source === bar.source && previous.minute_count === bar.minute_count &&
          previous.last_minute === bar.last_minute && previous.complete === bar.complete &&
          previous.updated_at === bar.updated_at && previous.trading_date === bar.trading_date &&
          previous.contract === bar.contract && previous.contract_count === bar.contract_count)) {
        duplicates++;
        continue;
      }
    }
    result ??= [...current];
    if (previous) result[i] = bar;
    else result.splice(i, 0, bar);
    start = Math.min(start, i);
  }
  return { bars: result ?? current, start, duplicates };
}
