from datetime import UTC, date, datetime
from decimal import Decimal

import httpx
import pytest

from app.market_data import decode_trades
from app.moex import MoexClient


def test_decode_trade_keeps_exact_values_and_optional_open_interest():
    original = {
        "trade_id": "6045987",
        "timestamp": "2026-11-26T19:00:00.123456+03:00",
        "price": "81010.123456789",
        "size": {"value": "3"},
        "side": "SIDE_SELL",
    }
    rows = decode_trades([original, {**original, "open_interest": {"value": "7526070"}}])
    assert rows[0] == {
        "trade_id": "6045987",
        "timestamp": datetime(2026, 11, 26, 16, 0, 0, 123456, tzinfo=UTC),
        "price": Decimal("81010.123456789"),
        "size": Decimal("3"),
        "side": "sell",
        "open_interest": None,
    }
    assert rows[1]["open_interest"] == Decimal("7526070")


@pytest.mark.asyncio
async def test_moex_daily_follows_cursor_and_includes_weekend_with_trades():
    def handle(request):
        assert request.url.params["history.columns"] == "TRADEDATE,NUMTRADES,OPENPOSITION"
        offset = int(request.url.params["start"])
        assert offset in (0, 1)
        item = ["2026-11-27", 10, 500] if offset == 0 else ["2026-11-28", 12, 550]
        return httpx.Response(
            200,
            json={
                "history": {"columns": ["TRADEDATE", "NUMTRADES", "OPENPOSITION"], "data": [item]},
                "history.cursor": {
                    "columns": ["INDEX", "TOTAL", "PAGESIZE"],
                    "data": [[offset, 2, 1]],
                },
            },
        )

    moex = MoexClient(transport=httpx.MockTransport(handle))
    try:
        start, end = date(2026, 11, 27), date(2026, 11, 28)
        rows = await moex.futures_daily("SiZ6", start, end)
        assert [row["open_interest"] for row in rows] == [500, 550]
        assert await moex.si_trading_dates(start, end) == {start, end}
    finally:
        await moex.close()


@pytest.mark.asyncio
async def test_continuous_candles_keep_selected_contract_identity():
    def handle(request):
        volume = 20 if request.url.path.endswith("SiH7/candles.json") else 10
        return httpx.Response(
            200,
            json={
                "candles": {
                    "columns": ["begin", "open", "high", "low", "close", "volume"],
                    "data": [["2026-11-27 07:00:00", 1, 2, 1, 2, volume]],
                }
            },
        )

    moex = MoexClient(transport=httpx.MockTransport(handle))
    try:
        bars = await moex.minute_bars("SI@CONT", date(2026, 11, 27))
        assert bars[0]["timestamp"] == "2026-11-27T04:00:00Z"
        assert bars[0]["contract"] == "SiH7@RTSX"
    finally:
        await moex.close()


@pytest.mark.asyncio
async def test_trade_stream_buffers_messages_and_flushes_on_shutdown(monkeypatch):
    import asyncio
    import json
    from contextlib import asynccontextmanager

    from app import market_data

    symbol = "SiZ6@RTSX"
    connected = asyncio.Event()
    timestamp = "2026-11-26T16:00:00Z"
    trade = {
        "trade_id": "7",
        "timestamp": timestamp,
        "price": "81010",
        "size": "3",
        "side": "SIDE_BUY",
    }
    frames = iter(
        [
            {"type": "EVENT", "event_info": {"event": "HANDSHAKE_SUCCESS"}},
            {
                "type": "DATA",
                "subscription_type": "INSTRUMENT_TRADES",
                "payload": {"symbol": symbol, "trades": [trade]},
            },
        ]
    )
    writes = []

    class Socket:
        async def send(self, value):
            assert json.loads(value)["data"] == {"symbol": symbol}

        async def recv(self):
            try:
                return json.dumps(next(frames))
            except StopIteration:
                connected.set()
                await asyncio.Future()

    @asynccontextmanager
    async def connect(*_args, **_kwargs):
        yield Socket()

    class Database:
        def save_trades(self, symbol, trades):
            writes.extend((symbol, trade["trade_id"]) for trade in trades)

    class Finam:
        async def get_token(self, **_kwargs):
            return "mock"

        async def latest_trades(self, _symbol):
            return []

    monkeypatch.setattr(market_data, "connect", connect)
    monkeypatch.setattr(market_data, "MARKET_DATA_SYMBOLS", (symbol,))
    state = {"disconnects": 0, "instruments": {symbol: {"last_trade": None}}}
    task = asyncio.create_task(market_data.collect_trades(Database(), Finam(), state))
    await asyncio.wait_for(connected.wait(), timeout=3)
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    assert writes == [(symbol, "7")]
    assert state["instruments"][symbol]["last_trade"] == "2026-11-26T16:00:00+00:00"
