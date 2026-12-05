"""Read-only historical analog research; no simulated orders or trading permissions."""

import math
from datetime import timedelta
from statistics import median

from finam_mcp.analytics import parse_timestamp

HORIZONS = (15, 30, 60, 180, 300, 600)
VERSION = "hsv-replay-v2"


def fingerprint(snapshot, report):
    if snapshot.is_demo or report.trade is None or report.freshness != "Свежие":
        return None
    if report.status not in {"ENTRY CONFIRMED", "WAIT", "LONG ZONE NEAR", "SHORT ZONE NEAR"}:
        return None
    price = snapshot.price
    atr = snapshot.indicators.get("15m", {}).get("atr14")
    if not price or not atr or atr <= 0 or report.side not in {"LONG", "SHORT"}:
        return None
    trade = report.trade
    if report.side == "LONG" and not trade.stop < price < trade.target1 < trade.target2:
        return None
    if report.side == "SHORT" and not trade.target2 < trade.target1 < price < trade.stop:
        return None
    features = {}
    for frame in ("5m", "15m", "1h"):
        values = snapshot.indicators.get(frame, {})
        for key in ("rsi14", "ema20", "ema50", "ema200"):
            val = values.get(key)
            if val is not None and math.isfinite(val):
                features[f"{frame}:{key}"] = val / 100 if key == "rsi14" else (price - val) / atr
    features["atr"] = atr / price
    features["risk"] = report.trade.risk_points / atr
    features["reward"] = report.trade.tp2_points / atr
    return {
        "symbol": snapshot.symbol,
        "status": report.status,
        "side": report.side,
        "methodology": report.methodology,
        "time": snapshot.generated_at.isoformat(),
        "features": features,
        "price": price,
        "stop": report.trade.stop,
        "tp1": report.trade.target1,
        "tp2": report.trade.target2,
    }


def similarity(left, right):
    for key in ("symbol", "status", "side", "methodology"):
        if left[key] != right[key]:
            return None
    a, b = left["features"], right["features"]
    common = a.keys() & b.keys()
    if len(common) < 9 or len(common) / len(a.keys() | b.keys()) < 0.8:
        return None
    distances = []
    for key in common:
        scale = 0.003 if key == "atr" else 0.15 if key.endswith("rsi14") else 1.0
        distances.append(min(abs(a[key] - b[key]) / scale, 1))
    return 1 - sum(distances) / len(distances)


def outcome(profile, bars, as_of):
    """Observe barriers after the report; reject incomplete or ambiguous minute paths."""
    start = parse_timestamp(profile["time"])
    first = start.replace(second=0, microsecond=0)
    if first < start:
        first += timedelta(minutes=1)
    end = first + timedelta(minutes=HORIZONS[-1])
    if end > as_of:
        return None
    selected = {}
    for bar in bars:
        stamp = parse_timestamp(bar["timestamp"])
        if first <= stamp < end:
            if stamp in selected:
                return None
            selected[stamp] = bar
    if len(selected) != HORIZONS[-1]:
        return None
    tp1 = tp2 = stop = None
    for i in range(HORIZONS[-1]):
        bar = selected.get(first + timedelta(minutes=i))
        if bar is None:
            return None
        high, low = float(bar["high"]), float(bar["low"])
        if not (math.isfinite(high) and math.isfinite(low) and high >= low):
            return None
        if profile["side"] == "LONG":
            hit1, hit2, hit_stop = (
                high >= profile["tp1"],
                high >= profile["tp2"],
                low <= profile["stop"],
            )
        else:
            hit1, hit2, hit_stop = (
                low <= profile["tp1"],
                low <= profile["tp2"],
                high >= profile["stop"],
            )
        if hit_stop and (hit2 or (hit1 and tp1 is None)):
            return None
        if hit_stop:
            stop = i + 1
            break
        if hit1 and tp1 is None:
            tp1 = i + 1
        if hit2:
            tp2 = i + 1
            break
    return {"tp1": tp1, "tp2": tp2, "sl": stop if tp1 is None else None}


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
    distribution = {
        "TP2": sum(m["tp2"] is not None for m in matches),
        "TP1 only": sum(m["tp1"] is not None and m["tp2"] is None for m in matches),
        "SL": sum(m["sl"] is not None for m in matches),
        "Timeout": sum(m["tp1"] is None and m["sl"] is None for m in matches),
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
        "similarity": round(100 * median(m["similarity"] for m in matches), 1) if count else None,
        "horizons": rows,
        "distribution": distribution,
        "matches": matches[:5],
    }
