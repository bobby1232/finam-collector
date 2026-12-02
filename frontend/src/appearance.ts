export type StudyId = "ema20" | "ema50" | "ema200" | "sma" | "rsi" | "atr";
export type StudySettings = { enabled: boolean; color: string; width: 1 | 2 | 3 | 4; height?: number };

export interface EngineSettings {
  theme: "dark" | "light";
  timeZone: "Europe/Moscow" | "UTC" | "local";
  dateFormat: "short" | "numeric";
  timeFormat: "24h" | "12h";
  background?: string;
  gridColor?: string;
  crosshairColor?: string;
  crosshairVisible: boolean;
  upColor?: string;
  downColor?: string;
  borderUpColor?: string;
  borderDownColor?: string;
  wickUpColor?: string;
  wickDownColor?: string;
  grid: boolean;
  magnet: boolean;
  fontFamily: string;
  fontSize: number;
  wicks: boolean;
  borders: boolean;
  priceScale: "normal" | "log" | "percent" | "indexed";
  invert: boolean;
  autoScale: boolean;
  lastPrice: boolean;
  precision: number | null;
  studies: Partial<Record<StudyId, StudySettings>>;
  volumeHeight: number;
  volumePaneHeight?: number;
  volumeOpacity: number;
  volumePane: boolean;
}

export const DARK = {
  background: "#131722", grid: "#242832", text: "#d1d4dc", border: "#2a2e39",
  crosshair: "#787b86", up: "#26a69a", down: "#ef5350", accent: "#8daaff",
};

export const LIGHT = {
  background: "#ffffff", grid: "#e7eaf0", text: "#323549", border: "#d5d9e3",
  crosshair: "#707887", up: "#087f74", down: "#cc3744", accent: "#285ac6",
};

export function palette(settings: Partial<EngineSettings>) {
  const theme = settings.theme === "light" ? LIGHT : DARK;
  const up = settings.upColor || theme.up;
  const down = settings.downColor || theme.down;
  return { ...theme, up, down,
    background: settings.background || theme.background,
    grid: settings.gridColor || theme.grid,
    crosshair: settings.crosshairColor || theme.crosshair,
    borderUp: settings.borderUpColor || up, borderDown: settings.borderDownColor || down,
    wickUp: settings.wickUpColor || up, wickDown: settings.wickDownColor || down,
  };
}

export function barDateTime(settings: Partial<EngineSettings>) {
  return new Intl.DateTimeFormat("ru-RU", {
    timeZone: timezone(settings), dateStyle: settings.dateFormat === "numeric" ? "short" : "medium",
    timeStyle: "short", hour12: settings.timeFormat === "12h",
  });
}

export function timezone(settings: Partial<EngineSettings>): string | undefined {
  return settings.timeZone === "local" ? undefined : settings.timeZone ?? "Europe/Moscow";
}

export function withOpacity(color: string, opacity: number): string {
  return `${color}${Math.round(Math.min(1, Math.max(0, opacity)) * 255).toString(16).padStart(2, "0")}`;
}
