"""Causal OHLCV features on complete, calendar-aligned candle buckets."""

from bisect import bisect_right
from datetime import date, timedelta
from statistics import mean, pstdev

from finam_mcp.analytics import INTERVAL_SECONDS as MCP_INTERVAL_SECONDS

from .analysis import ema_series, realized_vol, rsi_series
from .chart_sessions import MOSCOW, market_for, midnight, sessions

INTERVAL_SECONDS = {**MCP_INTERVAL_SECONDS, "4h": 14400, "1d": 86400}
MINUTE = timedelta(minutes=1)
DAY = timedelta(days=1)
CADENCE = 5
WARMUP_DAYS = {"1m": 3, "5m": 7, "15m": 14, "1h": 40, "4h": 120, "1d": 365}
FRAMES = tuple(WARMUP_DAYS)
WEIGHTS = {
    "momentum": 25,
    "trend": 20,
    "volume": 15,
    "structure": 15,
    "volatility": 10,
    "microstructure": 10,
    "session": 5,
}

# Only dimensionless or bounded coordinates participate in default similarity.
SCALES = {
    "momentum": {
        **{f"rsi14_{frame}": 12 for frame in FRAMES},
        **{f"rsi_delta_{frame}": 10 for frame in FRAMES},
        "rsi_disagreement": 20,
    },
    "trend": {
        **{f"ema{n}_distance_pct": 0.6 for n in (20, 50, 100, 200)},
        **{f"ema{n}_slope_pct": 0.07 for n in (20, 50, 100, 200)},
        "ema20_50_pct": 0.4,
        "adx14": 12,
        "macd_pct": 0.2,
        "macd_histogram_pct": 0.1,
        "regime_code": 1,
        "regime_change": 1,
    },
    "volume": {**{f"relative_volume_{n}": 0.5 for n in (7, 20, 50)}, "volume_zscore": 1.5},
    "structure": {
        "range_position": 0.35,
        "support_distance_atr": 1.5,
        "resistance_distance_atr": 1.5,
        "vwap_distance_pct": 0.4,
        "breakout": 1,
        "false_breakout": 1,
    },
    "volatility": {
        "atr_pct": 0.2,
        "realized_volatility_pct": 0.15,
        "range_atr": 0.8,
        "body_atr": 0.7,
        "upper_wick_atr": 0.5,
        "lower_wick_atr": 0.5,
        "atr_ratio": 0.5,
        "volatility_percentile": 0.3,
    },
    "microstructure": {
        "book_imbalance": 0.4,
        "spread_pct": 0.01,
        "trade_imbalance": 0.45,
        "oi_delta_pct": 0.5,
        "trade_intensity": 15,
        "oi_divergence": 1,
    },
    "session": {"session_progress": 0.35, "session_code": 1},
}


class Calendar:
    """Expected minute boundaries from the same calendar as Chart Engine."""

    def __init__(self, symbol, first_day, last_day):
        self.starts = []
        self.ends = []
        self.total = [0]
        self.slots = []
        self.trading_ends = {}
        first_day = max(first_day, date(2024, 1, 1))
        last_day = min(last_day, date(2026, 12, 31))
        for offset in range((last_day - first_day).days + 1):
            day = first_day + offset * DAY
            start = midnight(day)
            for slot in sessions(market_for(symbol), day):
                left = start + slot.start * MINUTE
                right = start + slot.end * MINUTE
                self.starts.append(left)
                self.ends.append(right)
                self.slots.append(slot)
                self.total.append(self.total[-1] + slot.end - slot.start)
                self.trading_ends[slot.trading_date] = right
        self.days = sorted(self.trading_ends)

    def cursor(self, at):
        complete = bisect_right(self.ends, at)
        if complete < len(self.starts) and self.starts[complete] < at:
            return self.total[complete] + int((at - self.starts[complete]) / MINUTE)
        return self.total[complete]

    def count(self, start, end):
        return self.cursor(end) - self.cursor(start)

    def slot(self, at):
        index = bisect_right(self.starts, at) - 1
        if index < 0 or at >= self.ends[index]:
            return None
        return index

    def horizon_end(self, at, horizon):
        number = int(horizon[:-1])
        if horizon.endswith("m"):
            return at + number * MINUTE
        index = self.slot(at - MINUTE)
        if index is None:
            return None
        i = bisect_right(self.days, self.slots[index].trading_date) + number - 1
        return self.trading_ends[self.days[i]] if i < len(self.days) else None


def finite_bar(row):
    return {
        **row,
        **{
            key: float(row[key]) if row[key] is not None else None
            for key in ("open", "high", "low", "close", "volume", "vwap")
        },
    }


def contract_for(symbol, row):
    return row["contract"] if symbol.endswith("@CONT") else row["contract"] or symbol


def continuous_runs(symbol, rows, width, calendar, excluded=None):
    run = []
    contract = None
    for raw in rows:
        at = raw["timestamp"]
        expected = calendar.count(at, at + width)
        current = contract_for(symbol, raw)
        valid = (
            raw["valid_ohlc"]
            and current
            and expected
            and expected == raw["minute_count"]
            and calendar.slot(raw["first_minute"]) is not None
            and calendar.slot(raw["last_minute"]) is not None
            and (
                all(calendar.slot(m) is not None for m in raw["noncontiguous_minutes"])
                if raw.get("noncontiguous_minutes") is not None
                else calendar.count(raw["first_minute"], raw["last_minute"] + MINUTE) == expected
            )
        )
        if not valid and excluded is not None:
            if not raw["valid_ohlc"]:
                excluded["INVALID_SOURCE_CANDLE"] += 1
            elif not current:
                excluded["UNKNOWN_OR_MIXED_CONTRACT"] += 1
            elif not expected:
                excluded["OUTSIDE_CALENDAR"] += 1
            else:
                excluded["INCOMPLETE_OR_UNSCHEDULED_BUCKET"] += 1
        if (
            not valid
            or current != contract
            or (run and calendar.count(run[-1]["timestamp"] + width, at))
        ):
            if run:
                yield run
                run = []
        if valid:
            run.append(finite_bar(raw))
        contract = current
    if run:
        yield run


def wilder_series(values, period=14):
    output = [None] * len(values)
    if len(values) >= period:
        current = mean(values[:period])
        output[period - 1] = current
        for i in range(period, len(values)):
            current = (current * (period - 1) + values[i]) / period
            output[i] = current
    return output


def indicators(bars):
    highs, lows, closes = ([b[key] for b in bars] for key in ("high", "low", "close"))
    ranges, pos, neg = [], [], []
    for i in range(1, len(bars)):
        ranges.append(
            max(highs[i] - lows[i], abs(highs[i] - closes[i - 1]), abs(lows[i] - closes[i - 1]))
        )
        up, down = highs[i] - highs[i - 1], lows[i - 1] - lows[i]
        pos.append(up if up > max(0, down) else 0)
        neg.append(down if down > max(0, up) else 0)
    atr = wilder_series(ranges)
    directional = [
        100 * abs(p - n) / (p + n) if p + n else 0
        for p, n in zip(wilder_series(pos)[13:], wilder_series(neg)[13:], strict=True)
    ]
    adx = [None] * min(14, len(bars)) + wilder_series(directional)
    ema = {n: ema_series(closes, n) for n in (12, 20, 26, 50, 100, 200)}
    macd = [a - b for a, b in zip(ema[12][25:], ema[26][25:], strict=True)]
    return [None, *atr], adx, ema, [None] * 25 + macd, [None] * 25 + ema_series(macd, 9)


def trend_and_structure(run, index, state, session_vwap):
    atr, adx, ema, macd, signal = state
    bar = run[index]
    close, op, hi, lo = (bar[k] for k in ("close", "open", "high", "low"))
    atr_now = atr[index]
    out = {
        "atr14": atr_now,
        "candle_direction": (close > op) - (close < op),
        "volume": bar["volume"],
        "adx14": adx[index] if index < len(adx) else None,
    }
    for n in (20, 50, 100, 200):
        value = ema[n][index]
        if value is not None:
            out[f"ema{n}"] = value
            out[f"ema{n}_distance_pct"] = 100 * (close - value) / close
            out[f"ema{n}_distance_atr"] = (close - value) / atr_now if atr_now else None
            out[f"above_ema{n}"] = int(close > value)
            if index and ema[n][index - 1] is not None:
                out[f"ema{n}_slope_pct"] = 100 * (value - ema[n][index - 1]) / close
    if out.get("ema50"):
        gap = out["ema20"] - out["ema50"]
        out.update(
            ema20_50_pct=100 * gap / close,
            ema20_50_atr=gap / atr_now if atr_now else None,
            regime_code=0 if (out["adx14"] or 0) < 20 else (1 if gap > 0 else -1),
        )
        if index and ema[50][index - 1] is not None and adx[index - 1] is not None:
            earlier_gap = ema[20][index - 1] - ema[50][index - 1]
            earlier_regime = 0 if adx[index - 1] < 20 else (1 if earlier_gap > 0 else -1)
            out["regime_change"] = int(earlier_regime != out["regime_code"])

    if macd[index] is not None:
        out["macd_pct"] = 100 * macd[index] / close
        if signal[index] is not None:
            out["macd_histogram_pct"] = 100 * (macd[index] - signal[index]) / close
    if atr_now is not None:
        out["atr_pct"] = 100 * atr_now / close
    if atr_now:
        out.update(
            range_atr=(hi - lo) / atr_now,
            body_atr=(close - op) / atr_now,
            upper_wick_atr=(hi - max(close, op)) / atr_now,
            lower_wick_atr=(min(close, op) - lo) / atr_now,
        )
        history = [value for value in atr[max(0, index - 100) : index] if value is not None]
        if len(history) >= 20:
            out["atr_ratio"] = atr_now / mean(history[-20:]) if any(history[-20:]) else None
            out["volatility_percentile"] = sum(x <= atr_now for x in history) / len(history)
    if index >= 20:
        bars = run[index - 20 : index]
        upper, lower = max(b["high"] for b in bars), min(b["low"] for b in bars)
        out.update(
            local_high=upper,
            local_low=lower,
            correction_points=upper - close,
            rebound_points=close - lower,
            breakout=int(close > upper) - int(close < lower),
            false_breakout=int(hi > upper >= close) - int(lo < lower <= close),
            range_position=(close - lower) / (upper - lower) if upper > lower else None,
            support_distance_atr=(close - lower) / atr_now if atr_now else None,
            resistance_distance_atr=(upper - close) / atr_now if atr_now else None,
        )
        out["realized_volatility_pct"] = realized_vol([b["close"] for b in (*bars, bar)], 20)
    if session_vwap is not None:
        out["session_vwap"] = session_vwap
        out["vwap_distance_pct"] = 100 * (close - session_vwap) / close
    for length in (7, 20, 50):
        volumes = [b["volume"] for b in run[max(0, index - length) : index]]
        if bar["volume"] is None or len(volumes) < length or None in volumes:
            continue
        typical = mean(volumes)
        if typical:
            out[f"relative_volume_{length}"] = bar["volume"] / typical
        if length == 7 and index:
            rising = bar["volume"] > volumes[-1]
            price_up = close > run[index - 1]["close"]
            out.update(
                volume_direction=int(rising) - int(bar["volume"] < volumes[-1]),
                price_up_volume_up=int(price_up and rising),
                price_up_volume_down=int(price_up and not rising and bar["volume"] < volumes[-1]),
                price_down_volume_up=int(close < run[index - 1]["close"] and rising),
                price_down_volume_down=int(
                    close < run[index - 1]["close"] and bar["volume"] < volumes[-1]
                ),
            )
        if length == 20:
            deviation = pstdev(volumes)
            out["volume_zscore"] = (bar["volume"] - typical) / deviation if deviation else None
    return out


def flow_features(flow, close, price_direction):
    book, trades, oi = (flow.get(k, {}) for k in ("book", "trades", "open_interest"))
    out = {}
    if book.get("status") == "observed":
        ratio = book.get("imbalance")
        if ratio is not None:
            out["book_imbalance"] = (ratio - 1) / (ratio + 1)
        if book.get("spread") is not None:
            out["spread_pct"] = 100 * book["spread"] / close
        out.update({key: book[key] for key in ("bid_depth", "ask_depth") if key in book})
    if trades.get("count"):
        out["trade_intensity"] = trades["count"] / 15
        if trades["count"] == trades.get("sided"):
            buy, sell = trades.get("buy_size") or 0, trades.get("sell_size") or 0
            if buy + sell > 0:
                out.update(
                    aggressive_buy_size=buy,
                    aggressive_sell_size=sell,
                    delta=buy - sell,
                    trade_imbalance=(buy - sell) / (buy + sell),
                )
    if trades.get("cumulative_delta") is not None:
        out["cumulative_delta"] = trades["cumulative_delta"]
    if oi.get("latest") is not None:
        out["open_interest"] = oi["latest"]
    if oi.get("status") == "observed" and oi.get("delta_ratio") is not None:
        change = oi["delta_ratio"]
        out["oi_delta_pct"] = 100 * change
        out["oi_divergence"] = int(price_direction * change < 0)
    return out


def build_features(symbol, frames, calendar, start, stop, flow, excluded=None):
    snapshots = {}
    for frame, rows in frames.items():
        width = timedelta(seconds=INTERVAL_SECONDS[frame])
        values, times = [], []
        source = (bar for bar in rows if start <= bar["timestamp"] + width <= stop)
        if frame == "5m" and excluded is not None:
            # Inspect only the processed day's buckets. Warmup can affect the indicators.
            for _ in continuous_runs(symbol, source, width, calendar, excluded):
                pass
        for run in continuous_runs(symbol, rows, width, calendar):
            rsi = rsi_series([b["close"] for b in run])
            metadata = indicators(run) if frame == "5m" else None
            vwap_volume = vwap_sum = 0.0
            previous_slot = None
            vwap_valid = False
            for i, bar in enumerate(run):
                at = bar["timestamp"] + width
                if at > stop:
                    break
                facts = {
                    "rsi": rsi[i],
                    "delta": rsi[i] - rsi[i - 1]
                    if i and rsi[i] is not None and rsi[i - 1] is not None
                    else None,
                }
                contract = contract_for(symbol, bar)
                times.append(at)
                values.append((contract, facts))
                if metadata is None:
                    continue
                slot = calendar.slot(at - MINUTE)
                if slot != previous_slot:
                    vwap_volume = vwap_sum = 0.0
                    vwap_valid = bar["first_minute"] == calendar.starts[slot]
                previous_slot = slot
                vwap_valid &= bar["vwap"] is not None or bar["volume"] == 0
                if vwap_valid and bar["volume"]:
                    vwap_volume += bar["volume"]
                    vwap_sum += bar["vwap"] * bar["volume"]
                if start <= at and (facts["rsi"] is None or not metadata[0][i]):
                    if excluded is not None:
                        reason = (
                            "INSUFFICIENT_WARMUP"
                            if facts["rsi"] is None or metadata[0][i] is None
                            else "ZERO_ATR"
                        )
                        excluded[reason] += 1
                elif start <= at:
                    vwap = vwap_sum / vwap_volume if vwap_valid and vwap_volume else None
                    vector = trend_and_structure(run, i, metadata, vwap)
                    vector["session_progress"] = (at - calendar.starts[slot]) / (
                        calendar.ends[slot] - calendar.starts[slot]
                    )
                    session = calendar.slots[slot].name
                    vector["session_code"] = (
                        "auction",
                        "morning",
                        "main",
                        "evening",
                        "weekend",
                    ).index(session)
                    snapshots[at] = (bar, contract, session, vector)
        frames[frame] = (times, values)

    for at, (bar, contract, session, vector) in snapshots.items():
        for frame, (times, values) in frames.items():
            i = bisect_right(times, at) - 1
            if i < 0 or values[i][0] != contract:
                continue
            # A missing closed bucket invalidates a carried-forward value.
            width = timedelta(seconds=INTERVAL_SECONDS[frame])
            last_boundary = midnight(at.astimezone(MOSCOW).date())
            last_boundary += ((at - last_boundary) // width) * width
            if calendar.count(times[i], last_boundary):
                continue
            facts = values[i][1]
            if facts["rsi"] is not None:
                value = facts["rsi"]
                vector[f"rsi14_{frame}"] = value
                vector[f"rsi_zone_{frame}"] = int(value >= 70) - int(value <= 30)
            if facts["delta"] is not None:
                vector[f"rsi_delta_{frame}"] = facts["delta"]
                vector[f"rsi_speed_{frame}"] = facts["delta"] / (width / MINUTE)
        rsi = [v for k, v in vector.items() if k.startswith("rsi14_")]
        if len(rsi) > 1:
            vector["rsi_disagreement"] = max(rsi) - min(rsi)
        vector.update(
            flow_features(flow.get((contract, at), {}), bar["close"], vector["candle_direction"])
        )
        yield {
            "at": at,
            "actual_contract": contract,
            "session": session,
            "market_regime": {-1: "down", 0: "range", 1: "up"}.get(
                vector.get("regime_code"), "unknown"
            ),
            "ohlcv": {k: bar[k] for k in ("open", "high", "low", "close", "volume")},
            "features": {k: v for k, v in vector.items() if v is not None},
        }
