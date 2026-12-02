"""Read-only Collector access and Telegram Bot API transport."""

import json
import math
from collections import defaultdict
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx

from finam_mcp.analytics import INTERVAL_SECONDS, parse_timestamp
from finam_mcp.market import Bar

from .rules import INTERVALS


class Collector:
    def __init__(self, client: httpx.AsyncClient):
        self.client = client

    async def symbols(self) -> set[str]:
        response = await self.client.get("/api/instruments")
        response.raise_for_status()
        return {
            row["symbol"]
            for row in response.json()["instruments"]
            if row["timeframe"] == "TIME_FRAME_M1"
        }

    async def minute_rows(self, symbol: str, limit: int) -> list[Bar]:
        response = await self.client.get(
            "/bars", params={"symbol": symbol, "timeframe": "TIME_FRAME_M1", "limit": limit}
        )
        response.raise_for_status()
        payload = response.json()
        if payload["symbol"] != symbol or payload["timeframe"] != "TIME_FRAME_M1":
            raise ValueError("Unexpected candle series")
        return payload["bars"]

    async def bars(
        self, symbol: str, interval: str, now: datetime, *, report: bool = False
    ) -> list[Bar]:
        response = await self.client.get(
            "/api/analytics/candles",
            params={
                "symbol": symbol,
                "interval": interval,
                "days": INTERVALS[interval],
                "limit": 500,
            },
        )
        if response.status_code == 404 and report and interval != "1m":
            # Even a continuous calendar has fewer than 10,000 buckets over these windows.
            response = await self.client.get(
                "/api/candles",
                params={
                    "symbol": symbol,
                    "interval": interval,
                    "timeframe": "TIME_FRAME_M1",
                    "start": (now - timedelta(days=INTERVALS[interval])).isoformat(),
                    "end": now.isoformat(),
                    "max_points": 10000,
                },
            )
        if response.status_code == 404:
            bars = aggregate_minutes(await self.minute_rows(symbol, 500), interval)
        else:
            response.raise_for_status()
            payload = response.json()
            if payload["symbol"] != symbol or payload["interval"] != interval:
                raise ValueError("Unexpected candle series")
            bars = payload["bars"]

        ordered = sorted(bars, key=lambda bar: parse_timestamp(bar["timestamp"]))[-500:]
        times = [parse_timestamp(bar["timestamp"]) for bar in ordered]
        if len(set(times)) != len(times) or any(t > now for t in times):
            raise ValueError("Invalid candle timeline")

        # Finam can revise the newest candle. A later observed bucket is required.
        width = timedelta(seconds=INTERVAL_SECONDS[interval])
        closed = []
        for bar, stamp in zip(ordered[:-1], times[:-1], strict=True):
            if stamp + width > now:
                break
            clean = dict(bar)
            for key in ("open", "high", "low", "close", "volume", "vwap"):
                value = bar.get(key)
                clean[key] = None if value is None else float(value)
                if clean[key] is not None and not math.isfinite(clean[key]):
                    raise ValueError("Invalid candle value")
            if any(clean[key] is None for key in ("open", "high", "low", "close")):
                raise ValueError("Missing OHLC")
            if not (
                clean["low"]
                <= min(clean["open"], clean["close"])
                <= max(clean["open"], clean["close"])
                <= clean["high"]
            ):
                raise ValueError("Inconsistent OHLC")
            closed.append(clean)
        return closed


def aggregate_minutes(raw: list[Bar], interval: str) -> list[Bar]:
    """Recover covered intraday buckets from the legacy Collector's minute window."""
    width = INTERVAL_SECONDS[interval]
    grouped: dict[int, list[Bar]] = defaultdict(list)
    seen = set()
    for bar in sorted(raw, key=lambda item: parse_timestamp(item["timestamp"])):
        stamp = parse_timestamp(bar["timestamp"]).timestamp()
        if stamp % 60 or stamp in seen:
            raise ValueError("Invalid minute timeline")
        seen.add(stamp)
        grouped[int(stamp) // width * width].append(bar)
    result = []
    for stamp, bars in grouped.items():
        first, last = bars[0], bars[-1]
        volumes = [bar.get("volume") for bar in bars]
        volume = None if None in volumes else sum(map(float, volumes))
        vwap = None
        if volume:
            vwap = sum(
                (float(bar["high"]) + float(bar["low"]) + float(bar["close"])) * float(amount)
                for bar, amount in zip(bars, volumes, strict=True)
            ) / (3 * volume)
        sources = {bar.get("source") for bar in bars}
        result.append(
            {
                "timestamp": datetime.fromtimestamp(stamp, UTC).isoformat(),
                "first_minute": parse_timestamp(first["timestamp"]).isoformat(),
                "last_minute": parse_timestamp(last["timestamp"]).isoformat(),
                "open": first["open"],
                "high": max(float(bar["high"]) for bar in bars),
                "low": min(float(bar["low"]) for bar in bars),
                "close": last["close"],
                "minute_count": len(bars),
                "volume": volume,
                "vwap": vwap,
                "contract_count": 0,
                "source": next(iter(sources)) if len(sources) == 1 else "mixed",
            }
        )
    return result


class TelegramRejected(RuntimeError):
    """Telegram responded with an explicit rejection."""


class TelegramUnavailable(RuntimeError):
    """Telegram did not confirm delivery."""


class Telegram:
    def __init__(self, client: httpx.AsyncClient, api_token: str):
        self.client = client
        self.api_token = api_token

    async def call(self, method: str, *, data=None, files=None) -> Any:
        try:
            response = await self.client.post(
                f"/bot{self.api_token}/{method}", data=data, files=files
            )
            payload = response.json()
            if payload.get("ok") is False:
                raise TelegramRejected(f"Telegram API error {response.status_code}")
            if response.is_success and payload.get("ok") is True:
                return payload["result"]
        except (httpx.HTTPError, ValueError, KeyError, AttributeError):
            raise TelegramUnavailable("Telegram did not confirm the response") from None
        raise TelegramUnavailable("Telegram did not confirm the response")

    async def updates(self, offset: int) -> list[dict]:
        return await self.call(
            "getUpdates",
            data={
                "offset": offset,
                "timeout": 25,
                "allowed_updates": '["message"]',
            },
        )

    async def message(self, chat: int, text: str) -> None:
        await self.call("sendMessage", data={"chat_id": chat, "text": text})

    async def photo(self, chat: int, png: bytes, caption: str) -> None:
        await self.call(
            "sendPhoto",
            data={"chat_id": chat, "caption": caption},
            files={"photo": ("signal.png", png, "image/png")},
        )

    async def photo_album(self, chat: int, pages: tuple[bytes, bytes], caption: str) -> None:
        media = [
            {"type": "photo", "media": "attach://market", "caption": caption},
            {"type": "photo", "media": "attach://risk"},
        ]
        await self.call(
            "sendMediaGroup",
            data={"chat_id": chat, "media": json.dumps(media, ensure_ascii=False)},
            files={
                "market": ("market.png", pages[0], "image/png"),
                "risk": ("risk.png", pages[1], "image/png"),
            },
        )
