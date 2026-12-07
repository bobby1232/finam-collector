"""Build and deliver Premium V4 reports using the existing worker and SQLite database."""

import asyncio
import json
import logging
import os
import re
from collections import Counter
from dataclasses import asdict, replace
from datetime import UTC, datetime, timedelta
from time import monotonic
from uuid import uuid4
from zoneinfo import ZoneInfo

import httpx
from playwright.async_api import Error as BrowserError

from finam_mcp.analytics import parse_timestamp

from .clients import Collector, Telegram, TelegramRejected, TelegramUnavailable
from .hsv import (
    REPLAY_BACKEND_ERRORS,
    REPLAY_EMPTY_REASONS,
    VERSION,
    fingerprint_with_reason,
    first_minute,
    si_history_symbol,
    similarity_with_reason,
    summarize,
)
from .recommendation import TradeTerms
from .report_config import ReportConfig, historical_lookback_days
from .reports.market import build_report, fetch_premium_snapshot
from .reports.renderer import STATUS_LABELS, number, render_pdf, render_png
from .reports.schema import PremiumReport, PremiumSnapshot, PremiumTerms
from .store import Store

LOG = logging.getLogger(__name__)
HMS_RESEARCH_ERRORS = {
    "HMS_STORE_UNINSTALLED",
    "HMS_INVALID_RESEARCH",
    "HMS_RESEARCH_ERROR",
    "HMS_DATABASE_TIMEOUT",
    "HMS_SCHEMA_INCOMPATIBLE",
    "HMS_DATABASE_UNAVAILABLE",
}


def hsv_failure(code, request_id, started, http_status=None, error_class=None):
    fields = {
        "reason_code": code,
        "request_id": request_id,
        "http_status": http_status,
        "elapsed_ms": round((monotonic() - started) * 1000),
    }
    LOG.warning(
        "%s",
        json.dumps(
            {
                "event": "hsv_worker_request_failed",
                **fields,
                "error_class": error_class,
            }
        ),
    )
    return {"status": "CALCULATION_ERROR", "source": "HSV недоступен", **fields}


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
            historical_similarity=options.get("historical_similarity"),
        )

    async def validate_history(self, snapshot, report, *, request_id=None):
        request_id = request_id or uuid4().hex
        current, reason = fingerprint_with_reason(snapshot, report)
        history_symbol = si_history_symbol(snapshot.symbol)
        unavailable = {
            "status": "DATA_UNAVAILABLE",
            "source": "Нет сопоставимого сценария",
            "reason_code": reason,
        }
        if not history_symbol or snapshot.is_demo:
            return unavailable
        params = {"symbol": history_symbol, "as_of": snapshot.generated_at.isoformat()}
        # Without a current scenario, read coverage without filtering the archive.
        if current is not None:
            params.update(side=current["side"], status=current["status"])
        response = await self.collector.client.get(
            "/api/hsv/candidates",
            headers={"X-Request-ID": request_id},
            params=params,
        )
        if current is None and response.status_code == 422:
            return unavailable  # Compatibility with a Collector that requires scenario filters.
        response.raise_for_status()
        payload = response.json()
        if not isinstance(payload, dict) or not isinstance(payload.get("version"), str):
            raise ValueError("Invalid HSV response envelope")
        if payload["version"] != VERSION:
            return {
                "status": "DATA_UNAVAILABLE",
                "source": "HSV · несовместимая витрина",
                "reason_code": "INCOMPATIBLE_REPLAY",
                "request_id": request_id,
            }
        coverage = payload.get("coverage")
        if (
            payload.get("symbol") != history_symbol
            or not isinstance(coverage, dict)
            or type(coverage.get("days")) is not int
            or coverage["days"] < 0
            or not isinstance(payload.get("rows"), list)
        ):
            raise ValueError("Invalid HSV response payload")
        if current is None:
            diagnostics = dict(payload.get("diagnostics") or {})
            diagnostics["scope_candidates"] = diagnostics.get("scenarios")
            return {
                **unavailable,
                "coverage": coverage,
                "diagnostics": diagnostics,
                "worker": payload.get("worker"),
                "request_id": request_id,
            }
        candidates = []
        excluded_by_filter = Counter()
        for row in payload["rows"]:
            historical = row["profile"]
            at = parse_timestamp(historical["time"])
            end = parse_timestamp(row["outcome_available_at"])
            if (
                not snapshot.generated_at - timedelta(days=historical_lookback_days())
                <= at
                < snapshot.generated_at
            ):
                excluded_by_filter["OUTSIDE_LOOKBACK"] += 1
                continue
            if end > snapshot.generated_at:
                excluded_by_filter["OUTCOME_NOT_AVAILABLE_AS_OF"] += 1
                continue
            score, reason = similarity_with_reason(current, historical)
            if score is not None and score >= 0.8:
                candidates.append(
                    (score, historical, row["outcome"], end, row.get("outcome_reason"))
                )
            else:
                excluded_by_filter[reason or "BELOW_SIMILARITY_THRESHOLD"] += 1
        matches = []
        windows = []
        excluded = 0
        outcome_exclusions = Counter()
        for score, historical, result, end, reason in sorted(
            candidates, key=lambda item: (-item[0], item[1]["time"])
        ):
            if len(windows) >= 500:
                outcome_exclusions["SAMPLE_LIMIT"] += 1
                continue
            start = first_minute(parse_timestamp(historical["time"]))
            if any(start < right and end > left for left, right in windows):
                outcome_exclusions["OVERLAP"] += 1
                continue
            windows.append((start, end))
            if result is None:
                excluded += 1
                outcome_exclusions[reason or "INVALID_OUTCOME_UNCLASSIFIED"] += 1
                continue
            matches.append({**result, "similarity": score, "time": historical["time"]})
        result = summarize(matches)
        result["candidates"] = len(candidates)
        result["coverage"] = payload["coverage"]
        result["selected"] = len(windows)
        result["excluded"] = excluded
        result["history_symbol"] = current["history_symbol"]
        result["request_id"] = request_id
        result["worker"] = payload.get("worker")
        result["diagnostics"] = {
            **(payload.get("diagnostics") or {}),
            "scope_candidates": len(payload["rows"]),
            "filtered": len(candidates),
            "valid": len(matches),
            "excluded_by_filter": dict(excluded_by_filter),
            "excluded_outcomes": dict(outcome_exclusions),
        }
        backend_reason = payload.get("reason_code")
        if isinstance(backend_reason, str) and backend_reason in REPLAY_EMPTY_REASONS:
            result["reason_code"] = backend_reason
        elif not payload["coverage"]["days"]:
            result["reason_code"] = "NO_REPLAY_COVERAGE"
        elif not payload["rows"]:
            result["reason_code"] = "NO_HISTORICAL_SCENARIOS"
        elif not candidates:
            result["reason_code"] = "NO_SIMILAR_SCENARIOS"
        elif not matches:
            result["reason_code"] = "NO_VALID_OUTCOME_WINDOWS"
        elif len(matches) < 30:
            result["reason_code"] = "INSUFFICIENT_VALID_SAMPLE"
        if result["status"] == "VALIDATED":
            result["status"] = "APPROXIMATE_RECONSTRUCTION"
        return result

    async def research_history(self, snapshot):
        started = monotonic()
        research_id = None

        def failure(reason, status="DATA_UNAVAILABLE", http_status=None, error_class=None):
            elapsed = round((monotonic() - started) * 1000)
            LOG.warning(
                "HMS report reason=%s symbol=%s research_id=%s "
                "http_status=%s class=%s elapsed_ms=%s",
                reason,
                snapshot.symbol,
                research_id,
                http_status,
                error_class,
                elapsed,
            )
            return {
                "status": status,
                "reason_code": reason,
                "research_id": research_id,
                "http_status": http_status,
                "elapsed_ms": elapsed,
            }

        token = os.environ.get("RESEARCH_API_TOKEN", "")
        if len(token) < 32:
            return failure("HMS_REPORT_TOKEN_UNCONFIGURED")
        path = "/api/research/market-similarity"
        headers = {"Authorization": f"Bearer {token}"}
        try:
            async with asyncio.timeout(10):
                response = await self.collector.client.post(
                    path,
                    headers=headers,
                    json={
                        "symbol": si_history_symbol(snapshot.symbol) or snapshot.symbol,
                        "as_of": snapshot.generated_at.isoformat(),
                        "observed_price": snapshot.price,
                        "horizons": ["15m", "60m", "180m", "300m"],
                        "price_barriers": [100, 200, 300, 500],
                        "top_n": 0,
                    },
                )
                response.raise_for_status()
                result = response.json()
                research_id = result.get("research_id")
                while result["status"] == "RUNNING":
                    if not research_id:
                        raise ValueError("Missing HMS research ID")
                    await asyncio.sleep(1)
                    response = await self.collector.client.get(
                        f"{path}/results/{research_id}", headers=headers
                    )
                    response.raise_for_status()
                    result = response.json()
                if result["status"] == "COMPLETE" and isinstance(result.get("result"), dict):
                    research = result["result"]
                    if research.get("reason_code"):
                        LOG.info(
                            "HMS report reason=%s symbol=%s research_id=%s",
                            research["reason_code"],
                            snapshot.symbol,
                            research_id,
                        )
                    return {**research, "research_id": research_id}
                if result["status"] not in {"DATA_UNAVAILABLE", "FAILED"}:
                    raise ValueError("Unexpected HMS status")
                reason = result.get("reason_code")
                return failure(
                    reason if reason in HMS_RESEARCH_ERRORS else "HMS_BACKEND_ERROR",
                    status=result["status"],
                )
        except (TimeoutError, httpx.TimeoutException) as error:
            return failure(
                "HMS_RESULT_WAIT_TIMEOUT" if research_id else "HMS_REQUEST_TIMEOUT",
                status="RUNNING" if research_id else "DATA_UNAVAILABLE",
                error_class=type(error).__name__,
            )
        except httpx.HTTPStatusError as error:
            status = error.response.status_code
            reason = {
                401: "HMS_BACKEND_UNAUTHORIZED",
                404: "HMS_ROUTE_OR_RESULT_NOT_FOUND",
                422: "HMS_REQUEST_REJECTED",
                429: "HMS_BACKEND_BUSY",
                503: "HMS_BACKEND_UNAVAILABLE",
            }.get(status, "HMS_HTTP_ERROR")
            try:
                detail = error.response.json().get("detail")
            except (ValueError, AttributeError):
                detail = None
            if status == 503 and detail == "Research API not configured":
                reason = "HMS_BACKEND_TOKEN_UNCONFIGURED"
            elif status == 422 and detail == "Symbol is not configured for HMSE":
                reason = "HMS_SYMBOL_UNCONFIGURED"
            elif status == 422 and detail == "as_of must be in the past":
                reason = "HMS_AS_OF_IN_FUTURE"
            return failure(reason, http_status=status, error_class=type(error).__name__)
        except httpx.RequestError as error:
            return failure("HMS_TRANSPORT_ERROR", error_class=type(error).__name__)
        except (ValueError, KeyError, TypeError, AttributeError) as error:
            return failure("HMS_RESPONSE_FORMAT", error_class=type(error).__name__)

    async def scenario_history(self, snapshot, report):
        request_id = uuid4().hex
        started = monotonic()
        try:
            return await asyncio.wait_for(
                self.validate_history(snapshot, report, request_id=request_id), timeout=12
            )
        except (TimeoutError, httpx.TimeoutException) as error:
            return hsv_failure(
                "HSV_REQUEST_TIMEOUT", request_id, started, error_class=type(error).__name__
            )
        except httpx.HTTPStatusError as error:
            code = "HSV_HTTP_ERROR"
            if error.response.status_code == 503:
                try:
                    detail = error.response.json()["detail"]
                    reason = detail["reason_code"]
                    if (
                        detail["request_id"] == request_id
                        and isinstance(reason, str)
                        and reason in REPLAY_BACKEND_ERRORS
                    ):
                        code = reason
                except (ValueError, KeyError, TypeError):
                    pass
            return hsv_failure(
                code, request_id, started, error.response.status_code, type(error).__name__
            )
        except (httpx.RequestError, OSError) as error:
            return hsv_failure(
                "HSV_TRANSPORT_ERROR", request_id, started, error_class=type(error).__name__
            )
        except (ValueError, KeyError, TypeError, AttributeError, OverflowError) as error:
            return hsv_failure(
                "HSV_RESPONSE_FORMAT", request_id, started, error_class=type(error).__name__
            )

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
        if config.hms_enabled:
            hsv, hms = await asyncio.gather(
                self.scenario_history(snapshot, report), self.research_history(snapshot)
            )
            options.update(historical_validation=hsv, historical_similarity=hms)
        else:
            options["historical_validation"] = await self.scenario_history(snapshot, report)
        report = replace(
            report,
            historical_validation=options["historical_validation"],
            historical_similarity=options.get("historical_similarity"),
        )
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
