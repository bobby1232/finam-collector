# ROADMAP.md — finam-collector

## Автоматический production релиз

- [x] Передавать из CI полный SHA, digest готового Collector и проверяемую ревизию MCP.
- [ ] Активировать профиль Finam в AI Dev Hub с двумя ограниченными credentials Coolify.
- [ ] Проверить первый релиз, прогресс бэкфилла и покрытие Si/CNY, новые и прежние MCP-инструменты через OAuth.
- [ ] Смержить контрольное безопасное изменение и зафиксировать автоматический статус VERIFIED.

Направление и порядок работ. Обновляет владелец; агент предлагает изменения через PR.

## В работе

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

## Не зафиксировано

Дальнейший план после staging в репозитории не записан. Владелец дополняет этот раздел.
