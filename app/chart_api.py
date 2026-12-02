"""Read-only, session-aware chart history, instrument metadata and streaming."""

import asyncio
import logging
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Annotated, Literal, get_args
from urllib.parse import urlsplit

import psycopg
from fastapi import APIRouter, HTTPException, Query, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse
from pydantic import BaseModel

from .chart_metadata import InstrumentDirectory, Security
from .chart_sessions import MOSCOW, calendar_end, market_for, midnight, session_status
from .config import DATABASE_URL, INSTRUMENTS, MOEX_ONLY_SYMBOLS, MOEX_POLL_SECONDS, POLL_SECONDS
from .db import Database

ChartInterval = Literal["1m", "3m", "5m", "15m", "30m", "45m", "1h", "2h", "4h", "1D", "1W", "1M"]
MINUTES = {
    "1m": 1,
    "3m": 3,
    "5m": 5,
    "15m": 15,
    "30m": 30,
    "45m": 45,
    "1h": 60,
    "2h": 120,
    "4h": 240,
}
INTERVALS = get_args(ChartInterval)
MAX_CURSOR = int(datetime(9999, 1, 1, tzinfo=UTC).timestamp())
Cursor = Annotated[int | None, Query(ge=0, le=MAX_CURSOR)]
Symbol = Annotated[str, Query(min_length=3, max_length=80)]
ASSETS = Path(__file__).parent / "static" / "chart"
log = logging.getLogger(__name__)
router = APIRouter(tags=["chart"])


class Candle(BaseModel):
    time: int
    end_time: int
    open: float
    high: float
    low: float
    close: float
    volume: float | None
    source: str
    minute_count: int
    minutes_with_volume: int
    last_minute: datetime
    updated_at: datetime
    complete: bool
    trading_date: date | None
    contract: str | None
    contract_count: int


class CandlePage(BaseModel):
    bars: list[Candle]
    next_before: int | None
    server_time: int
    session_basis: str


class TradingSession(BaseModel):
    market: str
    timezone: str = "Europe/Moscow"
    basis: str = "nominal_moex_schedule"


class InstrumentDetails(BaseModel):
    symbol: str
    display_name: str
    exchange: str | None
    instrument_type: str | None
    currency: str | None
    tick_size: float | None
    price_precision: int | None
    trading_session: TradingSession | None
    available_timeframes: list[ChartInterval]
    earliest_available_candle: int | None
    latest_available_candle: int | None
    latest_update: int | None
    data_source: str | None
    data_freshness_seconds: int | None
    active_contract: str | None


class Instruments(BaseModel):
    instruments: list[InstrumentDetails]


class MarketStatus(BaseModel):
    symbol: str
    collector_status: Literal["ok", "degraded", "unknown"]
    session_status: Literal["open", "closed", "break", "unknown"]
    session_kind: str | None
    trading_date: date | None
    latest_available_candle: int | None
    latest_update: int | None
    data_source: str | None
    data_freshness_seconds: int | None
    stale_after_seconds: int
    poll_seconds: int
    server_time: int


def _symbols() -> list[str]:
    return [item.symbol for item in INSTRUMENTS if item.timeframe == "TIME_FRAME_M1"]


def _minute_only(symbol: str) -> None:
    if symbol not in _symbols():
        raise HTTPException(404, "Minute instrument is not configured")


def _aligned(cursor: int, interval: ChartInterval) -> bool:
    if interval in MINUTES:
        # Intraday bars are aligned with each session's start, which can vary by day.
        return cursor % 60 == 0
    local = datetime.fromtimestamp(cursor, UTC).astimezone(MOSCOW)
    return (
        local.hour == local.minute == local.second == 0
        and (interval != "1W" or local.weekday() == 0)
        and (interval != "1M" or local.day == 1)
    )


def _timestamp(value: datetime | None) -> int | None:
    return int(value.timestamp()) if value is not None else None


def _poll_seconds(symbol: str) -> int:
    return MOEX_POLL_SECONDS if symbol in MOEX_ONLY_SYMBOLS else POLL_SECONDS


async def _query(method, *args, **kwargs):
    if not DATABASE_URL:
        raise HTTPException(503, "Market data temporarily unavailable")
    try:
        return await asyncio.to_thread(method, Database(DATABASE_URL), *args, **kwargs)
    except psycopg.Error:
        log.warning("Chart database read failed")
        raise HTTPException(503, "Market data temporarily unavailable") from None


async def _history(
    symbol: str,
    interval: ChartInterval,
    limit: int,
    *,
    before: int | None = None,
    since: int | None = None,
    around: int | None = None,
) -> CandlePage:
    now = datetime.now(UTC)
    market = market_for(symbol)
    width = MINUTES.get(interval)
    bounds = {
        name: datetime.fromtimestamp(cutoff, UTC)
        for name, cutoff in (("before", before), ("since", since), ("around", around))
        if cutoff is not None
    }
    rows = await _query(
        Database.chart_history,
        symbol,
        market,
        interval,
        width,
        now,
        limit + 1,
        **bounds,
    )
    bars = []
    for row in rows[-limit:]:
        stamp = row["timestamp"]
        end = (
            min(stamp + timedelta(minutes=width), row["session_end"])
            if width is not None
            else calendar_end(
                market, stamp.astimezone(MOSCOW).date(), interval, row["session_classified"]
            )
        )
        bars.append(
            Candle(
                time=int(stamp.timestamp()),
                end_time=int(end.timestamp()),
                complete=end <= now,
                **row,
            )
        )
    return CandlePage(
        bars=bars,
        next_before=bars[0].time if len(rows) > limit else None,
        server_time=int(now.timestamp()),
        session_basis="nominal_moex_schedule" if market else "calendar_fallback",
    )


@router.get("/chart", include_in_schema=False)
def workspace():
    index = ASSETS / "index.html"
    if not index.is_file():
        raise HTTPException(503, "Chart assets are missing. Build frontend/ first.")
    return FileResponse(index)


@router.get("/chart/assets/{name}", include_in_schema=False)
def asset(name: Literal["chart.js", "chart.css", "LICENSE", "NOTICE", "LICENSE.fancy-canvas"]):
    path = ASSETS / name
    if not path.is_file():
        raise HTTPException(404)
    return FileResponse(path)


@router.get("/api/chart/candles", response_model=CandlePage)
async def chart_candles(
    symbol: Symbol,
    interval: ChartInterval = "15m",
    limit: Annotated[int, Query(ge=1, le=1000)] = 500,
    before: Cursor = None,
    since: Cursor = None,
    around: Cursor = None,
) -> CandlePage:
    """Get chronological observed candles. Cursors are UTC Unix seconds."""
    _minute_only(symbol)
    if sum(value is not None for value in (before, since, around)) > 1:
        raise HTTPException(422, "Use only one of before, since, or around")
    for cursor in (before, since):
        if cursor is not None and not _aligned(cursor, interval):
            raise HTTPException(422, "Cursor must be aligned with the interval")
    return await _history(symbol, interval, limit, before=before, since=since, around=around)


@router.get("/api/chart/candles/latest", response_model=CandlePage)
async def latest_candle(symbol: Symbol, interval: ChartInterval = "15m") -> CandlePage:
    _minute_only(symbol)
    return await _history(symbol, interval, 1)


def _collector_status(request: Request) -> Literal["ok", "degraded", "unknown"]:
    runtime = getattr(request.app.state, "collector_runtime", None)
    if not runtime:
        return "unknown"
    if any(item.get("last_error") for item in runtime["instruments"].values()) or runtime[
        "backfill"
    ].get("status") in {"partial_error", "error"}:
        return "degraded"
    return "ok" if runtime["last_cycle"] or runtime["instruments"] else "unknown"


def _observations(row: dict, now: datetime) -> dict:
    latest = row["latest_ts"]
    return {
        "latest_available_candle": _timestamp(latest),
        "latest_update": _timestamp(row["updated_at"]),
        "data_source": row["source"],
        "data_freshness_seconds": max(0, int((now - latest).total_seconds())) if latest else None,
    }


def _instrument(row: dict, metadata: Security, now: datetime) -> InstrumentDetails:
    symbol = row["symbol"]
    market = market_for(symbol)
    kind = {
        "equities": "equity",
        "futures": "future",
        "currency": "forex",
    }.get(market)
    if symbol.endswith("@CONT"):
        kind = "continuous_future"
    return InstrumentDetails(
        symbol=symbol,
        display_name=metadata.name,
        exchange="MOEX" if market else None,
        instrument_type=kind,
        currency=metadata.currency,
        tick_size=metadata.tick_size,
        price_precision=metadata.precision,
        trading_session=TradingSession(market=market) if market else None,
        available_timeframes=list(INTERVALS),
        earliest_available_candle=_timestamp(row["earliest_ts"]),
        active_contract=row["contract"] if kind == "continuous_future" else None,
        **_observations(row, now),
    )


async def _directory(request: Request, symbols: list[str]) -> Instruments:
    directory = getattr(request.app.state, "chart_instrument_directory", None)
    if directory is None:
        directory = request.app.state.chart_instrument_directory = InstrumentDirectory()
    now = datetime.now(UTC)
    rows, metadata = await asyncio.gather(
        _query(Database.chart_instrument_bounds, symbols),
        directory.lookup(symbols),
    )
    return Instruments(instruments=[_instrument(row, metadata[row["symbol"]], now) for row in rows])


@router.get("/api/chart/instruments", response_model=Instruments)
async def chart_instruments(request: Request) -> Instruments:
    return await _directory(request, _symbols())


@router.get("/api/chart/instruments/{symbol}", response_model=InstrumentDetails)
async def chart_instrument(request: Request, symbol: str) -> InstrumentDetails:
    _minute_only(symbol)
    return (await _directory(request, [symbol])).instruments[0]


@router.get("/api/chart/market-status", response_model=MarketStatus)
async def chart_market_status(request: Request, symbol: Symbol) -> MarketStatus:
    _minute_only(symbol)
    now = datetime.now(UTC)
    rows = await _query(Database.chart_instrument_bounds, [symbol])
    status, kind, trading_date = session_status(market_for(symbol), now)
    poll_seconds = _poll_seconds(symbol)
    return MarketStatus(
        symbol=symbol,
        collector_status=_collector_status(request),
        session_status=status,
        session_kind=kind,
        trading_date=trading_date,
        poll_seconds=poll_seconds,
        stale_after_seconds=max(180, 3 * poll_seconds),
        server_time=int(now.timestamp()),
        **_observations(rows[0], now),
    )


@dataclass
class ActiveStream:
    queues: set[asyncio.Queue] = field(default_factory=set)
    last: dict | None = None
    task: asyncio.Task | None = None


class CandleStreams:
    """Fan out a single bounded poll per instrument and interval to local sockets."""

    limit = 32

    def __init__(self) -> None:
        self.active: dict[tuple[str, ChartInterval], ActiveStream] = {}
        self.sockets = 0
        self.reads = asyncio.Semaphore(4)

    def attach(self, key: tuple[str, ChartInterval], queue: asyncio.Queue) -> None:
        stream = self.active.get(key)
        if stream is None:
            stream = self.active[key] = ActiveStream()
            stream.task = asyncio.create_task(self._run(key, stream))
        stream.queues.add(queue)
        if stream.last:
            queue.put_nowait(stream.last)

    async def detach(self, key: tuple[str, ChartInterval], queue: asyncio.Queue) -> None:
        stream = self.active[key]
        stream.queues.discard(queue)
        if not stream.queues:
            self.active.pop(key)
            if stream.task:
                stream.task.cancel()
                await asyncio.gather(stream.task, return_exceptions=True)

    async def _run(self, key: tuple[str, ChartInterval], stream: ActiveStream) -> None:
        previous: list[dict] | None = None
        last_revision: str | None = None
        sequence = 0
        symbol, interval = key
        observations = 1440 if symbol in MOEX_ONLY_SYMBOLS else 90
        while True:
            try:
                now = datetime.now(UTC)
                closing = previous and any(
                    not bar["complete"] and bar["end_time"] <= now.timestamp() for bar in previous
                )
                async with self.reads:
                    latest, revision = await _query(
                        Database.chart_tail_revision,
                        symbol,
                        observations,
                    )
                    if previous is None or closing or revision != last_revision:
                        since = _recent_period_bound(market_for(symbol), interval, latest)
                        page = await _history(*key, 3, since=since)
                    else:
                        page = None
                if page is not None:
                    current = [bar.model_dump(exclude={"updated_at"}) for bar in page.bars]
                    if current != previous:
                        previous = current
                        sequence += 1
                        stream.last = {
                            "type": "candles",
                            "sequence": sequence,
                            **page.model_dump(mode="json"),
                            "next_before": None,
                        }
                        self._fanout(stream, stream.last)
                    last_revision = revision
            except Exception:
                # The client can reconnect with its REST cursor or poll while unavailable.
                log.warning("Chart stream history unavailable for %s / %s", *key)
                stream.last = None
                previous = None
                self._fanout(
                    stream, {"type": "error", "detail": "Market data temporarily unavailable"}
                )
            await asyncio.sleep(_poll_seconds(key[0]))

    @staticmethod
    def _fanout(stream: ActiveStream, value: dict) -> None:
        for queue in stream.queues:
            if queue.full():
                queue.get_nowait()
            queue.put_nowait(value)


def _recent_period_bound(
    market: str | None,
    interval: ChartInterval,
    latest: datetime | None,
) -> int | None:
    if latest is None or interval in MINUTES:
        return None
    local_day = latest.astimezone(MOSCOW).date()
    # Long periods only need their current and recent buckets during streaming.
    # Initial chart history and reconnect backfill use the cursor-based HTTP API.
    trading_day = session_status(market, latest)[2] or local_day
    if interval == "1D":
        start = trading_day - timedelta(days=7)
    elif interval == "1W":
        start = trading_day - timedelta(days=trading_day.weekday() + 14)
    else:
        start = trading_day.replace(day=1) - timedelta(days=1)
        start = (start.replace(day=1) - timedelta(days=1)).replace(day=1)
    return int(midnight(start).timestamp())


async def _socket_loop(socket: WebSocket, queue: asyncio.Queue) -> None:
    read = asyncio.create_task(socket.receive())
    update = asyncio.create_task(queue.get())
    try:
        while True:
            ready, _ = await asyncio.wait(
                (read, update),
                timeout=10,
                return_when=asyncio.FIRST_COMPLETED,
            )
            if read in ready:
                message = read.result()
                if message["type"] == "websocket.disconnect":
                    return
                if message.get("text") not in {"ping", "pong"}:
                    await socket.close(code=1008)
                    return
                read = asyncio.create_task(socket.receive())
            if update in ready:
                frame = update.result()
                await asyncio.wait_for(socket.send_json(frame), timeout=5)
                if frame["type"] == "error":
                    await socket.close(code=1011)
                    return
                update = asyncio.create_task(queue.get())
            if not ready:
                await asyncio.wait_for(
                    socket.send_json(
                        {
                            "type": "heartbeat",
                            "server_time": int(datetime.now(UTC).timestamp()),
                        }
                    ),
                    timeout=5,
                )
    finally:
        read.cancel()
        update.cancel()
        await asyncio.gather(read, update, return_exceptions=True)


def _accept_origin(socket: WebSocket) -> bool:
    origin = socket.headers.get("origin")
    if origin is None:
        return True
    try:
        parsed = urlsplit(origin)
    except ValueError:
        return False
    return (
        parsed.scheme in {"http", "https"}
        and parsed.netloc == socket.headers.get("host")
        and not (parsed.path or parsed.query or parsed.fragment or parsed.username)
    )


@router.websocket("/ws/market-data")
async def market_data(
    socket: WebSocket,
    symbol: Symbol,
    interval: ChartInterval = "15m",
    since: Cursor = None,
) -> None:
    if (
        symbol not in _symbols()
        or (since is not None and not _aligned(since, interval))
        or not _accept_origin(socket)
    ):
        await socket.close(code=1008)
        return
    streams = getattr(socket.app.state, "chart_streams", None)
    if streams is None:
        streams = socket.app.state.chart_streams = CandleStreams()
    if streams.sockets >= streams.limit:
        await socket.close(code=1013)
        return
    streams.sockets += 1
    key = (symbol, interval)
    queue: asyncio.Queue = asyncio.Queue(maxsize=1)
    attached = False
    try:
        await socket.accept()
        if since is not None:
            async with streams.reads:
                page = await _history(symbol, interval, 500, since=since)
            await asyncio.wait_for(
                socket.send_json(
                    {
                        "type": "candles",
                        "sequence": 0,
                        **page.model_dump(mode="json"),
                    }
                ),
                timeout=5,
            )
        streams.attach(key, queue)
        attached = True
        await _socket_loop(socket, queue)
    except HTTPException:
        with suppress(WebSocketDisconnect, TimeoutError):
            await asyncio.wait_for(
                socket.send_json(
                    {
                        "type": "error",
                        "detail": "Market data temporarily unavailable",
                    }
                ),
                timeout=5,
            )
            await socket.close(code=1011)
    except (WebSocketDisconnect, TimeoutError, asyncio.CancelledError):
        pass
    finally:
        streams.sockets -= 1
        if attached:
            with suppress(asyncio.CancelledError):
                await streams.detach(key, queue)
