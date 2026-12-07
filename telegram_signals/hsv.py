"""Read-only historical analog research; no simulated orders or trading permissions."""

import math
from datetime import timedelta
from statistics import median

from finam_mcp.analytics import parse_timestamp

from .recommendation import SI

HORIZONS = (15, 30, 60, 180, 300, 600)
VERSION = "hsv-replay-v3"
STATUSES = frozenset({"ENTRY CONFIRMED", "WAIT", "LONG ZONE NEAR", "SHORT ZONE NEAR"})
HISTORY_SYMBOL = "SI@CONT"
MINUTE = timedelta(minutes=1)
REPLAY_BACKEND_ERRORS = frozenset(
    {
        "HSV_TABLE_MISSING",
        "HSV_SCHEMA_INCOMPATIBLE",
        "HSV_DATABASE_UNAVAILABLE",
        "HSV_DATABASE_TIMEOUT",
        "HSV_SQL_ERROR",
        "HSV_INTERNAL_ERROR",
    }
)
REPLAY_EMPTY_REASONS = frozenset(
    {
        "HSV_EMPTY_STORE",
        "INCOMPATIBLE_REPLAY",
        "NO_REPLAY_COVERAGE",
        "NO_HISTORICAL_SCENARIOS",
    }
)


def si_history_symbol(symbol):
    if symbol == HISTORY_SYMBOL or SI.fullmatch(symbol):
        return HISTORY_SYMBOL
    return None


def fingerprint_with_reason(snapshot, report):
    if snapshot.is_demo:
        return None, "DEMO_SNAPSHOT"
    source = si_history_symbol(snapshot.symbol)
    if source is None:
        return None, "UNSUPPORTED_INSTRUMENT"
    if report.freshness != "Свежие":
        return None, "STALE_MARKET_DATA"
    if report.status not in STATUSES:
        return None, "UNSUPPORTED_SCENARIO_STATUS"
    if report.side not in {"LONG", "SHORT"}:
        return None, "MISSING_OR_INVALID_SIDE"
    if report.trade is None:
        return None, "MISSING_TRADE_PLAN"

    price = snapshot.price
    if price is None or not math.isfinite(price) or price <= 0:
        return None, "INVALID_MARKET_PRICE"
    atr = snapshot.indicators.get("15m", {}).get("atr14")
    if atr is None or not math.isfinite(atr) or atr <= 0:
        return None, "INVALID_ATR15M"

    trade = report.trade
    if trade.side != report.side:
        return None, "TRADE_SIDE_MISMATCH"
    direction = 1 if report.side == "LONG" else -1
    entry, stop, tp1, tp2 = trade.entry, trade.stop, trade.target1, trade.target2
    if not all(math.isfinite(x) and x > 0 for x in (entry, stop, tp1, tp2)):
        return None, "INVALID_PLAN_PRICE"
    if not stop * direction < entry * direction < tp1 * direction < tp2 * direction:
        return None, "INVALID_PLAN_GEOMETRY"
    conditional = report.status != "ENTRY CONFIRMED"
    low, high = trade.scenario.low, trade.scenario.high
    if conditional and not (
        math.isfinite(low)
        and math.isfinite(high)
        and 0 < low <= high
        and (stop < low and entry == high if direction == 1 else high < stop and entry == low)
    ):
        return None, "INVALID_ENTRY_ZONE"
    if not conditional and not entry * direction < price * direction < tp1 * direction:
        return None, "CONFIRMED_PRICE_OUTSIDE_ENTRY_RANGE"

    features = {}
    for frame in ("5m", "15m", "1h"):
        values = snapshot.indicators.get(frame, {})
        for key in ("rsi14", "ema20", "ema50", "ema200"):
            val = values.get(key)
            if val is not None and math.isfinite(val):
                features[f"{frame}:{key}"] = val / 100 if key == "rsi14" else (price - val) / atr
    features["atr"] = atr / price
    features["risk"] = abs(entry - stop) / atr
    features["reward"] = abs(tp2 - entry) / atr
    features["distance_to_entry"] = (price - entry) * direction / atr
    if conditional:
        features["zone_width"] = (high - low) / atr
    return {
        "symbol": snapshot.symbol,
        "history_symbol": source,
        "status": report.status,
        "side": report.side,
        "methodology": report.methodology,
        "time": snapshot.generated_at.isoformat(),
        "features": features,
        "price": price,
        "entry": entry,
        "zone_low": low,
        "zone_high": high,
        "conditional": conditional,
        "stop": stop,
        "tp1": tp1,
        "tp2": tp2,
    }, None


def fingerprint(snapshot, report):
    return fingerprint_with_reason(snapshot, report)[0]


def similarity_with_reason(left, right):
    left_source = left.get("history_symbol", left["symbol"])
    right_source = right.get("history_symbol", right["symbol"])
    if left_source != right_source:
        return None, "HISTORY_SYMBOL_MISMATCH"
    if any(left[key] != right[key] for key in ("status", "side", "methodology")):
        return None, "SCENARIO_OR_METHODOLOGY_MISMATCH"
    a, b = left["features"], right["features"]
    common = a.keys() & b.keys()
    if len(common) < 9 or len(common) / len(a.keys() | b.keys()) < 0.8:
        return None, "INSUFFICIENT_SHARED_FEATURES"
    distances = []
    for key in common:
        scale = 0.003 if key == "atr" else 0.15 if key.endswith("rsi14") else 1.0
        distances.append(min(abs(a[key] - b[key]) / scale, 1))
    return 1 - sum(distances) / len(distances), None


def similarity(left, right):
    return similarity_with_reason(left, right)[0]


def confirms_long(opening, low, close, stop, entry):
    return stop < low <= entry < close and close > opening


def confirms_short(opening, high, close, stop, entry, tp1):
    return opening >= entry > close > tp1 and high < stop


def confirmation(profile, candle):
    if profile["side"] == "LONG":
        return confirms_long(
            candle["open"], candle["low"], candle["close"], profile["stop"], profile["entry"]
        )
    return confirms_short(
        candle["open"],
        candle["high"],
        candle["close"],
        profile["stop"],
        profile["entry"],
        profile["tp1"],
    )


def first_minute(at):
    first = at.replace(second=0, microsecond=0)
    return first + MINUTE if first < at else first


def outcome_with_reason(profile, bars, as_of, expected):
    """Use 600 scheduled minutes. Entry requires a closed 15m signal, then a later open."""
    if len(expected) != HORIZONS[-1] or expected[-1] + MINUTE > as_of:
        return None, "IMMATURE_OUTCOME_WINDOW"
    selected = {}
    contract = profile.get("actual_contract")
    first, end = expected[0], expected[-1] + MINUTE
    for bar in bars:
        stamp = parse_timestamp(bar["timestamp"])
        if first <= stamp < end:
            if stamp in selected:
                return None, "DUPLICATE_MINUTE"
            if contract is not None and bar.get("contract") != contract:
                return None, "OUTCOME_CONTRACT_MISMATCH"
            if not bar.get("valid_ohlc", True):
                return None, "INVALID_OUTCOME_CANDLE"
            opening, high, low, close = (float(bar[k]) for k in ("open", "high", "low", "close"))
            if not (
                all(math.isfinite(x) for x in (opening, high, low, close))
                and 0 < low <= min(opening, close) <= max(opening, close) <= high
            ):
                return None, "INVALID_OUTCOME_CANDLE"
            selected[stamp] = {"open": opening, "high": high, "low": low, "close": close}
    if selected.keys() != set(expected):
        return None, "MISSING_OR_UNSCHEDULED_OUTCOME_MINUTE"

    direction = 1 if profile["side"] == "LONG" else -1
    active = not profile["conditional"]
    confirmed = False
    entry_at = 0 if active else None
    activation = "ENTERED" if active else "NO_CONFIRMATION"
    tp1 = tp2 = stop = None
    bucket = []
    for i, stamp in enumerate(expected, 1):
        bar = selected[stamp]
        if not active and confirmed:
            if not (
                profile["entry"] * direction <= bar["open"] * direction < profile["tp1"] * direction
            ):
                activation = "ENTRY_OUTSIDE_RANGE"
                break
            active = True
            activation = "ENTERED"
            entry_at = i
        if not active:
            if stamp.minute % 15 == 0 or (i > 1 and stamp - expected[i - 2] != MINUTE):
                bucket = []
            bucket.append(bar)
            if stamp.minute % 15 == 14 and len(bucket) == 15:
                close = bar["close"]
                if close * direction <= profile["stop"] * direction:
                    activation = "INVALIDATED_BEFORE_ENTRY"
                    break
                candle = {
                    "open": bucket[0]["open"],
                    "close": close,
                    "low": min(x["low"] for x in bucket),
                    "high": max(x["high"] for x in bucket),
                }
                confirmed = confirmation(profile, candle)
            elif stamp.minute % 15 == 14:
                bucket = []
            continue

        favorable = bar["high"] if direction == 1 else -bar["low"]
        adverse = bar["low"] if direction == 1 else -bar["high"]
        hit1, hit2 = (favorable >= profile[key] * direction for key in ("tp1", "tp2"))
        hit_stop = adverse <= profile["stop"] * direction
        if hit_stop and (hit2 or (hit1 and tp1 is None)):
            return None, "AMBIGUOUS_BARRIER_ORDER"
        if hit_stop:
            stop = i
            break
        if hit1 and tp1 is None:
            tp1 = i
        if hit2:
            tp2 = i
            break
    if confirmed and entry_at is None and activation == "NO_CONFIRMATION":
        activation = "CONFIRMED_WITHOUT_ENTRY_MINUTE"
    return {
        "tp1": tp1,
        "tp2": tp2,
        "sl": stop if tp1 is None else None,
        "activation": activation,
        "entry_at": entry_at,
    }, None


def outcome(profile, bars, as_of, expected):
    return outcome_with_reason(profile, bars, as_of, expected)[0]


def wilson_interval(hits, count):
    if not count:
        return None
    p = hits / count
    z = 1.96
    denominator = 1 + z * z / count
    center = (p + z * z / (2 * count)) / denominator
    half = z * math.sqrt(p * (1 - p) / count + z * z / (4 * count**2)) / denominator
    return [round(100 * max(0, center - half), 1), round(100 * min(1, center + half), 1)]


def summarize(matches):
    count = len(matches)
    unentered = sum(m.get("activation", "ENTERED") != "ENTERED" for m in matches)
    distribution = {
        "TP2": sum(m["tp2"] is not None for m in matches),
        "TP1 only": sum(m["tp1"] is not None and m["tp2"] is None for m in matches),
        "SL": sum(m["sl"] is not None for m in matches),
        "Timeout": sum(
            m["tp1"] is None and m["sl"] is None and m.get("activation", "ENTERED") == "ENTERED"
            for m in matches
        ),
        "No entry": unentered,
    }
    rows = []
    for horizon in HORIZONS:
        row = {"minutes": horizon}
        for key in ("tp1", "tp2", "sl"):
            hits = sum(item[key] is not None and item[key] <= horizon for item in matches)
            row[key] = round(100 * hits / count, 1) if count else None
            row[f"{key}_hits"] = hits
            row[f"{key}_ci"] = wilson_interval(hits, count)
        rows.append(row)
    return {
        "status": "VALIDATED" if count >= 30 else "INSUFFICIENT_SAMPLE",
        "method": VERSION,
        "source": "Market Replay · приближённая реконструкция по свечам",
        "count": count,
        "entered": count - unentered,
        "unentered": unentered,
        "similarity": round(100 * median(m["similarity"] for m in matches), 1) if count else None,
        "horizons": rows,
        "distribution": distribution,
        "matches": matches[:5],
    }
