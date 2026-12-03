"""Deterministic, explicitly synthetic market fixtures for Premium V4 presentation."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from functools import lru_cache
from math import sin

from telegram_signals.reports.market import build_report
from telegram_signals.reports.schema import Candle, PremiumSnapshot, PremiumTerms
from telegram_signals.rules import metrics

NOW = datetime(2026, 12, 2, 10, 54, tzinfo=UTC)
SYMBOL = "SiZ6@RTSX"
DURATIONS = {"5m": 5, "15m": 15, "1h": 60}
CASES = (
    "wait-long",
    "confirmed-long",
    "wait-short",
    "confirmed-short",
    "no-trade",
    "stale",
    "volatile",
    "insufficient-history",
)


@lru_cache(maxsize=4)
def minute_tape(direction: int, volatile: bool) -> tuple[Candle, ...]:
    """Build one tape so chart, volume, indicators and previous snapshot agree."""

    start = NOW - timedelta(minutes=60 * 225)
    tape = []
    previous_close = 83_300.0
    for index in range(60 * 225 + 1):
        distance = 60 * 225 - index
        price = 83_475 + direction * (
            -0.07 * distance + 100 * sin(index / 89) + 23 * sin(index / 6.7) - 55 * sin(index / 22)
        )
        spread = 8 + int(abs(5 * sin(index / 2.3)))
        if volatile and distance < 30:
            price += 530 * sin(index / 4.3)
            spread *= 7
        volume = 800 + int(320 * (1 + sin(index / 5)))
        if index % 577 == 0:
            volume = None
        tape.append(
            Candle(
                timestamp=start + timedelta(minutes=index),
                open=previous_close,
                high=max(previous_close, price) + spread,
                low=min(previous_close, price) - spread,
                close=price,
                volume=volume,
                complete=index < 60 * 225,
                coverage_known=True,
            )
        )
        previous_close = price
    return tuple(tape)


def aggregate(tape: tuple[Candle, ...], now: datetime, minutes: int) -> tuple[Candle, ...]:
    width = 60 * minutes
    groups: dict[int, list[Candle]] = {}
    for minute in tape:
        if minute.timestamp > now:
            break
        start = int(minute.timestamp.timestamp()) // width * width
        groups.setdefault(start, []).append(minute)
    return tuple(
        Candle(
            timestamp=datetime.fromtimestamp(start, UTC),
            open=values[0].open,
            high=max(value.high for value in values),
            low=min(value.low for value in values),
            close=values[-1].close,
            volume=(
                sum(value.volume for value in values)
                if all(value.volume is not None for value in values)
                else None
            ),
            complete=(
                len(values) == minutes
                and all(value.complete for value in values)
                and start + width <= now.timestamp()
            ),
            coverage_known=True,
        )
        for start, values in groups.items()
    )


def snapshot(
    now: datetime,
    quote_at: datetime,
    direction: int,
    *,
    volatile: bool = False,
    short_history: bool = False,
) -> PremiumSnapshot:
    tape = minute_tape(direction, volatile)
    if short_history:
        tape = tape[-6:]
    slice_ = tuple(candle for candle in tape if candle.timestamp <= quote_at)
    frames = {name: aggregate(slice_, quote_at, minutes) for name, minutes in DURATIONS.items()}
    indicators = {
        name: metrics(
            [
                dict(
                    open=candle.open,
                    high=candle.high,
                    low=candle.low,
                    close=candle.close,
                    volume=candle.volume,
                )
                for candle in bars
                if candle.complete
            ]
        )
        for name, bars in frames.items()
        if any(candle.complete for candle in bars)
    }
    return PremiumSnapshot(
        symbol=SYMBOL,
        generated_at=now,
        quote_at=slice_[-1].timestamp,
        price=slice_[-1].close,
        frames=frames,
        indicators=indicators,
        tick_size=1,
        rub_per_point=1,
        engine_action="LONG_BIAS" if direction == 1 else "SHORT_BIAS",
        collector_health="degraded",
        symbol_error=False,
        poll_seconds=30,
        instrument_errors=1,
        mcp_ready="Нет",
        quote_source="finam",
        is_demo=True,
    )


def make_report(case: str):
    """Render each requested UI state even where production confirmation remains gated."""

    if case not in CASES:
        raise ValueError(f"Unknown DEMO fixture {case!r}")
    direction = -1 if case in {"wait-short", "confirmed-short"} else 1
    volatile = case == "volatile"
    short_history = case == "insufficient-history"
    quote_at = NOW - timedelta(hours=4) if case == "stale" else NOW
    current = snapshot(NOW, quote_at, direction, volatile=volatile, short_history=short_history)
    previous = (
        snapshot(NOW - timedelta(minutes=16), quote_at - timedelta(minutes=16), direction)
        if case not in {"stale", "insufficient-history", "no-trade"}
        else None
    )
    if case == "no-trade":
        current = replace(current, engine_action="NO_TRADE")
    report = build_report(current, previous, PremiumTerms(1, 0.001, 1))
    # These synthetic snapshots exercise presentation states. They do not alter
    # the production market-confirmation gate or supply production evidence.
    if case in {"confirmed-long", "confirmed-short"}:
        side = "SHORT" if direction == -1 else "LONG"
        return replace(report, status="ENTRY CONFIRMED", side=side)
    return report
