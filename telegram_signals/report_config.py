"""Runtime options for the Premium V4 report."""

import math
import os
from dataclasses import dataclass
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


def flag(name: str, default: bool = True) -> bool:
    value = os.getenv(name)
    if value is None:
        return default
    if value.lower() not in {"true", "false", "1", "0"}:
        raise ValueError(f"{name}: ожидается true или false")
    return value.lower() in {"true", "1"}


def bounded(name: str, default: str, convert, low, high):
    try:
        value = convert(os.getenv(name, default))
        if not math.isfinite(value) or not low <= value <= high:
            raise ValueError
        return value
    except ValueError:
        raise ValueError(f"{name}: значение должно быть от {low} до {high}") from None


def historical_lookback_days(name: str = "HISTORICAL_LOOKBACK_DAYS") -> int:
    """Single lookback window for HSV/HMS replay, APIs and the Premium report."""
    return int(bounded(name, "365", int, 30, 3650))


@dataclass(frozen=True)
class ReportConfig:
    width: int = 1080
    timeframe: str = "5m"
    candle_count: int = 20
    volume_count: int = 8
    timezone: str = "Europe/Moscow"
    compare_previous: bool = True
    show_commission: bool = True
    pdf_enabled: bool = True
    format: str = "png"
    png_as_document: bool = False
    chart_url: str | None = None
    fee_rate: float = 0.001
    quantity: int = 1
    slippage: float = 0
    rub_per_point: float | None = None
    hms_enabled: bool = False

    @classmethod
    def from_env(cls):
        if os.getenv("REPORT_TEMPLATE", "premium_v4") != "premium_v4":
            raise ValueError("REPORT_TEMPLATE: поддерживается premium_v4")
        if os.getenv("REPORT_THEME", "dark") != "dark":
            raise ValueError("REPORT_THEME: поддерживается dark")
        timeframe = os.getenv("REPORT_CHART_TIMEFRAME", "5m")
        if timeframe not in {"1m", "5m", "15m", "1h"}:
            raise ValueError("REPORT_CHART_TIMEFRAME: ожидается 1m, 5m, 15m или 1h")
        timezone = os.getenv("REPORT_TIMEZONE", "Europe/Moscow")
        try:
            ZoneInfo(timezone)
        except (ValueError, ZoneInfoNotFoundError):
            raise ValueError("REPORT_TIMEZONE: укажи действующую зону IANA") from None
        format = os.getenv("REPORT_FORMAT", "png")
        pdf_enabled = flag("REPORT_PDF_ENABLED")
        if format not in {"png", "pdf"} or (format == "pdf" and not pdf_enabled):
            raise ValueError("REPORT_FORMAT: ожидается png или доступный pdf")
        href = os.getenv("REPORT_CHART_URL")
        if href:
            url = urlsplit(href)
            if (
                url.scheme not in {"http", "https"}
                or not url.hostname
                or url.username is not None
                or url.password is not None
                or url.query
                or url.fragment
            ):
                raise ValueError("REPORT_CHART_URL: ожидается HTTP(S) URL без учётных данных")
        point = None
        if os.getenv("REPORT_RUB_PER_POINT") is not None:
            point = bounded("REPORT_RUB_PER_POINT", "1", float, 0.000001, 1_000_000)
        return cls(
            width=bounded("REPORT_WIDTH", "1080", int, 960, 1440),
            timeframe=timeframe,
            candle_count=bounded("REPORT_CHART_CANDLES", "20", int, 15, 25),
            volume_count=bounded("REPORT_VOLUME_CANDLES", "8", int, 6, 8),
            timezone=timezone,
            compare_previous=flag("REPORT_COMPARE_PREVIOUS"),
            show_commission=flag("REPORT_SHOW_COMMISSION"),
            pdf_enabled=pdf_enabled,
            format=format,
            png_as_document=flag("REPORT_PNG_AS_DOCUMENT", False),
            chart_url=href,
            fee_rate=bounded("BROKER_FEE_RATE", "0.001", float, 0, 0.1),
            quantity=bounded("REPORT_POSITION_SIZE", "1", int, 1, 1_000_000),
            slippage=bounded("REPORT_SLIPPAGE_POINTS", "0", float, 0, 1_000_000),
            rub_per_point=point,
            hms_enabled=flag("REPORT_HMS_ENABLED", False),
        )
