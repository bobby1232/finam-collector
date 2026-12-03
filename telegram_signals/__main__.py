"""Run one private Telegram worker per rules database."""

import asyncio
import logging
import os
import re
from pathlib import Path
from urllib.parse import urlsplit

import httpx

from .bot import Bot
from .clients import Collector, Telegram
from .report_config import ReportConfig
from .report_service import PremiumReports
from .store import Store


def configured_url(name: str, *, optional: bool = False) -> str:
    value = os.environ.get(name, "")
    if optional and not value:
        return ""
    parsed = urlsplit(value)
    if (
        parsed.scheme not in {"http", "https"}
        or not parsed.hostname
        or parsed.username
        or parsed.password
        or parsed.query
        or parsed.fragment
    ):
        raise SystemExit(f"Set {name} to an HTTP(S) URL without credentials.")
    return value


async def main() -> None:
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "")
    if not re.fullmatch(r"[0-9]+:[A-Za-z0-9_-]+", token):
        raise SystemExit("Set TELEGRAM_BOT_TOKEN through the runtime secret store.")
    try:
        admins = {int(item) for item in os.environ.get("TELEGRAM_ADMIN_IDS", "").split(",")}
        raw_group = os.environ.get("TELEGRAM_SIGNALS_CHAT_ID")
        group = int(raw_group) if raw_group else None
    except ValueError:
        raise SystemExit("Configure numeric Telegram admin IDs and optional group ID.") from None
    if not admins or min(admins) <= 0 or (group is not None and group >= 0):
        raise SystemExit("Admin IDs must be positive. The Telegram group ID must be negative.")

    collector_url = configured_url("COLLECTOR_URL")
    mcp_health_url = configured_url("MCP_HEALTH_URL", optional=True)

    try:
        report_config = ReportConfig.from_env()
    except ValueError as exc:
        raise SystemExit(str(exc)) from None

    store = Store(Path(os.environ.get("SIGNALS_DB_PATH", "/data/signals.sqlite3")))
    async with (
        httpx.AsyncClient(base_url=collector_url, timeout=12, trust_env=False) as market,
        httpx.AsyncClient(
            base_url="https://api.telegram.org", timeout=35, trust_env=False
        ) as telegram,
        asyncio.TaskGroup() as tasks,
    ):
        collector = Collector(market)
        client = Telegram(telegram, token)
        reports = PremiumReports(store, collector, client, report_config, mcp_health_url)
        bot = Bot(store, collector, client, admins, group, mcp_health_url, reports)
        tasks.create_task(bot.run_admin())
        tasks.create_task(bot.run_signals())


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s %(message)s")
    # HTTP request URLs contain the Telegram token.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    asyncio.run(main())
