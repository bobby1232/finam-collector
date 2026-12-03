from datetime import UTC, datetime, timedelta
from io import BytesIO

import httpx
import pytest
from PIL import Image

from telegram_signals.bot import Bot
from telegram_signals.card import render
from telegram_signals.clients import Collector, Telegram, TelegramUnavailable
from telegram_signals.rules import evaluate, metrics, parse_rule
from telegram_signals.store import Store

NOW = datetime(2026, 12, 2, 12, 30, 30, tzinfo=UTC)
SYMBOL = "SI@CONT"
GROUP = -10012345
ADMIN = 123


def candles(now=NOW, close=110, *, incomplete_previous=False):
    first = now.replace(second=0, microsecond=0) - timedelta(minutes=24)
    bars = []
    for index in range(25):
        when = (first + timedelta(minutes=index)).isoformat()
        value = close if index == 23 else 100 + index * 0.1
        bars.append(
            dict(
                timestamp=when,
                first_minute=when,
                last_minute=when,
                open=value - 1,
                high=value + 1,
                low=value - 2,
                close=value,
                minute_count=0 if index == 23 and incomplete_previous else 1,
                volume=500,
                vwap=value - 0.5,
                contract_count=1,
                source="finam",
            )
        )
    return bars


class Harness:
    def __init__(self):
        self.bars = candles()
        self.requests = []
        self.failure = None

    def market(self, request):
        if request.url.path == "/api/instruments":
            return httpx.Response(
                200,
                json={
                    "instruments": [{"symbol": SYMBOL, "timeframe": "TIME_FRAME_M1"}],
                },
            )
        return httpx.Response(200, json={"symbol": SYMBOL, "interval": "1m", "bars": self.bars})

    def telegram(self, request):
        self.requests.append((request.url.path.rsplit("/", 1)[-1], request.content))
        if self.failure == "rejected":
            return httpx.Response(403, json={"ok": False})
        if self.failure == "unknown":
            raise httpx.ReadTimeout("Transport failed", request=request)
        return httpx.Response(200, json={"ok": True, "result": {"message_id": 1}})


@pytest.fixture
async def harness(tmp_path):
    api = Harness()
    store = Store(tmp_path / "signals.sqlite3")
    async with (
        httpx.AsyncClient(
            base_url="http://collector", transport=httpx.MockTransport(api.market)
        ) as market,
        httpx.AsyncClient(
            base_url="https://api.telegram.org", transport=httpx.MockTransport(api.telegram)
        ) as telegram,
    ):
        bot = Bot(store, Collector(market), Telegram(telegram, "fixture"), {ADMIN}, GROUP)
        yield api, store, bot


def enable(store, expression="close > ema20 & volume >= 500"):
    rule = store.save_rule(parse_rule(SYMBOL, "1m", "Тест", expression))
    assert store.toggle(rule, True, NOW - timedelta(minutes=2))
    return rule


def test_rule_combines_indicators_and_preserves_threshold():
    rule = parse_rule(SYMBOL, "1m", "Тест", "close>ema20 & rsi14 <= 99.12345678")
    checked = evaluate(rule, {"close": 102, "ema20": 101, "rsi14": None})
    assert [item.passed for item in checked] == [True, None]
    assert rule.expression == "close > ema20 & rsi14 <= 99.12345678"
    with pytest.raises(ValueError):
        parse_rule(SYMBOL, "1m", "Тест", "close > inf")


async def test_closed_buy_signal_sends_png_to_group_and_no_duplicate(harness):
    api, store, bot = harness
    enable(store)
    await bot.scan(NOW)
    await bot.scan(NOW)
    assert len(api.requests) == 1
    method, payload = api.requests[0]
    assert method == "sendPhoto"
    assert str(GROUP).encode() in payload
    assert b"\x89PNG\r\n\x1a\n" in payload
    assert [entry["status"] for entry in store.deliveries()] == ["sent"]


async def test_rule_must_reset_before_sending_another_signal(harness):
    api, store, bot = harness
    enable(store)
    for minute, value in ((0, 110), (1, 115), (2, 90), (3, 110)):
        now = NOW + timedelta(minutes=minute)
        api.bars = candles(now, value)
        await bot.scan(now)
    assert len(api.requests) == 2


async def test_skips_disabled_enabling_backfill_partial_and_stale(harness):
    api, store, bot = harness
    rule = store.save_rule(parse_rule(SYMBOL, "1m", "Тест", "close > 100"))
    await bot.scan(NOW)
    store.toggle(rule, True, NOW)
    await bot.scan(NOW)
    for now, data in (
        (NOW + timedelta(minutes=3), candles(incomplete_previous=True)),
        (NOW + timedelta(minutes=5), candles()),
    ):
        api.bars = data
        await bot.scan(now)
    api.bars = candles(NOW + timedelta(minutes=6), incomplete_previous=True)
    await bot.scan(NOW + timedelta(minutes=6))
    assert not api.requests
    assert not store.deliveries()


@pytest.mark.parametrize(("failure", "label"), [("rejected", "failed"), ("unknown", "uncertain")])
async def test_telegram_failure_has_no_automatic_duplicate(harness, failure, label):
    api, store, bot = harness
    enable(store)
    api.failure = failure
    await bot.scan(NOW)
    await bot.scan(NOW)
    assert len(api.requests) == 1
    assert store.deliveries()[0]["status"] == label


async def test_telegram_token_does_not_leak_in_transport_errors(harness):
    api, _, bot = harness
    api.failure = "unknown"
    with pytest.raises(TelegramUnavailable) as error:
        await bot.telegram.message(ADMIN, "test")
    assert "fixture" not in str(error.value)
    assert error.value.__cause__ is None


async def test_admin_commands_only_in_private_chat(harness):
    api, store, bot = harness

    async def command(text, sender=ADMIN, private=True):
        await bot.handle(
            {
                "message": {
                    "from": {"id": sender},
                    "chat": {
                        "id": sender if private else GROUP,
                        "type": "private" if private else "supergroup",
                    },
                    "text": text,
                }
            }
        )

    add = '/rule SI@CONT 1m "Тест" close > ema20 & volume >= 500'
    await command(add, sender=ADMIN + 1)
    await command(add, private=False)
    assert not store.list_rules()
    assert not api.requests
    await command(add)
    rules = store.list_rules()
    assert len(rules) == 1 and not rules[0].enabled
    await command("/rules SI@CONT 1")
    assert b"SI%40CONT" in api.requests[-1][1]
    await command(f"/disable {rules[0].id}")
    await command(f"/enable {rules[0].id}")
    assert store.list_rules()[0].enabled
    api.bars = candles(datetime.now(UTC))
    await command(f"/preview {rules[0].id}")
    method, payload = api.requests[-1]
    assert method == "sendPhoto" and b"\x89PNG" in payload
    assert str(GROUP).encode() not in payload


def test_card_is_valid_png():
    bars = candles()[:-1]
    rule = parse_rule(SYMBOL, "1m", "Пример условия", "close > ema20")
    values = metrics(bars)
    png = render(rule, bars, values, evaluate(rule, values), preview=True)
    with Image.open(BytesIO(png)) as image:
        assert image.size == (1100, 828)
        image.verify()


def test_database_claim_is_durable_and_old_rule_revision_cannot_send(tmp_path):
    path = tmp_path / "signals.sqlite3"
    store = Store(path)
    rule_id = enable(store)
    first = store.get_rule(rule_id)
    now = int(NOW.timestamp())
    assert first and store.claim(first, now - 80, now - 20, True, now)
    reopened = Store(path)
    assert reopened.claim(first, now - 80, now - 20, True, now) is None
    changed = parse_rule(SYMBOL, "1m", "Тест", "close > 999")
    assert reopened.save_rule(changed) == rule_id
    assert reopened.claim(first, now + 60, now + 120, True, now + 140) is None
    assert reopened.deliveries()[0]["status"] == "pending"


async def test_legacy_collector_uses_unsampled_minute_window_and_keeps_null_volume():
    raw = candles()
    raw[-3]["volume"] = None

    def legacy(request):
        if request.url.path == "/api/analytics/candles":
            return httpx.Response(404, json={"detail": "Not Found"})
        assert request.url.path == "/bars"
        assert request.url.params["limit"] == "500"
        return httpx.Response(
            200, json={"symbol": SYMBOL, "timeframe": "TIME_FRAME_M1", "bars": list(reversed(raw))}
        )

    async with httpx.AsyncClient(
        base_url="http://collector", transport=httpx.MockTransport(legacy)
    ) as client:
        market = Collector(client)
        minutes = await market.bars(SYMBOL, "1m", NOW)
        bars = await market.bars(SYMBOL, "5m", NOW)

    assert len(minutes) == len(raw) - 1
    assert bars[-1]["minute_count"] == 5
    assert bars[-1]["open"] == raw[-6]["open"]
    assert bars[-1]["close"] == raw[-2]["close"]
    assert bars[-1]["volume"] is None and bars[-1]["vwap"] is None
