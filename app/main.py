import asyncio
import json
import logging
import os
import time
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import UUID, uuid4

from fastapi import FastAPI, Header, HTTPException, Query, Response
from fastapi.responses import FileResponse

from .config import (
    DATABASE_URL,
    FINAM_MAX_REQUESTS_PER_SECOND,
    FINAM_SECRET,
    INSTRUMENTS,
    MARKET_DATA_SYMBOLS,
    MOEX_ONLY_SYMBOLS,
    MOEX_POLL_SECONDS,
    OPEN_INTEREST_POLL_SECONDS,
    ORDERBOOK_POLL_SECONDS,
    ORDERBOOK_RETENTION_DAYS,
    ORDERBOOK_SYMBOLS,
    POLL_SECONDS,
    SI_CURRENT_CONTRACT,
    SI_ROLLOVER_AT,
    backfill_start_for,
)
from .chart_api import router as chart_router
from .db import Database, INTERVALS
from .finam import FinamClient
from .market_data import collect_open_interest, collect_trades
from .flow_history import flow_loop
from .market_api import router as market_router
from .moex import MOSCOW, MoexClient
from .orderbook import collect_orderbooks
from .analysis import build_si_analysis, build_technical_snapshot, build_si_extended_snapshot
from .decision import build_si_entry_decision
from telegram_signals.hsv import HISTORY_SYMBOL

from .hsv_replay import ReplayRepository, replay_error_code, replay_loop
from .hmse_api import router as hmse_router
from .hmse_store import Repository as HMSERepository, worker as hmse_worker

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("finam-collector")

BACKFILL_FROM = os.getenv("BACKFILL_FROM", "2026-06-01").strip()
BACKFILL_ENABLED = os.getenv("BACKFILL_ENABLED", "true").lower() in {"1", "true", "yes", "on"}
BACKFILL_CONCURRENCY = max(1, min(int(os.getenv("BACKFILL_CONCURRENCY", "3")), 5))

HMSE_ENABLED = os.getenv("HMSE_ENABLED", "false").lower() in {"true", "1"}
HMSE_SYMBOLS = tuple(dict.fromkeys(x.strip() for x in os.getenv(
    "HMSE_SYMBOLS", f"SI@CONT,{SI_CURRENT_CONTRACT}").split(",") if x.strip()))
hmse_runtime = {"status": "STARTING" if HMSE_ENABLED else "DISABLED", "error": None}
HSV_REPLAY_ENABLED = os.getenv("HSV_REPLAY_ENABLED", "true").lower() in {"true", "1"}
hsv_runtime = {"status": "STARTING" if HSV_REPLAY_ENABLED else "DISABLED", "reason_code": None}


state = {
    "last_cycle": None,
    "cycle_running": False,
    "cycle_duration_seconds": None,
    "overlap_skips": 0,
    "instruments": {},
    "finam_api": {},
    "orderbook": {
        "enabled": bool(ORDERBOOK_SYMBOLS),
        "poll_seconds": ORDERBOOK_POLL_SECONDS,
        "retention_days": ORDERBOOK_RETENTION_DAYS,
        "instruments": {
            symbol: {"last_snapshot": None, "levels": None, "last_error": None}
            for symbol in ORDERBOOK_SYMBOLS
        },
    },
    "market_data": {
        "enabled": bool(MARKET_DATA_SYMBOLS),
        "connected": False,
        "disconnects": 0,
        "last_disconnect": None,
        "last_stream_error": None,
        "open_interest_poll_seconds": OPEN_INTEREST_POLL_SECONDS,
        "instruments": {
            symbol: {
                "last_trade": None,
                "last_open_interest": None,
                "open_interest_error": None,
                "replay_error": None,
            }
            for symbol in MARKET_DATA_SYMBOLS
        },
    },
    "backfill": {
        "enabled": BACKFILL_ENABLED,
        "from": BACKFILL_FROM,
        "status": "pending" if BACKFILL_ENABLED else "disabled",
        "current": None,
        "days_done": 0,
        "rows_written": 0,
        "last_error": None,
        "instruments": {},
    },
}


FINAM_LIVE_SYMBOLS = {
    "BR@CONT": "BRV6@RTSX",
    "SI@CONT": SI_CURRENT_CONTRACT,
}


def key(symbol: str, timeframe: str) -> str:
    return f"{symbol}|{timeframe}"


async def sync_one(
    db: Database, finam: FinamClient, symbol: str, timeframe: str, history_days: int
):
    if symbol in MOEX_ONLY_SYMBOLS and timeframe == "TIME_FRAME_M1":
        return  # The independent MOEX poller owns this series and its status.

    now = datetime.now(timezone.utc)
    latest = await asyncio.to_thread(db.latest_timestamp, symbol, timeframe)

    max_start = now - timedelta(days=history_days) + timedelta(minutes=5)
    if latest is None:
        start = max_start
    else:
        start = max(latest - timedelta(hours=1), max_start)

    if symbol == "SI@CONT" and SI_ROLLOVER_AT is not None:
        start = max(start, SI_ROLLOVER_AT)
        if start >= now:
            return

    finam_symbol = FINAM_LIVE_SYMBOLS.get(symbol, symbol)
    bars = await finam.bars(finam_symbol, timeframe, start, now)
    if symbol in FINAM_LIVE_SYMBOLS:
        bars = [{**bar, "contract": finam_symbol} for bar in bars]
    written = await asyncio.to_thread(db.upsert_bars, symbol, timeframe, bars, "finam")

    volume_present = sum(1 for b in bars if b.get("volume") is not None)
    volume_positive = 0
    for b in bars:
        v = b.get("volume")
        if isinstance(v, dict):
            v = v.get("value")
        try:
            if v is not None and float(v) > 0:
                volume_positive += 1
        except (TypeError, ValueError):
            pass

    result = {
        "symbol": symbol,
        "finam_symbol": finam_symbol,
        "timeframe": timeframe,
        "last_sync": now.isoformat(),
        "received": len(bars),
        "written": written,
        "payload_rows_with_volume": volume_present,
        "payload_rows_with_positive_volume": volume_positive,
        "last_error": None,
    }
    state["instruments"][key(symbol, timeframe)] = result
    log.info(
        "Synced %s via %s %s: bars=%s volume_present=%s volume_positive=%s",
        symbol,
        finam_symbol,
        timeframe,
        len(bars),
        volume_present,
        volume_positive,
    )


async def collector_loop(db: Database, finam: FinamClient):
    state["finam_api"] = finam.stats
    cycle_lock = asyncio.Lock()

    log.info(
        "Collector started instruments=%s poll=%ss",
        [f"{x.symbol}:{x.timeframe}" for x in INSTRUMENTS],
        POLL_SECONDS,
    )

    while True:
        cycle_started = time.monotonic()
        if cycle_lock.locked():
            state["overlap_skips"] += 1
            await asyncio.sleep(POLL_SECONDS)
            continue

        async with cycle_lock:
            state["cycle_running"] = True
            try:
                for instrument in INSTRUMENTS:
                    try:
                        await sync_one(
                            db,
                            finam,
                            instrument.symbol,
                            instrument.timeframe,
                            instrument.history_days,
                        )
                    except Exception as exc:
                        k = key(instrument.symbol, instrument.timeframe)
                        previous = state["instruments"].get(k, {})
                        state["instruments"][k] = {
                            **previous,
                            "symbol": instrument.symbol,
                            "timeframe": instrument.timeframe,
                            "last_error": repr(exc),
                        }
                        log.exception(
                            "Sync failed symbol=%s timeframe=%s",
                            instrument.symbol,
                            instrument.timeframe,
                        )
                state["last_cycle"] = datetime.now(timezone.utc).isoformat()
            finally:
                state["cycle_running"] = False
                state["cycle_duration_seconds"] = round(
                    time.monotonic() - cycle_started,
                    3,
                )

        # Fixed-rate intent with single-flight execution: if a cycle takes
        # longer than the interval, the next cycle starts immediately but
        # never concurrently.
        remaining = POLL_SECONDS - (time.monotonic() - cycle_started)
        if remaining > 0:
            await asyncio.sleep(remaining)


async def sync_moex_one(db: Database, moex: MoexClient, symbol: str, now: datetime):
    timeframe = "TIME_FRAME_M1"
    instrument_key = key(symbol, timeframe)
    today = now.astimezone(MOSCOW).date()
    latest = await asyncio.to_thread(db.latest_timestamp, symbol, timeframe)
    # Revisit yesterday after a restart or shortly after midnight to capture its final bars.
    first_day = (
        today
        if latest and latest.astimezone(MOSCOW).date() == today
        else today - timedelta(days=1)
    )
    # Continuous MOEX series select an underlying contract separately per day.
    bars = await moex.minute_bars(symbol, today)
    if first_day < today:
        bars = await moex.minute_bars(symbol, first_day) + bars
    written = await asyncio.to_thread(db.upsert_bars, symbol, timeframe, bars, "moex")
    state["instruments"][instrument_key] = {
        "symbol": symbol,
        "timeframe": timeframe,
        "last_sync": now.isoformat(),
        "sync": "moex",
        "received": len(bars),
        "written": written,
        "last_error": "No MOEX minute candles are available yet" if not bars and latest is None else None,
    }


async def moex_live_loop(db: Database, symbols: tuple[str, ...]):
    moex = MoexClient()
    try:
        while True:
            for symbol in symbols:
                try:
                    await sync_moex_one(db, moex, symbol, datetime.now(timezone.utc))
                except Exception as exc:
                    instrument_key = key(symbol, "TIME_FRAME_M1")
                    previous = state["instruments"].get(instrument_key, {})
                    state["instruments"][instrument_key] = {
                        **previous,
                        "symbol": symbol,
                        "timeframe": "TIME_FRAME_M1",
                        "sync": "moex",
                        "last_error": repr(exc),
                    }
                    log.exception("MOEX sync failed symbol=%s", symbol)
            await asyncio.sleep(MOEX_POLL_SECONDS)
    finally:
        await moex.close()


async def backfill_instrument(
    db: Database,
    moex: MoexClient,
    instrument,
    start_date,
    cutoff,
    semaphore: asyncio.Semaphore,
) -> bool:
    symbol = instrument.symbol
    # Refresh the historical contract labels on existing installations once.
    checkpoint_key = "SI@CONT:contract-provenance-v1" if symbol == "SI@CONT" else symbol
    progress = {
        "status": "running",
        "current": None,
        "days_done": 0,
        "rows_written": 0,
        "last_error": None,
    }
    state["backfill"]["instruments"][symbol] = progress

    day = start_date
    try:
        completed = await asyncio.to_thread(db.ensure_backfill_window, checkpoint_key, start_date)
        day = max(start_date, completed + timedelta(days=1))
        while day <= cutoff:
            progress["current"] = day.isoformat()

            active = [
                f"{name} {item.get('current')}"
                for name, item in state["backfill"]["instruments"].items()
                if item.get("status") == "running" and item.get("current")
            ]
            state["backfill"]["current"] = " | ".join(active[:4])

            async with semaphore:
                bars = await moex.minute_bars(symbol, day)

            if bars:
                written = await asyncio.to_thread(
                    db.upsert_bars,
                    symbol,
                    instrument.timeframe,
                    bars,
                    "moex",
                )
                progress["rows_written"] += written
                state["backfill"]["rows_written"] += written

            # Checkpoint every successfully processed calendar day, including weekends.
            await asyncio.to_thread(db.mark_backfill_completed, checkpoint_key, start_date, day)
            progress["days_done"] += 1
            state["backfill"]["days_done"] += 1
            progress["last_error"] = None
            day += timedelta(days=1)
            await asyncio.sleep(0.03)

        progress["status"] = "done"
        progress["current"] = None
        log.info(
            "Backfill completed symbol=%s rows_written=%s",
            symbol,
            progress["rows_written"],
        )
        return True
    except Exception as exc:
        progress["status"] = "error"
        progress["last_error"] = repr(exc)
        state["backfill"]["last_error"] = f"{symbol}: {exc!r}"
        log.exception("Backfill failed symbol=%s day=%s", symbol, day)
        return False


async def backfill_loop(db: Database):
    if not BACKFILL_ENABLED:
        return

    moex = MoexClient()
    try:
        start_date = datetime.fromisoformat(BACKFILL_FROM).date()
        while True:
            # Only closed dates enter the MOEX-only checkpoint. Current quotes use
            # the independent poller, even during a long historical import.
            today = datetime.now(MOSCOW).date()
            cutoff = today - timedelta(days=7)
            cutoff_moex = today - timedelta(days=1)
            state["backfill"].update(status="running", days_done=0, rows_written=0, last_error=None)
            state["backfill"]["instruments"] = {}
            semaphore = asyncio.Semaphore(BACKFILL_CONCURRENCY)

            instruments = [
                instrument for instrument in INSTRUMENTS if instrument.timeframe == "TIME_FRAME_M1"
            ]

            results = await asyncio.gather(
                *[
                    backfill_instrument(
                        db,
                        moex,
                        instrument,
                        backfill_start_for(instrument.symbol, start_date),
                        cutoff_moex if instrument.symbol in MOEX_ONLY_SYMBOLS else cutoff,
                        semaphore,
                    )
                    for instrument in instruments
                ],
                return_exceptions=False,
            )

            state["backfill"]["current"] = None
            state["backfill"]["status"] = "done" if all(results) else "partial_error"
            log.info(
                "Backfill finished status=%s rows_written=%s concurrency=%s",
                state["backfill"]["status"],
                state["backfill"]["rows_written"],
                BACKFILL_CONCURRENCY,
            )
            await asyncio.sleep(3600 if all(results) else 300)
    finally:
        await moex.close()


async def log_gmkn_snapshot_once():
    await asyncio.sleep(6)
    try:
        db = Database(DATABASE_URL)
        snapshot = await asyncio.to_thread(build_technical_snapshot, db, "GMKN@MISX")
        log.info("GMKN_TECH_SNAPSHOT %s", json.dumps(snapshot, ensure_ascii=False, default=str))
    except Exception:
        log.exception("GMKN technical snapshot failed")


async def log_si_snapshot_once():
    await asyncio.sleep(2)
    try:
        db = Database(DATABASE_URL)
        snapshot = await asyncio.to_thread(build_si_extended_snapshot, db, "SI@CONT")
        log.info("SI_EXTENDED_SNAPSHOT %s", json.dumps(snapshot, ensure_ascii=False, default=str))
    except Exception:
        log.exception("SI extended snapshot failed")


async def log_rosn_snapshot_once():
    await asyncio.sleep(3)
    try:
        db = Database(DATABASE_URL)
        snapshot = await asyncio.to_thread(build_technical_snapshot, db, "ROSN@MISX")
        log.info("ROSN_TECH_SNAPSHOT %s", json.dumps(snapshot, ensure_ascii=False, default=str))
    except Exception:
        log.exception("ROSN technical snapshot failed")


@asynccontextmanager
async def lifespan(app: FastAPI):
    db = Database(DATABASE_URL)
    await asyncio.to_thread(db.init_schema)
    finam = FinamClient(FINAM_SECRET, max_requests_per_second=FINAM_MAX_REQUESTS_PER_SECOND)
    tasks = [
        asyncio.create_task(collector_loop(db, finam)),
        asyncio.create_task(backfill_loop(db)),
        asyncio.create_task(log_gmkn_snapshot_once()),
        asyncio.create_task(log_si_snapshot_once()),
        asyncio.create_task(log_rosn_snapshot_once()),
    ]
    if HMSE_ENABLED and HMSE_SYMBOLS:
        tasks.append(asyncio.create_task(hmse_worker(HMSERepository(db), HMSE_SYMBOLS, hmse_runtime)))
    if HSV_REPLAY_ENABLED:
        # Replay reads stored minutes independently of the live polling list.
        tasks.append(asyncio.create_task(replay_loop(db, (HISTORY_SYMBOL,), hsv_runtime)))
    moex_symbols = tuple(
        x.symbol
        for x in INSTRUMENTS
        if x.symbol in MOEX_ONLY_SYMBOLS and x.timeframe == "TIME_FRAME_M1"
    )
    if moex_symbols:
        tasks.append(asyncio.create_task(moex_live_loop(db, moex_symbols)))
    if ORDERBOOK_SYMBOLS:
        tasks.append(
            asyncio.create_task(collect_orderbooks(db, finam, state["orderbook"]["instruments"]))
        )
    if os.getenv("FLOW_HISTORY_ENABLED", "true").lower() in {"true", "1"}:
        flow_symbols = tuple(dict.fromkeys((*MARKET_DATA_SYMBOLS, *ORDERBOOK_SYMBOLS)))
        if flow_symbols:
            tasks.append(asyncio.create_task(flow_loop(db, flow_symbols)))
    if MARKET_DATA_SYMBOLS:
        market_data = state["market_data"]
        tasks.extend(
            (
                asyncio.create_task(collect_trades(db, finam, market_data)),
                asyncio.create_task(collect_open_interest(db, finam, market_data["instruments"])),
            )
        )
    try:
        yield
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await finam.close()


app = FastAPI(title="Finam Quotes Collector", lifespan=lifespan)
app.state.collector_runtime = state


@app.get("/", include_in_schema=False)
def dashboard():
    return FileResponse(Path(__file__).parent / "static" / "index.html")


@app.get("/health")
def health():
    errors = any(item.get("last_error") for item in state["instruments"].values())
    orderbook = state["orderbook"]
    books = orderbook["instruments"].values()
    if not orderbook["enabled"]:
        orderbook_status = "disabled"
    elif any(book["last_error"] for book in books):
        orderbook_status = "degraded"
    elif any(not book["last_snapshot"] for book in books):
        orderbook_status = "pending"
    else:
        orderbook_status = "ok"

    return {
        "status": "degraded" if errors else "ok",
        "poll_seconds": POLL_SECONDS,
        "configured_instruments": [
            {"symbol": x.symbol, "timeframe": x.timeframe} for x in INSTRUMENTS
        ],
        **state,
        "orderbook": {**orderbook, "status": orderbook_status},
    }


@app.get("/stats")
async def stats():
    db = Database(DATABASE_URL)
    result = []
    for instrument in INSTRUMENTS:
        db_stats = await asyncio.to_thread(db.stats, instrument.symbol, instrument.timeframe)
        runtime = state["instruments"].get(key(instrument.symbol, instrument.timeframe), {})
        result.append(
            {
                "symbol": instrument.symbol,
                "timeframe": instrument.timeframe,
                **db_stats,
                "runtime": runtime,
            }
        )
    return {"instruments": result, "last_cycle": state["last_cycle"], "backfill": state["backfill"]}


@app.get("/backfill/status")
def backfill_status():
    return state["backfill"]


@app.get("/api/hsv/candidates")
async def hsv_candidates(
    symbol: str, as_of: datetime, response: Response,
    side: str | None = None, status: str | None = None,
    x_request_id: str | None = Header(default=None, alias="X-Request-ID"),
):
    if symbol not in {SI_CURRENT_CONTRACT, SI_CURRENT_CONTRACT.split("@")[0], HISTORY_SYMBOL}:
        raise HTTPException(422, "Unsupported HSV instrument")
    if (side is None) != (status is None) or side not in {None, "LONG", "SHORT"}:
        raise HTTPException(422, "Unsupported HSV instrument or side")
    if status not in {None, "WAIT", "LONG ZONE NEAR", "SHORT ZONE NEAR", "ENTRY CONFIRMED"}:
        raise HTTPException(422, "Unsupported HSV status")
    if as_of.tzinfo is None or as_of > datetime.now(timezone.utc) + timedelta(seconds=30):
        raise HTTPException(422, "Invalid HSV as_of")
    try:
        request_id = UUID(x_request_id).hex if x_request_id else uuid4().hex
    except ValueError:
        request_id = uuid4().hex
    started = time.monotonic()
    fields = {"event": "hsv_candidates", "request_id": request_id, "symbol": HISTORY_SYMBOL}
    try:
        result = await asyncio.to_thread(
            ReplayRepository(Database(DATABASE_URL)).candidates, HISTORY_SYMBOL, side, status, as_of
        )
    except Exception as error:
        code = replay_error_code(error)
        log.error("%s", json.dumps({
            **fields, "reason_code": code, "error_class": type(error).__name__,
            "sqlstate": getattr(error, "sqlstate", None), "http_status": 503,
            "elapsed_ms": round((time.monotonic() - started) * 1000),
        }))
        raise HTTPException(
            503, detail={"reason_code": code, "request_id": request_id},
            headers={"X-Request-ID": request_id},
        ) from None
    response.headers["X-Request-ID"] = request_id
    log.info("%s", json.dumps({
        **fields, "reason_code": result.get("reason_code"), "http_status": 200,
        "rows": len(result["rows"]), "elapsed_ms": round((time.monotonic() - started) * 1000),
    }))
    return {**result, "request_id": request_id, "worker": dict(hsv_runtime)}


@app.get("/api/instruments")
def instruments():
    return {"instruments": [{"symbol": x.symbol, "timeframe": x.timeframe} for x in INSTRUMENTS]}


def parse_iso(value: str | None):
    if not value:
        return None
    dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


@app.get("/api/candles")
async def api_candles(
    symbol: str = Query(...),
    timeframe: str = Query("TIME_FRAME_M1"),
    start: str | None = Query(None),
    end: str | None = Query(None),
    max_points: int = Query(5000, ge=100, le=10000),
    interval: str = Query("1m"),
):
    configured = {(x.symbol, x.timeframe) for x in INSTRUMENTS}
    timeframe = timeframe.upper()
    if (symbol, timeframe) not in configured:
        raise HTTPException(status_code=404, detail="Instrument/timeframe is not configured")

    if interval not in INTERVALS:
        raise HTTPException(status_code=400, detail="Unsupported interval")

    db = Database(DATABASE_URL)
    rows = await asyncio.to_thread(
        db.chart_bars,
        symbol,
        timeframe,
        parse_iso(start),
        parse_iso(end),
        max_points,
        interval,
    )
    rollovers = []
    if symbol == "SI@CONT" and timeframe == "TIME_FRAME_M1" and rows:
        rollovers = await asyncio.to_thread(
            db.rollovers,
            symbol,
            parse_iso(start) or rows[0]["timestamp"],
            parse_iso(end) or rows[-1]["timestamp"],
        )
    return {
        "symbol": symbol,
        "timeframe": timeframe,
        "interval": interval,
        "bars": rows,
        "rollovers": rollovers,
    }


@app.get("/api/analytics/candles")
async def analytics_candles(
    symbol: str = Query(...),
    interval: str = Query("15m"),
    days: int = Query(14, ge=1, le=1096),
    limit: int = Query(500, ge=1, le=10000),
):
    if not any(x.symbol == symbol and x.timeframe == "TIME_FRAME_M1" for x in INSTRUMENTS):
        raise HTTPException(status_code=404, detail="Minute instrument is not configured")
    max_days = {"1m": 14, "5m": 90, "15m": 90, "1h": 366, "4h": 366, "1d": 1096}
    if interval not in max_days or days > max_days[interval]:
        raise HTTPException(status_code=400, detail="Unsupported interval or date window")

    end = datetime.now(timezone.utc)
    local_start = (end.astimezone(MOSCOW) - timedelta(days=days)).replace(
        hour=0, minute=0, second=0, microsecond=0
    )
    db = Database(DATABASE_URL)
    rows = await asyncio.to_thread(db.analytics_bars, symbol, interval, local_start, end, limit + 1)
    return {
        "symbol": symbol,
        "interval": interval,
        "window_start": local_start.isoformat(),
        "window_end": end.isoformat(),
        "truncated": len(rows) > limit,
        "bars": rows[-limit:],
    }


@app.get("/bars")
async def bars(
    symbol: str = Query(...),
    timeframe: str = Query(...),
    limit: int = Query(10, ge=1, le=500),
):
    configured = {(x.symbol, x.timeframe) for x in INSTRUMENTS}
    timeframe = timeframe.upper()
    if (symbol, timeframe) not in configured:
        raise HTTPException(status_code=404, detail="Instrument/timeframe is not configured")

    db = Database(DATABASE_URL)
    rows = await asyncio.to_thread(db.recent_bars, symbol, timeframe, limit)
    return {"symbol": symbol, "timeframe": timeframe, "bars": rows}


@app.get("/api/analysis/si")
async def si_analysis():
    db = Database(DATABASE_URL)
    return await asyncio.to_thread(build_si_analysis, db, "SI@CONT")


@app.get("/api/decision/si")
async def si_entry_decision(
    symbol: str = Query("SI@CONT"),
    target_points: int = Query(500, ge=50, le=2000),
    horizon_days: int = Query(1, ge=1, le=5),
):
    configured = {x.symbol for x in INSTRUMENTS}
    if symbol not in configured:
        raise HTTPException(status_code=404, detail="Instrument is not configured")
    db = Database(DATABASE_URL)
    return await asyncio.to_thread(build_si_entry_decision, db, symbol, target_points, horizon_days)


# Protected read-only research endpoints.
from app.research_api import router as research_router

app.include_router(research_router)
app.include_router(hmse_router(lambda: HMSERepository(Database(DATABASE_URL)), HMSE_SYMBOLS, hmse_runtime))

app.include_router(market_router)

app.include_router(chart_router)
