from datetime import UTC, datetime, timedelta
from io import BytesIO

import httpx
import pytest
from PIL import Image

from telegram_signals.bot import Bot
from telegram_signals.clients import Collector, Telegram
from telegram_signals.recommendation import (
    DEFAULT_SYMBOL,
    Scenario,
    TradeTerms,
    compute_economics,
    fetch_report,
    parse_arguments,
)
from telegram_signals.recommendation_card import render_recommendation
from telegram_signals.store import Store

NOW = datetime(2026, 12, 2, 12, 35, tzinfo=UTC)


def example_market(now, *, stale=False, legacy=False, blocked=False):
    if stale:
        now -= timedelta(hours=4)

    def market(request):
        path = request.url.path
        if path == "/api/instruments":
            return httpx.Response(
                200,
                json={
                    "instruments": [{"symbol": DEFAULT_SYMBOL, "timeframe": "TIME_FRAME_M1"}],
                },
            )
        if path == "/health":
            return httpx.Response(
                200,
                json={
                    "status": "degraded",
                    "poll_seconds": 30,
                    "instruments": {"other": {"last_error": True}},
                },
            )
        if path == "/healthz":
            return httpx.Response(503, json={"status": "degraded"})
        if path == "/api/decision/si":
            return httpx.Response(
                200,
                json={
                    "symbol": DEFAULT_SYMBOL,
                    "generated_at": now.isoformat(),
                    "verdict": {"action": "NO_TRADE" if blocked else "LONG_BIAS"},
                },
            )
        if path.startswith("/api/chart/"):
            return httpx.Response(404)
        if legacy and path == "/api/analytics/candles":
            return httpx.Response(404)
        interval = request.url.params.get("interval", "1m")
        duration = {"1m": 60, "5m": 300, "15m": 900, "1h": 3600}[interval]
        clock = int(now.timestamp()) // duration * duration
        rows = []
        for i in range(61):
            level = 83_320 + i * 5 if interval != "1m" else 84_001
            stamp = datetime.fromtimestamp(clock - (60 - i) * duration, UTC).isoformat()
            rows.append(
                dict(
                    timestamp=stamp,
                    open=level,
                    high=level + 150,
                    low=level - 100,
                    close=level + 20,
                    volume=1500,
                )
            )
        return httpx.Response(
            200,
            json={
                "symbol": DEFAULT_SYMBOL,
                "interval": interval,
                "timeframe": "TIME_FRAME_M1",
                "bars": rows[-3:] if path == "/bars" else rows,
            },
        )

    return market


def test_fee_model_reproduces_reference_economics():
    terms = TradeTerms(69, 0.1, 1)
    result = compute_economics(Scenario(83_200, 83_200, 83_100, 83_500, 83_750), terms)
    assert result.gross == 37_950
    assert result.fee_at_target == pytest.approx(11_519.55)
    assert result.net == pytest.approx(26_430.45)
    assert result.loss_at_stop == pytest.approx(18_374.70)
    assert result.breakeven == pytest.approx(83_366.57, abs=0.01)
    assert parse_arguments("SiZ6 69 0,1 1") == ("SiZ6", terms)


async def test_report_supports_rollout_legacy_and_compiles_two_mobile_pages():
    async with httpx.AsyncClient(
        base_url="http://collector", transport=httpx.MockTransport(example_market(NOW, legacy=True))
    ) as client:
        report = await fetch_report(
            Collector(client),
            DEFAULT_SYMBOL,
            NOW,
            TradeTerms(1, 0.1, 1),
            "http://mcp/healthz",
        )
    assert report.decision == "ОЖИДАНИЕ / LONG"
    assert report.long.high < report.price
    assert report.long.stop < report.long.low <= report.long.high < report.long.target1
    assert report.short.target2 < report.short.target1 < report.short.low < report.short.stop
    assert report.snapshots["1h"]["ema50"] is not None
    assert dict(report.status)["MCP Ready"] == "Нет"
    assert report.economics is not None
    assert any("полноту" in issue for issue in report.limitations)
    for page in render_recommendation(report):
        with Image.open(BytesIO(page)) as png:
            assert png.width == 1040
            assert 800 <= png.height <= 1900
            assert png.getpixel((0, png.height - 1)) == (237, 242, 247)


@pytest.mark.parametrize("stale,blocked", [(True, False), (False, True)])
async def test_report_suppresses_scenarios_when_data_or_engine_blocks(stale, blocked):
    async with httpx.AsyncClient(
        base_url="http://collector",
        transport=httpx.MockTransport(example_market(NOW, stale=stale, blocked=blocked)),
    ) as client:
        report = await fetch_report(Collector(client), DEFAULT_SYMBOL, NOW, TradeTerms(1, 0.1, 1))
    assert report.long is report.short is report.economics is None
    assert report.decision == "ОЖИДАНИЕ"


async def test_recomendation_sends_two_photos_only_to_admin_and_leaves_rules_empty(tmp_path):
    sent = []

    def telegram(request):
        sent.append(request)
        return httpx.Response(200, json={"ok": True, "result": []})

    async with (
        httpx.AsyncClient(
            base_url="http://collector",
            transport=httpx.MockTransport(example_market(datetime.now(UTC))),
        ) as market,
        httpx.AsyncClient(
            base_url="https://api.telegram.org", transport=httpx.MockTransport(telegram)
        ) as transport,
    ):
        store = Store(tmp_path / "signals.sqlite3")
        bot = Bot(store, Collector(market), Telegram(transport, "fixture"), {41}, -10012345)
        for chat in [{"type": "supergroup", "id": -10012345}, {"type": "private", "id": 41}]:
            await bot.handle(
                {
                    "message": {
                        "from": {"id": 41},
                        "chat": chat,
                        "text": "/recomendation",
                    }
                }
            )
    assert len(sent) == 1 and sent[0].url.path.endswith("/sendMediaGroup")
    assert b'name="chat_id"\r\n\r\n41\r\n' in sent[0].content
    assert sent[0].content.count(b"\x89PNG\r\n\x1a\n") == 2
    assert not store.list_rules() and not store.deliveries()
