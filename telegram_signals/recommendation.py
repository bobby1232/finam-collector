"""Build the on-demand, read-only entry analysis from Collector observations."""

import asyncio
import math
import re
from dataclasses import dataclass
from datetime import datetime, timedelta

import httpx

from finam_mcp.analytics import INTERVAL_SECONDS, parse_timestamp
from finam_mcp.market import Bar

from .clients import Collector
from .rules import metrics

INTERVALS = ("5m", "15m", "1h")
DEFAULT_SYMBOL = "SiZ6@RTSX"
SI = re.compile(r"Si[A-Z][0-9]+@RTSX", re.IGNORECASE)
DATA_ERRORS = (httpx.HTTPError, ValueError, KeyError, TypeError, AttributeError)


@dataclass(frozen=True)
class TradeTerms:
    quantity: int
    fee_percent: float
    rub_per_point: float


@dataclass(frozen=True)
class Scenario:
    low: float
    high: float
    stop: float
    target1: float
    target2: float


@dataclass(frozen=True)
class Economics:
    gross: float
    fee_at_target: float
    net: float
    loss_at_stop: float
    reward_to_risk: float
    breakeven: float


@dataclass(frozen=True)
class EntryReport:
    symbol: str
    time: datetime
    price_at: datetime | None
    price: float | None
    snapshots: dict[str, dict[str, float | None]]
    levels: list[tuple[str, float]]
    long: Scenario | None
    short: Scenario | None
    terms: TradeTerms | None
    economics: Economics | None
    decision: str
    summary: str
    status: list[tuple[str, str]]
    limitations: list[str]


def parse_arguments(arguments: str) -> tuple[str, TradeTerms | None]:
    fields = arguments.split()
    if not fields:
        return DEFAULT_SYMBOL, None
    if len(fields) not in {1, 4} or not re.fullmatch(r"[A-Za-z0-9_.@-]{1,40}", fields[0]):
        raise ValueError("Формат: /recomendation [символ] [количество комиссия_% руб_за_пункт].")
    if len(fields) == 1:
        return fields[0], None
    try:
        quantity = int(fields[1])
        fee, point = (float(field.replace(",", ".")) for field in fields[2:])
    except ValueError:
        raise ValueError(
            "Укажи количество, комиссию за сторону в % и цену пункта в рублях."
        ) from None
    if not (1 <= quantity <= 1_000_000 and 0 <= fee <= 10 and 0 < point <= 1_000_000):
        raise ValueError("Количество и цена пункта должны быть положительными, комиссия 0–10%.")
    return fields[0], TradeTerms(quantity, fee, point)


def resolve_symbol(requested: str, symbols: set[str]) -> str:
    matches = [
        symbol
        for symbol in symbols
        if requested.casefold() in {symbol.casefold(), symbol.split("@", 1)[0].casefold()}
    ]
    if len(matches) != 1:
        raise ValueError("Укажи один точный символ из /symbols.")
    return matches[0]


def compute_economics(scenario: Scenario, terms: TradeTerms) -> Economics:
    entry, target, stop = scenario.high, scenario.target2, scenario.stop
    scale = terms.quantity * terms.rub_per_point
    rate = terms.fee_percent / 100
    gross = (target - entry) * scale
    fee = (target + entry) * scale * rate
    net = gross - fee
    loss = ((entry - stop) + (entry + stop) * rate) * scale
    return Economics(gross, fee, net, loss, net / loss, entry * (1 + rate) / (1 - rate))


def finite_price(value) -> float | None:
    try:
        price = float(value)
    except (TypeError, ValueError):
        return None
    return price if math.isfinite(price) and 0 < price < 1e9 else None


def build_scenarios(
    price: float, atr: float, levels: list[tuple[str, float]], tick: float | None
) -> tuple[Scenario | None, Scenario | None]:
    support = max(
        (value for name, value in levels if "Поддержка" in name and value < price), default=None
    )
    if support is None:
        return None, None
    step = tick or 0
    distance = max(atr * 1.5, step)

    def adjust(value: float, rounder) -> float:
        return round(rounder(value / step) * step, 10) if step else value

    low = adjust(support, math.ceil)
    high = adjust(min(support + atr * 0.25, price - step), math.floor)
    low = min(low, high)
    stop = adjust(low - distance, math.floor)
    risk = high - stop
    long = (
        Scenario(
            low, high, stop, adjust(high + risk, math.ceil), adjust(high + 2 * risk, math.ceil)
        )
        if 0 < stop < low <= high < price
        else None
    )
    entry = adjust(support - step, math.floor)
    short_stop = adjust(entry + distance, math.ceil)
    short_risk = short_stop - entry
    tp1 = adjust(entry - short_risk, math.floor)
    tp2 = adjust(entry - 2 * short_risk, math.floor)
    short = (
        Scenario(entry, entry, short_stop, tp1, tp2) if 0 < tp2 < tp1 < entry < short_stop else None
    )
    return long, short


def frame_levels(
    by_interval: dict[str, list[Bar]], values: dict[str, dict[str, float | None]]
) -> list[tuple[str, float]]:
    levels = []
    for interval, label in (("15m", "15 мин"), ("1h", "1 ч")):
        bars = by_interval[interval][-20:]
        if len(bars) != 20:
            continue
        low = min(bar["low"] for bar in bars)
        high = max(bar["high"] for bar in bars)
        if finite_price(low) and finite_price(high):
            levels.extend(((f"Поддержка · {label}", low), (f"Сопротивление · {label}", high)))
    e20 = finite_price(values["1h"].get("ema20"))
    if e20 is not None:
        levels.append(("EMA 20 · 1 ч", e20))
    return levels


async def optional(awaitable, fallback):
    try:
        return await awaitable
    except DATA_ERRORS:
        return fallback


async def fetch_report(
    collector: Collector,
    symbol: str,
    now: datetime,
    terms: TradeTerms | None,
    mcp_health_url: str | None = None,
) -> EntryReport:
    is_si = bool(SI.fullmatch(symbol)) or symbol == "SI@CONT"

    async def read(path: str, params=None) -> dict:
        response = await collector.client.get(path, params=params)
        response.raise_for_status()
        result = response.json()
        return result if isinstance(result, dict) else {}

    async def read_mcp_status() -> str:
        if not mcp_health_url:
            return "Не проверялось"
        response = await collector.client.get(mcp_health_url)
        if response.status_code == 503:
            return "Нет"
        response.raise_for_status()
        return {"ok": "Да", "degraded": "Нет", "error": "Нет"}.get(
            response.json().get("status"), "Нет данных"
        )

    quotes, five, fifteen, hour, health, market_meta, engine, mcp_ready = await asyncio.gather(
        optional(collector.minute_rows(symbol, 3), []),
        *(
            optional(collector.bars(symbol, interval, now, report=True), [])
            for interval in INTERVALS
        ),
        optional(read("/health"), {}),
        optional(read(f"/api/chart/instruments/{symbol}"), {}),
        optional(read("/api/decision/si", {"symbol": symbol}), {})
        if is_si
        else asyncio.sleep(0, result={}),
        optional(read_mcp_status(), "Нет данных"),
    )

    by_interval = dict(zip(INTERVALS, (five, fifteen, hour), strict=True))
    values = {interval: metrics(bars) if bars else {} for interval, bars in by_interval.items()}
    quotes = sorted(quotes, key=lambda bar: parse_timestamp(bar["timestamp"]))
    latest = quotes[-1] if quotes else None
    price_at = parse_timestamp(latest["timestamp"]) if latest else None
    price = finite_price(latest["close"]) if latest else None
    # Another minute may have begun while the HTTP requests were running.
    age = (now - price_at).total_seconds() if price_at else None
    fresh = price is not None and age is not None and -30 <= age <= 180
    close_at = (
        parse_timestamp(fifteen[-1]["timestamp"]) + timedelta(seconds=INTERVAL_SECONDS["15m"])
        if fifteen
        else None
    )
    frame_fresh = close_at is not None and 0 <= (now - close_at).total_seconds() <= 1800
    levels = frame_levels(by_interval, values)
    atr = finite_price(values["15m"].get("atr14"))
    tick = finite_price(market_meta.get("tick_size")) or (1 if is_si else None)
    verdict = engine.get("verdict") or {}
    engine_action = verdict.get("action")
    engine_fresh = (
        engine.get("symbol") == symbol
        and engine.get("generated_at") is not None
        and abs((now - parse_timestamp(engine["generated_at"])).total_seconds()) <= 300
    )

    long, short = None, None
    decision, summary = "ОЖИДАНИЕ", "Условные уровни требуют подтверждения закрытой свечой."
    if not fresh or not frame_fresh:
        summary = "Свежих данных недостаточно для расчёта сценариев."
    elif engine_fresh and engine_action == "NO_TRADE":
        summary = "Движок Collector заблокировал вход по своим проверкам данных."
    elif price is not None and atr is not None:
        long, short = build_scenarios(price, atr, levels, tick)
        if engine_fresh:
            decision = {
                "LONG_BIAS": "ОЖИДАНИЕ / LONG",
                "SHORT_BIAS": "ОЖИДАНИЕ / SHORT",
            }.get(engine_action, "ОЖИДАНИЕ")
        if long is None and short is None:
            summary = "Под ценой нет подтверждённой поддержки для сценария."
    else:
        summary = "Истории недостаточно для расчёта ATR и уровней входа."

    limitations = ["Сценарии: экстремумы последних 20 свечей, Stop Loss от 1,5 ATR, цели 1R и 2R."]
    if not engine_fresh:
        limitations.append("Факторы стакана и открытого интереса не подтверждены.")
    elif engine_fresh:
        cautions = verdict.get("cautions") or []
        if cautions and isinstance(cautions[0], str):
            limitations.append(cautions[0][:160])
    if not all(values[interval].get("ema50") is not None for interval in INTERVALS):
        limitations.append("Для части индикаторов недостаточно истории.")
    if any(bars and "minute_count" not in bars[-1] for bars in by_interval.values()):
        limitations.append("Legacy API не сообщает полноту наблюдаемых минут.")
    if tick is None:
        limitations.append(
            "Шаг цены инструмента недоступен. Уровни показаны как аналитические ориентиры."
        )
    limitations.extend(
        (
            "Учтена указанная комиссия. Налоги, сборы и проскальзывание вне модели.",
            "Сценарии не проверены бэктестом.",
        )
    )
    runtime = health.get("instruments") or {}
    errors = (
        sum(bool(instrument.get("last_error")) for instrument in runtime.values())
        if health
        else None
    )
    state = {"ok": "OK", "degraded": "Частичный сбой"}.get(health.get("status"), "Нет данных")
    poll = health.get("poll_seconds")
    status = [
        (
            "API / свежесть 1m",
            f"{'OK' if latest else 'Нет данных'} / {'Свежие' if fresh else 'Нет свежих'}",
        ),
        ("Интервал сбора", f"{poll} сек." if isinstance(poll, int) else "Нет данных"),
        ("Collector Health", state),
        ("MCP Ready", mcp_ready),
        ("Ошибки инструментов", str(errors) if errors is not None else "Нет данных"),
    ]
    economy = compute_economics(long, terms) if long and terms else None
    return EntryReport(
        symbol,
        now,
        price_at,
        price,
        values,
        levels,
        long,
        short,
        terms,
        economy,
        decision,
        summary,
        status,
        limitations,
    )
