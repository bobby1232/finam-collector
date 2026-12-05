import os
from dataclasses import dataclass
from datetime import date, datetime

FINAM_SECRET = os.getenv("FINAM_SECRET", "").strip()
DATABASE_URL = os.getenv("DATABASE_URL", "").strip()
PORT = int(os.getenv("PORT", "8080"))

TIMEFRAME_SECONDS = {
    "TIME_FRAME_M1": 60,
    "TIME_FRAME_M5": 300,
    "TIME_FRAME_M15": 900,
    "TIME_FRAME_M30": 1800,
    "TIME_FRAME_H1": 3600,
    "TIME_FRAME_H2": 7200,
    "TIME_FRAME_H4": 14400,
    "TIME_FRAME_H8": 28800,
    "TIME_FRAME_D": 86400,
    "TIME_FRAME_W": 604800,
    "TIME_FRAME_MN": 2592000,
    "TIME_FRAME_QR": 7776000,
}

HISTORY_DAYS = {
    "TIME_FRAME_M1": 7,
    "TIME_FRAME_M5": 30,
    "TIME_FRAME_M15": 30,
    "TIME_FRAME_M30": 30,
    "TIME_FRAME_H1": 30,
    "TIME_FRAME_H2": 30,
    "TIME_FRAME_H4": 30,
    "TIME_FRAME_H8": 30,
    "TIME_FRAME_D": 365,
    "TIME_FRAME_W": 365 * 5,
    "TIME_FRAME_MN": 365 * 5,
    "TIME_FRAME_QR": 365 * 5,
}


@dataclass(frozen=True)
class Instrument:
    symbol: str
    timeframe: str

    @property
    def history_days(self) -> int:
        return HISTORY_DAYS[self.timeframe]


def parse_instruments() -> list[Instrument]:
    """
    INSTRUMENTS format:
      GAZP@MISX:TIME_FRAME_M1,SiZ6@RTSX:TIME_FRAME_M1

    Symbol case is preserved intentionally: futures tickers in Finam may be mixed-case.
    Falls back to legacy TICKER/TIMEFRAME variables when INSTRUMENTS is absent.
    """
    raw = os.getenv("INSTRUMENTS", "").strip()

    if not raw:
        ticker = os.getenv("TICKER", "GAZP@MISX").strip()
        timeframe = os.getenv("TIMEFRAME", "TIME_FRAME_M1").strip().upper()
        raw = f"{ticker}:{timeframe}"

    result: list[Instrument] = []
    seen: set[tuple[str, str]] = set()

    for item in raw.split(","):
        item = item.strip()
        if not item:
            continue
        try:
            symbol, timeframe = item.rsplit(":", 1)
        except ValueError as exc:
            raise RuntimeError(
                f"Invalid INSTRUMENTS item: {item!r}. Expected SYMBOL:TIMEFRAME"
            ) from exc

        symbol = symbol.strip()
        timeframe = timeframe.strip().upper()

        if not symbol or "@" not in symbol:
            raise RuntimeError(f"Invalid Finam symbol: {symbol!r}; expected ticker@mic")
        if timeframe not in TIMEFRAME_SECONDS:
            raise RuntimeError(f"Unsupported TIMEFRAME: {timeframe}")

        key = (symbol, timeframe)
        if key not in seen:
            seen.add(key)
            result.append(Instrument(symbol=symbol, timeframe=timeframe))

    if not result:
        raise RuntimeError("INSTRUMENTS is empty")

    return result


INSTRUMENTS = parse_instruments()

# How often the worker starts a Finam synchronization cycle. The loop itself is
# single-flight, so a slow cycle is never overlapped by the next one.
POLL_SECONDS = max(1, int(os.getenv("POLL_SECONDS", "1")))
FINAM_MAX_REQUESTS_PER_SECOND = max(
    0.1,
    float(os.getenv("FINAM_MAX_REQUESTS_PER_SECOND", "3")),
)


def parse_market_symbols(raw: str, setting: str) -> tuple[str, ...]:
    entries = (item.strip() for item in raw.split(","))
    symbols = tuple(dict.fromkeys(filter(None, entries)))
    for symbol in symbols:
        ticker, separator, mic = symbol.partition("@")
        if (
            not separator
            or not ticker
            or not mic
            or mic == "CONT"
            or "@" in mic
            or any(map(str.isspace, symbol))
        ):
            raise RuntimeError(f"Invalid {setting} item: {symbol!r}; expected ticker@mic")
    return symbols


ORDERBOOK_SYMBOLS = parse_market_symbols(os.getenv("ORDERBOOK_SYMBOLS", ""), "ORDERBOOK_SYMBOLS")
ORDERBOOK_POLL_SECONDS = max(1, int(os.getenv("ORDERBOOK_POLL_SECONDS", "10")))
ORDERBOOK_RETENTION_DAYS = max(1, int(os.getenv("ORDERBOOK_RETENTION_DAYS", "365")))

(SI_CURRENT_CONTRACT,) = parse_market_symbols(
    os.getenv("SI_CURRENT_CONTRACT", "SiZ6@RTSX"), "SI_CURRENT_CONTRACT"
)
_si_rollover = os.getenv("SI_ROLLOVER_AT", "").strip()
SI_ROLLOVER_AT = datetime.fromisoformat(_si_rollover) if _si_rollover else None
if SI_ROLLOVER_AT is not None and SI_ROLLOVER_AT.tzinfo is None:
    raise RuntimeError("SI_ROLLOVER_AT must include a UTC offset")
_si_contracts = tuple(
    dict.fromkeys(
        x.symbol for x in INSTRUMENTS if x.symbol.startswith("Si") and x.symbol.endswith("@RTSX")
    )
)
if any(x.symbol == "SI@CONT" for x in INSTRUMENTS):
    _si_contracts = tuple(dict.fromkeys((*_si_contracts, SI_CURRENT_CONTRACT)))
MARKET_DATA_SYMBOLS = parse_market_symbols(
    os.getenv("MARKET_DATA_SYMBOLS", ",".join(_si_contracts)), "MARKET_DATA_SYMBOLS"
)
OPEN_INTEREST_POLL_SECONDS = max(10, int(os.getenv("OPEN_INTEREST_POLL_SECONDS", "30")))


def parse_backfill_overrides(raw: str) -> dict[str, date]:
    """
    BACKFILL_FROM_OVERRIDES format: SYMBOL=YYYY-MM-DD[,SYMBOL=YYYY-MM-DD]

    Per-instrument backfill start dates. Instruments without an entry keep the
    global BACKFILL_FROM, and changing an override resets only that instrument's
    checkpoint.
    """
    result: dict[str, date] = {}
    for item in raw.split(","):
        item = item.strip()
        if not item:
            continue
        symbol, separator, raw_date = item.partition("=")
        symbol = symbol.strip()
        if not separator or not symbol:
            raise RuntimeError(
                f"Invalid BACKFILL_FROM_OVERRIDES item: {item!r}; expected SYMBOL=YYYY-MM-DD"
            )
        try:
            result[symbol] = date.fromisoformat(raw_date.strip())
        except ValueError as exc:
            raise RuntimeError(f"Invalid BACKFILL_FROM_OVERRIDES date: {item!r}") from exc
    return result


BACKFILL_FROM_OVERRIDES = parse_backfill_overrides(os.getenv("BACKFILL_FROM_OVERRIDES", ""))


def backfill_start_for(symbol: str, global_start: date) -> date:
    return BACKFILL_FROM_OVERRIDES.get(symbol, global_start)


# Instruments Finam does not list (404 on /v1/instruments): skip the Finam live sync
# without marking the collector degraded and let MOEX backfill own the whole series.
MOEX_ONLY_SYMBOLS = parse_market_symbols(
    os.getenv("MOEX_ONLY_SYMBOLS", "CNYRUB_TOM@CETS"), "MOEX_ONLY_SYMBOLS"
)
MOEX_POLL_SECONDS = max(60, int(os.getenv("MOEX_POLL_SECONDS", "120")))
