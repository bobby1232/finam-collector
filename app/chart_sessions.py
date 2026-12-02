"""MOEX trading-day rules for charts and an explicit fallback for unknown venues."""

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from functools import lru_cache
from zoneinfo import ZoneInfo

MOSCOW = ZoneInfo("Europe/Moscow")
ONE_DAY = timedelta(days=1)
ETS = date(2026, 3, 23)
FUTURES_EARLY = date(2026, 7, 14)
MORNING_REOPEN = date(2025, 1, 27)
RESTRICTED_CURRENCY = date(2024, 6, 13)
EARLY_MAIN = date(2026, 9, 14)

# Official holiday and weekend schedules, including working Saturdays.
# https://www.moex.com/n64121, /n75066, /n96571 and /ru/tradingcalendar.
CLOSED = frozenset(
    map(
        date.fromisoformat,
        """
2024-01-01 2024-01-02 2024-01-07 2024-02-23 2024-03-08 2024-05-01
2024-05-09 2024-06-12 2024-11-04 2024-12-31
2025-01-01 2025-01-02 2025-01-07 2025-02-23 2025-03-08 2025-05-01
2025-05-09 2025-06-12 2025-11-04 2025-12-31
2026-01-01 2026-01-02 2026-01-07 2026-03-08 2026-05-09
""".split(),
    )
)
REGULAR_WEEKENDS = frozenset(
    map(
        date.fromisoformat,
        """
2024-04-27 2024-11-02 2024-12-28 2025-11-01
""".split(),
    )
)
EXTENDED_HOLIDAYS = frozenset(
    map(
        date.fromisoformat,
        """
2026-02-23 2026-05-01 2026-06-12 2026-11-04
""".split(),
    )
)
WEEKEND_CLOSED_2026 = frozenset(
    map(
        date.fromisoformat,
        """
2026-01-03 2026-01-04 2026-01-10 2026-01-11 2026-02-14 2026-02-15
2026-03-07 2026-03-08 2026-03-21 2026-03-22 2026-05-09 2026-05-10
2026-06-20 2026-06-21 2026-08-01 2026-08-02 2026-08-15 2026-08-16
2026-09-12 2026-09-13 2026-10-24 2026-10-25 2026-12-05 2026-12-06
""".split(),
    )
)

MARKETS = {"MISX": "equities", "RTSX": "futures", "CONT": "futures", "CETS": "currency"}


def market_for(symbol: str) -> str | None:
    return MARKETS.get(symbol.rsplit("@", 1)[-1])


def midnight(day: date) -> datetime:
    return datetime.combine(day, time(), tzinfo=MOSCOW)


def regular_day(day: date) -> bool:
    return day in REGULAR_WEEKENDS or (
        day.weekday() < 5 and day not in CLOSED and day not in EXTENDED_HOLIDAYS
    )


def next_regular_day(day: date) -> date:
    day += ONE_DAY
    while not regular_day(day):
        day += ONE_DAY
    return day


@dataclass(frozen=True)
class Session:
    start: int
    end: int
    trading_date: date
    name: str


@lru_cache(maxsize=16384)
def sessions(market: str | None, day: date) -> tuple[Session, ...]:
    if market is None or day in CLOSED:
        return ()
    if not regular_day(day):
        weekend_start = {"equities": date(2025, 3, 1), "futures": date(2025, 8, 16)}
        if market not in weekend_start or day < weekend_start[market] or day in WEEKEND_CLOSED_2026:
            return ()
        # Official equity/futures supplementary sessions join the next regular trading day.
        return (Session(590, 1140, next_regular_day(day), "weekend"),)
    if market == "currency":
        # MOEX n51095, a8163 and n103379. CETS opening-auction prints are genuine bars.
        start = 420 if day < RESTRICTED_CURRENCY else 540 if day >= EARLY_MAIN else 600
        return (Session(start - 10, start, day, "auction"), Session(start, 1140, day, "main"))
    if market == "equities":
        start = 540 if day >= EARLY_MAIN else 590
        main = (Session(start, 1140, day, "main"), Session(1140, 1430, day, "evening"))
        return (Session(410, start, day, "morning"), *main) if day >= MORNING_REOPEN else main
    if day < ETS:
        evening_day = next_regular_day(day)
        main = (
            Session(600, 840, day, "main"),
            Session(845, 1125, day, "main"),
            Session(1140, 1430, evening_day, "evening"),
        )
        if day >= MORNING_REOPEN:
            return (Session(530, 600, day, "morning"), *main)
        if day < RESTRICTED_CURRENCY:
            return (Session(540, 600, day, "morning"), *main)
        return (Session(590, 600, day, "auction"), *main)
    morning = 410 if day >= FUTURES_EARLY else 530
    start = 540 if day >= EARLY_MAIN else 600
    return (
        Session(morning, start, day, "morning"),
        Session(start, 1140, day, "main"),
        Session(1140, 1430, day, "evening"),
    )


def window_rows(market: str | None, first: date, last: date) -> list[dict]:
    """Partition each wall day without discarding observations outside nominal windows."""
    rows = []
    for offset in range((last - first).days + 1):
        day = first + timedelta(days=offset)
        profile = sessions(market, day)
        previous = 0
        for slot in (*profile, Session(1440, 1440, day, "end")):
            if slot.start > previous:
                rows.append(_window(day, Session(previous, slot.start, day, "unknown")))
            if slot.start < 1440:
                rows.append(_window(day, slot))
            previous = slot.end
    return rows


def _window(day: date, session: Session) -> dict:
    start = midnight(day)
    return {
        "wall_date": day.isoformat(),
        "opens": (start + timedelta(minutes=session.start)).isoformat(),
        "closes": (start + timedelta(minutes=session.end)).isoformat(),
        "trading_date": session.trading_date.isoformat(),
        "classified": session.name != "unknown",
    }


def session_status(market: str | None, timestamp: datetime) -> tuple[str, str | None, date | None]:
    local = timestamp.astimezone(MOSCOW)
    day = local.date()
    if market is None or day.year not in (2024, 2025, 2026):
        return "unknown", None, None
    periods = sessions(market, day)
    minute = local.hour * 60 + local.minute
    for period in periods:
        if period.start <= minute < period.end:
            return "open", period.name, period.trading_date
    if periods and periods[0].start <= minute < periods[-1].end:
        return "break", None, day
    return "closed", None, day


def calendar_end(market: str | None, day: date, interval: str, classified: bool) -> datetime:
    if interval == "1D":
        next_boundary = day + ONE_DAY
    elif interval == "1W":
        next_boundary = day + timedelta(days=7)
    else:
        next_boundary = date(day.year + (day.month == 12), day.month % 12 + 1, 1)
    if not classified:
        return midnight(next_boundary)
    last = next_boundary - ONE_DAY
    while last > day and not regular_day(last):
        last -= ONE_DAY
    closing = [period.end for period in sessions(market, last) if period.trading_date == last]
    return midnight(last) + timedelta(minutes=max(closing)) if closing else midnight(next_boundary)
