# HSV PostgreSQL replay v1

Supersedes archive matching and PR #20. Collector's optional HSV_REPLAY_ENABLED loop (default true) processes one UTC day per pass from the rolling 90-day range, with 60-day warmup, stores profiles and outcomes atomically in historical_validation.signals and daily progress in replay_days. Existing PostgreSQL and read-only HTTP API are reused; the Telegram worker receives precomputed candidates. No report publications required. No historical flow inputs are reconstructed: reuse candle factors and the Premium V4.1 build_report, with explicit missing flow factors and a 15-minute simulated observation cadence. This is approximate, not identical to live report decisions or an intrabar version. Completed final OHLC is assumed available at close; actual vintage/revision history is absent. Outcomes are calendar-minute barrier observations, not fills; gaps and ambiguous OHLC ordering exclude the path, which can substantially bias/reduce sample. Full session-aware horizons and real historical flow inputs remain future work. Requires 30 eligible nonoverlapping paths for chart rates. Recent source changes trigger daily replay refresh. Existing PNG/PDF use the same frozen result. Deploy Collector first, then Telegram worker; production data depth, resource use and CI must be verified. No changes to Trader, MCP or trading permissions.

## Replay v2

Start the outcome interval at the first whole minute at or after the signal, not one minute later. Select disjoint windows before checking whether an outcome exists; expose excluded counts. Show nominal Wilson 95% intervals and per-horizon hit counts; intervals assume independent observations and do not account for market regime dependence. Version v2 triggers a fresh replay without overwriting v1. Session-aware outcomes, full historical factors and walk-forward remain outstanding.

## Replay v3 — условный вход и непрерывный ряд

Контрольный сценарий SiZ6 на 07.12.2026 15:43 МСК сохраняет рыночную цену 83 368
и плановый вход 82 888 отдельно. Для WAIT → LONG проверяется
`82 732 < 82 888 < 83 044 < 83 200`. Цена наблюдения участвует в нормировке
факторов, а расстояние до планового входа входит в признаки сходства. Валидный
профиль передаётся в `/api/hsv/candidates`. Для уже подтверждённых сценариев
дополнительно проверяется положение цены между входом и TP1.

- HSV конкретных Si-контрактов читает 90 дней `SI@CONT`. Реальный контракт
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
