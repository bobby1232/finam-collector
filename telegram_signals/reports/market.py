"""Market snapshot acquisition and deterministic Premium V4 report calculations."""

import asyncio
from dataclasses import asdict
from datetime import datetime, timedelta
from hashlib import sha256
from statistics import mean
from urllib.parse import quote

from finam_mcp.analytics import INTERVAL_SECONDS, parse_timestamp
from finam_mcp.market import full_bucket

from ..clients import Collector
from ..formatting import number
from ..hsv import confirms_long, confirms_short
from ..recommendation import (
    SI,
    build_scenarios,
    finite_price,
    frame_levels,
    optional,
)
from ..rules import metrics
from .schema import (
    METHODOLOGY,
    Candle,
    IndicatorRow,
    PremiumReport,
    PremiumSnapshot,
    PremiumTerms,
    Scenario,
    Side,
    Status,
    Trade,
)

QUOTE_MAX_AGE = timedelta(minutes=3)
FRAME_MAX_AGE = timedelta(minutes=30)
ENGINE_MAX_AGE = timedelta(minutes=5)
HISTORY_COMPARE_MAX_AGE = timedelta(days=7)
DECISION_FRAME = "15m"
COMPARISON_FRAMES = ("5m", "15m", "1h")
LONG_CONDITION = "Касание зоны и закрытие 15m выше её верхней границы"
SHORT_CONDITION = "Закрытие 15m ниже уровня пробоя поддержки"


def _int(value) -> int | None:
    return value if type(value) is int and value >= 0 else None


def _timestamp(value) -> datetime | None:
    try:
        return parse_timestamp(value) if value else None
    except (ValueError, AttributeError, OverflowError):
        return None


def _si(symbol: str) -> bool:
    return symbol == "SI@CONT" or bool(SI.fullmatch(symbol))


def _futures(symbol: str) -> bool:
    return _si(symbol) or symbol.endswith(("@RTSX", "@CONT"))


def _candle(bar: dict, frame: str) -> Candle:
    known = {"minute_count", "first_minute", "contract_count"} <= set(bar)
    coverage = known and full_bucket(bar, frame)
    raw_volume = bar.get("volume")
    volume = raw_volume if raw_volume is not None and raw_volume >= 0 else None
    return Candle(
        parse_timestamp(bar["timestamp"]),
        bar["open"],
        bar["high"],
        bar["low"],
        bar["close"],
        volume,
        bar["complete"],
        coverage,
        bar.get("contract"),
    )


async def fetch_premium_snapshot(
    collector: Collector,
    symbol: str,
    now: datetime,
    mcp_health_url: str | None = None,
    *,
    chart_timeframe: str = "5m",
) -> PremiumSnapshot:
    if chart_timeframe not in INTERVAL_SECONDS:
        raise ValueError("Недопустимый таймфрейм графика.")
    frames = (*COMPARISON_FRAMES, "1m") if chart_timeframe == "1m" else COMPARISON_FRAMES

    async def read(path, params=None) -> dict:
        response = await collector.client.get(path, params=params)
        response.raise_for_status()
        data = response.json()
        return data if isinstance(data, dict) else {}

    async def mcp():
        if not mcp_health_url:
            return "Не проверялось"
        response = await collector.client.get(mcp_health_url)
        if response.status_code == 503:
            return "Нет"
        response.raise_for_status()
        return {"ok": "Да", "degraded": "Нет", "error": "Нет"}.get(
            response.json().get("status"),
            "Нет данных",
        )

    async def frame(interval):
        rows = await collector.bars(symbol, interval, now, report=True, include_open=True)
        return rows, tuple(_candle(bar, interval) for bar in rows[-61:])

    async def recent():
        rows = await collector.minute_rows(symbol, 3)
        quotes = [
            (stamp, price, bar.get("source"))
            for bar in rows
            if (stamp := _timestamp(bar.get("timestamp"))) is not None
            and stamp <= now + timedelta(seconds=30)
            and (price := finite_price(bar.get("close"))) is not None
        ]
        return max(quotes, key=lambda row: row[0]) if quotes else (None, None, None)

    recent_row, health, meta, engine, mcp_ready, *frame_results = await asyncio.gather(
        optional(recent(), (None, None, None)),
        optional(read("/health"), {}),
        optional(read(f"/api/chart/instruments/{quote(symbol, safe='@')}"), {}),
        optional(read("/api/decision/si", {"symbol": symbol}), {})
        if _si(symbol)
        else asyncio.sleep(0, result={}),
        optional(mcp(), "Нет данных"),
        *(optional(frame(interval), ([], ())) for interval in frames),
    )

    actual_frames = {}
    indicators = {}
    for interval, (bars, chart) in zip(frames, frame_results, strict=True):
        closed = [bar for bar in bars if bar["complete"]]
        actual_frames[interval] = chart
        indicators[interval] = metrics(closed) if closed else {}

    runtime = health.get("instruments")
    if not isinstance(runtime, dict):
        runtime = {}
    records = [record for record in runtime.values() if isinstance(record, dict)]
    symbol_records = [
        record
        for key, record in runtime.items()
        if isinstance(record, dict)
        and (record.get("symbol") == symbol or str(key).split("|", 1)[0] == symbol)
    ]
    engine_time = _timestamp(engine.get("generated_at"))
    verdict = engine.get("verdict")
    engine_action = verdict.get("action") if isinstance(verdict, dict) else None
    if (
        engine.get("symbol") != symbol
        or engine_time is None
        or not -timedelta(seconds=30) <= now - engine_time <= ENGINE_MAX_AGE
        or engine_action not in {"LONG_BIAS", "SHORT_BIAS", "WAIT", "NO_TRADE"}
    ):
        engine_time = engine_action = None
    quote_at, price, quote_source = recent_row
    tick = finite_price(meta.get("tick_size")) or (1.0 if _si(symbol) else None)
    return PremiumSnapshot(
        symbol,
        now,
        quote_at,
        price,
        actual_frames,
        indicators,
        tick_size=tick,
        rub_per_point=1.0 if _si(symbol) else None,
        engine_action=engine_action,
        engine_as_of=engine_time,
        collector_health=health.get("status"),
        symbol_error=any(record.get("last_error") for record in symbol_records)
        if symbol_records
        else None,
        poll_seconds=_int(health.get("poll_seconds")),
        instrument_errors=sum(bool(record.get("last_error")) for record in records)
        if health
        else None,
        mcp_ready=mcp_ready,
        chart_timeframe=chart_timeframe,
        quote_source=quote_source,
    )


def _trend(values: dict) -> str | None:
    close, ema20, ema50 = (values.get(key) for key in ("close", "ema20", "ema50"))
    if close is None or ema20 is None or ema50 is None:
        return None
    if close > ema20 > ema50:
        return "Рост"
    if close < ema20 < ema50:
        return "Снижение"
    return "Боковой"


def _overall(snapshot: PremiumSnapshot) -> str | None:
    trends = [_trend(snapshot.indicators.get(frame, {})) for frame in COMPARISON_FRAMES]
    if trends[1] is None or trends[2] is None:
        return None
    if trends[1] == trends[2]:
        return trends[1]
    return "Смешанный"


def _get(snapshot: PremiumSnapshot | None, frame: str, key: str) -> float | None:
    return snapshot.indicators.get(frame, {}).get(key) if snapshot else None


def _rows(snapshot: PremiumSnapshot, previous: PremiumSnapshot | None) -> list[IndicatorRow]:
    layout = (
        ("RSI 5m", "5m", "rsi14"),
        ("RSI 15m", "15m", "rsi14"),
        ("RSI 1h", "1h", "rsi14"),
        ("EMA20 5m", "5m", "ema20"),
        ("EMA50 5m", "5m", "ema50"),
    )
    rows = []
    for label, frame, key in layout:
        p, c = _get(previous, frame, key), _get(snapshot, frame, key)
        rows.append(IndicatorRow(label, p, c, c - p if p is not None and c is not None else None))
    old, new = _overall(previous) if previous else None, _overall(snapshot)
    delta = "Без изменений" if old == new else "Изменился"
    rows.append(IndicatorRow("Общий тренд", old, new, delta if old and new else None))
    return rows


def _closed(snapshot: PremiumSnapshot, frame: str) -> list[Candle]:
    return [candle for candle in snapshot.frames.get(frame, ()) if candle.complete]


def _close_at(candle: Candle, frame: str) -> datetime:
    return candle.timestamp + timedelta(seconds=INTERVAL_SECONDS[frame])


def _latest_closed(snapshot: PremiumSnapshot, frame: str) -> Candle | None:
    return next((bar for bar in reversed(snapshot.frames.get(frame, ())) if bar.complete), None)


def _levels(snapshot: PremiumSnapshot) -> list[tuple[str, float]]:
    bars = {
        frame: [asdict(bar) for bar in _closed(snapshot, frame)] for frame in (DECISION_FRAME, "1h")
    }
    values = {"1h": snapshot.indicators.get("1h", {})}
    return frame_levels(bars, values)


def _scenarios(
    snapshot: PremiumSnapshot,
    levels: list[tuple[str, float]],
) -> tuple[Scenario | None, Scenario | None]:
    atr = finite_price(_get(snapshot, DECISION_FRAME, "atr14"))
    if snapshot.price is None or atr is None:
        return None, None
    long, short = build_scenarios(snapshot.price, atr, levels, snapshot.tick_size)
    return (
        Scenario(**asdict(long), condition=LONG_CONDITION) if long else None,
        Scenario(**asdict(short), condition=SHORT_CONDITION) if short else None,
    )


def _state(snapshot: PremiumSnapshot) -> tuple[Status, str, str]:
    if snapshot.price is None or snapshot.quote_at is None:
        return "DATA UNAVAILABLE", "Нет котировки", "Collector не вернул цену инструмента."
    age = snapshot.generated_at - snapshot.quote_at
    if age > QUOTE_MAX_AGE or age < -timedelta(seconds=30):
        return "NO TRADE", "Устарели", "Цена показана из последнего наблюдения. Данные устарели."
    if snapshot.symbol_error:
        return "NO TRADE", "Ошибка инструмента", "Collector сообщил об ошибке этого инструмента."
    latest = _latest_closed(snapshot, DECISION_FRAME)
    if latest is None or snapshot.generated_at - _close_at(latest, DECISION_FRAME) > FRAME_MAX_AGE:
        return "NO TRADE", "Свечи 15m устарели", "Нужна свежая закрытая свеча 15m."
    if snapshot.engine_action == "NO_TRADE":
        return "NO TRADE", "Свежие", "Движок Collector заблокировал вход по своим проверкам."
    return "WAIT", "Свежие", "Дождаться подтверждения на закрытой свече 15m."


def _observed_signal(snapshot: PremiumSnapshot, previous: PremiumSnapshot) -> Candle | None:
    """Activation needs a new, numerically complete candle after publishing the setup."""
    candle = _latest_closed(snapshot, DECISION_FRAME)
    if (
        candle is None
        or not candle.coverage_known
        or _close_at(candle, DECISION_FRAME) <= previous.generated_at
        or _close_at(candle, DECISION_FRAME) > snapshot.generated_at
        or snapshot.generated_at - _close_at(candle, DECISION_FRAME) > FRAME_MAX_AGE
    ):
        return None
    return candle


def _prior_priority(previous: PremiumSnapshot) -> Side:
    return (
        "SHORT"
        if previous.engine_action == "SHORT_BIAS"
        or (previous.engine_action != "LONG_BIAS" and _overall(previous) == "Снижение")
        else "LONG"
    )


def _verdict(
    snapshot: PremiumSnapshot,
    previous: PremiumSnapshot | None,
    long: Scenario | None,
    short: Scenario | None,
    state: Status,
    message: str,
) -> tuple[Status, Side | None, str, Scenario | None]:
    if state != "WAIT" or snapshot.price is None:
        return state, None, message, None
    side = _prior_priority(snapshot) if long or short else None
    if side is None:
        return "WAIT", None, "Истории недостаточно для расчёта зоны и риска.", None
    selected = long if side == "LONG" else short
    if not selected:
        return "WAIT", None, "Приоритетный сценарий не рассчитан по доступным данным.", None
    price = snapshot.price

    if previous and snapshot.symbol_error is False and _state(previous)[0] == "WAIT":
        old_long, old_short = _scenarios(previous, _levels(previous))
        last = _observed_signal(snapshot, previous)
        old_side = _prior_priority(previous)
        old_main = old_long if old_side == "LONG" else old_short
        if (
            last
            and old_main
            and (
                (old_side == "LONG" and last.close <= old_main.stop)
                or (old_side == "SHORT" and last.close >= old_main.stop)
            )
        ):
            return (
                "SCENARIO INVALIDATED",
                old_side,
                "Закрытая 15m свеча прошла уровень отмены.",
                None,
            )
        if (
            last
            and old_long
            and snapshot.engine_action == "LONG_BIAS"
            and (
                confirms_long(last.open, last.low, last.close, old_long.stop, old_long.high)
                and old_long.high < price < old_long.target1
            )
        ):
            return (
                "ENTRY CONFIRMED",
                "LONG",
                "Закрытая 15m свеча подтвердила отскок от предыдущей зоны.",
                old_long,
            )
        if (
            last
            and old_short
            and snapshot.engine_action == "SHORT_BIAS"
            and (
                confirms_short(
                    last.open,
                    last.high,
                    last.close,
                    old_short.stop,
                    old_short.low,
                    old_short.target1,
                )
                and old_short.target1 < price < old_short.low
            )
        ):
            return (
                "ENTRY CONFIRMED",
                "SHORT",
                "Закрытая 15m свеча подтвердила пробой предыдущей поддержки.",
                old_short,
            )

    atr = finite_price(_get(snapshot, DECISION_FRAME, "atr14"))
    distance = max(selected.low - price, price - selected.high, 0)
    if atr is not None and distance <= 0.5 * atr:
        near: Status = "LONG ZONE NEAR" if side == "LONG" else "SHORT ZONE NEAR"
        return near, side, "Зона рядом. Дождаться подтверждения на закрытой свече 15m.", selected
    return "WAIT", side, message, selected


def make_trade(
    snapshot: PremiumSnapshot,
    scenario: Scenario,
    side: Side,
    terms: PremiumTerms,
) -> Trade:
    direction = 1 if side == "LONG" else -1
    entry = scenario.high if side == "LONG" else scenario.low
    risk = (entry - scenario.stop) * direction
    tp1, tp2 = ((target - entry) * direction for target in (scenario.target1, scenario.target2))
    value = terms.rub_per_point or snapshot.rub_per_point
    scale = terms.quantity * value if value is not None else None
    rate, slip = terms.fee_rate, terms.slippage
    in_quote = entry + direction * slip
    at_target = scenario.target2 - direction * slip
    at_stop = scenario.stop - direction * slip

    net_rr = breakeven = open_fee = close_fee = total_fee = net_profit = net_loss = slip_cost = None
    if min(in_quote, at_target, at_stop) > 0:
        reward = (at_target - in_quote) * direction - (in_quote + at_target) * rate
        loss = (in_quote - at_stop) * direction + (in_quote + at_stop) * rate
        net_rr = reward / loss if loss > 0 else None
        breakeven = in_quote * (1 + direction * rate) / (1 - direction * rate) + direction * slip
        if scale is not None:
            open_fee, close_fee = in_quote * rate * scale, at_target * rate * scale
            total_fee = open_fee + close_fee
            slip_cost = 2 * slip * scale
            net_profit, net_loss = reward * scale, loss * scale
    return Trade(
        side,
        scenario,
        entry,
        scenario.stop,
        scenario.target1,
        scenario.target2,
        risk,
        tp1,
        tp2,
        tp2 / risk,
        net_rr,
        open_fee,
        close_fee,
        total_fee,
        slip_cost,
        breakeven,
        net_profit,
        net_loss,
        terms.quantity,
        rate,
        slip,
        value,
    )


def _commentary(
    snapshot: PremiumSnapshot,
    previous: PremiumSnapshot | None,
    status: Status,
    summary: str,
) -> list[str]:
    comments = []
    rsi, old_rsi = _get(snapshot, "5m", "rsi14"), _get(previous, "5m", "rsi14")
    if rsi is not None and old_rsi is not None:
        if old_rsi >= 70 > rsi:
            comments.append("RSI 5m вышел из зоны перекупленности.")
        elif old_rsi <= 30 < rsi:
            comments.append("RSI 5m вышел из зоны перепроданности.")
        elif rsi != old_rsi:
            verb = "вырос" if rsi > old_rsi else "снизился"
            comments.append(f"RSI 5m {verb} на {number(abs(rsi - old_rsi))}.")
        else:
            comments.append("RSI 5m остался на прежнем уровне.")
    elif rsi is not None:
        comments.append(f"Текущий RSI 5m {number(rsi)}.")
    e20, e50 = _get(snapshot, "5m", "ema20"), _get(snapshot, "5m", "ema50")
    price = snapshot.price
    if price is not None and e20 is not None and e50 is not None:
        if price > max(e20, e50):
            comments.append("Котировка выше EMA20 и EMA50 5m.")
        elif price < min(e20, e50):
            comments.append("Котировка ниже EMA20 и EMA50 5m.")
        else:
            comments.append("Котировка между EMA20 и EMA50 5m либо на одной из них.")
    old_trend, current_trend = _overall(previous) if previous else None, _overall(snapshot)
    if current_trend:
        prefix = (
            "Структура тренда сохраняется"
            if old_trend == current_trend
            else "Тренд изменился"
            if old_trend is not None
            else "Тренд старших интервалов"
        )
        comments.append(f"{prefix} · {current_trend.lower()}.")
    if status == "ENTRY CONFIRMED":
        comments.append("Получено подтверждение точки наблюдения.")
    else:
        comments.append(summary)
    return comments


def _volume_comment(bars: list[Candle], levels: list[tuple[str, float]]) -> str:
    if not bars or bars[-1].volume is None:
        return "Объём последней закрытой свечи отсутствует."
    recent = [bar.volume for bar in bars[:-1] if bar.volume is not None]
    if not recent or mean(recent) <= 0:
        return "Сравнение требует доступных объёмов предыдущих свечей."
    last = bars[-1]
    change = (last.volume / mean(recent) - 1) * 100
    direction = "роста" if last.close >= last.open else "снижения"
    movement = "выше" if change > 0 else "ниже" if change < 0 else "на уровне"
    text = (
        f"Свеча {direction} · объём {movement} среднего"
        f"{f' на {number(abs(change))}%' if change else ''} по {len(recent)} пред. свечам."
    )
    if change < 0 and last.close < last.open:
        text += " Снижение прошло на меньшем объёме."
    elif change > 0:
        breakout = any(
            last.open <= level < last.close
            if name.startswith("Сопротивление")
            else last.close < level <= last.open
            for name, level in levels
            if name.startswith(("Сопротивление", "Поддержка"))
        )
        if breakout:
            text += " Пересечение уровня прошло на повышенном объёме."
    return text


def _distance(price: float, scenario: Scenario) -> float:
    return max(scenario.low - price, price - scenario.high, 0)


def _market_notes(
    price: float | None,
    bars: list[Candle],
    levels: list[tuple[str, float]],
    scenario: Scenario | None,
) -> list[str]:
    if price is None:
        return ["Уровни сравнения требуют доступной котировки."]
    notes = []
    if scenario is not None:
        notes.append(f"До зоны входа · {number(_distance(price, scenario))} п.")
    if bars:
        high = max(candle.high for candle in bars)
        if price < high:
            notes.append(f"Коррекция от максимума · {number(high - price)} п.")
        else:
            notes.append(f"Выше максимума окна · {number(price - high)} п.")
    resistances = [v for k, v in levels if k.startswith("Сопротивление") and v >= price]
    supports = [v for k, v in levels if k.startswith("Поддержка") and v <= price]
    if resistances:
        notes.append(f"Ближайшее сопротивление · {number(min(resistances))}")
    if supports:
        notes.append(f"Ближайшая поддержка · {number(max(supports))}")
    return notes


def _range(scenario: Scenario) -> str:
    a, b = number(scenario.low), number(scenario.high)
    return a if a == b else f"{a}–{b}"


def build_report(
    snapshot: PremiumSnapshot,
    previous: PremiumSnapshot | None = None,
    terms: PremiumTerms | None = None,
    *,
    candle_count: int = 20,
    volume_count: int = 8,
) -> PremiumReport:
    if previous and (
        previous.symbol != snapshot.symbol
        or not timedelta(0)
        < snapshot.generated_at - previous.generated_at
        <= HISTORY_COMPARE_MAX_AGE
    ):
        previous = None
    terms = terms or PremiumTerms()
    price = snapshot.price
    newest = list(snapshot.frames.get(snapshot.chart_timeframe, ()))
    candles = newest[-candle_count:]
    closed = _closed(snapshot, snapshot.chart_timeframe)
    volume = closed[-volume_count:]
    state, freshness, message = _state(snapshot)
    levels = _levels(snapshot)
    long, short = _scenarios(snapshot, levels) if state == "WAIT" else (None, None)
    status, side, summary, selected = _verdict(snapshot, previous, long, short, state, message)
    if status == "ENTRY CONFIRMED" and selected:
        if side == "LONG":
            long = selected
        else:
            short = selected
    trade = make_trade(snapshot, selected, side, terms) if selected and side else None
    valid_until = None
    if selected and snapshot.quote_at:
        valid_until = min(
            snapshot.generated_at + timedelta(minutes=15), snapshot.quote_at + QUOTE_MAX_AGE
        )

    reference = closed[-1].close if closed else None
    reference_at = _close_at(closed[-1], snapshot.chart_timeframe) if closed else None
    reference_label = f"к закрытию {snapshot.chart_timeframe}"
    if (
        previous
        and previous.price is not None
        and previous.price > 0
        and previous.quote_at
        and snapshot.quote_at
        and previous.quote_at <= snapshot.quote_at
    ):
        reference, reference_at = previous.price, previous.generated_at
        reference_label = "к предыдущему анализу"
    change = price - reference if price is not None and reference and reference > 0 else None
    pct = change / reference * 100 if change is not None and reference else None
    if change is None:
        reference_at = None
        reference_label = ""

    source = {"finam": "Finam", "moex": "MOEX ISS", "mixed": "Finam + MOEX ISS"}.get(
        snapshot.quote_source, "Не указан"
    )
    health = [
        ("Источник котировки", source),
        ("Свежесть", freshness),
        ("Collector Health", snapshot.collector_health or "Нет данных"),
        (
            "Состояние инструмента",
            "Ошибка"
            if snapshot.symbol_error
            else "OK"
            if snapshot.symbol_error is False
            else "Не подтверждено",
        ),
        ("Интервал сбора", f"{snapshot.poll_seconds} с" if snapshot.poll_seconds else "Нет данных"),
        (
            "Ошибки инструментов",
            str(snapshot.instrument_errors)
            if snapshot.instrument_errors is not None
            else "Нет данных",
        ),
        ("MCP Ready", snapshot.mcp_ready),
    ]
    limitations = [
        "Уровни по 20 свечам. Стоп от 1,5 ATR 15m, цели 1R и 2R.",
        "Цвет объёма соответствует направлению свечи. Сценарии не проверены бэктестом.",
        "Модель комиссии по введённой ставке. Налоги и дополнительные сборы вне расчёта.",
    ]
    if (
        snapshot.collector_health == "degraded"
        and snapshot.symbol_error is False
        and state == "WAIT"
    ):
        limitations.append(
            "Collector сообщает о сбое. Доступная котировка инструмента прошла проверку свежести."
        )
    if snapshot.symbol_error is None:
        limitations.append("Статус инструмента неизвестен. Подтверждение входа отключено.")
    if snapshot.engine_action is None:
        limitations.append("Вердикт движка Si недоступен. Доступны условные сценарии.")
    if not candles or not all(candle.coverage_known for candle in volume):
        limitations.append("Полнота наблюдаемых минут подтверждена не для всех свечей.")
    if trade and trade.rub_per_point is None:
        limitations.append("Для расчёта сумм в рублях требуется стоимость пункта инструмента.")
    if trade and trade.net_rr is not None and trade.net_rr <= 0:
        limitations.append("При заданных издержках модельный результат на TP2 неположительный.")
    if trade and trade.net_rr is None:
        limitations.append(
            "Введённое проскальзывание вывело расчётные цены за допустимый диапазон."
        )

    identity = sha256(
        (
            f"{snapshot.data_id}|{previous.data_id if previous else ''}|{terms}|"
            f"{candle_count}|{volume_count}|{METHODOLOGY}|{snapshot.generated_at.isoformat()}"
        ).encode()
    ).hexdigest()[:16]
    return PremiumReport(
        snapshot.symbol,
        snapshot.generated_at,
        snapshot.quote_at,
        price,
        change,
        pct,
        reference_at,
        status,
        side,
        summary,
        candles,
        levels,
        long,
        short,
        _rows(snapshot, previous),
        _commentary(snapshot, previous, status, summary),
        volume,
        _volume_comment(volume, levels),
        trade,
        valid_until,
        health,
        limitations,
        identity,
        previous.generated_at if previous else None,
        snapshot.is_demo,
        METHODOLOGY,
        snapshot.chart_timeframe,
        freshness,
        _market_notes(price, closed[-candle_count:], levels, selected),
        ("Покупка после отскока" if side == "LONG" else "Продажа после пробоя")
        if selected
        else "Ожидание свежих подтверждений",
        selected.condition if selected else "—",
        f"Закрытие 15m за уровнем {number(selected.stop)}" if selected else "—",
        f"Пробой · {_range(short)}" if short and side != "SHORT" else "—",
        "контр." if _futures(snapshot.symbol) else "ед.",
        newest[-1].timestamp if newest else None,
        reference_label,
    )
