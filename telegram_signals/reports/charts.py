"""SVG geometry calculated from the report's OHLC, timestamps and quoted levels."""

from __future__ import annotations

import math
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from finam_mcp.analytics import INTERVAL_SECONDS, parse_timestamp

WIDTH = 980
HEIGHT = 220
LEFT, RIGHT = 12, 861
TOP, BOTTOM = 12, 181


def numeric(value):
    """Treat missing and non-finite observations as gaps."""
    if value is None:
        return None
    try:
        converted = float(value)
    except (ValueError, TypeError):
        return None
    return converted if math.isfinite(converted) else None


def moment(value) -> datetime | None:
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(value, tz=ZoneInfo("UTC"))
    if value is None:
        return None
    return parse_timestamp(value)


def candle_chart(report, zone: ZoneInfo) -> dict | None:
    raw = [
        bar
        for bar in report.candles
        if numeric(bar.low) is not None
        and numeric(bar.high) is not None
        and numeric(bar.open) is not None
        and numeric(bar.close) is not None
        and moment(bar.timestamp) is not None
    ]
    bars = sorted(raw, key=lambda bar: moment(bar.timestamp))
    if not bars:
        return None

    last = next((bar for bar in reversed(bars) if bar.complete), None)
    price, quote_at = numeric(report.price), moment(report.quote_at)
    side = report.side if report.side in {"LONG", "SHORT"} else None
    scenario = report.long if side == "LONG" else report.short if side == "SHORT" else None
    candle_low = min(bars, key=lambda bar: float(bar.low))
    candle_high = max(bars, key=lambda bar: float(bar.high))
    values = [float(candle_low.low), float(candle_high.high)]
    if price is not None:
        values.append(price)
    levels = nearest_levels(report.levels, price if price is not None else float(bars[-1].close))
    values.extend(value for _, value in levels)
    if scenario:
        values.extend((float(scenario.low), float(scenario.high)))
    low, high = min(values), max(values)
    delta = (high - low) * 0.08 or max(abs(high) * 0.00005, 0.001)
    low, high = low - delta, high + delta

    def position(price):
        return round(TOP + (high - float(price)) / (high - low) * (BOTTOM - TOP), 2)

    gap = (RIGHT - LEFT - 20) / (len(bars) + 1)
    start = LEFT + gap
    body_width = min(23, gap * 0.51)
    x_by_time = {
        moment(bar.timestamp): round(start + index * gap, 2) for index, bar in enumerate(bars)
    }
    laid_out = []
    for bar in bars:
        x = x_by_time[moment(bar.timestamp)]
        body_top, body_bottom = sorted((position(bar.open), position(bar.close)))
        laid_out.append(
            {
                "x": x,
                "left": round(x - body_width / 2, 2),
                "width": round(body_width, 2),
                "high": position(bar.high),
                "low": position(bar.low),
                "body_top": body_top,
                "body_height": max(1.6, round(body_bottom - body_top, 2)),
                "color": "up" if float(bar.close) >= float(bar.open) else "down",
                "partial": not bar.complete,
            }
        )

    quote = None
    if price is not None:
        quote_x = RIGHT
        line = None
        seconds = INTERVAL_SECONDS.get(getattr(report, "chart_timeframe", "5m"), 300)
        if last and quote_at and quote_at > moment(last.timestamp) + timedelta(seconds=seconds):
            # The dotted segment connects two observed points. It ends inside the plotted domain.
            source_x = x_by_time[moment(last.timestamp)]
            if quote_at >= moment(bars[-1].timestamp):
                quote_x = min(RIGHT, x_by_time[moment(bars[-1].timestamp)] + gap * 0.65)
            else:
                quote_x = min(RIGHT, source_x + gap * 0.70)
            line = {"x": source_x, "y": position(last.close)}
        quote = {"value": price, "x": quote_x, "y": position(price), "line": line}

    tick_marks = [
        {"y": position(high - (high - low) * i / 4), "value": high - (high - low) * i / 4}
        for i in range(5)
    ]
    if quote:
        for tick in tick_marks:
            tick["hide_label"] = abs(quote["y"] - tick["y"]) < 23
    label_indices = sorted({round(i * (len(bars) - 1) / 4) for i in range(5)})
    time_labels = [
        {
            "x": x_by_time[moment(bars[i].timestamp)],
            "text": moment(bars[i].timestamp).astimezone(zone).strftime("%H:%M"),
        }
        for i in label_indices
    ]
    range_middle = (TOP + BOTTOM) / 2
    extrema = []
    for bar, price in ((candle_high, candle_high.high), (candle_low, candle_low.low)):
        y = position(price)
        extrema.append(
            {
                "x": x_by_time[moment(bar.timestamp)],
                "y": y,
                "label_y": y + 15 if y < range_middle else y - 10,
                "value": float(price),
            }
        )
    # Identical extremes on a flat series receive just one annotation.
    if extrema[0]["value"] == extrema[1]["value"]:
        extrema.pop()

    band = None
    if scenario:
        upper = position(scenario.high)
        lower = position(scenario.low)
        band = {
            "y": round(upper - max(0, 3 - (lower - upper)) / 2, 2),
            "height": max(3, round(lower - upper, 2)),
            "color": side.lower(),
        }
    return {
        "width": WIDTH,
        "height": HEIGHT,
        "left": LEFT,
        "right": RIGHT,
        "top": TOP,
        "bottom": BOTTOM,
        "bars": laid_out,
        "ticks": tick_marks,
        "times": time_labels,
        "quote": quote,
        "band": band,
        "extrema": extrema,
        "levels": [{"name": name, "y": position(value)} for name, value in levels],
    }


def nearest_levels(levels, price: float) -> list:
    observed = [(name, float(value)) for name, value in levels if numeric(value) is not None]
    below = max(
        (
            (name, value)
            for name, value in observed
            if value < price and "поддерж" in name.casefold()
        ),
        key=lambda item: item[1],
        default=None,
    )
    above = min(
        (
            (name, value)
            for name, value in observed
            if value > price and "сопротив" in name.casefold()
        ),
        key=lambda item: item[1],
        default=None,
    )
    return [level for level in (below, above) if level is not None]


def volume_chart(bars, zone: ZoneInfo) -> list:
    closed = [bar for bar in bars if bar.complete]
    volumes = [numeric(bar.volume) for bar in closed]
    largest = max((value for value in volumes if value is not None and value >= 0), default=0.0)
    return [
        {
            "time": moment(bar.timestamp).astimezone(zone).strftime("%H:%M"),
            "value": value,
            "percentage": round(100 * value / largest, 3)
            if value is not None and value >= 0 and largest
            else 0,
            "color": "up" if float(bar.close) >= float(bar.open) else "down",
        }
        for bar, value in zip(closed, volumes, strict=True)
        if moment(bar.timestamp) is not None
    ]


def hms_charts(payload):
    if not payload or not payload.get("levels"):
        return None
    level = payload["levels"][0]
    trajectory = level["trajectory"]
    envelope = None
    if trajectory:
        ceiling = max(0, *(row["p90"] for row in trajectory))
        floor = min(0, *(row["p10"] for row in trajectory))
        span = ceiling - floor or 1

        def coordinate(row, index, key):
            x = 56 + 542 * index / max(1, len(trajectory) - 1)
            y = 18 + 122 * (ceiling - row[key]) / span
            return round(x, 2), round(y, 2)

        middle = [coordinate(row, i, "median") for i, row in enumerate(trajectory)]
        band = [coordinate(row, i, "p90") for i, row in enumerate(trajectory)]
        band += [coordinate(trajectory[i], i, "p10") for i in reversed(range(len(trajectory)))]
        envelope = {
            "median": " ".join(f"{x},{y}" for x, y in middle),
            "band": " ".join(f"{x},{y}" for x, y in band),
            "zero_y": 18 + 122 * ceiling / span,
            "ceiling": ceiling,
            "floor": floor,
            "labels": [(middle[i][0], row["horizon"]) for i, row in enumerate(trajectory)],
        }

    def bars(rows):
        if not rows:
            return []
        maximum = max(row["count"] for row in rows) or 1
        width = 540 / len(rows)
        return [
            {
                "x": 56 + i * width,
                "width": width - 3,
                "height": 82 * row["count"] / maximum,
                "label": f"{row['min']:.0f}–{row['max']:.0f}",
                "count": row["count"],
            }
            for i, row in enumerate(rows)
        ]

    horizon = next(
        (
            h
            for h in ("300m", "180m", "60m", "15m")
            if h in level["horizons"] and level["horizons"][h]["independent_episodes"]
        ),
        None,
    )
    sample = level["horizons"].get(horizon, {})
    barrier_bars = [
        {"level": key, "up": data["up"]["frequency"], "down": data["down"]["frequency"]}
        for key, data in sample.get("barriers", {}).items()
        if data["up"]["frequency"] is not None and data["down"]["frequency"] is not None
    ]
    return {
        "trajectory": envelope,
        "horizon": horizon,
        "barriers": barrier_bars,
        "returns": bars(sample.get("change_histogram")),
        "scores": bars(level.get("similarity_histogram")),
    }
