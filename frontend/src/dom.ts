export function element<T extends HTMLElement = HTMLElement>(id: string): T {
  return document.getElementById(id) as T;
}

export function text(id: string, value: string): void {
  element(id).textContent = value;
}

export const number = new Intl.NumberFormat("ru-RU", { maximumFractionDigits: 6 });
export const display = (value: number | null | undefined) => value == null ? "—" : number.format(value);
