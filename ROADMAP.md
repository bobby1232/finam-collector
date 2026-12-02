# ROADMAP.md — finam-collector

Направление и порядок работ. Обновляет владелец; агент предлагает изменения через PR.

## В работе

- EPIC 01 — Chart Engine. Рабочая область Collector, поток свечей, история,
  базовые индикаторы и экспорт. Проверки, preview и условия выкладки —
  в [отчёте EPIC 01](docs/epics/EPIC-01-CHART-ENGINE.md).

- Машина решения по входу для Si: движок факторов, `/api/decision/si`, панель дашборда и
  MCP-инструмент `get_si_entry_decision` — состояние в `HANDOFF.md` и
  `ai-dev handoff finam si-entry-decision`.
- Изолированный staging для образа Finam MCP и публикация образа по SHA в GHCR — PR #2,
  состояние в `HANDOFF.md`.

## Регулярные операции

- Ролловер фьючерса. `ORDERBOOK_SYMBOLS` и `INSTRUMENTS` указывают на конкретный контракт;
  текущий SiZ6 истекает в декабре 2026. Список обновляется вручную при ролловере (`README.md`, Configuration).
- Фьючерс CNY/RUB обновляется так же: `CRH7` (CNY-3.27) → `CRM7` (CNY-6.27) в марте 2027,
  меняется в `INSTRUMENTS` (`README.md`, CNY/RUB pair). Спот `CNYRUB_TOM@CETS` не роллируется.
- Контракт SiZ6 меняется одновременно в трёх местах: `INSTRUMENTS` и `ORDERBOOK_SYMBOLS` здесь,
  `TBANK_INSTRUMENT_UID` и FIGI в `algo_tcs`.

## Следующий EPIC

**EPIC 02 — Drawing Tools.** Подключить инструменты через `DrawingManager`.
Сперва горизонтальный уровень, трендовая линия и прямоугольник. Затем
выбор, перемещение и удаление, привязка к свечам и undo/redo. Хранить
координаты в UTC и рыночной цене, а привязку рисунка — в пространстве символа.
Проверить масштабирование, смену интервала, темы и экспорт рисунков.
