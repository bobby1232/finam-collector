import asyncio
import logging
import time
from datetime import UTC, datetime, timedelta

from .config import ORDERBOOK_POLL_SECONDS, ORDERBOOK_RETENTION_DAYS, ORDERBOOK_SYMBOLS
from .db import Database
from .finam import FinamClient

log = logging.getLogger("finam-collector.orderbook")


async def collect_orderbooks(db: Database, finam: FinamClient, progress: dict) -> None:
    next_cleanup = time.monotonic()
    while True:
        cycle_started = time.monotonic()
        for symbol in ORDERBOOK_SYMBOLS:
            status = progress[symbol]
            try:
                levels = await finam.orderbook(symbol)
                collected_at = datetime.now(UTC)
                await asyncio.to_thread(db.save_orderbook_snapshot, symbol, collected_at, levels)
            except Exception as exc:
                status["last_error"] = repr(exc)
                log.exception("Order book collection failed symbol=%s", symbol)
            else:
                status.update(
                    last_snapshot=collected_at.isoformat(),
                    levels=len(levels),
                    last_error=None,
                )

        if time.monotonic() >= next_cleanup:
            before = datetime.now(UTC) - timedelta(days=ORDERBOOK_RETENTION_DAYS)
            try:
                await asyncio.to_thread(db.prune_orderbook_snapshots, before)
            except Exception:
                log.exception("Order book retention cleanup failed")
            next_cleanup = time.monotonic() + 3600

        await asyncio.sleep(max(0, ORDERBOOK_POLL_SECONDS - (time.monotonic() - cycle_started)))
