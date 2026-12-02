import { TimeframeManager, type Instrument, type Timeframe } from "./data";
import { element } from "./dom";
import { STUDY_DEFAULTS } from "./engine";
import { DEFAULTS, STUDIES, TYPES, type ChartSettings, type ChartType } from "./settings";

type Patch = (settings: Partial<ChartSettings>) => void;
type SettingKey = keyof ChartSettings;

export class ChartToolbar {
  private readonly symbol = element<HTMLSelectElement>("symbol");
  private readonly search = element<HTMLInputElement>("instrument-search");
  private readonly timeframes = element("timeframes");
  private readonly interval = element<HTMLSelectElement>("timeframe-select");
  private readonly type = element<HTMLSelectElement>("chart-type");
  private readonly volume = element<HTMLButtonElement>("volume");
  private readonly ema = element<HTMLButtonElement>("ema");
  private symbols: Instrument[] = [];
  private active?: Readonly<ChartSettings>;

  constructor(update: Patch, signal: AbortSignal) {
    this.timeframes.replaceChildren();
    this.type.replaceChildren(...Object.entries(TYPES).map(([value, name]) => new Option(name, value)));
    for (const interval of TimeframeManager.options) {
      const button = document.createElement("button");
      button.type = "button";
      button.textContent = interval;
      button.dataset.interval = interval;
      button.setAttribute("aria-label", `Интервал ${interval}`);
      button.addEventListener("click", () => update({ timeframe: interval }), { signal });
      this.timeframes.append(button);
    }
    this.symbol.addEventListener("change", () => {
      const symbol = this.symbol.value;
      if (!symbol) return;
      this.search.value = "";
      update({ symbol });
    }, { signal });
    this.search.addEventListener("input", () => this.renderSymbols(), { signal });
    this.search.addEventListener("keydown", event => {
      if (event.key !== "Enter") return;
      const option = Array.from(this.symbol.options).find(item => !item.disabled && item.value);
      if (option) {
        this.search.value = "";
        update({ symbol: option.value });
      }
    }, { signal });
    this.interval.addEventListener("change", () => update({ timeframe: this.interval.value as Timeframe }), { signal });
    this.type.addEventListener("change", () => update({ type: this.type.value as ChartType }), { signal });
    this.volume.addEventListener("click", () => update({ volume: this.volume.ariaPressed !== "true" }), { signal });
    this.ema.addEventListener("click", () => {
      const enabled = this.ema.ariaPressed !== "true";
      const studies = this.active?.studies;
      update({ ema: enabled, studies: { ...studies,
        ema20: { ...STUDY_DEFAULTS.ema20, ...studies?.ema20, enabled } } });
    }, { signal });
  }

  instruments(symbols: Instrument[]): void {
    this.symbols = symbols;
    this.renderSymbols();
  }

  private renderSymbols(): void {
    const query = this.search.value.trim().toLocaleLowerCase("ru");
    const options = this.symbols
      .filter(item => `${item.symbol} ${item.display_name} ${item.exchange ?? ""}`
        .toLocaleLowerCase("ru").includes(query))
      .map(item => new Option(query ? `${item.display_name} · ${item.symbol}` : item.symbol, item.symbol));
    if (!options.length || (query && !options.some(option => option.value === this.active?.symbol))) {
      const placeholder = new Option(options.length ? "Выберите инструмент" : "Нет совпадений", "");
      placeholder.disabled = true;
      options.unshift(placeholder);
    }
    this.symbol.replaceChildren(...options);
    this.symbol.disabled = !options.some(option => option.value);
    this.symbol.value = options.some(option => option.value === this.active?.symbol)
      ? this.active!.symbol : "";
  }

  render(settings: Readonly<ChartSettings>, instrument?: Instrument): void {
    const symbolChanged = this.active?.symbol !== settings.symbol;
    this.active = settings;
    if (symbolChanged) this.renderSymbols();
    const available = instrument?.available_timeframes ?? TimeframeManager.options;
    if (this.interval.dataset.options !== available.join()) {
      this.interval.dataset.options = available.join();
      this.interval.replaceChildren(...TimeframeManager.options.map(timeframe => {
        const enabled = available.includes(timeframe);
        const option = new Option(enabled ? timeframe : `${timeframe} · нет данных`, timeframe);
        option.disabled = !enabled;
        return option;
      }));
    }
    this.interval.value = settings.timeframe;
    this.type.value = settings.type;
    this.volume.ariaPressed = String(settings.volume);
    this.ema.ariaPressed = String(settings.studies?.ema20?.enabled ?? settings.ema);
    for (const button of this.timeframes.querySelectorAll("button")) {
      const timeframe = button.dataset.interval as Timeframe;
      button.hidden = !settings.favorites.includes(timeframe);
      button.disabled = !available.includes(timeframe);
      button.title = button.disabled ? "Нет данных для этого интервала" : `Таймфрейм ${timeframe}`;
      button.ariaPressed = String(timeframe === settings.timeframe);
    }
  }
}

export class ChartSettingsDialog {
  private readonly dialog = element<HTMLDialogElement>("settings-dialog");
  private readonly form = element<HTMLFormElement>("settings-form");
  private settings?: Readonly<ChartSettings>;

  constructor(update: Patch, restore: () => void, signal: AbortSignal) {
    const favorites = element("favorite-choices");
    favorites.replaceChildren(...TimeframeManager.options.map(interval => {
      const label = document.createElement("label");
      const control = document.createElement("input");
      control.type = "checkbox";
      control.dataset.favorite = interval;
      label.append(control, interval);
      return label;
    }));
    const studies = element("study-choices");
    studies.replaceChildren(...Object.entries(STUDIES).map(([id, name]) => {
      const row = document.createElement("div");
      row.className = "study-row";
      row.innerHTML = `<label><input id="study-${id}" type="checkbox" data-study="${id}" data-prop="enabled"> ${name}</label>
        <input type="color" aria-label="Цвет ${name}" data-study="${id}" data-prop="color">
        <select aria-label="Толщина ${name}" data-study="${id}" data-prop="width">
          <option value="1">1 px</option><option value="2">2 px</option>
          <option value="3">3 px</option><option value="4">4 px</option>
        </select>`;
      return row;
    }));
    const open = (section: string) => {
      if (!this.dialog.open) this.dialog.showModal();
      element(section).scrollIntoView({ block: "nearest" });
    };
    element("settings").addEventListener("click", () => open("appearance-settings"), { signal });
    element("indicators").addEventListener("click", () => open("indicator-settings"), { signal });
    element("close-settings").addEventListener("click", () => this.dialog.close(), { signal });
    element("restore-settings").addEventListener("click", restore, { signal });
    this.form.addEventListener("submit", event => event.preventDefault(), { signal });
    this.form.addEventListener("change", event => {
      const input = event.target as HTMLInputElement | HTMLSelectElement;
      const settings = this.settings ?? DEFAULTS;
      if (input.dataset.favorite) {
        const favorites = [...this.form.querySelectorAll<HTMLInputElement>("[data-favorite]:checked")]
          .map(control => control.dataset.favorite as Timeframe);
        update({ favorites });
      } else if (input.dataset.study) {
        const study = input.dataset.study as keyof typeof STUDIES;
        const prop = input.dataset.prop as "enabled" | "color" | "width";
        const value = prop === "enabled" ? (input as HTMLInputElement).checked
          : prop === "width" ? Number(input.value) : input.value;
        const defaults = STUDY_DEFAULTS[study];
        const memo = settings.studies?.[study];
        update({ studies: { ...settings.studies, [study]: { ...defaults, ...memo, [prop]: value } } });
      } else if (input.dataset.setting) {
        const key = input.dataset.setting as SettingKey;
        const value = input.type === "checkbox" ? (input as HTMLInputElement).checked
          : input.type === "number" || input.type === "range"
            ? (input.value === "" ? null : Number(input.value)) : input.value;
        update({ [key]: value });
      }
    }, { signal });
  }

  render(settings: Readonly<ChartSettings>): void {
    this.settings = settings;
    const light = settings.theme === "light";
    const themeColors = {
      background: light ? "#ffffff" : "#131722",
      gridColor: light ? "#e7eaf0" : "#242832",
      crosshairColor: light ? "#707887" : "#787b86",
      upColor: light ? "#087f74" : "#26a69a", downColor: light ? "#cc3744" : "#ef5350",
      borderUpColor: settings.upColor ?? (light ? "#087f74" : "#26a69a"), borderDownColor: settings.downColor ?? (light ? "#cc3744" : "#ef5350"),
      wickUpColor: settings.upColor ?? (light ? "#087f74" : "#26a69a"), wickDownColor: settings.downColor ?? (light ? "#cc3744" : "#ef5350"),
    };
    for (const input of this.form.querySelectorAll<HTMLInputElement | HTMLSelectElement>("[data-setting]")) {
      const key = input.dataset.setting as SettingKey;
      const value = settings[key] ?? themeColors[key as keyof typeof themeColors];
      if (input.type === "checkbox") (input as HTMLInputElement).checked = !!value;
      else input.value = value == null ? "" : String(value);
    }
    for (const input of this.form.querySelectorAll<HTMLInputElement>("[data-favorite]")) {
      input.checked = settings.favorites.includes(input.dataset.favorite as Timeframe);
    }
    for (const input of this.form.querySelectorAll<HTMLInputElement | HTMLSelectElement>("[data-study]")) {
      const id = input.dataset.study as keyof typeof STUDIES;
      const prop = input.dataset.prop as "enabled" | "color" | "width";
      const values = { ...STUDY_DEFAULTS[id], ...settings.studies?.[id] };
      if (id === "ema20" && !settings.studies?.ema20) values.enabled = settings.ema;
      if (prop === "enabled") (input as HTMLInputElement).checked = values.enabled;
      else input.value = String(values[prop]);
    }
  }
}
