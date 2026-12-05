"""Build and deliver Premium V4 reports using the existing worker and SQLite database."""

import asyncio
import json
import re
from dataclasses import asdict, replace
from datetime import UTC, datetime, timedelta
from uuid import uuid4
from zoneinfo import ZoneInfo

import httpx
from playwright.async_api import Error as BrowserError

from finam_mcp.analytics import parse_timestamp

from .clients import Collector, Telegram, TelegramRejected, TelegramUnavailable
from .hsv import HORIZONS, fingerprint, outcome, similarity, summarize
from .recommendation import TradeTerms
from .report_config import ReportConfig
from .reports.market import build_report, fetch_premium_snapshot
from .reports.renderer import STATUS_LABELS, number, render_pdf, render_png
from .reports.schema import PremiumReport, PremiumSnapshot, PremiumTerms
from .store import Store


class ReportRenderError(RuntimeError):
    """Report could not be rendered."""


class PremiumReports:
    def __init__(
        self,
        store: Store,
        collector: Collector,
        telegram: Telegram,
        config: ReportConfig,
        mcp_health_url: str | None,
    ):
        self.store = store
        self.collector = collector
        self.telegram = telegram
        self.config = config
        self.mcp_health_url = mcp_health_url

    @staticmethod
    def report(snapshot, previous, options, report_id):
        return replace(
            build_report(
                snapshot, previous, PremiumTerms(**options["terms"]), **options["analysis"]
            ),
            report_id=report_id,
            historical_validation=options.get("historical_validation"),
        )

    async def validate_history(self, snapshot, report):
        current = fingerprint(snapshot, report)
        if current is None:
            return {"status": "DATA_UNAVAILABLE", "source": "Нет сопоставимого сценария"}
        candidates = []
        seen = set()
        for row in self.store.historical_analyses(snapshot.symbol):
            old = PremiumSnapshot.from_json(row["snapshot"])
            if (
                not snapshot.generated_at - timedelta(days=90)
                <= old.generated_at
                < snapshot.generated_at
            ):
                continue
            if old.data_id in seen:
                continue
            seen.add(old.data_id)
            options = json.loads(row["options"])
            previous = PremiumSnapshot.from_json(row["previous"]) if row["previous"] else None
            historical = fingerprint(old, self.report(old, previous, options, "historical"))
            if historical is None:
                continue
            score = similarity(current, historical)
            if score is not None and score >= 0.8:
                candidates.append((score, historical))
        # Select non-overlapping observation windows without looking at outcomes.
        selected = []
        windows = []
        for score, historical in sorted(candidates, key=lambda item: (-item[0], item[1]["time"])):
            start = parse_timestamp(historical["time"]).replace(second=0, microsecond=0)
            start += timedelta(minutes=1)
            end = start + timedelta(minutes=HORIZONS[-1])
            if end > snapshot.generated_at:
                continue
            if any(start < other_end and end > other_start for other_start, other_end in windows):
                continue
            windows.append((start, end))
            selected.append((score, historical, start, end))
            if len(selected) == 100:
                break

        semaphore = asyncio.Semaphore(4)

        async def evaluate(item):
            score, historical, start, end = item
            async with semaphore:
                try:
                    bars = await self.collector.historical_minutes(snapshot.symbol, start, end)
                    result = outcome(historical, bars, snapshot.generated_at)
                except (httpx.HTTPError, ValueError, KeyError, TypeError, OSError):
                    return None
            if result is None:
                return None
            return {**result, "similarity": score, "time": historical["time"]}

        results = await asyncio.gather(*(evaluate(item) for item in selected))
        matches = [item for item in results if item is not None]
        result = summarize(matches)
        result["candidates"] = len(candidates)
        result["selected"] = len(selected)
        result["excluded"] = len(selected) - len(matches)
        return result

    def buttons(self, report_id: str) -> list[list[dict]]:
        config = self.config
        actions = [{"text": "Обновить анализ", "callback_data": f"r:{report_id}"}]
        if config.pdf_enabled and config.format != "pdf":
            actions.append({"text": "Получить PDF", "callback_data": f"p:{report_id}"})
        result = [actions]
        if config.chart_url:
            result.append([{"text": "Открыть график", "url": config.chart_url}])
        return result

    @staticmethod
    def caption(report: PremiumReport, timezone: str, reason: str) -> str:
        value = report.generated_at.astimezone(ZoneInfo(timezone))
        zone = "МСК" if timezone == "Europe/Moscow" else timezone
        label = STATUS_LABELS[report.status][0]
        if report.status == "WAIT" and report.side:
            label = f"WAIT → {report.side}"
        elif report.status == "ENTRY CONFIRMED":
            label = f"{label} · {report.side}"
        lines = [
            f"FINAM COLLECTOR | {report.symbol}",
            f"Цена: {number(report.price)} · {report.freshness}",
            f"Сигнал: {label}",
            report.summary,
        ]
        if report.trade:
            lines.append("Уровни входа, SL и TP — в отчёте.")
            if report.trade.net_rr is not None:
                lines.append(f"Net R/R до TP2: {number(report.trade.net_rr)}")
        if reason:
            lines.append(reason)
        lines.append(f"{value:%d.%m.%Y %H:%M} {zone}")
        return "\n".join(lines)

    async def render(self, report, options, format):
        renderer = render_pdf if format == "pdf" else render_png
        try:
            return await renderer(report, **options["layout"])
        except (BrowserError, OSError, RuntimeError) as exc:
            raise ReportRenderError("Не удалось сформировать отчёт.") from exc

    async def send(
        self,
        chat: int,
        symbol: str,
        *,
        group: bool = False,
        rule: str = "",
        override: TradeTerms | PremiumTerms | None = None,
        now: datetime | None = None,
    ) -> str:
        config = self.config
        terms = PremiumTerms(
            config.quantity, config.fee_rate, config.rub_per_point, config.slippage
        )
        if isinstance(override, PremiumTerms):
            terms = override
        elif override:
            terms = PremiumTerms(
                override.quantity,
                override.fee_percent / 100,
                override.rub_per_point,
                config.slippage,
            )
        snapshot = await fetch_premium_snapshot(
            self.collector,
            symbol,
            now or datetime.now(UTC),
            self.mcp_health_url,
            chart_timeframe=config.timeframe,
        )
        previous_json = self.store.previous_analysis(symbol) if config.compare_previous else None
        previous = PremiumSnapshot.from_json(previous_json) if previous_json else None
        options = {
            "terms": asdict(terms),
            "analysis": {"candle_count": config.candle_count, "volume_count": config.volume_count},
            "layout": {
                "width": config.width,
                "timezone": config.timezone,
                "show_commission": config.show_commission,
            },
        }
        report_id = uuid4().hex[:16]
        report = self.report(snapshot, previous, options, report_id)
        if rule and report.freshness != "Свежие":
            return "skipped"
        try:
            options["historical_validation"] = await asyncio.wait_for(
                self.validate_history(snapshot, report), timeout=12
            )
        except (ValueError, KeyError, TypeError, OSError, TimeoutError):
            options["historical_validation"] = {
                "status": "CALCULATION_ERROR",
                "source": "HSV недоступен",
            }
        report = replace(report, historical_validation=options["historical_validation"])
        content = await self.render(report, options, config.format)
        self.store.save_analysis(
            report_id,
            symbol,
            chat,
            snapshot.to_json(),
            previous_json,
            json.dumps(options),
        )
        key = snapshot.data_id
        if group and not self.store.claim_publication(chat, key, report_id):
            status = self.store.get_publication_status(chat, key)
            return "duplicate" if status == "sent" else status

        buttons = self.buttons(report_id)
        caption = self.caption(report, config.timezone, rule)
        filename = f"finam-{report_id}.{config.format}"
        state = "sent"
        try:
            if config.format == "pdf":
                await self.telegram.document(
                    chat, content, filename, "application/pdf", caption, buttons=buttons
                )
            elif config.png_as_document or len(content) > 10_000_000:
                await self.telegram.document(
                    chat, content, filename, "image/png", caption, buttons=buttons
                )
            else:
                await self.telegram.photo(chat, content, caption, buttons=buttons)
        except TelegramRejected:
            state = "failed"
            raise
        except TelegramUnavailable:
            state = "uncertain"
            raise
        finally:
            if group:
                # A cancelled or interrupted upload leaves the claim pending for review.
                if state != "sent":
                    self.store.publication_status(chat, key, state)
        if group:
            self.store.publication_status(chat, key, "sent")
        return "sent"

    async def callback(self, chat: int, callback_id: str, data: str, *, group: bool) -> None:
        match = re.fullmatch(r"([rp]):([0-9a-f]{16})", data)
        row = self.store.get_analysis(match[2], chat) if match else None
        if row is None:
            await self.telegram.acknowledge(callback_id, "Отчёт недоступен.")
            return
        snapshot = PremiumSnapshot.from_json(row["snapshot"])
        options = json.loads(row["options"])
        if match[1] == "r":
            await self.telegram.acknowledge(callback_id, "Проверяю данные…")
            terms = PremiumTerms(**options["terms"])
            await self.send(chat, snapshot.symbol, group=group, override=terms)
            return

        if not self.config.pdf_enabled:
            await self.telegram.acknowledge(callback_id, "Экспорт PDF отключён.")
            return
        await self.telegram.acknowledge(callback_id, "Готовлю PDF…")
        previous = PremiumSnapshot.from_json(row["previous"]) if row["previous"] else None
        report = self.report(snapshot, previous, options, row["report_id"])
        pdf = await self.render(report, options, "pdf")
        await self.telegram.document(chat, pdf, f"finam-{report.report_id}.pdf", "application/pdf")
