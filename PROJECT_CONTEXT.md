# PROJECT_CONTEXT.md — карта finam-collector

Краткая карта для ориентирования. Подробности — в `README.md` и `docs/CHATGPT_MCP_SETUP.md`.

## Что это

Два независимых сервиса в одном репозитории:

1. **Коллектор** (`app/`) — собирает бары и снимки стакана Finam в PostgreSQL и отдаёт их по HTTP.
2. **MCP-сервис** (`finam_mcp/`) — read-only MCP для ChatGPT под OAuth. Читает только HTTP API коллектора.

## Коллектор — `app/`

| Модуль | Назначение |
|---|---|
| `main.py` | FastAPI-приложение: циклы сбора, `/health`, `/stats`, `/bars`, `/si_analysis`, `/api/decision/si` |
| `finam.py` | `FinamClient` — REST Finam, retry и rate limit |
| `moex.py` | `MoexClient` — свечи MOEX ISS: акции, фьючерсы FORTS, валютный спот CETS |
| `orderbook.py` | Сбор снимков стакана и очистка по сроку хранения |
| `db.py` | Схема PostgreSQL, UPSERT свечей, снимки стакана, read-only выборки для движка решения |
| `analysis.py` | EMA, RSI, ATR, волатильность, снапшоты Si |
| `decision.py` | Движок решения по входу: факторы, скор 0–100, гейты, вердикт, исторические аналоги |
| `research_api.py` | Read-only `/api/research` под токен |
| `dashboard.py`, `static/` | HTML-дашборд с панелью «Решение по входу» |
| `config.py` | Настройки из окружения, включая `BACKFILL_FROM_OVERRIDES` |

Таблицы: `candles` (ключ `ticker, timeframe, ts`) и `orderbook_snapshots` (ключ `ticker, collected_at`).

## MCP-сервис — `finam_mcp/` и `deploy/finam-mcp/`

| Модуль | Назначение |
|---|---|
| `server.py` | MCP-сервер и семь read-only tools, включая `get_si_entry_decision` |
| `auth.py` | Проверка JWT от Keycloak, fail-closed |
| `collector.py` | HTTP-клиент к коллектору, allowlist символов и интервалов |
| `rate_limit.py` | Скользящий лимит запросов на subject токена |
| `analytics.py` | Нормализация баров, только завершённые свечи, EMA, RSI, ATR |

Стек `deploy/finam-mcp/docker-compose.yml`: `gateway` (Caddy), `finam-mcp`, `keycloak`, `keycloak-db`.
Наружу публикуется только gateway, остальные сервисы недоступны.

## Деплой

- Всё развёрнуто через Coolify. MCP-стек — из `main`, compose-файл `deploy/finam-mcp/docker-compose.yml`.
- `railway.toml` остался от прежнего размещения, Railway больше не используется.
- CI — `MCP CI`: линт, mypy, тесты, pip-audit, сборка образа и скан Trivy.

## Связанные проекты

`algo_tcs` использует бары коллектора для реплеев стратегии.
