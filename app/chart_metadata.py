"""Display metadata from MOEX ISS with verified fallback for common instruments."""

import asyncio
import logging
import time
from dataclasses import dataclass
from urllib.parse import quote

import httpx

from .moex import MoexClient

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class Security:
    name: str
    tick_size: float | None = None
    precision: int | None = None
    currency: str | None = None


# ISS board snapshots (2026-12-02). Continuous aliases are Collector series.
KNOWN = {
    "SI@CONT": Security("USD/RUB · непрерывный фьючерс Si", 1, 0, "RUB"),
    "BR@CONT": Security("Brent · непрерывный фьючерс", 0.01, 2, "USD"),
    "SiZ6@RTSX": Security("Si-12.26", 1, 0, "RUB"),
    "CRH7@RTSX": Security("CNY-3.27", 0.001, 3, "RUB"),
    "CNYRUB_TOM@CETS": Security("CNY/RUB TOM", 0.0005, 5, "RUB"),
    "ROSN@MISX": Security("Роснефть", 0.05, 2, "RUB"),
    "GAZP@MISX": Security("Газпром", 0.01, 2, "RUB"),
    "SBER@MISX": Security("Сбербанк", 0.01, 2, "RUB"),
    "GMKN@MISX": Security("Норникель", 0.02, 2, "RUB"),
}
BOARDS = {
    "RTSX": "futures/markets/forts/boards/RFUD",
    "MISX": "stock/markets/shares/boards/TQBR",
    "CETS": "currency/markets/selt/boards/CETS",
}


class InstrumentDirectory:
    def __init__(self) -> None:
        self.cache: dict[str, tuple[float, Security]] = {}
        self.lock = asyncio.Lock()

    async def lookup(self, symbols: list[str]) -> dict[str, Security]:
        now = time.monotonic()
        missing = [symbol for symbol in symbols if self._needs_lookup(symbol, now)]
        if missing:
            async with self.lock:
                missing = [symbol for symbol in missing if self._needs_lookup(symbol, now)]
                if missing:
                    await self._refresh(missing)
        return {
            symbol: self.cache.get(symbol, (0, KNOWN.get(symbol, Security(symbol.split("@")[0]))))[
                1
            ]
            for symbol in symbols
        }

    def _needs_lookup(self, symbol: str, now: float) -> bool:
        return (
            symbol not in KNOWN
            and symbol.rsplit("@", 1)[-1] in BOARDS
            and (symbol not in self.cache or self.cache[symbol][0] <= now)
        )

    async def _refresh(self, symbols: list[str]) -> None:
        client = MoexClient()
        slots = asyncio.Semaphore(8)

        async def fetch(symbol: str) -> None:
            code, mic = symbol.rsplit("@", 1)
            board = f"https://iss.moex.com/iss/engines/{BOARDS[mic]}"
            url = f"{board}/securities/{quote(code, safe='')}.json"
            try:
                async with slots:
                    response = await client.client.get(
                        url,
                        params={
                            "iss.only": "securities",
                            "iss.meta": "off",
                            "securities.columns": "SECID,SHORTNAME,MINSTEP,DECIMALS,CURRENCYID",
                        },
                        timeout=0.8,
                    )
                response.raise_for_status()
                table = response.json()["securities"]
                row = next(
                    (
                        dict(zip(table["columns"], item, strict=True))
                        for item in table["data"]
                        if item[0] == code
                    ),
                    {},
                )
                name = row.get("SHORTNAME") or code
                tick, precision, currency = (
                    row.get("MINSTEP"),
                    row.get("DECIMALS"),
                    row.get("CURRENCYID"),
                )
                value = Security(
                    name,
                    float(tick) if tick is not None and float(tick) > 0 else None,
                    precision if isinstance(precision, int) and 0 <= precision <= 12 else None,
                    "RUB" if currency == "SUR" else currency,
                )
                ttl = 21600 if row else 300
            except (httpx.HTTPError, KeyError, TypeError, ValueError):
                log.info("MOEX metadata unavailable for %s", symbol)
                value, ttl = Security(code), 60
            self.cache[symbol] = time.monotonic() + ttl, value

        try:
            async with asyncio.timeout(1.0):
                await asyncio.gather(*(fetch(symbol) for symbol in symbols))
        except TimeoutError:
            for symbol in symbols:
                if symbol not in self.cache:
                    self.cache[symbol] = time.monotonic() + 60, Security(symbol.split("@")[0])
        finally:
            await client.close()
