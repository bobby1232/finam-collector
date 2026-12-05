import asyncio
from datetime import UTC, date, datetime, time, timedelta
from typing import Literal

import httpx
from fastapi import APIRouter, HTTPException, Query

from .config import (
    DATABASE_URL, INSTRUMENTS, MARKET_DATA_SYMBOLS, ORDERBOOK_SYMBOLS,
    ORDERBOOK_RETENTION_DAYS,
)
from .db import Database
from .flow_history import coverage
from .moex import MOSCOW, MoexClient

router = APIRouter(prefix="/api/market", tags=["market data"])


def _midnight(day: date) -> datetime:
    return datetime.combine(day, time.min, tzinfo=MOSCOW)


def _calendar_bounds(start: date, end: date) -> None:
    if end < start or (end - start).days > 366:
        raise HTTPException(422, "Use an ordered range of at most 367 calendar days")


@router.get("/contracts")
async def contracts():
    stored = await asyncio.to_thread(Database(DATABASE_URL).market_contracts)
    return {"contracts": sorted(set(stored).union(MARKET_DATA_SYMBOLS, ORDERBOOK_SYMBOLS))}


@router.get("/coverage/si")
async def si_coverage(start: date, end: date):
    _calendar_bounds(start, end)
    today = datetime.now(MOSCOW).date()
    if end >= today:
        raise HTTPException(422, "Coverage is available through the previous Moscow calendar day")
    moex = MoexClient()
    try:
        dates = await moex.si_trading_dates(start, end)
        counts = await asyncio.to_thread(
            Database(DATABASE_URL).daily_candle_coverage,
            "SI@CONT",
            _midnight(start),
            _midnight(end + timedelta(days=1)),
        )
    except (httpx.HTTPError, ValueError, KeyError) as exc:
        raise HTTPException(502, "MOEX trading history is unavailable") from exc
    finally:
        await moex.close()
    return {
        "symbol": "SI@CONT",
        "start": start,
        "end": end,
        "basis": "MOEX RFUD dates with reported trades in the Si candidate contracts",
        "expected_days": len(dates),
        "days_with_candles": len(dates.intersection(counts)),
        "missing_days": sorted(dates.difference(counts)),
        "days": [{"date": day, "candles": counts.get(day, 0)} for day in sorted(dates)],
    }


@router.get("/coverage/si/minutes")
async def si_minute_coverage(day: date):
    return await minute_coverage("SI@CONT", day)


@router.get("/coverage/minutes")
async def instrument_minute_coverage(symbol: str, day: date):
    if not any(x.symbol == symbol and x.timeframe == "TIME_FRAME_M1" for x in INSTRUMENTS):
        raise HTTPException(404, "Minute instrument is not configured")
    return await minute_coverage(symbol, day)


async def minute_coverage(symbol: str, day: date):
    if day >= datetime.now(MOSCOW).date():
        raise HTTPException(422, "Coverage is available through the previous Moscow calendar day")
    moex = MoexClient()
    try:
        # Compare the same clock minutes with published ISS candles. Market
        # halts and minutes without trades do not create false positives.
        reference = await moex.minute_bars(symbol, day)
        local = await asyncio.to_thread(
            Database(DATABASE_URL).candle_timestamps,
            symbol,
            _midnight(day),
            _midnight(day + timedelta(days=1)),
        )
    except (httpx.HTTPError, ValueError, KeyError, RuntimeError) as exc:
        raise HTTPException(502, "MOEX minute reference is unavailable") from exc
    finally:
        await moex.close()
    expected = {datetime.fromisoformat(bar["timestamp"]) for bar in reference}
    return {
        "symbol": symbol,
        "date": day,
        "reference_contract": reference[0].get("contract") if reference else None,
        "moex_minutes": len(expected),
        "stored_minutes": len(local),
        "matching_minutes": len(expected.intersection(local)),
        "missing_minutes": sorted(expected.difference(local)),
    }


@router.get("/open-interest/daily")
async def daily_open_interest(
    start: date,
    end: date,
    symbol: str = Query(pattern=r"^Si[HMUZ][0-9]@RTSX$"),
):
    _calendar_bounds(start, end)
    moex = MoexClient()
    try:
        rows = await moex.futures_daily(symbol.split("@")[0], start, end)
    except (httpx.HTTPError, ValueError, KeyError) as exc:
        raise HTTPException(502, "MOEX daily contract history is unavailable") from exc
    finally:
        await moex.close()
    return {"symbol": symbol, "source": "moex", "rows": rows}


@router.get("/history/{kind}")
async def history(
    kind: Literal["trades", "open-interest", "orderbook"],
    start: datetime,
    end: datetime,
    symbol: str = Query(max_length=32, pattern=r"^[A-Za-z0-9.]+@[A-Za-z0-9]+$"),
    limit: int = Query(200, ge=1, le=500),
    after: datetime | None = None,
    after_trade_id: str | None = Query(None, max_length=128),
):
    if start.tzinfo is None or end.tzinfo is None:
        raise HTTPException(422, "Market history timestamps require a timezone")
    if not timedelta(0) < end - start <= timedelta(days=31):
        raise HTTPException(422, "Use a positive interval up to 31 days")
    if after is not None and (after.tzinfo is None or not start <= after < end):
        raise HTTPException(
            422, "The cursor must have a timezone and be inside the requested interval"
        )
    if bool(after_trade_id) != (kind == "trades" and after is not None):
        raise HTTPException(422, "A trades cursor requires after and after_trade_id together")
    rows = await asyncio.to_thread(
        Database(DATABASE_URL).market_history,
        symbol,
        kind,
        start.astimezone(UTC),
        end.astimezone(UTC),
        limit + 1,
        after,
        after_trade_id,
    )
    next_cursor = None
    if len(rows) > limit:
        last = rows[limit - 1]
        next_cursor = {"after": last["timestamp"]}
        if kind == "trades":
            next_cursor["after_trade_id"] = last["trade_id"]
    return {"symbol": symbol, "rows": rows[:limit], "next": next_cursor}


@router.get("/quality")
async def market_quality(
    symbol: str = Query(max_length=32, pattern=r"^[A-Za-z0-9.]+@[A-Za-z0-9]+$"),
    days: int = Query(90, ge=1, le=366),
):
    end = datetime.now(UTC)
    start = end - timedelta(days=days)
    data = await asyncio.to_thread(coverage, Database(DATABASE_URL), symbol, start, end)
    return {
        "symbol": symbol, "start": start, "end": end,
        "orderbook_retention_days": ORDERBOOK_RETENTION_DAYS,
        "basis": "Observed UTC minutes; absence is not proof of missing exchange trades",
        "series": data,
    }
