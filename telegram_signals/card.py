"""PNG report with observed candles and a transparent rule breakdown."""

from datetime import timedelta
from io import BytesIO
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

from finam_mcp.analytics import INTERVAL_SECONDS, parse_timestamp
from finam_mcp.market import MOSCOW, Bar

from .rules import ConditionResult, Rule

BG = "#10151e"
PANEL = "#171f2b"
TEXT = "#f0f4fb"
MUTED = "#a9bbcc"
GRID = "#2c3949"
GREEN = "#65dfad"
RED = "#ff898c"
AMBER = "#ffca84"

FONT_PATHS = (
    Path("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"),
    Path("/System/Library/Fonts/Supplemental/Arial.ttf"),
)


def number(value: float | None) -> str:
    if value is None:
        return "—"
    return f"{value:,.4f}".rstrip("0").rstrip(".").replace(",", " ").replace(".", ",")


def render(
    rule: Rule,
    bars: list[Bar],
    values: dict[str, float | None],
    checks: tuple[ConditionResult, ...],
    *,
    preview: bool = False,
) -> bytes:
    font_path = next((path for path in FONT_PATHS if path.exists()), None)
    if font_path is None:
        raise RuntimeError("Cyrillic font unavailable")
    heading = ImageFont.truetype(str(font_path), 52)
    label = ImageFont.truetype(str(font_path), 29)
    small = ImageFont.truetype(str(font_path), 22)
    image = Image.new("RGB", (1100, 780 + 48 * len(checks)), BG)
    draw = ImageDraw.Draw(image)
    latest = bars[-1]
    end = parse_timestamp(latest["timestamp"]) + timedelta(seconds=INTERVAL_SECONDS[rule.interval])
    clock = end.astimezone(MOSCOW).strftime("%d.%m.%Y %H:%M МСК")
    draw.text(
        (40, 35),
        "Предпросмотр правила" if preview else "Сигнал на покупку",
        font=heading,
        fill=TEXT,
    )
    draw.text(
        (43, 107),
        f"{rule.symbol}   ·   {rule.interval}   ·   Закрытие {clock}",
        font=small,
        fill=MUTED,
    )
    draw.text(
        (43, 145),
        f"{rule.name}   ·   Цена закрытия {number(values['close'])}",
        font=label,
        fill=GREEN,
    )

    chart = bars[-54:]
    low = min(bar["low"] for bar in chart)
    high = max(bar["high"] for bar in chart)
    pad = (high - low) * 0.05 or max(abs(high) * 0.0001, 0.01)
    low, high = low - pad, high + pad
    draw.rounded_rectangle((40, 200, 1060, 524), 16, fill=PANEL)
    for i in range(5):
        y = 222 + i * 66
        draw.line((65, y, 906, y), fill=GRID, width=1)
        draw.text(
            (921, y), number(high - (high - low) * i / 4), anchor="lm", fill=MUTED, font=small
        )
    step = 830 / len(chart)

    def price_y(price: float) -> int:
        return round(222 + (high - price) / (high - low) * 264)

    for i, bar in enumerate(chart):
        x = round(65 + (i + 0.5) * step)
        half = max(2, min(8, round(step / 3)))
        color = GREEN if bar["close"] >= bar["open"] else RED
        draw.line((x, price_y(bar["high"]), x, price_y(bar["low"])), fill=color, width=2)
        top, bottom = sorted((price_y(bar["open"]), price_y(bar["close"])))
        draw.rectangle((x - half, top, x + half, max(top + 1, bottom)), fill=color)

    sources = {
        "finam": "Finam",
        "moex": "MOEX ISS",
        "mixed": "Finam + MOEX ISS",
        "fixture": "Тестовые данные",
    }
    source = sources.get(latest.get("source"), "Источник не указан")
    draw.text((65, 496), f"{source}   ·   Наблюдаемые свечи", font=small, fill=MUTED)
    for i, key in enumerate(("ema20", "ema50", "ema200", "rsi14", "atr14", "volume", "vwap")):
        x = 43 + i % 4 * 255
        y = 550 + i // 4 * 40
        draw.text((x, y), f"{key.upper()}  {number(values[key])}", font=small, fill=TEXT)

    draw.text((43, 650), "Условия правила", font=label, fill=TEXT)
    for i, item in enumerate(checks):
        y = 698 + i * 48
        if item.passed is None:
            result = "Нет данных"
            color = AMBER
        else:
            result = "Да" if item.passed else "Нет"
            color = GREEN if item.passed else RED
        detail = f"{item.condition.expression}   ·   {number(item.left)} и {number(item.right)}"
        draw.text((43, y), detail, font=small, fill=TEXT)
        draw.text((1055, y), result, anchor="rt", font=small, fill=color)
    footer = "Последняя закрытая свеча   ·   Все условия обязательны"
    draw.text((43, image.height - 42), footer, font=small, fill=MUTED)
    output = BytesIO()
    image.save(output, "PNG", optimize=True)
    return output.getvalue()
