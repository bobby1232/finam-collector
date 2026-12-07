# HANDOFF.md — finam-collector

Состояние задач на 30 ноября 2026. Один раздел на задачу, агент правит только свой раздел.
После мержа PR раздел снимается, а итог одной строкой переносится в «Завершено».

## Активные задачи

### HSV — диагностика production-запроса

- Ветка `ai/hsv-production-audit`. Collector и Telegram Worker разделяют HTTP, SQL, версии и состояния покрытия и связывают журнал и отчёт по идентификатору запроса. [Коды и проверка](docs/HSV.md).
- Фактический результат production-аудита и блокер выпуска фиксируются в `ai-dev handoff finam hsv-production-audit`.

### Premium V4.1 — восстановление HMS и HSV

- На изолированной PostgreSQL воспроизведено падение HSV после прогрева. SQL возвращал VWAP как `Decimal`, а сериализация Premium ожидала числовое значение Python. Replay использует общую нормализацию OHLCV/VWAP и запускается независимо от списка опрашиваемых символов.
- HMSE применяет миграцию при включённом worker, отдаёт приоритет 90 дням отчёта, отдаёт диагностические коды. Premium выводит этапы и причины отсева для HMS и HSV.
- Срез из 500 реальных минут `SiZ6@RTSX` из MCP, загруженный в отдельную PostgreSQL, дал 85 наборов признаков, 84 кандидата и 3 совпадения HMS. По одному независимому исходу на 15m и 60m, по нулю на 180m и 300m.
- Подтверждение рабочего образа, SQL-инвентаря, ошибок фоновых задач и нового Premium в Coolify требует подключения к домашнему серверу.

### HMSE — исторические аналоги рынка

- Ветка `ai/historical-market-similarity`. Признаки и исходы PostgreSQL, защищённый Research API, OAuth MCP и раздел HMS в Premium. Дополнительная миграция и worker включаются по согласованному порядку.
- Контрольная закрытая цена SiZ6 на 13:18 МСК 07.12.2026 проверена через production MCP. Глубокое исследование ограничено доступной минутной выдачей. [Методология, проверка и порядок выпуска](docs/HISTORICAL_MARKET_SIMILARITY.md).
- Состояние задачи и команды проверки доступны через `ai-dev handoff finam historical-market-similarity`.

### Market Data Quality & Retention

- Ветка ai/market-quality-retention: default стакана 365 дней, read-only фактическое покрытие и объём таблиц, минутная витрина market_quality с checkpoint. ENV production не изменён. UI, сверка пропусков и HSV integration остаются открытыми.

### HSV — условный вход и сессионный replay

- Ветка `ai/hsv-conditional-entry`. WAIT → LONG валидируется относительно планового входа. Replay v3 использует 600 ожидаемых торговых минут и фактический контракт из `SI@CONT`. Масштаб и выкладка отслеживаются через `ai-dev handoff finam hsv-conditional-entry`.
- Методология и диагностика отказов — в [документации HSV](docs/HSV.md).

### HSV — PostgreSQL replay

- `ai/hsv-statistical-audit`: v2 исправляет начало окна исхода, исключение по качеству после выбора непересекающихся окон, добавляет номинальные интервалы Уилсона. Production и CI новой версии не проверены.

- Ветка `ai/hsv-postgres-replay` заменяет архивный источник. PR #20 не нужен.
- Историческая реконструкция Premium по минутным данным с фиксированным шагом 15 минут; отсутствующие исторические факторы потока явно не восстановлены. PostgreSQL хранит профили, исходы и дневные checkpoint. CI и production не проверены.

### Telegram-бот сигналов

- Ветка `ai/telegram-signals`. Отдельный воркер, таблица правил по инструментам,
  сигналы по закрытым свечам и отчёты Premium V4 в PNG и PDF.
  [Методология, конфигурация, визуальные эталоны](TELEGRAM_PREMIUM_V4_IMPLEMENTATION.md).
- Состояние задачи — `ai-dev handoff finam telegram-signals`.

### EPIC 01 — Chart Engine

- Управляемая ветка `ai/chart-engine`. Рабочая область `/chart`, восемь типов,
  12 интервалов, WebSocket свечей, базовые индикаторы, настройки и экспорт.
- Проверки, ограничения календаря, preview и rollback в
  [отчёте EPIC 01](docs/epics/EPIC-01-CHART-ENGINE.md).
- Состояние задачи, ссылки на PR и CI, точная ревизия и следующий шаг —
  `ai-dev handoff finam chart-engine`.

### Production-релиз Collector и MCP — BLOCKED

Целевой Git SHA — `ecefee97a834681d2fb8b8f800a9f87deb3c31d6`. Это проверенный
HEAD `main` на 1 декабря 2026 года. [CI целевого коммита](https://github.com/bobby1232/finam-collector/actions/runs/46695811873).
Релиз выполняет владелец, по порядку **Collector → MCP**. Запись handoff хаба
доступна через `ai-dev handoff finam safe-production-release`.
PR с этим отчётом оставить в draft до выкладки целевого SHA, чтобы он сам
не сдвигал HEAD `main`.

**Состояние до выкладки.** В Coolify Collector — Service с образом
`local/finam-collector:cf36094d`. MCP — Git Compose Application, последний деплой
`68350012392778c8220f446129fbb5b88015bf42`. Collector отвечает `degraded`, спот
получает 404 от Finam, бэкфилл завершает проход с ошибкой TLS. MCP сообщает
`instrument_errors=1`; старый `get_si_quote` работает, универсальные инструменты
в подключении ChatGPT отсутствуют, маршрут `/api/decision/si` возвращает 404.

**Штатная автоматизация.** Текущий `deploy-gw` проверяет Git Applications через
`/applications/{uuid}`, Git-репозиторий, ветку, HEAD, CI и фактический коммит в
истории деплоя. Для UUID Collector `/applications/{uuid}` отвечает 404, а
`/services/{uuid}` — 200. Готовый локальный образ загружается в Docker отдельно,
и текущий шлюз для такого Service не подтверждает его идентичность.

- Для MCP владелец может утвердить отдельную запись `finam-mcp` в allowlist хаба
  с UUID существующего MCP Application, `production: true`, своей
  `confirm_phrase`, репозиторием `bobby1232/finam-collector`, веткой `main`,
  обязательными проверками `test` и `image` и MCP `/healthz`.
- Для автоматизации Collector требуется отдельное ревью поддержки типа Service
  с проверкой неизменяемого образа до и после деплоя либо отдельное решение о
  переходе на Git Application с сохранением БД и маршрутизации. После этого
  владелец может утвердить отдельную запись `finam-collector` с собственным
  подтверждением, теми же Git/CI-проверками и проверкой версии и данных Collector.
- Оба ресурса допускаются к программной выкладке только при штатном `deploy`-доступе,
  ограниченном на стороне Coolify этими конкретными ресурсами. Текущий токен остаётся
  read-only. Грант на весь проект или команду не подойдёт. До появления
  подтверждённого узкого доступа владелец использует UI. Для автоматизации будущего
  релиза сохранить dry-run, последовательность, журнал и контроль запущенной версии.
  Текущий `POST /deploy` получает UUID, поэтому для точного релиза нужно сверять
  закреплённый SHA приложения перед запуском и фактическую ревизию после.
  [Права API Coolify](https://coolify.io/docs/api/permissions).

#### Выкладка владельцем через Coolify

1. **Подготовить Collector.** Получить архив
   `finam-collector-ecefee97a834681d2fb8b8f800a9f87deb3c31d6-linux-amd64.docker.tar`
   с контрольной суммой из handoff хаба. Импортировать проверенный архив на
   существующий Docker-хост штатным доступом владельца. Эта операция готовит
   образ. Создание контейнера выполняет Coolify.

   ```bash
   RELEASE_SHA=ecefee97a834681d2fb8b8f800a9f87deb3c31d6
   ARCHIVE="finam-collector-${RELEASE_SHA}-linux-amd64.docker.tar"
   sha256sum -c "$ARCHIVE.sha256"
   docker image load -i "$ARCHIVE"
   docker image inspect "local/finam-collector:$RELEASE_SHA"      --format '{{.Id}} {{.Os}}/{{.Architecture}} {{index .Config.Labels "org.opencontainers.image.revision"}}'
   ```

   Должны совпасть архитектура `linux/amd64` и полный SHA. Записать image ID.
   Если штатный импорт недоступен, остановиться до предоставления владельцем
   образа с тем же SHA через утверждённый канал артефактов.

2. **Обновить существующий Collector Service.** Открыть
   **Configuration → General → Edit Compose File → Source Compose** у
   `finam-collector`. Записать исходную ссылку на образ для отката. Заменить
   только `image:` приложения на `local/finam-collector:<полный SHA>`.
   Убедиться, что итоговый Compose передаёт обе записи `TIME_FRAME_M1` —
   `CNYRUB_TOM@CETS` и `CRH7@RTSX` — и сохраняет действующие настройки БД,
   портов, сети и остальных инструментов. Для начала истории спота с 1 декабря
   2023 года Collector должен получать `BACKFILL_FROM_OVERRIDES` с элементом
   `CNYRUB_TOM@CETS=2023-12-01`. Для фьючерса проверить, что `BACKFILL_FROM`
   не позже 1 июня 2026 года, либо добавить элемент `CRH7@RTSX=2026-06-01`
   в тот же список. Если переменная задаётся в Coolify UI, сверить, что Source
   Compose передаёт её в контейнер. Проверить `BACKFILL_ENABLED` и, если
   `MOEX_ONLY_SYMBOLS` задан явно, наличие `CNYRUB_TOM@CETS`. При необходимости
   владелец добавляет только отсутствующие несекретные параметры, сохраняя
   остальные элементы списков. Сохранить Compose, выбрать **Deploy** и дождаться
   запуска приложения. Действие **Restart** с прежним образом оставит старую
   версию. [Compose Services в Coolify](https://coolify.io/docs/services/configuration/docker-compose).

3. **Принять Collector перед MCP.** На странице компонентов Coolify сверить
   запущенный image ID с ID импортированного образа и OCI revision. При доступе
   владельца к Docker достаточно `docker inspect --format '{{.Image}} {{.Config.Image}}' <collector-container>`.
   Проверить внутренние `/health`, `/stats`, `/bars`, `/api/analytics/candles`
   и `/api/decision/si?symbol=SI@CONT`. Для `/bars` использовать
   `timeframe=TIME_FRAME_M1&limit=1` для каждого CNY-символа. Ожидается
   `/health` HTTP 200 и JSON `status=ok`, без `last_error` у инструментов.
   В `/bars` ожидаются ненулевые серии, `source=moex` у спота и
   `source=finam` у актуальной минуты CRH7. Сравнить timestamps со временем
   последней торговой минуты источника. `volume=null` у ISS-спота допустим.
   Аналитика и решение Si должны вернуть HTTP 200. Если источники, версия
   или здоровье расходятся либо бэкфилл даёт TLS-ошибку, остановить переход к
   MCP и разобрать причину. Работающий бэкфилл может продолжаться отдельно.

4. **Обновить существующий MCP Git Application после успешного шага 3.**
   Открыть **Configuration → General**. Сверить репозиторий, ветку `main`,
   **Base Directory** `/deploy/finam-mcp` и **Compose Location**
   `/docker-compose.yml`. В поле **Git Commit SHA**, если оно доступно,
   зафиксировать полный целевой SHA. Если такого поля нет, непосредственно
   до **Deploy/Redeploy** убедиться, что HEAD `main` всё ещё равен цели.
   Сохранить текущие OAuth-настройки, volumes Keycloak и адрес Collector.
   Дождаться успешной сборки и проверить полный SHA в **Deployments**.
   Сверить образ запущенного `finam-mcp` с образом из журнала сборки. Если
   в собранном образе нет OCI revision, владелец может сверить SHA-256
   файлов `/app/finam_mcp/server.py` и `/app/finam_mcp/market_tools.py`
   внутри контейнера с результатом `git show "$RELEASE_SHA:<путь>" | sha256sum`
   для тех же файлов в репозитории. Общий статус Coolify не заменяет сверку.
   [Git Compose в Coolify](https://coolify.io/docs/applications/builds/docker-compose).

5. **Проверить production через OAuth.** У шлюза ожидаются `/healthz` HTTP 200
   и `status=ok`, у OAuth metadata HTTP 200, у `/mcp` без авторизации HTTP 401.
   В подключении ChatGPT с имеющимся OAuth проверить `tools/list` или
   список инструментов клиента, при необходимости обновить каталог. Выполнить
   `get_quote`, `get_candles`, `get_rsi`, `get_analysis`,
   `get_market_overview`, `get_correlation` и `get_rebound_research`, а также
   `get_si_quote`, `get_si_analysis` и `get_si_entry_decision`. У
   `get_collector_health` должны быть `mcp_ready=true` и
   `instrument_errors=0`. Исторические результаты без достаточной выборки
   проверять отдельно после завершения бэкфилла.

6. **Закрыть проверку исторических данных.** Для каждой закрытой московской
   даты взять из MOEX ISS дневные строки с `NUMTRADES > 0`, обойти все страницы
   `history.cursor`, сопоставить с датами минутных свечей Collector. Для
   дневных дат Collector использовать `/api/candles?interval=1d` с границами
   проверяемого окна и `max_points=10000`. Для спота использовать CETS ISS,
   для CRH7 — историю FORTS/RFUD. После бэкфилла повторить сверку по окнам
   `2023-12-01…2026-11-30` для спота и `2026-06-01…2026-11-30` для
   фьючерса. Предрелизный production содержал **0/762** и **5/129** торговых
   дат соответственно. Проверить `/api/market/coverage/minutes` за 30 ноября
   и на выборке ранних дат. За 30 ноября исходный результат — **0/601** минут
   по споту и **770/770** по CRH7. Сохранить в отчёте отсутствующие даты и
   минуты. HTTP 200 на `/health` сам по себе не подтверждает полноту истории.
   [Дневная история CNYRUB_TOM в ISS](https://iss.moex.com/iss/history/engines/currency/markets/selt/boards/CETS/securities/CNYRUB_TOM.json) · [Дневная история CRH7 в ISS](https://iss.moex.com/iss/history/engines/futures/markets/forts/boards/RFUD/securities/CRH7.json).

Если нужно отменить выкладку, владелец возвращает предыдущую ревизию MCP из
Deployment History и предыдущую строку `image:` Collector в обратном порядке
для уже обновлённых компонентов. Данные, volumes и OAuth-конфигурация сохраняются.
При сбое Collector до шага MCP откат затрагивает только Collector.

### Мультиинструментальная аналитика

- Ветка `ai/multi-instrument-analytics`. Проверка источников CNY/RUB, регулярный сбор спота,
  универсальные read-only MCP-инструменты, контроль покрытия и исследование отскоков.
- Состояние и критерии проверки: `ai-dev handoff finam multi-instrument-analytics`.

### Валютная пара CNY/RUB и трёхлетняя история

- Ветка `ai/cnyrub-history`. Спот `CNYRUB_TOM@CETS` (новая ветка CETS в `MoexClient`),
  фьючерс `CRH7@RTSX` (CNY-3.27; идёт через существующий путь @RTSX), per-instrument
  окно бэкфилла `BACKFILL_FROM_OVERRIDES` (у пары — 2023-12-01, Si/GAZP не перекачиваются).
  Объём в минутках CETS у ISS пустой — хранится как NULL. Состояние:
  `ai-dev handoff finam cnyrub-history`.

### Машина решения по входу для Si

- Ветка `ai/si-entry-decision`. Движок `app/decision.py` (факторы по закрытым 15m свечам,
  скор 0–100, гейты, вердикт LONG_BIAS/SHORT_BIAS/WAIT/NO_TRADE, исторические аналоги с
  интервалами Уилсона), эндпоинт `/api/decision/si`, панель на дашборде, MCP-инструмент
  `get_si_entry_decision` (седьмой read-only). Только чтение БД, прод не затронут.
  Состояние: `ai-dev handoff finam si-entry-decision`.

### Сдвиг графика и покрытие данных Si

- Ветка `ai/chart-right-space`. Перетаскивание и масштабирование графика, метки ролловеров, хранение сделок и OI по контрактам Si, покрытие по итогам MOEX и SSL-контекст для НУЦ Минцифры.

### [PR #2] Validate and publish Finam MCP in isolated staging

- Ветка: `ai/finam-staging-pilot` — draft, mergeable, 3 коммита, 4 файла.
- Сделано: отдельный staging для образа Finam MCP — синтетические ответы коллектора, endpoint только на loopback;
  публикация просканированного образа по SHA в отдельный пакет GHCR; драйвер PostgreSQL для существующих
  mocked-тестов.
- Не завершено: staging ожидает проверки, публикация — решения владельца.
- Не трогать: production-конфигурацию MCP-стека (`deploy/finam-mcp/` в `main`).

## Свободные задачи

Пока пусто. Агент предлагает задачу, владелец переносит её сюда.

## Завершено

- PR #4 (29.11.2026) — готовность MCP не зависит от доступности стакана.
- PR #3 (29.11.2026) — сбор снимков стакана Finam.
- Более ранние — в списке PR на GitHub.
