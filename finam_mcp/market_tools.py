from __future__ import annotations

import asyncio
from datetime import UTC, date, datetime
from typing import Annotated, Any, Literal

from mcp.server import MCPServer
from mcp.types import ToolAnnotations
from pydantic import Field

from .analytics import wilder_rsi
from .collector import CollectorClient, CollectorError
from .config import Settings
from .market import (
    HISTORY_DAYS,
    MOSCOW,
    Bar,
    Timeframe,
    changes,
    closed_rows,
    correlation,
    quality,
    rebound_research,
    snapshot,
)
from .rate_limit import SlidingWindowRateLimiter

Intraday = Literal["1m", "5m", "15m", "1h", "4h"]
Symbol = Annotated[str, Field(min_length=3, max_length=64, pattern=r"^[^\s@]+@[^\s@]+$")]


def register_market_tools(
    server: MCPServer,
    client: CollectorClient,
    settings: Settings,
    limiter: SlidingWindowRateLimiter,
    annotations: ToolAnnotations,
) -> None:
    async def require_symbols(*symbols: str) -> None:
        configured = await client.instruments()
        missing = [symbol for symbol in symbols if symbol not in configured]
        if missing:
            raise ValueError(f"Unconfigured minute symbol: {', '.join(missing)}")

    async def quote(symbol: str, now: datetime, max_age: int) -> dict[str, Any]:
        minute_payload, daily_payload = await asyncio.gather(
            client.market_bars(symbol, "1m", 2, 241),
            client.market_bars(symbol, "1d", 14, 15),
        )
        minutes: list[Bar] = minute_payload["bars"]
        daily: list[Bar] = daily_payload["bars"]
        latest = minutes[-1] if minutes else None
        if latest is None:
            # Search beyond the recent windows through the indexed legacy minute route.
            latest = await client.latest_minute(symbol)
            if latest:
                latest.update(
                    first_minute=latest["timestamp"],
                    last_minute=latest["timestamp"],
                    minute_count=1,
                    minutes_with_volume=int(latest["volume"] is not None),
                )
        session = daily[-1] if daily else None
        return {
            "symbol": symbol,
            "price": latest["close"] if latest else None,
            "timestamp_utc": latest["last_minute"] if latest else None,
            "source": latest["source"] if latest else None,
            "price_semantics": "Close-so-far of the latest observed one-minute candle.",
            "price_changes": changes(minutes or ([latest] if latest else []), daily),
            "trading_day_change_basis": "Previous observed Moscow session close.",
            "session_date": (
                datetime.fromisoformat(session["timestamp"]).astimezone(MOSCOW).date().isoformat()
                if session
                else None
            ),
            "session_volume": session["volume"] if session else None,
            "session_vwap": session["vwap"] if session else None,
            "session_vwap_methodology": (
                "Volume-weighted typical price of observed minutes since Moscow midnight."
            ),
            "data_quality": quality([latest] if latest else [], now, max_age),
        }

    async def analysis(symbol: str, timeframe: Timeframe, now: datetime) -> dict[str, Any]:
        market, payload = await asyncio.gather(
            quote(symbol, now, settings.freshness_seconds),
            client.market_bars(symbol, timeframe, HISTORY_DAYS[timeframe], 501),
        )
        bars = closed_rows(payload["bars"], timeframe, now)[-500:]
        summary = snapshot(bars, timeframe)
        summary.update(
            timeframe=timeframe,
            candles_used=len(bars),
            last_candle_volume=bars[-1]["volume"] if bars else None,
            last_candle_vwap=bars[-1]["vwap"] if bars else None,
            indicator_coverage=quality(bars, now, settings.freshness_seconds),
        )
        return {**market, **summary}

    @server.tool(annotations=annotations, structured_output=True)
    async def get_quote(
        symbol: Symbol, max_age_seconds: Annotated[int, Field(ge=30, le=3600)] = 180
    ) -> dict[str, Any]:
        """Get the latest observed candle close, volume, session VWAP and price changes."""
        await limiter.check()
        await require_symbols(symbol)
        return await quote(symbol, datetime.now(UTC), max_age_seconds)

    @server.tool(annotations=annotations, structured_output=True)
    async def get_candles(
        symbol: Symbol,
        timeframe: Timeframe = "15m",
        limit: Annotated[int, Field(ge=1, le=500)] = 100,
        completed_only: bool = True,
        coverage_date: date | None = None,
    ) -> dict[str, Any]:
        """Read OHLCV and observed minute counts. Optionally compare a past Moscow date with ISS."""
        await limiter.check()
        await require_symbols(symbol)
        now = datetime.now(UTC)
        if coverage_date is not None and coverage_date >= now.astimezone(MOSCOW).date():
            raise ValueError("Coverage date must be a past Moscow calendar date")
        payload = await client.market_bars(symbol, timeframe, HISTORY_DAYS[timeframe], limit + 1)
        raw = payload["bars"]
        reference = (
            await client.minute_coverage(symbol, coverage_date)
            if coverage_date is not None
            else None
        )
        rows = (closed_rows(raw, timeframe, now) if completed_only else raw)[-limit:]
        return {
            "symbol": symbol,
            "timeframe": timeframe,
            "requested": limit,
            "count": len(rows),
            "completed_only": completed_only,
            "data_quality": quality(rows, now, settings.freshness_seconds),
            "moex_coverage": reference,
            "bars": rows,
        }

    @server.tool(annotations=annotations, structured_output=True)
    async def get_rsi(
        symbol: Symbol,
        timeframe: Timeframe = "15m",
        period: Annotated[int, Field(ge=2, le=100)] = 14,
    ) -> dict[str, Any]:
        """Calculate Wilder RSI from observed closed candles."""
        await limiter.check()
        await require_symbols(symbol)
        now = datetime.now(UTC)
        payload = await client.market_bars(
            symbol, timeframe, HISTORY_DAYS[timeframe], min(501, max(120, period * 5 + 1))
        )
        bars = closed_rows(payload["bars"], timeframe, now)
        return {
            "symbol": symbol,
            "timeframe": timeframe,
            "period": period,
            "rsi": wilder_rsi([float(bar["close"]) for bar in bars], period),
            "candles_used": len(bars),
            "last_completed_candle": bars[-1]["timestamp"] if bars else None,
            "data_quality": quality(bars, now, settings.freshness_seconds),
        }

    @server.tool(annotations=annotations, structured_output=True)
    async def get_analysis(symbol: Symbol, timeframe: Timeframe = "15m") -> dict[str, Any]:
        """Read RSI14, EMA20/50/200, ATR14, VWAP, volumes, price changes and 20-bar levels."""
        await limiter.check()
        await require_symbols(symbol)
        return await analysis(symbol, timeframe, datetime.now(UTC))

    @server.tool(annotations=annotations, structured_output=True)
    async def get_market_overview(
        symbols: Annotated[list[Symbol], Field(min_length=1, max_length=12)] | None = None,
    ) -> dict[str, Any]:
        """Summarize the latest quote, freshness and price changes for configured symbols."""
        await limiter.check()
        configured = await client.instruments()
        selected = configured if symbols is None else list(dict.fromkeys(symbols))
        missing = [symbol for symbol in selected if symbol not in configured]
        if missing:
            raise ValueError(f"Unconfigured minute symbol: {', '.join(missing)}")
        now = datetime.now(UTC)
        concurrency = asyncio.Semaphore(3)

        async def read(symbol: str) -> dict[str, Any]:
            async with concurrency:
                try:
                    return await quote(symbol, now, settings.freshness_seconds)
                except CollectorError:
                    return {"symbol": symbol, "status": "unavailable", "price": None}

        return {"as_of": now.isoformat(), "instruments": await asyncio.gather(*map(read, selected))}

    @server.tool(annotations=annotations, structured_output=True)
    async def get_correlation(
        symbol_a: Symbol = "SI@CONT",
        symbol_b: Symbol = "CNYRUB_TOM@CETS",
        timeframe: Intraday = "15m",
        days: Annotated[int, Field(ge=1, le=14)] = 14,
    ) -> dict[str, Any]:
        """Calculate Pearson correlation of synchronized intraday candle returns."""
        await limiter.check()
        if symbol_a == symbol_b:
            raise ValueError("Choose two distinct symbols")
        await require_symbols(symbol_a, symbol_b)
        now = datetime.now(UTC)
        payloads = await asyncio.gather(
            client.market_bars(symbol_a, timeframe, days, 10000),
            client.market_bars(symbol_b, timeframe, days, 10000),
        )
        # Independent row limits may differ between markets; restrict returns to shared times.
        left, right = [closed_rows(payload["bars"], timeframe, now) for payload in payloads]
        return {
            "symbol_a": symbol_a,
            "symbol_b": symbol_b,
            "timeframe": timeframe,
            "days": days,
            "truncated": any(payload["truncated"] for payload in payloads),
            **correlation(left, right, timeframe),
            "coverage_a": quality(left, now, settings.freshness_seconds),
            "coverage_b": quality(right, now, settings.freshness_seconds),
        }

    @server.tool(annotations=annotations, structured_output=True)
    async def get_rebound_research(
        symbol: Symbol,
        timeframe: Literal["15m", "1h"] = "15m",
        days: Annotated[int, Field(ge=1, le=90)] = 90,
        drop_atr: Annotated[float, Field(gt=0, le=10)] = 1.5,
        max_rsi: Annotated[float, Field(gt=0, le=100)] = 30,
        min_volume_ratio: Annotated[float, Field(gt=0, le=20)] = 1.5,
        horizon: Annotated[int, Field(ge=1, le=20)] = 4,
        rebound_atr: Annotated[float, Field(gt=0, le=10)] = 1.0,
    ) -> dict[str, Any]:
        """Estimate historical rebound frequencies by RSI, ATR and relative volume."""
        await limiter.check()
        await require_symbols(symbol)
        now = datetime.now(UTC)
        payload = await client.market_bars(symbol, timeframe, days, 10000)
        bars = closed_rows(payload["bars"], timeframe, now)
        return {
            "symbol": symbol,
            "timeframe": timeframe,
            "parameters": {
                "days": days,
                "drop_atr": drop_atr,
                "max_rsi": max_rsi,
                "min_volume_ratio": min_volume_ratio,
                "horizon": horizon,
                "rebound_atr": rebound_atr,
            },
            "first_candle": bars[0]["timestamp"] if bars else None,
            "last_candle": bars[-1]["timestamp"] if bars else None,
            "candles_used": len(bars),
            "data_quality": quality(bars, now, settings.freshness_seconds),
            **rebound_research(
                bars, timeframe, drop_atr, max_rsi, min_volume_ratio, horizon, rebound_atr
            ),
        }
