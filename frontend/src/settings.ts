import { INTERVALS, TimeframeManager, type Timeframe } from "./data";
import type { EngineSettings } from "./engine";

export const TYPES = {
  candlestick: "Японские свечи",
  hollow: "Полые свечи",
  bars: "Бары OHLC",
  line: "Линия",
  area: "Область",
  baseline: "Базовая линия",
  heikin: "Heikin Ashi",
  step: "Ступенчатая линия",
} as const;

export const STUDIES = {
  ema20: "EMA 20", ema50: "EMA 50", ema200: "EMA 200", sma: "SMA 20", rsi: "RSI 14", atr: "ATR 14",
} as const;

export type ChartType = keyof typeof TYPES;
export type Viewport = { symbol: string; timeframe: Timeframe; from: number; to: number; followLatest?: boolean };
export type ChartSettings = Partial<EngineSettings> & {
  symbol: string;
  timeframe: Timeframe;
  type: ChartType;
  volume: boolean;
  ema: boolean;
  favorites: Timeframe[];
  viewport?: Viewport;
};

export const DEFAULTS: ChartSettings = {
  symbol: "SI@CONT", timeframe: "15m", type: "candlestick", volume: true, ema: false,
  favorites: [...INTERVALS],
  theme: "dark", timeZone: "Europe/Moscow", dateFormat: "short", timeFormat: "24h",
  grid: true, magnet: false, crosshairVisible: true, fontFamily: "system-ui", fontSize: 12, wicks: true, borders: true,
  priceScale: "normal", invert: false, autoScale: true, lastPrice: true, precision: null,
  volumeHeight: 20, volumeOpacity: 45, volumePane: false,
};

const HEX = /^#[0-9a-f]{6}$/i;
const validNumber = (value: unknown, min: number, max: number): value is number =>
  typeof value === "number" && Number.isFinite(value) && value >= min && value <= max;

function validate(raw: unknown): ChartSettings {
  if (!raw || typeof raw !== "object") return { ...DEFAULTS };
  const input = raw as Record<string, unknown>;
  const settings = { ...DEFAULTS };
  if (typeof input.symbol === "string" && input.symbol.length <= 100) settings.symbol = input.symbol;
  if (TimeframeManager.accepts(input.timeframe)) settings.timeframe = input.timeframe;
  if (typeof input.type === "string" && Object.hasOwn(TYPES, input.type)) settings.type = input.type as ChartType;
  if (Array.isArray(input.favorites)) {
    settings.favorites = [...new Set(input.favorites.filter(TimeframeManager.accepts))];
  }
  for (const key of ["volume", "ema", "grid", "magnet", "wicks", "borders", "invert", "autoScale",
    "lastPrice", "volumePane", "crosshairVisible"] as const) {
    if (typeof input[key] === "boolean") settings[key] = input[key];
  }
  if (input.theme === "light") settings.theme = "light";
  if (input.timeZone === "UTC" || input.timeZone === "local") settings.timeZone = input.timeZone;
  if (input.dateFormat === "numeric") settings.dateFormat = "numeric";
  if (input.timeFormat === "12h") settings.timeFormat = "12h";
  if (input.priceScale === "log" || input.priceScale === "percent" || input.priceScale === "indexed") {
    settings.priceScale = input.priceScale;
  }
  if (input.fontFamily === "monospace" || input.fontFamily === "serif") settings.fontFamily = input.fontFamily;
  if (validNumber(input.fontSize, 10, 20)) settings.fontSize = input.fontSize;
  if (validNumber(input.precision, 0, 10) && Number.isInteger(input.precision)) settings.precision = input.precision;
  if (validNumber(input.volumeHeight, 8, 60)) settings.volumeHeight = input.volumeHeight;
  if (validNumber(input.volumePaneHeight, 60, 800)) settings.volumePaneHeight = input.volumePaneHeight;
  if (validNumber(input.volumeOpacity, 5, 100)) settings.volumeOpacity = input.volumeOpacity;
  for (const key of ["background", "gridColor", "crosshairColor", "upColor", "downColor", "borderUpColor",
    "borderDownColor", "wickUpColor", "wickDownColor"] as const) {
    if (typeof input[key] === "string" && HEX.test(input[key])) settings[key] = input[key];
  }
  if (input.studies && typeof input.studies === "object") {
    const studies = input.studies as NonNullable<EngineSettings["studies"]>;
    settings.studies = {};
    for (const id of Object.keys(STUDIES) as (keyof typeof STUDIES)[]) {
      const entry = studies[id];
      if (!entry || typeof entry.enabled !== "boolean" || !HEX.test(entry.color) ||
          ![1, 2, 3, 4].includes(entry.width)) continue;
      settings.studies[id] = { enabled: entry.enabled, color: entry.color, width: entry.width,
        height: validNumber(entry.height, 60, 800) ? entry.height : undefined };
    }
  }
  if (input.viewport && typeof input.viewport === "object") {
    const { symbol, timeframe, from, to, followLatest } = input.viewport as Viewport;
    if (symbol === settings.symbol && timeframe === settings.timeframe &&
        Number.isSafeInteger(from) && Number.isSafeInteger(to) && to > from) {
      settings.viewport = { symbol, timeframe, from, to };
      if (typeof followLatest === "boolean") settings.viewport.followLatest = followLatest;
    }
  }
  return settings;
}

export class ChartPersistence {
  private readonly key = "finam.chart.v2";

  load(): ChartSettings {
    try {
      return validate(JSON.parse(localStorage.getItem(this.key) ??
        localStorage.getItem("finam.chart.v1") ?? "{}"));
    } catch {
      return { ...DEFAULTS };
    }
  }

  save(settings: ChartSettings): void {
    try {
      localStorage.setItem(this.key, JSON.stringify(settings));
    } catch {
      // The workspace remains usable when storage is disabled.
    }
  }
}

export class ChartSettingsStore {
  private settings: ChartSettings;

  constructor(private readonly persistence = new ChartPersistence()) {
    this.settings = persistence.load();
  }

  get value(): Readonly<ChartSettings> { return this.settings; }

  update(patch: Partial<ChartSettings>): void {
    this.settings = validate({ ...this.settings, ...patch });
    this.persistence.save(this.settings);
  }

  restoreDefaults(): void {
    const { symbol, timeframe, type } = this.settings;
    this.settings = { ...DEFAULTS, symbol, timeframe, type };
    this.persistence.save(this.settings);
  }
}
