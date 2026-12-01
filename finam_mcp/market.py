from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timedelta
from itertools import pairwise
from math import sqrt
from typing import Any, Literal
from zoneinfo import ZoneInfo

from .analytics import (
    INTERVAL_SECONDS,
    ema,
    parse_timestamp,
    technical_analysis,
    wilder_atr,
    wilder_rsi,
)

Timeframe = Literal["1m", "5m", "15m", "1h", "4h", "1d"]
SECONDS = {**INTERVAL_SECONDS, "4h": 14400, "1d": 86400}
HISTORY_DAYS: dict[Timeframe, int] = {
    "1m": 14,
    "5m": 21,
    "15m": 60,
    "1h": 120,
    "4h": 240,
    "1d": 600,
}
MOSCOW = ZoneInfo("Europe/Moscow")
Bar = dict[str, Any]


def closed_rows(bars: list[Bar], timeframe: Timeframe, now: datetime) -> list[Bar]:
    duration = timedelta(seconds=SECONDS[timeframe])
    return [bar for bar in bars if parse_timestamp(bar["timestamp"]) + duration <= now]


def quality(bars: list[Bar], now: datetime, freshness_seconds: int) -> dict[str, Any]:
    last = bars[-1] if bars else None
    age = (now - parse_timestamp(last["last_minute"])).total_seconds() if last else None
    ingest_age = (now - parse_timestamp(last["updated_at"])).total_seconds() if last else None
    holes: list[dict[str, Any]] = []
    missing = 0
    for bar in bars:
        first, end = map(parse_timestamp, (bar["first_minute"], bar["last_minute"]))
        count = int((end - first).total_seconds() // 60) + 1 - bar["minute_count"]
        if count > 0:
            holes.append({"from": first.isoformat(), "to": end.isoformat(), "minutes": count})
            missing += count
    cross_date_breaks = 0
    for previous, current in pairwise(bars):
        left, right = map(parse_timestamp, (previous["last_minute"], current["first_minute"]))
        count = int((right - left).total_seconds() // 60) - 1
        if count <= 0:
            continue
        if left.astimezone(MOSCOW).date() != right.astimezone(MOSCOW).date():
            cross_date_breaks += 1
        else:
            missing += count
            holes.append({"after": left.isoformat(), "before": right.isoformat(), "minutes": count})
    return {
        "data_age_seconds": age,
        "ingest_age_seconds": ingest_age,
        "is_fresh": (
            age is not None
            and ingest_age is not None
            and 0 <= age <= freshness_seconds + 60
            and 0 <= ingest_age <= freshness_seconds
        ),
        "observed_minutes": sum(bar["minute_count"] for bar in bars),
        "minutes_with_volume": sum(bar["minutes_with_volume"] for bar in bars),
        "unobserved_minutes_within_date": missing,
        "gap_examples": holes[:10],
        "cross_date_breaks": cross_date_breaks,
        "coverage_basis": (
            "Observed minute timestamps only. Same-date gaps can include venue breaks, "
            "no trades or data loss. No trading calendar or expected trade timestamps were applied."
        ),
    }


def snapshot(bars: list[Bar], timeframe: Timeframe) -> dict[str, Any]:
    if not bars:
        return dict.fromkeys(
            ("close", "rsi14", "ema20", "ema50", "ema200", "atr14", "support_20", "resistance_20")
        )
    result = technical_analysis(bars, timeframe)
    result["ema200"] = ema([float(bar["close"]) for bar in bars], 200)
    if len(bars) < 20:
        result.update(support_20=None, resistance_20=None)
    result["methodology"] = (
        "Wilder RSI14 and ATR14, EMA20/50/200, and the low/high of 20 elapsed candle buckets. "
        "Calculated from observed data; see coverage for missing minutes and session breaks."
    )
    return result


def changes(minutes: list[Bar], days: list[Bar]) -> dict[str, Any]:
    if not minutes:
        return dict.fromkeys(("15m", "1h", "4h", "trading_day"))
    latest = minutes[-1]
    end = parse_timestamp(latest["timestamp"])
    by_time = {parse_timestamp(bar["timestamp"]): bar for bar in minutes}
    current_date = end.astimezone(MOSCOW).date()
    previous_days = [
        bar
        for bar in days
        if parse_timestamp(bar["timestamp"]).astimezone(MOSCOW).date() < current_date
    ]
    anchors = {
        interval: by_time.get(end - timedelta(seconds=SECONDS[interval]))
        for interval in ("15m", "1h", "4h")
    }
    anchors["trading_day"] = previous_days[-1] if previous_days else None
    output: dict[str, Any] = {}
    for period, anchor in anchors.items():
        if anchor is None or float(anchor["close"]) <= 0:
            output[period] = None
        else:
            change = float(latest["close"]) - float(anchor["close"])
            output[period] = {
                "absolute": change,
                "pct": 100 * change / float(anchor["close"]),
                "reference_timestamp": anchor["last_minute"],
            }
    return output


def full_bucket(bar: Bar, timeframe: Timeframe) -> bool:
    return (
        bar["minute_count"] == SECONDS[timeframe] // 60
        and bar["first_minute"] == bar["timestamp"]
        and bar["contract_count"] <= 1
    )


def consecutive(previous: Bar, current: Bar, timeframe: Timeframe) -> bool:
    return (
        parse_timestamp(current["timestamp"]) - parse_timestamp(previous["timestamp"])
        == timedelta(seconds=SECONDS[timeframe])
        and parse_timestamp(current["timestamp"]).astimezone(MOSCOW).date()
        == parse_timestamp(previous["timestamp"]).astimezone(MOSCOW).date()
        and current["contract"] == previous["contract"]
    )


def correlation(left: list[Bar], right: list[Bar], timeframe: Timeframe) -> dict[str, Any]:
    indexed = [{bar["timestamp"]: bar for bar in side} for side in (left, right)]
    shared = sorted(indexed[0].keys() & indexed[1].keys())
    returns: list[tuple[float, float]] = []
    first = last = None
    for before, after in pairwise(shared):
        pair = []
        for series in indexed:
            previous, current = series[before], series[after]
            if (
                not full_bucket(previous, timeframe)
                or not full_bucket(current, timeframe)
                or not consecutive(previous, current, timeframe)
                or float(previous["close"]) <= 0
                or float(current["close"]) <= 0
            ):
                break
            pair.append(float(current["close"]) / float(previous["close"]) - 1)
        if len(pair) == 2:
            returns.append((pair[0], pair[1]))
            first = first or after
            last = after
    value = None
    if len(returns) >= 3:
        x, y = zip(*returns, strict=True)
        mean_x, mean_y = sum(x) / len(x), sum(y) / len(y)
        dx = [v - mean_x for v in x]
        dy = [v - mean_y for v in y]
        denominator = sqrt(sum(v * v for v in dx) * sum(v * v for v in dy))
        if denominator:
            value = max(
                -1.0, min(1.0, sum(a * b for a, b in zip(dx, dy, strict=True)) / denominator)
            )
    return {
        "pearson": value,
        "paired_returns": len(returns),
        "shared_candles": len(shared),
        "excluded_return_intervals": max(0, len(shared) - 1 - len(returns)),
        "first_return_timestamp": first,
        "last_return_timestamp": last,
        "methodology": "Pearson on simple close returns of adjacent, fully populated buckets "
        "shared by both symbols. Cross-date returns and known contract changes are excluded.",
    }


def rebound_research(
    bars: list[Bar],
    timeframe: Timeframe,
    drop_atr: float,
    max_rsi: float,
    min_volume_ratio: float,
    horizon: int,
    rebound_atr: float,
) -> dict[str, Any]:
    cohorts: dict[str, list[bool]] = defaultdict(list)
    excluded_volume = eligible = 0
    previous_event = -horizon - 1
    observed: list[Bar] = []
    for i, current in enumerate(bars):
        if not full_bucket(current, timeframe):
            continue
        if observed and current["contract"] != observed[-1]["contract"]:
            observed.clear()
        history = observed[-120:]
        observed.append(current)
        if (
            len(history) < 20
            or not consecutive(history[-1], current, timeframe)
            or i + horizon >= len(bars)
            or i <= previous_event + horizon
        ):
            continue
        atr = wilder_atr(history)
        close = float(current["close"])
        rsi = wilder_rsi([float(bar["close"]) for bar in history] + [close])
        if not atr or rsi is None or rsi > max_rsi:
            continue
        if float(history[-1]["close"]) - close < drop_atr * atr:
            continue
        future = bars[i + 1 : i + horizon + 1]
        if not all(
            full_bucket(end, timeframe) and consecutive(begin, end, timeframe)
            for begin, end in zip([current, *future[:-1]], future, strict=True)
        ):
            continue
        previous_event = i
        eligible += 1
        volumes = [bar["volume"] for bar in history[-20:]]
        if current["volume"] is None or any(volume is None for volume in volumes):
            excluded_volume += 1
            continue
        volume_mean = sum(volumes) / len(volumes)
        if volume_mean <= 0:
            excluded_volume += 1
            continue
        label = (
            "elevated" if current["volume"] / volume_mean >= min_volume_ratio else "below_threshold"
        )
        cohorts[label].append(
            any(float(bar["high"]) >= close + rebound_atr * atr for bar in future)
        )
    return {
        "eligible_before_volume_filter": eligible,
        "excluded_without_volume": excluded_volume,
        "cohorts": {
            name: {
                "events": len(observations),
                "rebounds": sum(observations),
                "probability": sum(observations) / len(observations) if observations else None,
            }
            for name in ("elevated", "below_threshold")
            for observations in (cohorts[name],)
        },
        "methodology": "Signal close drops by the requested multiple of pre-event Wilder ATR14, "
        "and signal RSI14 is below or equal to the threshold. Compare signal volume with "
        "the preceding 20 candles. A rebound occurs when a subsequent high reaches the "
        "signal close plus the requested ATR multiple within the horizon. Uses non-overlapping "
        "events with contiguous signal and outcome candles. Indicator history uses prior full "
        "buckets of the same contract; the observed fraction is descriptive.",
    }
