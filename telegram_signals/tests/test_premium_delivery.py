"""Premium report delivery through the existing Telegram update entry point."""

from dataclasses import replace
from datetime import timedelta
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

from telegram_signals import report_service
from telegram_signals.bot import Bot
from telegram_signals.clients import TelegramUnavailable
from telegram_signals.report_config import ReportConfig
from telegram_signals.report_service import PremiumReports
from telegram_signals.store import Store
from telegram_signals.tests.premium_fixtures import NOW, SYMBOL, snapshot

ADMIN, GROUP = 15, -10035
PNG = b"demo-png"
PDF = b"demo-pdf"


@pytest.fixture
def worker(monkeypatch, tmp_path):
    store = Store(tmp_path / "signals.sqlite3")
    telegram = AsyncMock()
    collector = AsyncMock()
    collector.symbols.return_value = {SYMBOL}
    current = snapshot(NOW, NOW, 1)
    fetch = AsyncMock(return_value=current)
    png = AsyncMock(return_value=PNG)
    pdf = AsyncMock(return_value=PDF)
    monkeypatch.setattr(report_service, "fetch_premium_snapshot", fetch)
    monkeypatch.setattr(report_service, "render_png", png)
    monkeypatch.setattr(report_service, "render_pdf", pdf)
    config = ReportConfig(chart_url="https://collector.example/chart")
    reports = PremiumReports(store, collector, telegram, config, None)
    return Bot(store, collector, telegram, {ADMIN}, GROUP, reports=reports), fetch, png, pdf


def command(text):
    return {
        "message": {"chat": {"id": ADMIN, "type": "private"}, "from": {"id": ADMIN}, "text": text}
    }


def callback(data, *, actor=ADMIN, chat=ADMIN):
    return {
        "callback_query": {
            "id": "test",
            "from": {"id": actor},
            "data": data,
            "message": {"chat": {"id": chat, "type": "private"}},
        }
    }


@pytest.mark.asyncio
async def test_manual_report_and_frozen_pdf(worker):
    bot, fetch, png, pdf = worker
    await bot.handle(command("/recomendation SiZ6 2 0,1 1"))
    photo = bot.telegram.photo.await_args
    assert photo.args[:2] == (ADMIN, PNG)
    buttons = photo.kwargs["buttons"]
    assert buttons[1][0]["url"] == "https://collector.example/chart"
    pdf_data = buttons[0][1]["callback_data"]
    await bot.handle(callback(pdf_data, actor=19))
    await bot.handle(callback(pdf_data, chat=GROUP))
    pdf.assert_not_awaited()

    fetch.return_value = snapshot(NOW + timedelta(minutes=10), NOW, -1)
    await bot.handle(callback(pdf_data))
    fetch.assert_awaited_once()
    assert png.await_args == pdf.await_args
    assert bot.telegram.document.await_args.args[:2] == (ADMIN, PDF)

    await bot.handle(callback(buttons[0][0]["callback_data"]))
    assert fetch.await_count == 2
    assert png.await_args.args[0].previous_at == NOW


@pytest.mark.asyncio
async def test_group_deduplicates_and_preserves_uncertain_state(worker):
    bot, _, _, _ = worker
    reports = bot.reports
    await bot.handle(command("/publish_report SiZ6"))
    await bot.handle(command("/publish_report SiZ6"))
    bot.telegram.photo.assert_awaited_once()
    assert bot.telegram.photo.await_args.args[0] == GROUP

    assert await reports.send(GROUP, SYMBOL, group=True) == "duplicate"
    other_group = -10036
    bot.telegram.photo.side_effect = TelegramUnavailable
    with pytest.raises(TelegramUnavailable):
        await reports.send(other_group, SYMBOL, group=True)
    reopened = PremiumReports(
        Store(bot.store.path), bot.collector, bot.telegram, reports.config, None
    )
    assert await reopened.send(other_group, SYMBOL, group=True) == "uncertain"
    assert bot.telegram.photo.await_count == 2


@pytest.mark.asyncio
async def test_hms_uses_continuous_history_even_when_hsv_rejects(worker, monkeypatch):
    bot, _, png, _ = worker
    service = bot.reports
    service.config = replace(service.config, hms_enabled=True)
    service.validate_history = AsyncMock(
        return_value={
            "status": "DATA_UNAVAILABLE",
            "reason_code": "INVALID_PLAN_GEOMETRY",
        }
    )
    monkeypatch.setenv("RESEARCH_API_TOKEN", "public-fixture-" + "0" * 24)
    upstream = Mock()
    upstream.json.return_value = {"status": "COMPLETE", "result": {"status": "COMPLETE"}}
    service.collector.client.post.return_value = upstream
    await service.send(ADMIN, SYMBOL)
    post = service.collector.client.post.await_args
    assert post.args == ("/api/research/market-similarity",)
    assert post.kwargs["json"]["symbol"] == "SI@CONT"
    assert post.kwargs["json"]["observed_price"] is not None
    report = png.await_args.args[0]
    assert report.historical_validation["reason_code"] == "INVALID_PLAN_GEOMETRY"
    assert report.historical_similarity["status"] == "COMPLETE"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("http_status", "reason"),
    [
        (401, "HMS_BACKEND_UNAUTHORIZED"),
        (404, "HMS_ROUTE_OR_RESULT_NOT_FOUND"),
        (503, "HMS_BACKEND_UNAVAILABLE"),
    ],
)
async def test_hms_reports_exact_transport_failure(
    worker, monkeypatch, caplog, http_status, reason
):
    bot, _, png, _ = worker
    service = bot.reports
    service.config = replace(service.config, hms_enabled=True)
    token = "public-fixture-" + "0" * 24
    monkeypatch.setenv("RESEARCH_API_TOKEN", token)
    request = httpx.Request("POST", "http://collector.test/api/research/market-similarity")
    response = httpx.Response(http_status, request=request)
    service.collector.client.post.return_value = response
    await service.send(ADMIN, SYMBOL)
    result = png.await_args.args[0].historical_similarity
    assert result["reason_code"] == reason
    assert result["http_status"] == http_status
    assert reason in caplog.text
    assert token not in caplog.text
