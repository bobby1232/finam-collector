# AGENTS.md — finam-collector

Правила для агентов (Codex, ZCode). Остальные файлы контекста: `PROJECT_CONTEXT.md` (карта проекта),
`ROADMAP.md` (план), `HANDOFF.md` (текущие задачи), `DECISIONS.md` (принятые решения).

## Протокол работы

1. Перед любой задачей прочитай `HANDOFF.md` — там текущие ветки, PR и блокеры.
2. Собираешься менять устройство системы — сначала прочитай `DECISIONS.md`: решение может быть уже принято.
3. Задача берётся из `ROADMAP.md` или `HANDOFF.md`. Новая задача сначала записывается в `HANDOFF.md`.
4. В конце обнови свой раздел в `HANDOFF.md` и описание PR.

## Безопасность (жёстко)

- **Репозиторий публичный.** Токены, пароли, адреса внутренней сети и учётные данные не попадают
  ни в код, ни в историю, ни в описания PR. Секреты приложений — в Coolify, credentials
  CD — в защищённых файлах доверенного исполнителя.
- MCP-сервис только читает данные коллектора. Не добавлять в него запись в базу и доступ к токену Finam.
- OAuth: не отключать проверку JWT, не ослаблять проверки issuer, audience и scope.
- Не менять переменные в Coolify, не делать redeploy, не выключать Tailscale Funnel без явного разрешения в задаче.
  Штатную выкладку утверждённого main разрешено инициировать через доверенный
  deploy-gw после активации профиля владельцем. После merge отдельное подтверждение для
  штатных изменений не требуется. DDL, данные, секреты, OAuth/Keycloak, маршруты и production
  Compose требуют отдельного согласования точного SHA. Агенты не получают credentials исполнителя.
- Volume `keycloak-data` не удалять; realm импортируется только в пустую базу Keycloak.
- `FINAM_SECRET` и `DATABASE_URL` — только в Coolify. `.env` не коммитить.

## Источники и качество рыночных данных

- `CNYRUB_TOM@CETS` собирается через MOEX ISS. `CRH7@RTSX` (CNY-3.27) поступает
  через Finam. При экспирации проверь новый контракт в Trade API и обнови
  конфигурацию с владельцем. Бэкфилл спота ведётся отдельно от текущего опроса.
- Новые универсальные MCP-методы читают минутные инструменты из `/api/instruments`
  и свечи из `/api/analytics/candles`. Сохраняй сигнатуры прежних MCP-методов Si.
- Сохраняй отсутствующий объём как NULL. Агрегаты и VWAP требуют объёма каждой
  наблюдаемой минуты. Проверяй полноту за закрытую дату сверкой с опубликованными
  минутами MOEX и записывай дату, источник и фактические пропуски в handoff.
- После мержа Collector проходит production smoke перед MCP. В production проверь
  `/health`, `/stats`, свежесть и покрытие Si/CNY, OAuth-доступ к новым методам и
  совместимость старых. Срок бэкфилла проверяй по его прогрессу и датам в `/stats`.

## Статусы production

В handoff фиксируй DEVELOPED, TESTED, MERGED, DEPLOYING, DEPLOYED,
VERIFIED, BLOCKED или ROLLED_BACK. VERIFIED означает, что оба приложения
ответили с ожидаемой ревизией и прошли production smoke. Сохраняй полный SHA,
digest Collector, ссылку на CI, результат smoke и сведения об откате.


## Git

- Задача начинается через `ai-dev start finam TASK` (хаб `~/Desktop/ai-dev`): ветка `ai/TASK` от `origin/main`
  в отдельном worktree. Существующие ветки `feature/*`, `fix/*`, `ai/*` продолжают свою историю.
- В `main` не коммитить. Синхронизация — `ai-dev update finam TASK` (слияние `origin/main` с проверкой
  конфликтов). Force-push и удаление веток запрещены.
- Публикация — `ai-dev finish finam TASK --files … --draft`: тесты, gitleaks, push, draft-PR. Мержит владелец.
- Передача задачи между агентами — `ai-dev handoff finam TASK`: состояние читается из файла, история чата не нужна.
- Описание PR: `## Changes`, `## Verification`. Честно писать, что проверено и что не проверено.
- Сообщения коммитов — на английском, повелительным наклонением.

## Проверки

Перед коммитом, из корня проекта, в окружении `.venv`
(`python3 -m venv .venv && .venv/bin/pip install -r requirements-mcp-dev.txt -r requirements.txt`):

```bash
ruff format --check finam_mcp tests
ruff check finam_mcp tests
mypy finam_mcp
pytest -q
python -m compileall -q finam_mcp
pip-audit -r requirements-mcp.txt
docker compose -f deploy/finam-mcp/docker-compose.yml --env-file deploy/finam-mcp/.env.example config --quiet
```

- То же одной командой: `ai-dev check finam --task TASK`.
- Список повторяет `MCP CI` (`.github/workflows/mcp-ci.yml`). CI дополнительно собирает `Dockerfile.mcp`
  и сканирует образ Trivy на CRITICAL и HIGH — локально не требуется.
- Историю коммитов не переписывать: репозиторий публичный, по коммитам есть внешние ссылки.
