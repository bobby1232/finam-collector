"""Render one self-contained Premium V4 layout to PNG or PDF."""

from __future__ import annotations

import asyncio
import base64
from datetime import datetime
from functools import lru_cache
from pathlib import Path
from zoneinfo import ZoneInfo

from jinja2 import Environment, FileSystemLoader, select_autoescape
from markupsafe import Markup
from playwright.async_api import async_playwright

from .charts import candle_chart, hms_charts, moment, numeric, volume_chart

DIRECTORY = Path(__file__).parent
ENV = Environment(
    loader=FileSystemLoader(DIRECTORY / "templates"),
    autoescape=select_autoescape(("html", "xml", "svg")),
    trim_blocks=True,
    lstrip_blocks=True,
)

STATUS_LABELS = {
    "WAIT": ("WAIT", "amber"),
    "LONG": ("LONG", "long"),
    "SHORT": ("SHORT", "short"),
    "LONG ZONE NEAR": ("WAIT · Зона LONG рядом", "amber"),
    "SHORT ZONE NEAR": ("WAIT · Зона SHORT рядом", "amber"),
    "ENTRY CONFIRMED": ("Вход подтверждён", None),
    "SCENARIO INVALIDATED": ("Сценарий отменён", "amber"),
    "NO TRADE": ("NO TRADE", "muted"),
    "DATA UNAVAILABLE": ("Нет свежих данных", "muted"),
}


def number(value, digits: int = 2, signed: bool = False) -> str:
    parsed = numeric(value)
    if parsed is None:
        return str(value) if isinstance(value, str) and value else "—"
    if abs(parsed) < 0.5 * 10**-digits:
        parsed = 0.0
    prefix = "+" if signed and parsed > 0 else ""
    whole, _, frac = f"{abs(parsed):,.{digits}f}".partition(".")
    if parsed < 0:
        prefix = "−"
    tail = frac.rstrip("0")
    return prefix + whole.replace(",", "\u202f") + ("," + tail if tail else "")


def time_in(value: datetime | None, zone: ZoneInfo, format: str = "%H:%M") -> str:
    timestamp = moment(value)
    return timestamp.astimezone(zone).strftime(format) if timestamp else "—"


def color(value) -> str:
    parsed = numeric(value)
    if parsed is None or parsed == 0:
        return ""
    return "positive" if parsed > 0 else "negative"


def percent(value) -> str:
    return number(value, 2, True) + "%" if numeric(value) is not None else "—"


ENV.filters.update(amount=number, local_time=time_in, change_color=color, percent=percent)


@lru_cache(maxsize=1)
def css() -> Markup:
    font_data = (DIRECTORY / "assets/fonts/InterVariable.woff2").read_bytes()
    font = base64.b64encode(font_data).decode("ascii")
    stylesheet = (DIRECTORY / "styles/premium_dark.css").read_text(encoding="utf-8")
    return Markup(stylesheet.replace("__INTER_FONT__", font))  # noqa: S704


def build_html(
    report, *, width: int = 1080, timezone: str = "Europe/Moscow", show_commission: bool = True
) -> str:
    if not isinstance(width, int) or not 640 <= width <= 1440:
        raise ValueError("Ширина отчёта должна быть от 640 до 1440 px")
    zone = ZoneInfo(timezone)
    side = report.side.lower() if report.side in {"LONG", "SHORT"} else "muted"
    label, tone = STATUS_LABELS.get(report.status, STATUS_LABELS["DATA UNAVAILABLE"])
    zone_label = "МСК" if timezone == "Europe/Moscow" else timezone
    return ENV.get_template("premium_analysis.html").render(
        report=report,
        css=css(),
        width=width,
        zone=zone,
        zone_label=zone_label,
        label=label,
        tone=tone or side,
        chart=candle_chart(report, zone),
        volume=volume_chart(report.volume, zone),
        hms_charts=hms_charts(report.historical_similarity),
        show_commission=show_commission,
    )


_RENDER_SLOTS = asyncio.Semaphore(2)


async def _render(
    report,
    *,
    width: int,
    timezone: str,
    show_commission: bool,
    pdf: bool,
) -> bytes:
    html = build_html(report, width=width, timezone=timezone, show_commission=show_commission)
    async with _RENDER_SLOTS, async_playwright() as playwright:
        browser = await playwright.chromium.launch()
        try:
            page = await browser.new_page(
                viewport={"width": width, "height": 1920},
                device_scale_factor=1,
                offline=True,
                service_workers="block",
            )
            await page.set_content(html, wait_until="load")
            await page.evaluate("document.fonts.ready")
            await page.emulate_media(media="screen")
            surface = page.locator("main")
            if not pdf:
                return await surface.screenshot(type="png", animations="disabled")
            # PDF uses the exact same content and viewport, exported as one vertical page.
            geometry = await surface.bounding_box()
            if geometry is None:
                raise RuntimeError("Отчёт не появился в браузере.")
            return await page.pdf(
                width=f"{width}px",
                height=f"{int(geometry['height']) + 4}px",
                print_background=True,
                display_header_footer=False,
                margin={"top": "0", "right": "0", "bottom": "0", "left": "0"},
            )
        finally:
            await browser.close()


async def render_png(
    report, *, width: int = 1080, timezone: str = "Europe/Moscow", show_commission: bool = True
) -> bytes:
    return await _render(
        report, width=width, timezone=timezone, show_commission=show_commission, pdf=False
    )


async def render_pdf(
    report, *, width: int = 1080, timezone: str = "Europe/Moscow", show_commission: bool = True
) -> bytes:
    return await _render(
        report, width=width, timezone=timezone, show_commission=show_commission, pdf=True
    )
