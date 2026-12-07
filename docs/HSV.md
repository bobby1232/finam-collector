# HSV PostgreSQL replay v1

Supersedes archive matching and PR #20. Collector's optional HSV_REPLAY_ENABLED loop (default true) processes one UTC day per pass from the rolling HISTORICAL_LOOKBACK_DAYS range (default 365, shared with HMS, flow factors and the Premium report), with 60-day warmup, stores profiles and outcomes atomically in historical_validation.signals and daily progress in replay_days. Existing PostgreSQL and read-only HTTP API are reused; the Telegram worker receives precomputed candidates. No report publications required. No historical flow inputs are reconstructed: reuse candle factors and the Premium V4.1 build_report, with explicit missing flow factors and a 15-minute simulated observation cadence. This is approximate, not identical to live report decisions or an intrabar version. Completed final OHLC is assumed available at close; actual vintage/revision history is absent. Outcomes are calendar-minute barrier observations, not fills; gaps and ambiguous OHLC ordering exclude the path, which can substantially bias/reduce sample. Full session-aware horizons and real historical flow inputs remain future work. Requires 30 eligible nonoverlapping paths for chart rates. Recent source changes trigger daily replay refresh. Existing PNG/PDF use the same frozen result. Deploy Collector first, then Telegram worker; production data depth, resource use and CI must be verified. No changes to Trader, MCP or trading permissions.

## Replay v2

Start the outcome interval at the first whole minute at or after the signal, not one minute later. Select disjoint windows before checking whether an outcome exists; expose excluded counts. Show nominal Wilson 95% intervals and per-horizon hit counts; intervals assume independent observations and do not account for market regime dependence. Version v2 triggers a fresh replay without overwriting v1. Session-aware outcomes, full historical factors and walk-forward remain outstanding.

## Replay v3 — условный вход и непрерывный ряд

Контрольный сценарий SiZ6 на 07.12.2026 15:43 МСК сохраняет рыночную цену 83 368
и плановый вход 82 888 отдельно. Для WAIT → LONG проверяется
`82 732 < 82 888 < 83 044 < 83 200`. Цена наблюдения участвует в нормировке
факторов, а расстояние до планового входа входит в признаки сходства. Валидный
профиль передаётся в `/api/hsv/candidates`. Для уже подтверждённых сценариев
дополнительно проверяется положение цены между входом и TP1.

- HSV конкретных Si-контрактов читает `HISTORICAL_LOOKBACK_DAYS` дней (по умолчанию 365) `SI@CONT`. Реальный контракт
  сохраняется в каждом профиле. Прогрев индикаторов отсекается на границе
  фактического контракта, а в исход допускаются только минуты этого же контракта.
  Данные без подтверждённого происхождения исключаются. Это может заметно
  сократить покрытие после ролловера.
- Сценарий WAIT или ZONE NEAR ищет подтверждение по целой закрытой 15m свече.
  LONG использует отскок от зоны и закрытие выше её верхней границы, SHORT
  использует закрытие ниже уровня пробоя. Проверки свечи общие с Premium.
  Архивная модель использует свечное подтверждение и доступные цены открытия.
  Исторический живой поток и решение движка по потоку восстановить нельзя.
- После подтверждения вход моделируется на открытии следующей наблюдаемой
  торговой минуты, если открытие остаётся между плановой ценой входа и TP1.
  До этого TP/SL не учитываются. Отмена на закрытой свече, отсутствие
  подтверждения и открытие вне диапазона отмечаются как «Без входа».
  Эти сценарии отдельно видны в распределении. Частоты TP/SL используют
  все валидные сценарии в знаменателе. Достижение двух несовместимых барьеров
  внутри одной минуты исключается как неоднозначное.
- Максимальный горизонт отсчитывает 600 ожидаемых торговых минут с момента
  наблюдения по календарю Chart Engine. Плановый перерыв, выходные и закрытие
  сессии не расходуют торговые минуты. Пропущенная ожидаемая свеча,
  неожиданная свеча между сессиями, дубль, невалидный OHLC, незавершённое
  окно или смена контракта исключают исход. Непересечение определяется
  по фактической границе окна в календарном времени.
- Код причины доступен в поле `reason_code` отчёта. Отказы профиля разделены
  по инструменту, DEMO, свежести, статусу, направлению, отсутствию плана,
  цене, ATR15m, геометрии, зоне и цене уже подтверждённого входа. Отдельно
  обозначаются несовместимая версия реплея, отсутствие покрытия, сценариев,
  совпадений, валидных окон и достаточной выборки, а также недоступность API.
- Запрос HMS для Si также использует `SI@CONT` и передаёт наблюдаемую
  цену отдельно. HMS запускается независимо от результата HSV, если
  `REPORT_HMS_ENABLED=true`. HSV v3 создаёт новые записи под новой версией
  в существующей схеме. Обновить сначала Collector, дождаться реплея v3,
  затем обновить Telegram worker.

## Диагностика запроса

Telegram Worker передаёт `X-Request-ID`. Collector возвращает этот идентификатор
в заголовке и в JSON. В отчёте при недоступности или недостаточной выборке
отображаются код причины и идентификатор. Для HTTP-ошибки дополнительно
отображается статус. Логи `hsv_candidates` и `hsv_worker_request_failed`
пишут идентификатор, код причины, время и класс исключения. Collector также
пишет PostgreSQL SQLSTATE. Текст исключения, тело ответа и строка подключения
в эти записи не попадают.

| Код | Значение |
|---|---|
| `HSV_HTTP_ERROR` | HTTP-ошибка на стороне Worker. При 404 проверить фактическую ревизию Collector и наличие маршрута. |
| `HSV_TABLE_MISSING` | PostgreSQL сообщил об отсутствующей таблице или схеме. |
| `HSV_SCHEMA_INCOMPATIBLE` | PostgreSQL сообщил о несовместимой колонке, типе или функции. |
| `HSV_SQL_ERROR` | Другая ошибка PostgreSQL с SQLSTATE в журнале Collector. |
| `HSV_DATABASE_UNAVAILABLE`, `HSV_DATABASE_TIMEOUT` | Ошибка соединения с PostgreSQL или прерванный SQL-запрос. |
| `INCOMPATIBLE_REPLAY` | Версия ответа отличается от версии Worker либо витрина содержит только другие версии. |
| `HSV_EMPTY_STORE` | У инструмента отсутствуют записи и контрольные точки всех версий. |
| `NO_REPLAY_COVERAGE` | История текущей версии в БД есть, но у запрошенного окна нет обработанных минут. |
| `NO_HISTORICAL_SCENARIOS` | Обработанные минуты присутствуют, но запрос не вернул сценариев этого типа. |
| `HSV_REQUEST_TIMEOUT`, `HSV_TRANSPORT_ERROR`, `HSV_RESPONSE_FORMAT` | Таймаут Worker, сетевая ошибка или некорректная структура ответа. |

Для восстановления сначала сверить работающий образ Collector и контрольный
GET из терминала Telegram Worker. Для HSV v3 Collector создаёт схему
`historical_validation` при старте активного replay. Replay проверяет хранящиеся
минуты `SI@CONT` независимо от списка опрашиваемых символов. В ответе Collector
проверять `worker.status`, `coverage.days_with_candles`, `diagnostics.source` и
причины отсева. Запрос без `side` и `status` возвращает покрытие без отбора
сценариев. Счётчики расчёта признаков относятся к обработанным UTC-дням,
а исходные минуты и кандидаты — к точному интервалу запроса.
[Порядок обновления HMSE](HISTORICAL_MARKET_SIMILARITY.md).
