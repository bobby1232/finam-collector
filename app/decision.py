"""Si entry-decision engine: read-only synthesis of collector data into a
checkable trade-entry assessment.

The engine works on completed 15m candles with 1h context. Absent data
(order book, trades, open interest) is reported as an explicit "missing"
factor, never as a zero. Everything here is descriptive analytics,
not investment advice and not an executable signal.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from statistics import median
from zoneinfo import ZoneInfo

from .analysis import atr, ema, ema_series, realized_vol, rsi, rsi_series, wilson
from .db import Database

MSK = ZoneInfo("Europe/Moscow")

DECISION_INTERVAL_SECONDS = 900
CONTEXT_INTERVAL_SECONDS = 3600
BARS_PER_DAY_15M = 56
HISTORY_DAYS = 120
MIN_HISTORY_BARS = 210
BAR_MAX_AGE_SECONDS = 45 * 60
ORDERBOOK_MAX_AGE_SECONDS = 120
TRADES_WINDOW_SECONDS = 15 * 60
OPEN_INTEREST_WINDOW_SECONDS = 3600
CLEARING_START_MINUTE = 13 * 60 + 55
CLEARING_END_MINUTE = 14 * 60 + 10
LATE_SESSION_MINUTE = 23 * 60 + 30
SPREAD_MAX_POINTS = 30.0
IMBALANCE_RATIO = 1.3
FLOW_RATIO = 1.3
OI_DELTA_RATIO = 0.005
SCORE_NEUTRAL = 50.0
BIAS_THRESHOLD = 15.0
ADX_TREND_MIN = 25.0
ANALOG_STRIDE = 2
MIN_BUCKET_SAMPLES = 20

VERDICTS = ("LONG_BIAS", "SHORT_BIAS", "WAIT", "NO_TRADE")

FACTOR_WEIGHTS = {
    "trend_15m": 1.0,
    "trend_1h": 1.5,
    "ema200_15m": 0.75,
    "trend_strength_adx": 0.5,
    "momentum_rsi_15m": 0.75,
    "momentum_macd_15m": 0.75,
    "level_breakout": 1.0,
    "vwap_session": 0.5,
    "order_flow": 0.75,
    "orderbook_imbalance": 0.5,
    "open_interest": 0.5,
}


def _f(v):
    return float(v) if v is not None else None


def completed_bars(bars: list[dict], seconds: int, now: datetime) -> list[dict]:
    """Drop trailing candles that have not closed yet."""
    out = list(bars)
    while out:
        ts = out[-1]["timestamp"]
        if ts.timestamp() + seconds <= now.timestamp():
            break
        out.pop()
    return out


def atr_series(bars: list[dict], period: int = 14) -> list[float | None]:
    n = len(bars)
    out: list[float | None] = [None] * n
    if n <= period:
        return out
    trs = [0.0]
    prev_close = _f(bars[0]["close"])
    for b in bars[1:]:
        hi, lo, cl = _f(b["high"]), _f(b["low"]), _f(b["close"])
        trs.append(max(hi - lo, abs(hi - prev_close), abs(lo - prev_close)))
        prev_close = cl
    a = sum(trs[1 : period + 1]) / period
    out[period] = a
    for i in range(period + 1, n):
        a = (a * (period - 1) + trs[i]) / period
        out[i] = a
    return out


def adx_series(bars: list[dict], period: int = 14) -> list[float | None]:
    """Wilder ADX. Returns one value per bar (None until enough history)."""
    n = len(bars)
    out: list[float | None] = [None] * n
    if n < period * 2 + 1:
        return out
    tr = [0.0] * n
    plus_dm = [0.0] * n
    minus_dm = [0.0] * n
    prev = bars[0]
    for i in range(1, n):
        hi, lo = _f(bars[i]["high"]), _f(bars[i]["low"])
        phi, plo, pc = _f(prev["high"]), _f(prev["low"]), _f(prev["close"])
        up, dn = hi - phi, plo - lo
        plus_dm[i] = up if up > dn and up > 0 else 0.0
        minus_dm[i] = dn if dn > up and dn > 0 else 0.0
        tr[i] = max(hi - lo, abs(hi - pc), abs(lo - pc))
        prev = bars[i]
    tr_s = sum(tr[1 : period + 1])
    p_s = sum(plus_dm[1 : period + 1])
    m_s = sum(minus_dm[1 : period + 1])
    dx: list[float | None] = [None] * n
    for i in range(period + 1, n):
        if i > period + 1:
            tr_s = tr_s - tr_s / period + tr[i]
            p_s = p_s - p_s / period + plus_dm[i]
            m_s = m_s - m_s / period + minus_dm[i]
        pdi = 100 * p_s / tr_s if tr_s else 0.0
        mdi = 100 * m_s / tr_s if tr_s else 0.0
        dx[i] = 100 * abs(pdi - mdi) / (pdi + mdi) if pdi + mdi else 0.0
    ready = [i for i in range(period + 1, n) if dx[i] is not None]
    if len(ready) < period:
        return out
    a = sum(dx[i] for i in ready[:period]) / period
    out[ready[period - 1]] = a
    for k in range(period, len(ready)):
        i = ready[k]
        a = (a * (period - 1) + dx[i]) / period
        out[i] = a
    return out


def macd_parts(closes: list[float]) -> tuple[float | None, float | None]:
    """Last MACD line and signal values, or (None, None) without enough data."""
    e12 = ema_series(closes, 12)
    e26 = ema_series(closes, 26)
    line = [None if a is None or b is None else a - b for a, b in zip(e12, e26, strict=False)]
    idx = [i for i, v in enumerate(line) if v is not None]
    signal = [None] * len(line)
    if len(idx) < 9:
        return None, None
    e = sum(line[i] for i in idx[:9]) / 9
    signal[idx[8]] = e
    alpha = 2 / 10
    for k in range(9, len(idx)):
        i = idx[k]
        e = alpha * line[i] + (1 - alpha) * e
        signal[i] = e
    last = idx[-1]
    return line[last], signal[last]


def parse_book_levels(levels, depth: int = 10) -> tuple[list[tuple], list[tuple]]:
    """Finam order book rows -> (bids, asks) as (price, size), best first."""

    def value(v):
        if isinstance(v, dict):
            v = v.get("value")
        try:
            return float(v)
        except (TypeError, ValueError):
            return None

    bids, asks = [], []
    for row in levels or []:
        if not isinstance(row, dict):
            continue
        price = value(row.get("price"))
        if price is None:
            continue
        buy = value(row.get("buy_size"))
        sell = value(row.get("sell_size"))
        if buy:
            bids.append((price, buy))
        if sell:
            asks.append((price, sell))
    bids.sort(key=lambda x: -x[0])
    asks.sort(key=lambda x: x[0])
    return bids[:depth], asks[:depth]


def session_dates(bars: list[dict]) -> list:
    return sorted({b["timestamp"].astimezone(MSK).date() for b in bars})


def session_vwap(bars: list[dict], day) -> float | None:
    pv = vol = 0.0
    for b in bars:
        if b["timestamp"].astimezone(MSK).date() != day:
            continue
        v = _f(b["volume"]) or 0.0
        tp = (_f(b["high"]) + _f(b["low"]) + _f(b["close"])) / 3
        pv += tp * v
        vol += v
    return pv / vol if vol else None


def trend_direction(close, e20, e50) -> tuple[int, str]:
    if close is None or e20 is None or e50 is None:
        return 0, "insufficient_data"
    if close > e20 > e50:
        return 1, "up"
    if close < e20 < e50:
        return -1, "down"
    return 0, "mixed"


def rsi_bucket(value) -> str:
    if value is None:
        return "unknown"
    if value <= 32:
        return "oversold"
    if value < 45:
        return "weak"
    if value <= 55:
        return "neutral"
    if value <= 68:
        return "strong"
    return "overbought"


def factor(name, group, direction, weight, status, explanation, value=None) -> dict:
    return {
        "name": name,
        "group": group,
        "direction": direction,
        "weight": weight,
        "status": status,
        "value": value,
        "explanation": explanation,
    }


def evaluate_candle_factors(bars15: list[dict], bars1h: list[dict]) -> tuple[list[dict], dict]:
    """Directional factors derived from candles only (no order flow data)."""
    closes15 = [_f(b["close"]) for b in bars15]
    closes1h = [_f(b["close"]) for b in bars1h]
    px = closes15[-1]
    e20s, e50s, e200s = (
        ema_series(closes15, 20),
        ema_series(closes15, 50),
        ema_series(closes15, 200),
    )
    e20_1h, e50_1h = ema(closes1h, 20), ema(closes1h, 50)
    e200_1h = ema(closes1h, 200)
    rs = rsi(closes15, 14)
    ax_series = adx_series(bars15)
    ax = ax_series[-1]
    macd_line, macd_signal = macd_parts(closes15)
    atr15 = atr(bars15, 14)
    rv = realized_vol(closes15, 20)
    rv_values = [realized_vol(closes15[: i + 1], 20) for i in range(59, len(closes15), 4)]
    rv_history = [v for v in rv_values if v is not None]
    vol_status = "unknown"
    if rv is not None and len(rv_history) >= 20:
        vol_status = (
            "elevated"
            if rv >= median(rv_history) * 1.5
            else ("low" if rv <= median(rv_history) * 0.5 else "normal")
        )

    factors: list[dict] = []

    d15, s15 = trend_direction(px, e20s[-1], e50s[-1])
    factors.append(
        factor(
            "trend_15m",
            "regime",
            d15,
            FACTOR_WEIGHTS["trend_15m"],
            s15,
            "Положение цены относительно EMA20/EMA50 на 15 минутах.",
            {"close": px, "ema20": e20s[-1], "ema50": e50s[-1]},
        )
    )
    d1h, s1h = trend_direction(px, e20_1h, e50_1h)
    factors.append(
        factor(
            "trend_1h",
            "regime",
            d1h,
            FACTOR_WEIGHTS["trend_1h"],
            s1h,
            "Положение цены относительно EMA20/EMA50 на часовом контексте.",
            {"ema20": e20_1h, "ema50": e50_1h},
        )
    )
    e200 = e200s[-1]
    d200 = 0 if px is None or e200 is None else (1 if px > e200 else -1)
    factors.append(
        factor(
            "ema200_15m",
            "regime",
            d200,
            FACTOR_WEIGHTS["ema200_15m"],
            "insufficient_data" if e200 is None else ("above" if d200 > 0 else "below"),
            "Положение цены относительно долгосрочной EMA200 на 15 минутах.",
            {"ema200": e200},
        )
    )
    adx_strong = ax is not None and ax >= ADX_TREND_MIN
    d_adx = d15 if adx_strong else 0
    factors.append(
        factor(
            "trend_strength_adx",
            "regime",
            d_adx,
            FACTOR_WEIGHTS["trend_strength_adx"],
            "strong_trend"
            if adx_strong
            else "weak_trend"
            if ax is not None
            else "insufficient_data",
            "ADX14 подтверждает направление 15-минутного тренда при значениях от 25.",
            {"adx14": ax},
        )
    )

    if rs is None:
        factors.append(
            factor(
                "momentum_rsi_15m",
                "momentum",
                0,
                FACTOR_WEIGHTS["momentum_rsi_15m"],
                "insufficient_data",
                "RSI14 недоступен: недостаточно закрытых свечей.",
            )
        )
    else:
        d_rsi = 1 if rs > 55 else (-1 if rs < 45 else 0)
        factors.append(
            factor(
                "momentum_rsi_15m",
                "momentum",
                d_rsi,
                FACTOR_WEIGHTS["momentum_rsi_15m"],
                rsi_bucket(rs),
                "RSI14 выше 55 читается как перевес покупателей, ниже 45 — продавцов.",
                {"rsi14": rs},
            )
        )
    if macd_line is None or macd_signal is None:
        factors.append(
            factor(
                "momentum_macd_15m",
                "momentum",
                0,
                FACTOR_WEIGHTS["momentum_macd_15m"],
                "insufficient_data",
                "MACD недоступен: недостаточно закрытых свечей.",
            )
        )
    else:
        d_macd = 1 if macd_line > macd_signal else -1
        factors.append(
            factor(
                "momentum_macd_15m",
                "momentum",
                d_macd,
                FACTOR_WEIGHTS["momentum_macd_15m"],
                "above_signal" if d_macd > 0 else "below_signal",
                "Линия MACD выше сигнальной — краткосрочный импульс вверх.",
                {"macd": macd_line, "signal": macd_signal},
            )
        )

    dates = session_dates(bars15)
    completed_dates = [d for d in dates if d != dates[-1]]
    prev_sessions = completed_dates[-20:]
    session_bars = {d: [] for d in dates}
    for b in bars15:
        session_bars[b["timestamp"].astimezone(MSK).date()].append(b)
    if prev_sessions:
        hi20 = max(_f(b["high"]) for d in prev_sessions for b in session_bars[d])
        lo20 = min(_f(b["low"]) for d in prev_sessions for b in session_bars[d])
        buffer = (atr15 or 0.0) * 0.25
        if px is not None and px > hi20 + buffer:
            d_lvl, s_lvl = 1, "breakout_up"
        elif px is not None and px < lo20 - buffer:
            d_lvl, s_lvl = -1, "breakdown"
        elif px is not None and px >= hi20 - buffer:
            d_lvl, s_lvl = 0, "at_20_session_high"
        elif px is not None and px <= lo20 + buffer:
            d_lvl, s_lvl = 0, "at_20_session_low"
        else:
            d_lvl, s_lvl = 0, "inside_range"
        factors.append(
            factor(
                "level_breakout",
                "levels",
                d_lvl,
                FACTOR_WEIGHTS["level_breakout"],
                s_lvl,
                "Пробой диапазона 20 предыдущих сессий трактуется как продолжение, "
                "касание границы — как зона наблюдения.",
                {"high20": hi20, "low20": lo20},
            )
        )
    else:
        factors.append(
            factor(
                "level_breakout",
                "levels",
                0,
                FACTOR_WEIGHTS["level_breakout"],
                "insufficient_data",
                "Недостаточно завершённых сессий для уровней.",
            )
        )

    today = dates[-1]
    vw = session_vwap(bars15, today)
    d_vw = 0 if vw is None or px is None else (1 if px > vw else -1)
    factors.append(
        factor(
            "vwap_session",
            "levels",
            d_vw,
            FACTOR_WEIGHTS["vwap_session"],
            "above" if d_vw > 0 else "below" if d_vw < 0 else "insufficient_data",
            "Цена выше VWAP текущей сессии — средняя цена сделок ниже текущей.",
            {"vwap": vw},
        )
    )

    factors.append(
        factor(
            "volatility",
            "risk",
            0,
            0.0,
            vol_status,
            "Волатильность не задаёт направление, но влияет на размер стопа и статус риска.",
            {"rv20_pct": rv, "atr14_15m": atr15},
        )
    )

    context = {
        "price": px,
        "ema20_15m": e20s[-1],
        "ema50_15m": e50s[-1],
        "ema200_15m": e200,
        "ema20_1h": e20_1h,
        "ema50_1h": e50_1h,
        "ema200_1h": e200_1h,
        "rsi14_15m": rs,
        "adx14_15m": ax,
        "macd_15m": macd_line,
        "macd_signal_15m": macd_signal,
        "atr14_15m": atr15,
        "atr14_1h": atr(bars1h, 14),
        "rv20_pct_per_bar": rv,
        "vwap_session": vw,
        "high20_sessions": max(
            (_f(b["high"]) for d in prev_sessions for b in session_bars[d]), default=None
        ),
        "low20_sessions": min(
            (_f(b["low"]) for d in prev_sessions for b in session_bars[d]), default=None
        ),
        "adx_strong": adx_strong,
    }
    return factors, context


def evaluate_order_flow_factors(
    bars15: list[dict],
    orderbook: dict | None,
    trades_summary: dict | None,
    oi_change: dict | None,
    now: datetime,
) -> list[dict]:
    """Optional factors. Missing data yields explicit 'missing' status."""
    factors: list[dict] = []

    if orderbook is None:
        factors.append(
            factor(
                "orderbook_imbalance",
                "order_flow",
                0,
                FACTOR_WEIGHTS["orderbook_imbalance"],
                "missing",
                "Снимков стакана нет: коллектор ещё не сохранял книгу по символу.",
            )
        )
    else:
        age = (now - orderbook["collected_at"]).total_seconds()
        if age > ORDERBOOK_MAX_AGE_SECONDS:
            factors.append(
                factor(
                    "orderbook_imbalance",
                    "order_flow",
                    0,
                    FACTOR_WEIGHTS["orderbook_imbalance"],
                    "stale",
                    f"Последний снимок стакана старше {int(age)} с — не учитывается.",
                )
            )
            spread_points = None
        else:
            bids, asks = parse_book_levels(orderbook["levels"])
            if not bids or not asks:
                factors.append(
                    factor(
                        "orderbook_imbalance",
                        "order_flow",
                        0,
                        FACTOR_WEIGHTS["orderbook_imbalance"],
                        "missing",
                        "В свежем снимке стакана нет двусторонних уровней.",
                    )
                )
                spread_points = None
            else:
                bid_sum = sum(s for _, s in bids)
                ask_sum = sum(s for _, s in asks)
                spread_points = asks[0][0] - bids[0][0]
                ratio = bid_sum / ask_sum if ask_sum else None
                if ratio is None:
                    d_ob, s_ob = 0, "one_sided"
                elif ratio >= IMBALANCE_RATIO:
                    d_ob, s_ob = 1, "bid_dominant"
                elif ratio <= 1 / IMBALANCE_RATIO:
                    d_ob, s_ob = -1, "ask_dominant"
                else:
                    d_ob, s_ob = 0, "balanced"
                factors.append(
                    factor(
                        "orderbook_imbalance",
                        "order_flow",
                        d_ob,
                        FACTOR_WEIGHTS["orderbook_imbalance"],
                        s_ob,
                        "Соотношение объёмов top-10 заявок покупки и продажи.",
                        {
                            "spread_points": spread_points,
                            "bid_volume": bid_sum,
                            "ask_volume": ask_sum,
                            "ratio": ratio,
                            "snapshot_age_seconds": round(age, 1),
                        },
                    )
                )

    if not trades_summary or not trades_summary["trades"]:
        factors.append(
            factor(
                "order_flow",
                "order_flow",
                0,
                FACTOR_WEIGHTS["order_flow"],
                "missing",
                "Сделок за окно нет: поток тиков ещё не собирается для символа.",
            )
        )
    else:
        buy = float(trades_summary["buy_size"] or 0)
        sell = float(trades_summary["sell_size"] or 0)
        if buy + sell <= 0:
            factors.append(
                factor(
                    "order_flow",
                    "order_flow",
                    0,
                    FACTOR_WEIGHTS["order_flow"],
                    "missing",
                    "В сделках за окно нет сторон (buy/sell) — дисбаланс не считается.",
                    {"trades": trades_summary["trades"]},
                )
            )
        else:
            ratio = buy / sell if sell else None
            if ratio is None:
                d_flow, s_flow = 0, "one_sided"
            elif ratio >= FLOW_RATIO:
                d_flow, s_flow = 1, "buy_dominant"
            elif ratio <= 1 / FLOW_RATIO:
                d_flow, s_flow = -1, "sell_dominant"
            else:
                d_flow, s_flow = 0, "balanced"
            factors.append(
                factor(
                    "order_flow",
                    "order_flow",
                    d_flow,
                    FACTOR_WEIGHTS["order_flow"],
                    s_flow,
                    "Дисбаланс агрессивных покупок и продаж за последние 15 минут.",
                    {
                        "buy_size": buy,
                        "sell_size": sell,
                        "ratio": ratio,
                        "trades": trades_summary["trades"],
                    },
                )
            )

    if not oi_change or not oi_change["samples"]:
        factors.append(
            factor(
                "open_interest",
                "order_flow",
                0,
                FACTOR_WEIGHTS["open_interest"],
                "missing",
                "Открытый интерес не собирался для символа за последний час.",
            )
        )
    else:
        first = _f(oi_change["first_value"])
        last = _f(oi_change["last_value"])
        if first is None or last is None or first <= 0:
            factors.append(
                factor(
                    "open_interest",
                    "order_flow",
                    0,
                    FACTOR_WEIGHTS["open_interest"],
                    "missing",
                    "Некорректные значения открытого интереса за окно.",
                )
            )
        else:
            delta_ratio = (last - first) / first
            closes15 = [_f(b["close"]) for b in bars15]
            hour_ago = closes15[-5] if len(closes15) >= 5 else None
            price_up = hour_ago is not None and closes15[-1] > hour_ago
            if abs(delta_ratio) < OI_DELTA_RATIO:
                d_oi, s_oi = 0, "flat"
            elif delta_ratio > 0:
                d_oi = 1 if price_up else -1
                s_oi = "rising_with_up_move" if price_up else "rising_against_move"
            else:
                d_oi, s_oi = 0, "falling"
            factors.append(
                factor(
                    "open_interest",
                    "order_flow",
                    d_oi,
                    FACTOR_WEIGHTS["open_interest"],
                    s_oi,
                    "Рост ОИ вместе с ростом цены — новые длинные; рост против — новые короткие; "
                    "падение — закрытие позиций.",
                    {"first": first, "last": last, "delta_ratio": round(delta_ratio, 4)},
                )
            )
    return factors


def current_bucket(factors: list[dict]) -> dict:
    """Historical-analog bucket: 15m trend, RSI zone, ADX confirmation."""
    by_name = {f["name"]: f for f in factors}
    return {
        "trend_15m": by_name["trend_15m"]["status"],
        "rsi_zone": by_name["momentum_rsi_15m"]["status"],
        "adx_strong": by_name["trend_strength_adx"]["status"] == "strong_trend",
    }


def historical_analogs(
    bars15: list[dict],
    bucket: dict,
    target_points: float,
    horizon_days: int,
) -> dict:
    """Forward outcomes of setups whose 15m factor bucket matches the current one.

    Only candle-derived factors are used so history and the current state are
    comparable: order book/trades/OI history is too short for statistics.
    """
    horizon_bars = horizon_days * BARS_PER_DAY_15M
    closes = [_f(b["close"]) for b in bars15]
    highs = [_f(b["high"]) for b in bars15]
    lows = [_f(b["low"]) for b in bars15]
    e20 = ema_series(closes, 20)
    e50 = ema_series(closes, 50)
    rs = rsi_series(closes, 14)
    ax = adx_series(bars15)

    def bucket_at(i: int) -> tuple:
        t, status = trend_direction(closes[i], e20[i], e50[i])
        return (t, rsi_bucket(rs[i]), ax[i] is not None and ax[i] >= ADX_TREND_MIN)

    current = (bucket["trend_15m"], bucket["rsi_zone"], bucket["adx_strong"])
    status_to_dir = {"up": 1, "down": -1, "mixed": 0, "insufficient_data": 0}
    current_key = (
        status_to_dir.get(current[0], 0),
        current[1],
        current[2],
    )

    totals: dict[tuple, dict] = {}
    overall = {"samples": 0, "up_first": 0, "down_first": 0, "same_bar": 0, "no_hit": 0}
    last = len(closes) - horizon_bars - 1
    for i in range(MIN_HISTORY_BARS, last, ANALOG_STRIDE):
        key = bucket_at(i)
        stats = totals.setdefault(
            key,
            {
                "samples": 0,
                "up_first": 0,
                "down_first": 0,
                "same_bar": 0,
                "no_hit": 0,
                "bars_to_hit": [],
            },
        )
        entry = closes[i]
        stats["samples"] += 1
        overall["samples"] += 1
        outcome = None
        for j in range(i + 1, i + 1 + horizon_bars):
            up = highs[j] >= entry + target_points
            dn = lows[j] <= entry - target_points
            if outcome is None and up and dn:
                outcome = "same"
            elif outcome is None and up:
                outcome = "up"
            elif outcome is None and dn:
                outcome = "down"
            if outcome is not None:
                stats["bars_to_hit"].append(j - i)
                break
        if outcome == "up":
            stats["up_first"] += 1
            overall["up_first"] += 1
        elif outcome == "down":
            stats["down_first"] += 1
            overall["down_first"] += 1
        elif outcome == "same":
            stats["same_bar"] += 1
            overall["same_bar"] += 1
        else:
            stats["no_hit"] += 1
            overall["no_hit"] += 1

    def serialize(samples: int, up: int, down: int, no_hit: int, bars_to_hit: list) -> dict:
        up_lo, up_hi = wilson(up, samples)
        return {
            "samples": samples,
            "up_first_pct": round(100 * up / samples, 1) if samples else None,
            "up_first_ci95_pct": [
                round(100 * up_lo, 1) if up_lo is not None else None,
                round(100 * up_hi, 1) if up_hi is not None else None,
            ],
            "down_first_pct": round(100 * down / samples, 1) if samples else None,
            "no_hit_pct": round(100 * no_hit / samples, 1) if samples else None,
            "median_bars_to_hit": int(median(bars_to_hit)) if bars_to_hit else None,
        }

    match = totals.get(current_key)
    match_stats = (
        serialize(
            match["samples"],
            match["up_first"],
            match["down_first"],
            match["no_hit"],
            match["bars_to_hit"],
        )
        if match
        else {"samples": 0}
    )
    warnings = []
    if not match or match["samples"] < MIN_BUCKET_SAMPLES:
        warnings.append("В текущем бакете меньше 20 исторических примеров — статистика ненадёжна.")
    return {
        "current_bucket": {
            "trend_15m": current[0],
            "rsi_zone": current[1],
            "adx_strong": current[2],
        },
        "bucket": match_stats,
        "overall": serialize(
            overall["samples"],
            overall["up_first"],
            overall["down_first"],
            overall["no_hit"],
            [],
        ),
        "buckets_available": len(totals),
        "warnings": warnings,
        "horizon_days": horizon_days,
        "target_points": target_points,
    }


def compute_score(factors: list[dict]) -> dict:
    weighted = sum(f["weight"] * f["direction"] for f in factors)
    total_weight = sum(f["weight"] for f in factors)
    score = SCORE_NEUTRAL + 50.0 * weighted / total_weight
    score = round(max(0.0, min(100.0, score)), 1)
    long_count = sum(1 for f in factors if f["direction"] > 0)
    short_count = sum(1 for f in factors if f["direction"] < 0)
    return {
        "value": score,
        "scale": "0-100",
        "neutral": SCORE_NEUTRAL,
        "weighted_direction": round(weighted, 3),
        "total_weight": round(total_weight, 2),
        "long_factors": long_count,
        "short_factors": short_count,
        "weights": dict(FACTOR_WEIGHTS),
    }


def build_si_entry_decision(
    db: Database,
    symbol: str,
    target_points: int = 500,
    horizon_days: int = 1,
    now: datetime | None = None,
) -> dict:
    now = now or datetime.now(UTC)
    start = now - timedelta(days=HISTORY_DAYS)
    raw15 = db.chart_bars(symbol, "TIME_FRAME_M1", start, now, 10000, "15m")
    raw1h = db.chart_bars(symbol, "TIME_FRAME_M1", start, now, 10000, "1h")
    bars15 = completed_bars(raw15, DECISION_INTERVAL_SECONDS, now)
    bars1h = completed_bars(raw1h, CONTEXT_INTERVAL_SECONDS, now)

    orderbook = db.latest_orderbook_snapshot(symbol)
    trades = db.recent_trades_summary(symbol, now - timedelta(seconds=TRADES_WINDOW_SECONDS))
    oi = db.open_interest_change(symbol, now - timedelta(seconds=OPEN_INTEREST_WINDOW_SECONDS))

    result = {
        "symbol": symbol,
        "generated_at": now.isoformat(),
        "decision_timeframe": "15m",
        "context_timeframe": "1h",
        "target_points": target_points,
        "horizon_days": horizon_days,
    }

    gates = {}
    if not bars15 or not bars1h:
        gates["bars_available"] = {"status": "fail", "detail": "Нет закрытых свечей для символа."}
        result["verdict"] = {
            "action": "NO_TRADE",
            "reasons": ["Нет данных по свечам: решение невозможно."],
            "cautions": [],
        }
        result["gates"] = gates
        result["methodology"] = METHODOLOGY
        return result

    last_ts = bars15[-1]["timestamp"]
    bar_age = (now - last_ts).total_seconds()
    gates["bars_fresh"] = {
        "status": "ok" if bar_age <= BAR_MAX_AGE_SECONDS else "fail",
        "detail": f"Последняя закрытая 15m свеча: {last_ts.isoformat()} "
        f"(возраст {int(bar_age)} с).",
        "age_seconds": round(bar_age, 1),
    }
    gates["history_depth"] = {
        "status": "ok" if len(bars15) >= MIN_HISTORY_BARS else "degraded",
        "detail": f"Закрытых 15m свечей в окне: {len(bars15)} "
        f"(минимум для EMA200: {MIN_HISTORY_BARS}).",
    }
    if gates["bars_fresh"]["status"] == "fail":
        result["verdict"] = {
            "action": "NO_TRADE",
            "reasons": [
                "Рынок закрыт или данные устарели: последняя закрытая свеча старше 45 минут."
            ],
            "cautions": [],
        }
        result["gates"] = gates
        result["methodology"] = METHODOLOGY
        return result

    candle_factors, context = evaluate_candle_factors(bars15, bars1h)
    flow_factors = evaluate_order_flow_factors(bars15, orderbook, trades, oi, now)
    factors = candle_factors + flow_factors
    score = compute_score(factors)

    price = context["price"]
    atr15 = context["atr14_15m"]
    stop_distance = round(1.5 * atr15, 1) if atr15 else None
    risk_context = {
        "price": price,
        "stop_distance_points_1_5x_atr": stop_distance,
        "target_points": target_points,
        "risk_reward": round(target_points / stop_distance, 2) if stop_distance else None,
        "atr14_15m": atr15,
        "atr14_1h": context["atr14_1h"],
    }

    now_msk = now.astimezone(MSK)
    minute_of_day = now_msk.hour * 60 + now_msk.minute
    cautions = []
    if CLEARING_START_MINUTE <= minute_of_day <= CLEARING_END_MINUTE:
        cautions.append(
            "Около дневного клиринга MOEX (13:55–14:10 МСК): исполнение непредсказуемо."
        )
    if minute_of_day >= LATE_SESSION_MINUTE:
        cautions.append("Поздняя сессия (после 23:30 МСК): ликвидность падает.")
    spread = None
    wide_spread = False
    for f in flow_factors:
        if f["name"] == "orderbook_imbalance" and isinstance(f["value"], dict):
            spread = f["value"].get("spread_points")
    if spread is not None and spread > SPREAD_MAX_POINTS:
        wide_spread = True
        cautions.append(f"Широкий спред стакана ({spread:.0f} пунктов): вход невыгоден.")
    if gates["history_depth"]["status"] == "degraded":
        cautions.append("Истории меньше 210 свечей: долгосрочные индикаторы ненадёжны.")

    bucket = current_bucket(candle_factors)
    analogs = historical_analogs(bars15, bucket, float(target_points), horizon_days)

    reasons = []
    for f in factors:
        if f["direction"] > 0:
            reasons.append(f"За покупку: {f['name']} ({f['status']}).")
        elif f["direction"] < 0:
            reasons.append(f"За продажу: {f['name']} ({f['status']}).")

    score_value = score["value"]
    if score_value >= SCORE_NEUTRAL + BIAS_THRESHOLD:
        action = "LONG_BIAS"
    elif score_value <= SCORE_NEUTRAL - BIAS_THRESHOLD:
        action = "SHORT_BIAS"
    else:
        action = "WAIT"
    if action in ("LONG_BIAS", "SHORT_BIAS") and wide_spread:
        action = "WAIT"
        cautions.append("Вердикт понижен до WAIT из-за широкого спреда.")

    if action == "WAIT" and not reasons:
        reasons.append("Факторы разнонаправлены или отсутствуют: перевеса нет.")

    result["gates"] = gates
    result["verdict"] = {"action": action, "reasons": reasons, "cautions": cautions}
    result["score"] = score
    result["factors"] = factors
    result["risk_context"] = risk_context
    result["historical"] = analogs
    result["methodology"] = METHODOLOGY
    return result


METHODOLOGY = (
    "Решение строится только по закрытым 15-минутным свечам с часовым контекстом; "
    "текущая незавершённая свеча исключается. Факторы: режим рынка (EMA20/50/200, ADX14), "
    "импульс (RSI14, MACD), уровни (диапазон 20 сессий, VWAP сессии), поток заказов "
    "(стакан, сделки, открытый интерес — при наличии данных; их отсутствие даёт явный "
    "статус missing, а не ноль). Скор 0-100 — взвешенная сумма направлений факторов, "
    "50 — нейтрально, порог смещения ±15. Исторические аналоги используют только "
    "факторы по свечам: для совпавшего бакета (тренд 15m, зона RSI, сила ADX) показано, "
    "как часто цена проходила +target раньше -target за выбранный горизонт, с "
    "интервалами Уилсона 95%. Это описательная аналитика по историческим данным, "
    "не торговый сигнал, не инвестиционная рекомендация и не гарантия результата."
)
