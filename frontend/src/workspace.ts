import {
  ChartDataProvider, MarketStream, TimeframeManager, lowerBound, reconcileCandles,
  type Candle, type CandlePage, type Connection, type Instrument, type MarketStatus, type Timeframe,
} from "./data";
import { ChartEngine, barDateTime, STUDY_DEFAULTS } from "./engine";
import { ChartSettingsStore, type ChartSettings, type Viewport } from "./settings";
import { ChartSettingsDialog, ChartToolbar } from "./controls";
import { display, element, number, text } from "./dom";
import { download, makeCsv, makePng } from "./workspace-export";

const SOURCES: Record<string, string> = { finam: "Finam", moex: "MOEX ISS", mixed: "Finam + MOEX ISS" };
const RANGE_INTERVAL: Record<string, Timeframe> = {
  "1D": "1m", "5D": "15m", "1M": "1h", "3M": "4h", "6M": "1D",
  YTD: "1D", "1Y": "1D", "5Y": "1W", ALL: "1W",
};
const CONNECTIONS: Record<Connection, string> = {
  connecting: "Подключение", connected: "Соединение установлено",
  reconnecting: "Переподключение", disconnected: "Соединение прервано",
};
const MAX_BARS = 100_000;

interface Selection {
  controller: AbortController;
  navigation?: AbortController;
  instrument: Instrument;
  interval: Timeframe;
  bars: Candle[];
  feedLast?: Candle;
  next: number | null;
  busy: boolean;
  paging: boolean;
  historical: boolean;
  interacted: boolean;
  error: boolean;
  serverTime: number;
  lastPoll: number;
  status?: MarketStatus;
  recovery?: CandlePage;
}

class ChartStatusBar {
  private timer?: number;
  connection: Connection = "connecting";
  readonly metrics = {
    chart_initial_load_ms: 0,
    chart_update_latency_ms: 0,
    candles_loaded_total: 0,
    websocket_reconnect_total: 0,
    candle_gap_total: 0,
    candle_duplicate_total: 0,
    chart_render_errors_total: 0,
  };

  setConnection(state: Connection): void {
    this.connection = state;
    const node = element("connection");
    node.dataset.state = state;
    node.textContent = CONNECTIONS[state];
  }

  measure(name: "chart_initial_load_ms" | "chart_update_latency_ms", ms: number): void {
    this.metrics[name] = Math.round(ms * 100) / 100;
    performance.measure(name, { start: performance.now() - ms, duration: ms });
    performance.clearMeasures(name);
  }

  render(selection: Selection, settings: Readonly<ChartSettings>): void {
    const { bars, historical, status, error, serverTime } = selection;
    const latest = selection.feedLast;
    const timestamp = latest ? Date.parse(latest.last_minute) : NaN;
    const age = Number.isFinite(timestamp) ? Math.max(0, serverTime - timestamp / 1000) : null;
    const stale = age !== null && status?.session_status !== "closed" &&
      status?.session_status !== "break" && age > (status?.stale_after_seconds ?? 300);
    const indicator = element("status");
    indicator.textContent = error ? "Ошибка обновления" : historical ? "Архивный диапазон"
      : bars.length ? "Данные получены" : "Нет свечей";
    indicator.dataset.state = error ? "error" : bars.length ? "ready" : "empty";
    const timestampLabel = latest ? barDateTime(settings).format(Date.parse(latest.updated_at)) : "";
    const freshness = element("freshness");
    freshness.textContent = latest ? `${stale ? "Устаревшие данные · " : ""}Обновлено ${timestampLabel} · ${ageLabel(age)}` : "";
    freshness.classList.toggle("old", stale);
    freshness.title = latest ? `Последняя минута ${barDateTime(settings).format(timestamp)}` : "";
    text("source", latest ? [SOURCES[latest.source] ?? latest.source,
      `${number.format(bars.length)} свечей`, latest.volume == null ? "Объём отсутствует" : ""]
      .filter(Boolean).join(" · ") : "");
    const collector = element("collector-status");
    collector.dataset.state = status?.collector_status ?? "";
    collector.textContent = status?.collector_status === "degraded" ? "Collector: сбой"
      : status?.collector_status === "ok" ? "Collector: работает" : "Collector: нет статуса";
    const sessionLabels: Record<string, string> = { open: "Сессия открыта", closed: "Сессия закрыта",
      break: "Перерыв", unknown: "Сессия: нет статуса" };
    text("session-status", sessionLabels[status?.session_status ?? "unknown"] ?? sessionLabels.unknown);
    window.clearTimeout(this.timer);
    this.timer = window.setTimeout(() => {
      const entries = Object.entries(this.metrics).flatMap(([name, value]) => {
        const label = document.createElement("dt");
        label.textContent = name;
        const item = document.createElement("dd");
        item.textContent = String(value);
        return [label, item];
      });
      element("metrics").replaceChildren(...entries);
    }, 100);
  }

  loading(): void {
    text("status", "Загрузка данных");
    element("status").dataset.state = "loading";
    for (const id of ["freshness", "source", "collector-status", "session-status"]) text(id, "");
  }

  destroy(): void { window.clearTimeout(this.timer); }
}

function ageLabel(age: number | null): string {
  if (age == null) return "возраст неизвестен";
  if (age < 60) return `${Math.floor(age)} с назад`;
  if (age < 3600) return `${Math.floor(age / 60)} мин назад`;
  if (age < 86400) return `${Math.floor(age / 3600)} ч назад`;
  return `${Math.floor(age / 86400)} дн. назад`;
}

function epoch(value: number | string | null | undefined): number | undefined {
  const time = typeof value === "number" ? value : value ? Date.parse(value) / 1000 : NaN;
  return Number.isFinite(time) ? time : undefined;
}

function relativeStart(range: string, end: number, earliest: number): number {
  const mos = new Date((end + 10800) * 1000);
  switch (range) {
    case "ALL": return earliest;
    case "YTD": return Date.UTC(mos.getUTCFullYear(), 0, 1) / 1000 - 10800;
    case "1D": return end - 86400;
    case "5D": return end - 5 * 86400;
    default: {
      const months = Number.parseInt(range) * (range.endsWith("Y") ? 12 : 1);
      const day = mos.getUTCDate();
      mos.setUTCDate(1);
      mos.setUTCMonth(mos.getUTCMonth() - months);
      const days = new Date(Date.UTC(mos.getUTCFullYear(), mos.getUTCMonth() + 1, 0)).getUTCDate();
      mos.setUTCDate(Math.min(day, days));
      return mos.getTime() / 1000 - 10800;
    }
  }
}

export class ChartWorkspace {
  private readonly lifecycle = new AbortController();
  private readonly store = new ChartSettingsStore();
  private readonly provider = new ChartDataProvider();
  private readonly toolbar: ChartToolbar;
  private readonly dialog: ChartSettingsDialog;
  private readonly engine: ChartEngine;
  private readonly status = new ChartStatusBar();
  private readonly older = element<HTMLButtonElement>("older");
  private readonly retry = element<HTMLButtonElement>("retry");
  private readonly chart = element("chart");
  private selection?: Selection;
  private hover?: Candle;
  private symbols: Instrument[] = [];
  private timer: number;
  private viewSave?: number;
  private selectedRange?: string;

  constructor() {
    const { signal } = this.lifecycle;
    this.toolbar = new ChartToolbar(patch => this.change(patch), signal);
    this.dialog = new ChartSettingsDialog(patch => this.change(patch), () => {
      this.store.restoreDefaults();
      this.applySettings();
      this.engine.fit();
    }, signal);
    this.engine = new ChartEngine(this.chart, this.store.value);
    const interact = () => {
      if (this.selection) this.selection.interacted = true;
    };
    this.chart.addEventListener("pointerdown", interact, { signal, capture: true });
    this.chart.addEventListener("wheel", interact, { signal, passive: true, capture: true });
    element("surface").addEventListener("pointerup", () => this.rememberPaneSizes(), { signal });
    this.engine.events.on("crosshair", bar => {
      this.hover = bar;
      this.renderCandle();
    }, signal);
    this.engine.events.on("logUnavailable", invalid => {
      if (invalid) this.notice("Логарифмическая шкала недоступна для неположительных цен.");
    }, signal);
    this.engine.events.on("range", range => {
      if (!range || !this.selection?.interacted) return;
      if (range.from < 25) void this.loadOlder(this.selection);
      this.scheduleViewSave();
    }, signal);
    this.older.addEventListener("click", () => {
      if (this.selection) void this.loadOlder(this.selection);
    }, { signal });
    this.retry.addEventListener("click", () => {
      if (this.selection) void this.poll(this.selection, true);
      else void this.start();
    }, { signal });
    this.setupNavigation(signal);
    document.addEventListener("visibilitychange", () => {
      if (!document.hidden && this.selection) void this.poll(this.selection, true);
    }, { signal });
    this.timer = window.setInterval(() => {
      const selection = this.selection;
      if (!selection || document.hidden) return;
      selection.serverTime = Math.max(selection.serverTime, Math.floor(Date.now() / 1000));
      if (this.status.connection !== "connected") {
        const period = Math.max(10, Math.min(120, selection.status?.poll_seconds ?? 15));
        if (Date.now() - selection.lastPoll >= period * 1000) void this.poll(selection);
      }
    }, 1_000);
    this.applySettings();
    void this.start();
  }

  private async start(): Promise<void> {
    this.status.loading();
    this.showMessage("Загрузка инструментов…");
    this.retry.hidden = true;
    const { signal } = this.lifecycle;
    try {
      this.symbols = await this.provider.instruments(signal);
      if (signal.aborted) return;
      this.toolbar.instruments(this.symbols);
      const selected = this.symbols.find(item => item.symbol === this.store.value.symbol) ?? this.symbols[0];
      if (!selected) {
        this.status.setConnection(navigator.onLine ? "connected" : "disconnected");
        text("status", "Нет инструментов");
        this.showMessage("Нет настроенных инструментов с минутной историей");
        return;
      }
      this.change({ symbol: selected.symbol });
    } catch {
      if (signal.aborted) return;
      this.status.setConnection("disconnected");
      text("status", "Ошибка обновления");
      element("status").dataset.state = "error";
      this.showMessage("Не удалось загрузить список инструментов");
      this.retry.hidden = false;
    }
  }

  private change(patch: Partial<ChartSettings>, range?: string): void {
    const old = this.store.value;
    const instrument = this.symbols.find(item => item.symbol === (patch.symbol ?? old.symbol));
    const requested = patch.timeframe ?? old.timeframe;
    const interval = instrument?.available_timeframes.length &&
      !instrument.available_timeframes.includes(requested) ? instrument.available_timeframes[0] : requested;
    const datasetChanged = old.symbol !== (patch.symbol ?? old.symbol) || old.timeframe !== interval;
    this.store.update({ ...patch, timeframe: interval, ...(datasetChanged ? { viewport: undefined } : {}) });
    this.applySettings();
    if (!instrument || (this.selection?.instrument.symbol === instrument.symbol &&
      this.selection.interval === interval)) return;
    window.clearTimeout(this.viewSave);
    this.selection?.controller.abort();
    const selection: Selection = { controller: new AbortController(), instrument, interval,
      bars: [], next: null, busy: false, paging: false, historical: false, interacted: false,
      error: false, serverTime: 0, lastPoll: 0 };
    this.selection = selection;
    this.hover = undefined;
    this.selectedRange = range;
    this.engine.setInstrument({ tick_size: instrument.tick_size, price_precision: instrument.price_precision });
    this.engine.setBars([], true);
    this.renderCandle();
    this.updateOlder();
    this.renderRanges();
    this.notice("");
    this.status.setConnection("connecting");
    this.status.loading();
    this.showMessage("Загрузка свечей…");
    this.retry.hidden = true;
    void this.openSelection(selection, range);
  }

  private async openSelection(selection: Selection, range?: string): Promise<void> {
    const { controller, instrument, interval } = selection;
    const started = performance.now();
    const saved = this.store.value.viewport;
    const cached = this.provider.peek(instrument.symbol, interval);
    if (cached) this.receive(selection, cached);
    void this.marketStatus(selection);
    await this.poll(selection, !cached);
    if (controller.signal.aborted) return;
    if (this.store.value.viewport === saved && saved && selection.bars.length && !selection.interacted) {
      await this.restoreViewport(selection, saved);
    }
    if (range && !controller.signal.aborted) await this.showQuickRange(range);
    if (controller.signal.aborted) return;
    if (selection.bars.length && !cached) {
      this.status.measure("chart_initial_load_ms", performance.now() - started);
    }
    new MarketStream(instrument.symbol, interval, () => this.streamCursor(selection),
      page => this.receive(selection, page), state => this.status.setConnection(state),
      serverTime => {
        if (serverTime !== undefined) selection.serverTime = Math.max(selection.serverTime, serverTime);
        this.renderStatus(selection);
        if (!selection.status || Date.now() - selection.lastPoll >= 60_000) {
          selection.lastPoll = Date.now();
          void this.marketStatus(selection);
        }
      }, () => {
        this.status.metrics.websocket_reconnect_total++;
        if (Date.now() - selection.lastPoll > 8_000) void this.poll(selection, true);
      }).start(controller.signal);
  }

  private async restoreViewport(selection: Selection, saved: Viewport): Promise<void> {
    const last = selection.bars.at(-1)!;
    const followLatest = saved.followLatest ?? saved.to >= (selection.bars.at(-2) ?? last).time;
    if (!followLatest && saved.to < selection.bars[0].time) {
      await this.goTo(saved.to, saved.from, saved.to);
      return;
    }

    // Older candles can extend a live view without replacing its latest page.
    const to = followLatest ? last.time : saved.to;
    const from = saved.from + (to - saved.to);
    await this.loadHistoryUntil(selection, from);
    if (!selection.controller.signal.aborted && !selection.interacted) {
      this.engine.showRange(from, to);
    }
  }

  private streamCursor(selection: Selection): number | undefined {
    return selection.historical ? selection.feedLast?.time
      : selection.bars.at(-3)?.time ?? selection.bars[0]?.time;
  }

  private async marketStatus(selection: Selection): Promise<void> {
    try {
      const status = await this.provider.marketStatus(selection.instrument.symbol, selection.controller.signal);
      if (!selection.controller.signal.aborted) {
        selection.status = status;
        this.renderStatus(selection);
      }
    } catch {
      // Data requests continue independently of the status endpoint.
    }
  }

  private async poll(selection: Selection, refresh = false): Promise<void> {
    if (selection.busy || selection.controller.signal.aborted) return;
    selection.busy = true;
    selection.lastPoll = Date.now();
    this.retry.disabled = true;
    const { controller, instrument, interval } = selection;
    try {
      const since = refresh || selection.bars.length ? this.streamCursor(selection) : undefined;
      const page = await this.provider.candles(instrument.symbol, interval, controller.signal, { since }, refresh);
      if (controller.signal.aborted) return;
      this.receive(selection, page);
      void this.marketStatus(selection);
    } catch {
      if (controller.signal.aborted) return;
      selection.error = true;
      this.renderStatus(selection);
      if (!selection.bars.length) this.showMessage("Не удалось загрузить свечи");
      this.retry.hidden = false;
    } finally {
      selection.busy = false;
      if (!controller.signal.aborted) this.retry.disabled = false;
    }
  }

  private receive(selection: Selection, page: CandlePage): void {
    const started = performance.now();
    if (selection.controller.signal.aborted) return;
    selection.serverTime = Math.max(selection.serverTime, page.server_time);
    selection.error = false;
    const latest = page.bars.reduce<Candle | undefined>((best, bar) =>
      !best || bar.time >= best.time ? bar : best, undefined);
    if (latest) {
      const last = selection.feedLast;
      if (!last || latest.time > last.time ||
          (latest.time === last.time && Date.parse(latest.updated_at) >= Date.parse(last.updated_at))) {
        selection.feedLast = latest;
      }
    }
    try {
      if (!selection.historical) {
        if (selection.recovery) {
          selection.recovery.bars = reconcileCandles(selection.recovery.bars, page.bars).bars;
          return;
        }
        const previousLast = selection.bars.at(-1)?.time;
        if (previousLast !== undefined && page.next_before != null && page.bars[0]?.time > previousLast) {
          selection.recovery = { ...page };
          void this.recoverGap(selection, previousLast);
          return;
        }
        const reset = !selection.bars.length;
        const result = reconcileCandles(reset ? [] : selection.bars, page.bars);
        if (reset) selection.next = page.next_before;
        const length = result.bars.length - (reset ? 0 : selection.bars.length);
        const previous = selection.bars.at(-1);
        const next = result.bars.at(-1);
        if (!reset && next && previous && next.trading_date &&
            next.trading_date === previous.trading_date &&
            next.time - previous.time > TimeframeManager.seconds(selection.interval)) {
          this.status.metrics.candle_gap_total++;
        }
        this.status.metrics.candle_duplicate_total += result.duplicates;
        this.status.metrics.candles_loaded_total += Math.max(0, length);
        if (result.bars !== selection.bars) {
          if (result.bars.length > MAX_BARS) {
            const bars = result.bars.slice(-MAX_BARS);
            selection.next = bars[0].time;
            this.setBars(selection, bars, true);
            this.notice("Достигнут предел свечей в памяти. Архив доступен через переход к дате.");
          } else {
            this.setBars(selection, result.bars, reset, result.start);
          }
          if (!reset) this.status.measure("chart_update_latency_ms", performance.now() - started);
        }
      }
      this.showMessage(selection.bars.length ? "" : "Для инструмента пока нет свечей");
      this.retry.hidden = true;
    } catch {
      this.status.metrics.chart_render_errors_total++;
      selection.error = true;
      this.notice("Не удалось обновить график. Повторите запрос.");
      this.retry.hidden = false;
    }
    this.renderStatus(selection);
  }

  private async recoverGap(selection: Selection, lastSeen: number): Promise<void> {
    const recovery = selection.recovery!;
    const { signal } = selection.controller;
    const pages: Candle[][] = [];
    let cursor = recovery.next_before;
    let length = recovery.bars.length;
    try {
      while (cursor !== null && cursor > lastSeen && length < MAX_BARS) {
        const page = await this.provider.candles(selection.instrument.symbol, selection.interval,
          signal, { before: cursor }, true);
        if (signal.aborted || selection.recovery !== recovery) return;
        if (page.next_before !== null && page.next_before >= cursor) throw new Error("Non-advancing cursor");
        pages.push(page.bars);
        length += page.bars.length;
        cursor = page.next_before;
      }
      if (signal.aborted || selection.recovery !== recovery) return;
      selection.recovery = undefined;
      if (cursor === null || cursor <= lastSeen) {
        // Keep the loaded prefix. Exclude old pages that overlap it except
        // the cursor candle, which can get a final OHLCV revision.
        const bars = [...pages.reverse().flat(), ...recovery.bars].filter(bar => bar.time >= lastSeen);
        this.receive(selection, { ...recovery, bars, next_before: null });
      } else {
        this.resetAfterGap(selection, recovery);
      }
    } catch {
      if (!signal.aborted && selection.recovery === recovery) {
        selection.recovery = undefined;
        this.resetAfterGap(selection, recovery);
      }
    }
  }

  private resetAfterGap(selection: Selection, page: CandlePage): void {
    selection.bars = [];
    this.receive(selection, page);
    this.notice("Перерыв превысил окно восстановления. Открыты последние свечи; более ранние доступны в истории.");
  }

  private async loadHistoryUntil(selection: Selection, target: number): Promise<void> {
    for (let page = 0; page < 8 && selection.next !== null && selection.bars[0].time > target; page++) {
      const next = selection.next;
      await this.loadOlder(selection);
      if (selection.controller.signal.aborted || selection.next === next) break;
    }
  }

  private async loadOlder(selection: Selection): Promise<void> {
    if (selection.next === null || selection.paging || selection.controller.signal.aborted) return;
    if (selection.bars.length >= MAX_BARS) {
      this.notice("Достигнут предел свечей в памяти. Выберите более крупный таймфрейм или дату.");
      return;
    }
    const { controller, next, instrument, interval } = selection;
    selection.paging = true;
    this.updateOlder();
    try {
      const page = await this.provider.candles(instrument.symbol, interval, controller.signal, { before: next });
      if (controller.signal.aborted || selection.next !== next) return;
      const older = reconcileCandles([], page.bars).bars
        .filter(bar => bar.time < next).slice(-(MAX_BARS - selection.bars.length));
      selection.next = page.next_before;
      this.status.metrics.candles_loaded_total += older.length;
      this.setBars(selection, [...older, ...selection.bars], false);
      this.renderStatus(selection);
    } catch {
      if (!controller.signal.aborted) this.notice("История недоступна. Повторите загрузку.");
    } finally {
      selection.paging = false;
      if (!controller.signal.aborted) this.updateOlder();
    }
  }

  private setBars(selection: Selection, bars: Candle[], reset: boolean, start?: number): void {
    if (reset) this.hover = undefined;
    const canUpdate = start !== undefined && !reset && selection.bars.length &&
      bars[start]?.time === selection.bars[start]?.time;
    if (canUpdate || (!reset && start === selection.bars.length && selection.bars.length)) {
      this.engine.updateBars(bars, start!);
    } else {
      this.engine.setBars(bars, reset);
    }
    selection.bars = bars;
    if (this.hover) {
      const at = bars[lowerBound(bars, this.hover.time)];
      this.hover = at?.time === this.hover.time ? at : undefined;
    }
    this.renderCandle();
    this.updateOlder();
  }

  private renderStatus(selection: Selection): void {
    if (!selection.controller.signal.aborted) {
      this.status.render(selection, this.store.value);
      this.renderCandle();
      this.renderRanges();
    }
  }

  private applySettings(): void {
    const settings = this.store.value;
    document.documentElement.dataset.theme = settings.theme ?? "dark";
    if (settings.background) document.documentElement.style.setProperty("--chart", settings.background);
    else document.documentElement.style.removeProperty("--chart");
    this.engine.apply(settings);
    const instrument = this.symbols.find(item => item.symbol === settings.symbol);
    this.toolbar.render(settings, instrument);
    this.dialog.render(settings);
    const label = instrument?.display_name || settings.symbol;
    text("candle-symbol", `${label} · ${settings.timeframe}`);
    const exchange = [instrument?.exchange, instrument?.currency].filter(Boolean).join(" · ");
    text("candle-exchange", exchange);
    element("candle-symbol").title = [settings.symbol, instrument?.instrument_type,
      instrument?.tick_size ? `Шаг ${display(instrument.tick_size)}` : "",
      instrument?.active_contract ? `Текущий контракт ${instrument.active_contract}` : "",
      exchange].filter(Boolean).join(" · ");
    const timezone = { "Europe/Moscow": "МСК", UTC: "UTC", local: "Локальное время" };
    text("timezone", timezone[settings.timeZone ?? "Europe/Moscow"]);
    element("synthetic").hidden = settings.type !== "heikin";
    this.renderCandle();
  }

  private renderCandle(): void {
    const selection = this.selection;
    const settings = this.store.value;
    const bar = this.hover ?? selection?.bars.at(-1);
    text("candle-time", bar ? barDateTime(settings).format(bar.time * 1000) : "");
    element("candle-values").hidden = !bar;
    element("raw-caption").hidden = !bar;
    element("forming").hidden = !bar || (bar.complete !== undefined ? bar.complete :
      bar.time + TimeframeManager.seconds(settings.timeframe) <= (selection?.serverTime ?? 0));
    if (!bar) return;
    for (const [name, value] of Object.entries({
      open: bar.open, high: bar.high, low: bar.low, close: bar.close, traded: bar.volume,
    })) text(name, display(value));
    const detail = [
      settings.timeframe === "1m" ? "" : `${bar.minute_count} наблюд. мин`,
      bar.contract ? `Контракт ${bar.contract}` :
        (bar.contract_count ?? 0) > 1 ? `Контрактов ${bar.contract_count}` : "",
    ];
    text("minute-count", detail.filter(Boolean).join(" · "));
    const previous = selection?.bars[lowerBound(selection.bars, bar.time) - 1];
    this.renderChange("change-open", bar.close, bar.open);
    this.renderChange("change-prior", bar.close, previous?.close);
    element("candle-values").dataset.direction = bar.close >= bar.open ? "up" : "down";
  }

  private renderChange(id: string, close: number, reference?: number): void {
    const node = element(id);
    if (reference === undefined) {
      node.textContent = "—";
      return;
    }
    const delta = close - reference;
    const percent = reference ? delta / Math.abs(reference) * 100 : null;
    node.textContent = `${delta > 0 ? "+" : ""}${display(delta)}${percent !== null
      ? ` (${percent > 0 ? "+" : ""}${percent.toFixed(2)}%)` : ""}`;
    node.dataset.direction = delta >= 0 ? "up" : "down";
  }

  private async goTo(target: number, from?: number, to?: number): Promise<void> {
    const selection = this.selection;
    if (!selection || !Number.isSafeInteger(target) || target < 0) return;
    selection.interacted = true;
    selection.navigation?.abort();
    if (selection.bars[0]?.time <= (from ?? target) && (selection.bars.at(-1)?.time ?? 0) >= target) {
      if (from != null && to != null) this.engine.showRange(from, to);
      else this.engine.goTo(target);
      this.scheduleViewSave();
      return;
    }
    const nav = new AbortController();
    selection.navigation = nav;
    const signal = AbortSignal.any([nav.signal, selection.controller.signal]);
    try {
      const page = await this.provider.candles(selection.instrument.symbol, selection.interval, signal, { around: target });
      if (signal.aborted) return;
      if (!page.bars.length) {
        this.notice("Данные на указанную дату отсутствуют.");
        return;
      }
      selection.historical = true;
      selection.recovery = undefined;
      selection.next = page.next_before;
      this.setBars(selection, reconcileCandles([], page.bars).bars, true);
      if (from != null && to != null) this.engine.showRange(from, to);
      else this.engine.goTo(target);
      this.scheduleViewSave();
      this.renderStatus(selection);
      this.showMessage("");
    } catch {
      if (!signal.aborted) this.notice("Не удалось перейти к выбранной дате.");
    }
  }

  private async jumpLatest(): Promise<void> {
    const selection = this.selection;
    if (!selection) return;
    selection.navigation?.abort();
    if (selection.historical) {
      const nav = new AbortController();
      selection.navigation = nav;
      const signal = AbortSignal.any([nav.signal, selection.controller.signal]);
      try {
        const page = await this.provider.candles(selection.instrument.symbol, selection.interval, signal, {}, true);
        if (signal.aborted) return;
        selection.historical = false;
        selection.bars = [];
        this.receive(selection, page);
      } catch {
        if (!signal.aborted) this.notice("Не удалось загрузить последние свечи.");
        return;
      }
    }
    this.engine.latest();
    this.selectedRange = undefined;
    this.renderRanges();
    this.scheduleViewSave();
  }

  private renderRanges(): void {
    const selected = this.selection;
    const latest = epoch(selected?.feedLast?.last_minute ?? selected?.instrument.latest_available_candle);
    const earliest = epoch(selected?.instrument.earliest_available_candle);
    for (const button of element("ranges").querySelectorAll<HTMLButtonElement>("button")) {
      const range = button.dataset.range!;
      const complete = latest !== undefined && earliest !== undefined &&
        (range === "ALL" || relativeStart(range, latest, earliest) >= earliest);
      button.disabled = latest === undefined;
      button.dataset.availability = complete ? "available" : button.disabled ? "unavailable" : "partial";
      button.title = button.disabled ? "История отсутствует" : complete ? range : "Доступна часть диапазона";
      button.ariaPressed = String(range === this.selectedRange);
    }
  }

  private async showQuickRange(range: string): Promise<void> {
    const selection = this.selection;
    if (!selection) return;
    const required = RANGE_INTERVAL[range];
    if (TimeframeManager.seconds(selection.interval) < TimeframeManager.seconds(required) &&
      selection.instrument.available_timeframes.includes(required)) {
      this.change({ timeframe: required }, range);
      return;
    }
    if (selection.historical) await this.jumpLatest();
    if (selection.controller.signal.aborted || selection.historical || !selection.bars.length) return;
    const last = selection.bars.at(-1)!.time;
    const end = epoch(selection.feedLast?.last_minute) ?? last;
    const earliest = epoch(selection.instrument.earliest_available_candle) ?? selection.bars[0].time;
    const target = relativeStart(range, end, earliest);
    await this.loadHistoryUntil(selection, target);
    if (selection.controller.signal.aborted) return;
    selection.interacted = true;
    this.selectedRange = range;
    this.engine.showRange(Math.max(target, selection.bars[0].time), last);
    this.renderRanges();
    this.notice(selection.bars[0].time > target ? "Доступна часть выбранного диапазона." : "");
    this.scheduleViewSave();
  }

  private setupNavigation(signal: AbortSignal): void {
    const menu = element("context-menu");
    const menuButton = element("actions");
    const dateDialog = element<HTMLDialogElement>("date-dialog");
    const dateInput = element<HTMLInputElement>("date-target");
    const showDate = () => {
      if (dateDialog.open) return;
      dateInput.value = "";
      dateDialog.showModal();
    };
    const closeMenu = () => {
      menu.hidden = true;
      menuButton.ariaExpanded = "false";
    };
    const openMenu = (x?: number, y?: number) => {
      const bounds = element("surface").getBoundingClientRect();
      menu.hidden = false;
      menuButton.ariaExpanded = "true";
      menu.style.left = `${Math.max(4, Math.min((x ?? bounds.right - 18) - bounds.left, bounds.width - menu.offsetWidth - 8))}px`;
      menu.style.top = `${Math.max(4, Math.min((y ?? bounds.bottom) - bounds.top, bounds.height - menu.offsetHeight - 8))}px`;
      menu.querySelector<HTMLButtonElement>("button")?.focus({ preventScroll: true });
    };
    const actions: Record<string, () => void> = {
      fit: () => { this.engine.fit(); this.scheduleViewSave(); },
      latest: () => { void this.jumpLatest(); },
      date: showDate,
      copy: () => { void this.exportChart(true); },
      csv: () => this.exportCsv(),
      settings: () => element("settings").click(),
    };
    for (const id of ["fit", "latest"]) element(id).addEventListener("click", actions[id], { signal });
    element("go-date").addEventListener("click", showDate, { signal });
    element("cancel-date").addEventListener("click", () => dateDialog.close(), { signal });
    element("date-form").addEventListener("submit", event => {
      event.preventDefault();
      const value = dateInput.value;
      const zone = this.store.value.timeZone;
      const suffix = zone === "UTC" ? "Z" : zone === "local" ? "" : "+03:00";
      const target = Date.parse(value + suffix) / 1000;
      if (Number.isFinite(target)) {
        dateDialog.close();
        void this.goTo(target);
      }
    }, { signal });
    const ranges = element("ranges");
    ranges.replaceChildren();
    for (const range of Object.keys(RANGE_INTERVAL)) {
      const button = document.createElement("button");
      button.type = "button";
      button.textContent = range;
      button.dataset.range = range;
      button.disabled = true;
      button.addEventListener("click", () => void this.showQuickRange(range), { signal });
      ranges.append(button);
    }
    this.chart.addEventListener("contextmenu", event => {
      event.preventDefault();
      openMenu(event.clientX, event.clientY);
    }, { signal });
    menuButton.addEventListener("click", () => menu.hidden ? openMenu() : closeMenu(), { signal });
    menu.addEventListener("click", event => {
      const action = (event.target as HTMLElement).closest("button")?.dataset.action;
      if (action) {
        closeMenu();
        actions[action]?.();
      }
    }, { signal });
    document.addEventListener("pointerdown", event => {
      if (!menu.contains(event.target as Node) && !menuButton.contains(event.target as Node)) closeMenu();
    }, { signal });
    document.addEventListener("keydown", event => {
      if (event.key === "Escape" && !menu.hidden) {
        closeMenu();
        menuButton.focus();
      }
    }, { signal });
    this.chart.addEventListener("keydown", event => {
      const keys: Record<string, () => void> = {
        ArrowLeft: () => this.engine.pan(-5), ArrowRight: () => this.engine.pan(5),
        "+": () => this.engine.zoom(1.25), "=": () => this.engine.zoom(1.25),
        "-": () => this.engine.zoom(0.8), End: actions.latest, Home: actions.fit,
        ContextMenu: () => openMenu(), F10: () => { if (event.shiftKey) openMenu(); },
      };
      if (!keys[event.key] || (event.key === "F10" && !event.shiftKey)) return;
      event.preventDefault();
      if (this.selection) this.selection.interacted = true;
      keys[event.key]();
      this.scheduleViewSave();
    }, { signal });
    const fullscreen = element<HTMLButtonElement>("fullscreen");
    fullscreen.disabled = !document.fullscreenEnabled;
    fullscreen.addEventListener("click", () => {
      const promise = document.fullscreenElement ? document.exitFullscreen() : element("workspace").requestFullscreen();
      void promise.catch(() => this.notice("Полноэкранный режим недоступен."));
    }, { signal });
    document.addEventListener("fullscreenchange", () => {
      fullscreen.ariaPressed = String(!!document.fullscreenElement);
    }, { signal });
    element<HTMLButtonElement>("copy-png").disabled = typeof ClipboardItem === "undefined" || !navigator.clipboard?.write;
    element("export-png").addEventListener("click", () => void this.exportChart(false), { signal });
  }

  private async exportChart(copy: boolean): Promise<void> {
    const settings = this.store.value;
    const selection = this.selection;
    if (!selection?.bars.length) {
      this.notice("Для экспорта нужны свечи.");
      return;
    }
    const { instrument } = selection;
    try {
      const range = this.engine.visibleRange();
      const visible = range ? selection.bars.slice(lowerBound(selection.bars, range.from),
        lowerBound(selection.bars, range.to + 1)) : selection.bars;
      const sources = [...new Set(visible.map(bar => SOURCES[bar.source] ?? bar.source))].join(" / ");
      const blob = makePng(this.engine.screenshot(),
        `${instrument.symbol} · ${settings.timeframe} · ${sources || "—"} · ${barDateTime(settings).format(Date.now())}`,
        `${settings.type === "heikin" ? "Heikin Ashi · синтетические свечи · " : ""}TradingView Lightweight Charts™`,
        settings.theme === "light");
      if (copy) {
        await navigator.clipboard.write([new ClipboardItem({ "image/png": blob })]);
        this.notice("Изображение скопировано.");
      } else {
        download(await blob, this.exportName("png"));
      }
    } catch {
      this.notice("Не удалось экспортировать изображение.");
    }
  }

  private exportCsv(): void {
    const selection = this.selection;
    const range = this.engine.visibleRange();
    if (!selection || !range) return;
    const bars = selection.bars.slice(lowerBound(selection.bars, range.from),
      lowerBound(selection.bars, range.to + 1));
    if (!bars.length) {
      this.notice("В выбранном диапазоне нет свечей.");
      return;
    }
    download(makeCsv(bars), this.exportName("csv"));
  }

  private exportName(extension: string): string {
    const { symbol, timeframe } = this.store.value;
    return `${symbol.replace(/[^\w-]/g, "_")}-${timeframe}.${extension}`;
  }

  private rememberPaneSizes(): void {
    if (!this.selection) return;
    const heights = this.engine.paneHeights();
    const settings = this.store.value;
    const studies = { ...settings.studies };
    let changed = false;
    for (const id of ["rsi", "atr"] as const) {
      const height = heights[id];
      if (height === undefined || Math.abs(height - (studies[id]?.height ?? height)) < 2 &&
          studies[id]?.height !== undefined) continue;
      studies[id] = { ...STUDY_DEFAULTS[id], ...studies[id], height };
      changed = true;
    }
    const volumePaneHeight = heights.volume;
    if (changed || (volumePaneHeight && volumePaneHeight !== settings.volumePaneHeight)) {
      this.store.update({ studies, ...(volumePaneHeight ? { volumePaneHeight } : {}) });
    }
  }

  private scheduleViewSave(): void {
    window.clearTimeout(this.viewSave);
    this.viewSave = window.setTimeout(() => this.rememberView(), 180);
  }

  private rememberView(): void {
    const selection = this.selection;
    const { symbol, timeframe } = this.store.value;
    const range = this.engine.visibleRange();
    if (!selection || selection.instrument.symbol !== symbol || selection.interval !== timeframe ||
        !range || range.to <= range.from) return;
    const followFrom = selection.bars.at(-2) ?? selection.bars.at(-1);
    const followLatest = !selection.historical && followFrom !== undefined && range.to >= followFrom.time;
    this.store.update({ viewport: { symbol, timeframe, ...range, followLatest } });
  }

  private updateOlder(): void {
    const selection = this.selection;
    this.older.disabled = !selection || selection.next === null || selection.paging ||
      selection.bars.length >= MAX_BARS;
    this.older.textContent = selection?.paging ? "Загрузка…" : "Загрузить ещё";
  }

  private showMessage(value: string): void {
    text("message", value);
    element("message").hidden = !value;
  }

  private notice(message: string): void { text("notice", message); }

  destroy(): void {
    this.rememberView();
    this.lifecycle.abort();
    this.selection?.controller.abort();
    window.clearInterval(this.timer);
    window.clearTimeout(this.viewSave);
    this.status.destroy();
    this.engine.destroy();
  }
}
