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
  ни в код, ни в историю, ни в описания PR. Секреты — только в Coolify.
- MCP-сервис только читает данные коллектора. Не добавлять в него запись в базу и доступ к токену Finam.
- OAuth: не отключать проверку JWT, не ослаблять проверки issuer, audience и scope.
- Не менять переменные в Coolify, не делать redeploy, не выключать Tailscale Funnel без явного разрешения в задаче.
  Деплой — только Coolify, агент его не запускает.
- Volume `keycloak-data` не удалять; realm импортируется только в пустую базу Keycloak.
- `FINAM_SECRET` и `DATABASE_URL` — только в Coolify. `.env` не коммитить.

## Git

- Ветка — от `origin/main`, имя `agent/<slug>`, в отдельном worktree:
  `git worktree add ../.worktrees/finam-collector/<slug> -b <ветка> origin/main`.
  Существующие ветки `feature/*`, `ai/*` и другие продолжают свою историю.
- В `main` не коммитить. Синхронизация — `git merge origin/main`. Rebase и force-push запрещены.
- PR — draft в `main`, мержит владелец.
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

- Список повторяет `MCP CI` (`.github/workflows/mcp-ci.yml`). CI дополнительно собирает `Dockerfile.mcp`
  и сканирует образ Trivy на CRITICAL и HIGH — локально не требуется.
- Историю коммитов не переписывать: репозиторий публичный, по коммитам есть внешние ссылки.
