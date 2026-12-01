# DECISIONS.md — finam-collector

## Production CI/CD через AI Dev Hub

Сохраняем Collector как Coolify Service, а MCP как существующий Git Compose
Application. Collector CI публикует просканированный образ, исполнитель
выбирает его по digest и запускает только компонент Collector. MCP получает
закреплённый полный SHA после успешного Collector smoke. Ревизия, встроенная в
образ, возвращается в health. Production-сборка Collector открывает транзакцию
только для проверки ожидаемой схемы при старте. Изменения PostgreSQL проводятся
как отдельная согласованная операция. Существующий Compose, сеть, история
котировок и Keycloak остаются на прежних ресурсах.

Индекс принятых решений. Полный текст — по ссылке. Новое решение: строка в таблице, при необходимости — файл в `docs/`.

| № | Дата | Решение | Документ |
|---|---|---|---|
| 1 | 17.11.2026 | Research API защищается отдельным токеном и остаётся read-only | PR #1, `app/research_api.py` |
| 2 | — | MCP-сервис read-only: читает только HTTP API коллектора, без доступа к PostgreSQL и токену Finam | `docs/CHATGPT_MCP_SETUP.md` |
| 3 | — | OAuth через Keycloak: Authorization Code + PKCE, короткоживущий JWT со scope `finam:read`, проверка fail-closed | `docs/CHATGPT_MCP_SETUP.md` |
| 4 | — | Наружу публикуется только gateway, и только `/mcp` и OAuth-метаданные; остальное — 404 | `docs/CHATGPT_MCP_SETUP.md` |
| 5 | — | Realm импортируется только в пустую базу Keycloak; volume `keycloak-data` не удаляется | `docs/CHATGPT_MCP_SETUP.md` |
| 6 | — | Деплой MCP-стека — Coolify, Docker Compose из `main` | `docs/CHATGPT_MCP_SETUP.md` |
| 7 | 29.11.2026 | Снимки стакана хранятся ограниченный срок (`ORDERBOOK_RETENTION_DAYS`), ключ `(ticker, collected_at)` | PR #3, `README.md` |
| 8 | 29.11.2026 | Готовность MCP (`/health`) не зависит от доступности стакана: статус стакана — отдельное поле | PR #4, `README.md` |
| 9 | 01.12.2026 | Движок решения по входу считает только по закрытым 15m свечам; отсутствие стакана/сделок/ОИ — явный статус `missing`, а не ноль; результат — описательная аналитика, не торговый сигнал | `app/decision.py`, `README.md` |
| 10 | 01.12.2026 | Универсальный MCP читает наблюдаемые минутные свечи без разрежения. ISS обслуживает спот отдельно от бэкфилла. Отсутствие объёма и пропуски сохраняются явно | `README.md`, `finam_mcp/market.py` |

Если новое решение меняет старое, у старого пишется «пересмотрено, см. №».
