# S4: Provenance для agent-loop сессии

> **Для исполнителя:** superpower-test-driven-development. Чекбоксы по ходу.

**Goal:** сессия, доведённая циклом агента до `done`, оставляет отчёт и
RO-Crate: `GET /sessions/{id}/report` отдаёт 200, а не 404; отчёт содержит
ответ агента и его журнал, crate — ответ как выход.

**Architecture:** новый финализатор `finalize_agent_run` в
`loom/provenance/finalize.py` повторяет ветку «agent-only» графа
(отчёт + минимальный RO-Crate, без вердикта), но берёт данные из
`AgentRun` и таблицы `decisions`, а не из сообщений графа. Раннер зовёт
его до публикации `done`; провал финализации — терминальный статус
`failed` с кодом `provenance_failed` (как в `_finish`).

**Spec:** `docs/agent-auto.md` §3.2 (report to human), §14 (RO-Crate);
`docs/agent-review-backlog.md` §«Отложено», п. 1.

## Global constraints

- Вердикт не пишется: у agent-loop нет ground truth (§12).
- `done` публикуется только после того, как отчёт уже в артефактах.
- Провал финализации не оставляет сессию в `done`.
- Проверки: ruff, format, mypy, pytest.

## Задачи

### T1. Рендер отчёта

Файлы: `loom/provenance/report.py`, `tests/test_provenance.py`.

- [x] Тест: отчёт содержит ответ агента, шаги/вызовы и баннер режима.
- [x] Тест: пустой журнал не ломает отчёт.
- [x] Коммит: `feat(provenance): render the agent-loop report`.

### T2. Финализатор

Файлы: `loom/provenance/finalize.py`, `tests/test_provenance.py`.

- [x] Тест: отчёт и crate зарегистрированы, вердикта нет.
- [x] Тест: crate содержит ответ как `PropertyValue`.
- [x] Коммит: `feat(provenance): finalize an agent-loop session`.

### T3. Проводка в раннер

Файлы: `loom/server/runner_service.py`, `tests/test_runner_agent.py`.

- [x] Тест: успешная сессия имеет артефакт `report` и отдаёт его через API.
- [x] Тест: провал финализации → `failed` + событие `error` с `provenance_failed`.
- [x] Коммит: `feat(agent): write provenance before the agent session is done`.

### T4. Полный прогон

- [x] ruff, format, mypy, pytest — зелёные (1252 passed, 8 skipped, coverage 86%).
- [x] Обновить бэклог (п. 1 закрыт).
- [x] Коммит: `docs(agent): provenance on agent done is closed`.

## Не входит

- Вердикт и метрики для agent-loop (нет ground truth).
- Trace пайплайнов, запущенных инструментом `run_pipeline` (отдельный пункт бэклога).
