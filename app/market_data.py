import asyncio
import json
import logging
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from websockets.asyncio.client import connect
from websockets.exceptions import ConnectionClosed

from .config import MARKET_DATA_SYMBOLS, OPEN_INTEREST_POLL_SECONDS
from .db import Database
from .finam import FinamClient

log = logging.getLogger("finam-collector.market-data")
FINAM_WEBSOCKET = "wss://api.finam.ru/ws"


def _timestamp(value: str) -> datetime:
    ts = datetime.fromisoformat(value)
    if ts.tzinfo is None:
        raise ValueError("Finam timestamp must carry a UTC offset")
    return ts.astimezone(UTC)


def _decimal(value: Any) -> Decimal:
    if isinstance(value, dict):
        value = value["value"]
    result = Decimal(str(value))
    if not result.is_finite():
        raise ValueError("Invalid Finam market-data decimal")
    return result


def decode_trades(trades: list[dict[str, Any]]) -> list[dict[str, Any]]:
    result = []
    for trade in trades:
        trade_id = str(trade["trade_id"])
        if not trade_id or trade["trade_id"] is None:
            raise ValueError("Finam trade ID is missing")
        oi = trade.get("open_interest")
        result.append(
            {
                "trade_id": trade_id,
                "timestamp": _timestamp(trade["timestamp"]),
                "price": _decimal(trade["price"]),
                "size": _decimal(trade["size"]),
                "side": {"SIDE_BUY": "buy", "SIDE_SELL": "sell"}.get(trade.get("side")),
                "open_interest": _decimal(oi) if oi is not None else None,
            }
        )
    return result


async def collect_open_interest(db: Database, finam: FinamClient, progress: dict) -> None:
    while True:
        for symbol in MARKET_DATA_SYMBOLS:
            item = progress[symbol]
            try:
                quote = await finam.last_quote(symbol)
                if quote.get("open_interest") is None:
                    raise ValueError("Finam quote omitted open interest")
                ts = _timestamp(quote["timestamp"])
                await asyncio.to_thread(
                    db.save_open_interest, symbol, ts, _decimal(quote["open_interest"])
                )
            except Exception as exc:
                item["open_interest_error"] = type(exc).__name__
                log.warning(
                    "Finam open interest collection failed symbol=%s type=%s",
                    symbol,
                    type(exc).__name__,
                )
            else:
                item.update(last_open_interest=ts.isoformat(), open_interest_error=None)
        await asyncio.sleep(OPEN_INTEREST_POLL_SECONDS)


def _stream_event(message: dict) -> str | None:
    if message["type"] == "ERROR":
        # Upstream error text can echo the subscription token.
        raise RuntimeError("Finam rejected market data subscription")
    event = message.get("event_info", {}).get("event")
    if event == "CONNECTION_CLOSED":
        raise RuntimeError("Finam closed market data stream")
    return event


async def _write_trades(db: Database, symbol: str, trades: list[dict], progress: dict) -> None:
    if not trades:
        return
    await asyncio.to_thread(db.save_trades, symbol, trades)
    latest = max(t["timestamp"] for t in trades)
    previous = progress[symbol]["last_trade"]
    progress[symbol]["last_trade"] = (
        max(latest, datetime.fromisoformat(previous)).isoformat()
        if previous
        else latest.isoformat()
    )


async def _replay_latest(db: Database, finam: FinamClient, progress: dict) -> None:
    for symbol in MARKET_DATA_SYMBOLS:
        try:
            trades = decode_trades(await finam.latest_trades(symbol))
            await _write_trades(db, symbol, trades, progress)
        except Exception as exc:
            progress[symbol]["replay_error"] = type(exc).__name__
            log.warning("Finam trades replay failed symbol=%s type=%s", symbol, type(exc).__name__)
        else:
            progress[symbol]["replay_error"] = None


async def _flush_trades(db: Database, pending: dict, progress: dict) -> None:
    for symbol, trades in pending.items():
        await _write_trades(db, symbol, trades, progress)
        trades.clear()


async def collect_trades(db: Database, finam: FinamClient, status: dict) -> None:
    retry = 1
    token = None
    progress = status["instruments"]
    pending: dict[str, list[dict]] = {symbol: [] for symbol in MARKET_DATA_SYMBOLS}
    while True:
        try:
            await _flush_trades(db, pending, progress)
            token = await finam.get_token(rejected_token=token)
            async with connect(FINAM_WEBSOCKET, open_timeout=10, max_queue=128) as socket:
                async with asyncio.timeout(10):
                    while _stream_event(json.loads(await socket.recv())) != "HANDSHAKE_SUCCESS":
                        pass
                for symbol in MARKET_DATA_SYMBOLS:
                    await socket.send(
                        json.dumps(
                            {
                                "action": "SUBSCRIBE",
                                "type": "INSTRUMENT_TRADES",
                                "data": {"symbol": symbol},
                                "token": token,
                            }
                        )
                    )
                replay = asyncio.create_task(_replay_latest(db, finam, progress))
                status.update(connected=True, last_stream_error=None)
                try:
                    deadline = asyncio.get_running_loop().time() + 1
                    buffered = 0
                    while True:
                        remaining = max(0, deadline - asyncio.get_running_loop().time())
                        try:
                            async with asyncio.timeout(remaining):
                                raw = await socket.recv()
                        except TimeoutError:
                            await _flush_trades(db, pending, progress)
                            buffered = 0
                            deadline = asyncio.get_running_loop().time() + 1
                            continue
                        except ConnectionClosed:
                            break
                        message = json.loads(raw)
                        _stream_event(message)
                        if (
                            message["type"] != "DATA"
                            or message["subscription_type"] != "INSTRUMENT_TRADES"
                        ):
                            continue
                        payload = message["payload"]
                        symbol = payload["symbol"]
                        if symbol in pending:
                            trades = decode_trades(payload.get("trades", []))
                            pending[symbol].extend(trades)
                            buffered += len(trades)
                            retry = 1
                        if buffered >= 500:
                            await _flush_trades(db, pending, progress)
                            buffered = 0
                            deadline = asyncio.get_running_loop().time() + 1
                finally:
                    replay.cancel()
                    await asyncio.gather(replay, return_exceptions=True)
                    await _flush_trades(db, pending, progress)
            raise RuntimeError("Finam market data stream ended")
        except Exception as exc:
            status.update(
                connected=False,
                last_stream_error=type(exc).__name__,
                last_disconnect=datetime.now(UTC).isoformat(),
                disconnects=status["disconnects"] + 1,
            )
            log.warning(
                "Finam trades stream disconnected type=%s; retry in %ss", type(exc).__name__, retry
            )
            await asyncio.sleep(retry)
            retry = min(60, retry * 2)
