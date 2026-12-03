"""Private rule administration and scheduled group delivery."""

import asyncio
import logging
import shlex
from collections import defaultdict
from datetime import UTC, datetime, timedelta

import httpx

from finam_mcp.analytics import INTERVAL_SECONDS, parse_timestamp
from finam_mcp.market import MOSCOW, full_bucket

from .card import number, render
from .clients import Collector, Telegram, TelegramRejected, TelegramUnavailable
from .recommendation import fetch_report, parse_arguments, resolve_symbol
from .recommendation_card import render_recommendation
from .report_service import PremiumReports, ReportRenderError
from .rules import Rule, evaluate, metrics, parse_rule
from .store import Store

LOG = logging.getLogger(__name__)
DATA_ERRORS = (httpx.HTTPError, ValueError, KeyError, TypeError)
HELP = """Правила сигналов на покупку
/symbols — инструменты Collector
/rules [символ] [страница] — таблица правил
/rule SYMBOL TF "Название" условие & условие — сохранить правило
/enable ID и /disable ID — включить или выключить
/preview ID — PNG в личном чате
/analysis [символ] и /recomendation [символ] — разбор сценариев входа
/publish_report [символ] — отчёт в настроенную группу
/deliveries — журнал доставки

Интервалы: 1m, 5m, 15m, 1h.
Поля: close, volume, ema20, ema50, ema200, rsi14, atr14, vwap.
Операторы: >, >=, <, <=. Все условия через & должны выполняться."""


class Bot:
    def __init__(
        self,
        store: Store,
        collector: Collector,
        telegram: Telegram,
        admins: set[int],
        group: int | None,
        mcp_health_url: str | None = None,
        reports: PremiumReports | None = None,
    ):
        self.store = store
        self.collector = collector
        self.telegram = telegram
        self.admins = admins
        self.group = group
        self.mcp_health_url = mcp_health_url
        self.reports = reports

    async def scan(self, now: datetime | None = None) -> None:
        if self.group is None:
            return

        batches: dict[tuple[str, str], list[Rule]] = defaultdict(list)
        for rule in self.store.list_rules(active=True):
            batches[(rule.symbol, rule.interval)].append(rule)
        for (symbol, interval), rules in batches.items():
            current = now or datetime.now(UTC)
            try:
                bars = await self.collector.bars(symbol, interval, current)
                if not bars or not full_bucket(bars[-1], interval):
                    continue
                stamp = parse_timestamp(bars[-1]["timestamp"])
                close_time = stamp + timedelta(seconds=INTERVAL_SECONDS[interval])
            except DATA_ERRORS as exc:
                LOG.warning(
                    "Market data unavailable for %s / %s (%s)", symbol, interval, type(exc).__name__
                )
                continue

            if (current - close_time).total_seconds() > 180:
                continue
            values = metrics(bars)
            for rule in rules:
                checks = evaluate(rule, values)
                if any(check.passed is None for check in checks):
                    continue
                delivery = self.store.claim(
                    rule,
                    int(stamp.timestamp()),
                    int(close_time.timestamp()),
                    all(check.passed for check in checks),
                    int(current.timestamp()),
                )
                if delivery is None:
                    continue
                if self.reports:
                    await self.deliver_report(delivery, symbol, interval, rule, current)
                    continue
                try:
                    png = render(rule, bars, values, checks)
                except (OSError, ValueError, RuntimeError) as exc:
                    self.store.delivery(delivery, "failed")
                    LOG.error("Rendering failed for delivery %d (%s)", delivery, type(exc).__name__)
                    continue

                caption = (
                    f"Сигнал на покупку · {symbol} · {interval}\n"
                    f"{rule.name} · закрытие {number(values['close'])}\n"
                    f"{close_time.astimezone(MOSCOW):%d.%m.%Y %H:%M} МСК · сигнал #{delivery}"
                )
                try:
                    await self.telegram.photo(self.group, png, caption)
                except TelegramRejected:
                    self.store.delivery(delivery, "failed")
                    LOG.warning("Telegram rejected delivery %d", delivery)
                except TelegramUnavailable:
                    self.store.delivery(delivery, "uncertain")
                    LOG.warning("Telegram did not confirm delivery %d", delivery)
                else:
                    self.store.delivery(delivery, "sent")
                    LOG.info("Delivered signal %d for %s / %s", delivery, symbol, interval)

    async def deliver_report(
        self, delivery: int, symbol: str, interval: str, rule: Rule, now: datetime
    ) -> None:
        assert self.reports is not None and self.group is not None
        state = "failed"
        try:
            result = await self.reports.send(
                self.group,
                symbol,
                group=True,
                rule=f"Условие правила #{rule.id} выполнено · {rule.name} · {interval}",
                now=now,
            )
            if result in {"sent", "duplicate"}:
                state = "sent"
            elif result in {"uncertain", "pending"}:
                state = "uncertain"
        except TelegramUnavailable:
            state = "uncertain"
        except (*DATA_ERRORS, TelegramRejected, ReportRenderError) as exc:
            LOG.warning("Premium delivery %d failed (%s)", delivery, type(exc).__name__)
        self.store.delivery(delivery, state)

    async def handle_callback(self, callback: dict) -> None:
        if not self.reports:
            return
        sender = callback.get("from", {}).get("id")
        chat = callback.get("message", {}).get("chat", {})
        chat_id = chat.get("id")
        is_group = self.group is not None and chat_id == self.group
        is_private = chat_id == sender and chat.get("type") == "private"
        callback_id = callback.get("id")
        if not isinstance(callback_id, str):
            return
        if sender not in self.admins or not (is_group or is_private):
            await self.telegram.acknowledge(callback_id, "Команда доступна администратору.")
            return
        try:
            await self.reports.callback(
                chat_id, callback_id, callback.get("data", ""), group=is_group
            )
        except (*DATA_ERRORS, ReportRenderError) as exc:
            LOG.warning("Premium callback failed (%s)", type(exc).__name__)
            await self.telegram.message(sender, "Не удалось сформировать отчёт.")

    async def handle(self, update: dict) -> None:
        if "callback_query" in update:
            await self.handle_callback(update["callback_query"])
            return
        message = update.get("message", {})
        sender = message.get("from", {}).get("id")
        chat = message.get("chat", {})
        text = message.get("text", "")
        if chat.get("type") != "private" or sender not in self.admins or sender != chat.get("id"):
            return
        if not text.startswith("/") or len(text) > 1024:
            return
        parts = text.split(maxsplit=1)
        command = parts[0].partition("@")[0]
        arguments = parts[1] if len(parts) == 2 else ""
        try:
            if command in {"/start", "/help"}:
                reply = HELP
            elif command == "/symbols":
                symbols = sorted(await self.collector.symbols())
                reply = "Инструменты Collector\n" + "\n".join(symbols[:70])
                if len(symbols) > 70:
                    reply += "\n…"
            elif command == "/rules":
                reply = self.rules_table(arguments)
            elif command == "/rule":
                reply = await self.save_rule(arguments)
            elif command in {"/enable", "/disable"}:
                reply = self.toggle(command, self.rule_id(arguments))
            elif command == "/preview":
                await self.preview(sender, self.rule_id(arguments))
                return
            elif command == "/publish_report" and self.reports:
                if self.group is None:
                    reply = "Группа сигналов ещё не настроена."
                else:
                    requested, terms = parse_arguments(arguments)
                    symbol = resolve_symbol(requested, await self.collector.symbols())
                    result = await self.reports.send(self.group, symbol, group=True, override=terms)
                    reply = (
                        "Отчёт опубликован."
                        if result == "sent"
                        else "Публикация этого снимка уже зарегистрирована."
                    )
            elif command in {"/analysis", "/recomendation", "/recommendation"}:
                await self.recommendation(sender, arguments)
                return
            elif command == "/deliveries":
                reply = self.delivery_table()
            else:
                reply = "Команда неизвестна. Список команд — /help."
        except (ValueError, ReportRenderError) as exc:
            reply = str(exc)
        except (httpx.HTTPError, KeyError, TypeError):
            reply = "Не удалось получить данные от Collector."
        await self.telegram.message(sender, reply)

    @staticmethod
    def rule_id(value: str) -> int:
        if not value.isascii() or not value.isdecimal() or len(value) > 12 or int(value) < 1:
            raise ValueError("Укажи числовой ID правила из /rules.")
        return int(value)

    async def save_rule(self, arguments: str) -> str:
        try:
            fields = shlex.split(arguments)
        except ValueError:
            fields = []
        if len(fields) < 4:
            raise ValueError('Формат: /rule SYMBOL TF "Название" условие & условие')
        symbol, interval, name, *terms = fields
        rule = parse_rule(symbol, interval, name, " ".join(terms))
        if rule.symbol not in await self.collector.symbols():
            raise ValueError("Инструмент отсутствует в конфигурации Collector. См. /symbols.")
        rule_id = self.store.save_rule(rule)
        saved = self.store.get_rule(rule_id)
        state = "включено" if saved and saved.enabled else "выключено"
        return f"Правило #{rule_id} сохранено · {state}\n{rule.expression}"

    def toggle(self, command: str, rule_id: int) -> str:
        enable = command == "/enable"
        if enable and self.group is None:
            return "Группа сигналов ещё не настроена."
        if not self.store.toggle(rule_id, enable, datetime.now(UTC)):
            return "Правило не найдено."
        return f"Правило #{rule_id} " + ("включено." if enable else "выключено.")

    def rules_table(self, arguments: str) -> str:
        parts = arguments.split()
        if len(parts) > 2 or (len(parts) == 2 and not parts[1].isdigit()):
            raise ValueError("Формат: /rules [символ] [страница]")
        page = self.rule_id(parts[-1]) if parts and parts[-1].isdigit() else 1
        symbol = parts[0] if parts and not parts[0].isdigit() else None
        rows = self.store.list_rules(symbol)
        if not rows:
            return "Правил пока нет. Создать правило — /rule, инструкция — /help."
        per_page = 8
        pages = (len(rows) + per_page - 1) // per_page
        if page > pages:
            raise ValueError(f"Доступные страницы: 1–{pages}.")
        lines = [f"Правила по инструментам · {page}/{pages}"]
        for rule in rows[(page - 1) * per_page : page * per_page]:
            state = "ВКЛ" if rule.enabled else "ВЫКЛ"
            lines.append(
                f"#{rule.id} │ {rule.symbol} │ {rule.interval} │ {state}\n"
                f"{rule.name}\n{rule.expression}"
            )
        return "\n\n".join(lines)

    def delivery_table(self) -> str:
        labels = {
            "pending": "не подтверждено",
            "sent": "отправлено",
            "failed": "ошибка",
            "uncertain": "ответ не получен",
        }
        rows = self.store.deliveries()
        lines = [
            f"#{row['id']}  {row['symbol']}  {row['interval']}  "
            f"{datetime.fromtimestamp(row['candle'], MOSCOW):%d.%m %H:%M} МСК  "
            f"{labels[row['status']]}"
            for row in rows
        ]
        return "\n".join(["Последние отправки", *lines]) if lines else "Отправок пока нет."

    async def preview(self, chat: int, rule_id: int) -> None:
        rule = self.store.get_rule(rule_id)
        if rule is None:
            await self.telegram.message(chat, "Правило не найдено.")
            return
        try:
            bars = await self.collector.bars(rule.symbol, rule.interval, datetime.now(UTC))
        except DATA_ERRORS:
            await self.telegram.message(chat, "Не удалось получить свечи от Collector.")
            return
        if not bars:
            await self.telegram.message(chat, "Нет подтверждённых закрытых свечей.")
            return
        values = metrics(bars)
        try:
            png = render(rule, bars, values, evaluate(rule, values), preview=True)
        except (OSError, ValueError, RuntimeError):
            await self.telegram.message(chat, "Не удалось сформировать PNG.")
            return
        await self.telegram.photo(
            chat,
            png,
            f"Предпросмотр правила #{rule.id} · отправка в группу выключена для предпросмотра.",
        )

    async def recommendation(self, chat: int, arguments: str) -> None:
        requested, terms = parse_arguments(arguments)
        symbol = resolve_symbol(requested, await self.collector.symbols())
        if self.reports:
            await self.reports.send(chat, symbol, override=terms)
            return
        report = await fetch_report(
            self.collector, symbol, datetime.now(UTC), terms, self.mcp_health_url
        )
        try:
            pages = render_recommendation(report)
        except (OSError, ValueError, RuntimeError):
            await self.telegram.message(chat, "Не удалось сформировать карточку анализа.")
            return
        await self.telegram.photo_album(
            chat, pages, f"{symbol} · {report.decision}\n{report.summary}"
        )

    async def run_signals(self) -> None:
        while True:
            try:
                await self.scan()
            except Exception as exc:
                LOG.error("Signal scan failed (%s)", type(exc).__name__)
            await asyncio.sleep(15)

    async def run_admin(self) -> None:
        while True:
            try:
                for update in await self.telegram.updates(self.store.offset()):
                    try:
                        await self.handle(update)
                    except (TelegramRejected, TelegramUnavailable):
                        LOG.warning("Telegram admin response not confirmed")
                    self.store.save_offset(int(update["update_id"]) + 1)
            except (TelegramRejected, TelegramUnavailable):
                LOG.warning("Telegram long poll failed")
                await asyncio.sleep(5)
