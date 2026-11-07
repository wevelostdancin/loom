# Loom agent platform Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: superpower-subagent-driven-development.
> Checkbox syntax for tracking. Метод исполнения задан пользователем: параллельные
> субагенты по волнам + ревью каждого большого обновления свежим независимым субагентом.

**Goal:** автономный биоинфо-агент уровня Hermes по общению/автономности с
доказательным исполнением loom (спека выше).

**Architecture:** расширяем существующий `run_loop` (durable transcript, policy, budget —
на месте); новые подсистемы — минимальные модули рядом (retry, memory, sources, jobs,
goals, scheduler); SPA получает новые события SSE и карточки.

**Tech Stack:** Python 3.11/3.12, uv, FastAPI, SQLite (WAL, FTS5), React+TS.

**Spec:** docs/superpowers/specs/2026-11-07-agent-platform-design.md

## Global Constraints

- Python: `uv run --frozen`; глобальных pip install нет; зависимости только `uv add`.
- Проверки перед «готово» (AGENTS.md репо): `ruff check`, `ruff format --check`,
  `mypy loom`, `pytest tests/ -q --cov=loom --cov-fail-under=82`;
  webapp: `npm run typecheck && npm test && npm run format:check && npm run check:contrast && npm run build`,
  `npx playwright test --ignore-snapshots`.
- Коммиты: conventional, английский. Токены темы — править только `web/design/tokens.css`
  + `npm run sync-tokens`. Новый API-эндпоинт → stub в `webapp/tests/visual/support/api.ts`.
- Стиль: ponytail — минимум кода; нейминг и структура следуют существующим модулям.

## Review Focus

1. Параллельные tool-calls: повторный tool_call_id и незавершённые вызовы при стопе —
   история остаётся парной (ответ «not executed»), как в текущем loop.
2. Бесконечные бюджеты: guard от лупов (no-progress, повторы) обязан работать без
   USD/step-лимитов; `Budget` с 0 = unlimited не должен резервировать и падать.
3. Ретраи: идемпотентность — ретраи только для вызова модели, не для tool side-effects.
4. bash: команда из deny-glob/hardline не выполняется ни при каком approve; каждая
   выполненная команда попадает в журнал/RO-Crate.
5. steer/retry: rewind не ломает durable-транскрипт (парность tool_call/answer), реплей
   не дублирует side-effects.

## Волна 1 — ядро (параллельные субагенты, владение файлами не пересекается)

### Task 1: Tool-calls пакетами + бесконечные бюджеты + ретраи (core)
**Files:** `loom/agent/tools/base.py` (+ `parallel_safe: bool = False` в ToolSpec — внесено
заранее), `loom/agent/loop.py`, `loom/agent/model.py`, `loom/agent/budget.py`,
новый `loom/agent/retry.py`, `loom/core/config.py`, tests: `test_agent_loop.py`,
`test_agent_model.py`, `test_agent_budget.py`, новый `test_agent_retry.py`.
**Interfaces:** `ModelDecision` получает `tool_calls: tuple[ToolCallArgs,...]`
(`ToolCallArgs = (tool, arguments, tool_call_id)`), `final` без изменений; loop
выполняет последовательные пары «параллельная группа → exclusive-барьер» (ThreadPool,
max 4); 0 в лимитах = unlimited; `retry_call(fn, *, policy)` в retry.py с классификацией
и fallback-списком моделей из `agent_model_fallback`.
**Done:** тесты: пакет из 2 parallel_safe идёт параллельно; exclusive ждёт группу;
незавершённый вызов получает ответ; 0-бюджет не стопает сессию из-за денег;
транзиентная ошибка модели ретраится, не-транзиентная — фоллбек; повторный пакет
та же guard-логика. Все проверки Python зелёные.

### Task 2: Реестр источников + bioRxiv + bash (tools)
**Files:** новый `loom/agent/tools/sources/{__init__,base,biorxiv,registry}.py`,
`loom/agent/tools/network.py` (переход на источники), новый `loom/agent/tools/shell.py`,
`loom/agent/tools/base.py` (только регистрация), `loom/agent/policy.py`, tests:
`test_agent_sources.py`, `test_agent_shell.py`, `test_agent_network_tools.py`.
**Interfaces:** `class BioSource(Protocol): name; def search(query: str, limit: int) -> ToolResult; def fetch(identifier: str) -> ToolResult`;
тул `papers(source: str, query: str | None, identifier: str | None, limit: int)`;
тул `bash(command: str, cwd: str | None, timeout: int)` (effect=SHELL, `parallel_safe=False`);
пер-тулы баз помечаются `parallel_safe=True`. Каждая команда bash → journal-запись
`kind=tool_call` + строка в RO-Crate env/log.
**Done:** biorxiv search/fetch на фикстуре; новый источник добавляется без правки
network.py; bash в off-режиме отклоняется, в ask — ждёт approve, hardline — всегда deny;
команда видна в журнале.

### Task 3: Память + универсальные скиллы + session_search (knowledge)
**Files:** новый `loom/agent/memory.py`, `loom/agent/skills.py`, `loom/agent/skills_service.py`,
`loom/agent/tools/knowledge.py`, `loom/server/store.py`, `loom/server/api.py` (+эндпоинты),
tests: `test_agent_memory.py`, `test_agent_skills.py`, `test_api_memory.py`.
**Interfaces:** `memory_add(text, kind)`, `memory_search(query, limit)` (FTS5 таблица
`memories`); авто-извлечение после терминального состояния сессии (aux-модель, fallback —
пропустить); скиллы: убрать обязательный `pipelines`, оставить как хинт; `skill_write(name,
description, body)`; `GET /sessions/search?q=` по FTS транскрипта.
**Done:** факты из сессии находятся в следующей (тест с фикстурой); скилл без пайплайна
загружается в каталог; skill_write создаёт файл в ~/.loom/skills.

## Волна 2 — разговорный слой и UX (после волны 1)

### Task 4: Стриминг ответа
**Files:** `loom/agent/model.py` (stream-декодер), `loom/server/events.py`, `webapp/src/lib/sse.ts`,
`webapp/src/components/Transcript.tsx`. Событие `answer_delta {seq, text_delta}`; финал —
как сейчас (одна запись транскрипта).
**Done:** текст ответа появляется в UI посимвольно; сеть упала — финал всё равно durable.

### Task 5: pause / steer / retry / очередь
**Files:** `loom/agent/loop.py`, `loom/server/api.py` (`POST /sessions/{id}/steer`,
`POST /sessions/{id}/rewind`, `POST /sessions/{id}/messages?queue=1`),
`loom/server/runner_service.py`, webapp: Composer + кнопки сессии.
**Done:** steer попадает в транскрипт на границе шагов и меняет поведение; rewind
откатывает последний ход без нарушения парности; пауза уважается циклом.

### Task 6: Цели + todo + jobs + cron + Inbox
**Files:** новый `loom/agent/goals.py`, `loom/server/jobs.py`, `loom/server/scheduler.py`,
`loom/server/store.py`, `loom/agent/tools/base.py` (регистрация), webapp: карточки
Goal/Todo/Job/Schedule.
**Interfaces:** `goals(id, objective, phase, revision, rounds)` + round-driver в
runner_service; `todo_write(items)`; jobs для bash/download (`read_job(id)`);
`scheduled_tasks(cron|interval|at, payload)` + тик в воркере; уведомления в Inbox.
**Done:** активная цель продолжает сессию после паузы (тест); cron создаёт драйв;
завершение джоба светится в Inbox.

### Task 7: PTC — run_python зовёт тулы
**Files:** `loom/agent/tools/code.py`, `loom/execution/*` (мост JSON-RPC в sandbox),
tests: `test_agent_code_tool.py`.
**Done:** код в run_python вызывает `tools.ncbi(...)` и получает результат; вызовы
журналируются под-шагами; policy действует как на прямые вызовы.

### Task 8: UI-аудит и рефакторинг webapp
**Files:** webapp (все views), `web/design/tokens.css` при необходимости; бриф —
`docs/superpowers/specs/2026-11-07-ui-brief.md` (аудит кода Hermes web/ + DSH
dsh-client-ui-*, скиллы frontend-design + ui-ux-pro-max).
**Done:** нет легаси-остатков; этап/статус агента виден всегда; контраст/axe/visual
зелёные; UX-бриф приложен.

## Волна 3 — доменная закалка

### Task 9: references pin (`loom references pin` + пины публичных core-референсов)
### Task 10: контейнерная песочница run_python/bash (docker, fallback process)
### Task 11: remote execution через профили Nextflow + конфиг секретов
### Task 12: task-level evals на synthetic fixture + финальный прогон всех проверок
+ обновление README (Known limitations/Roadmap).

## Протокол ревью

После каждой волны: свежий независимым субагент (чистый контекст) делает code review
по spec + Review Focus; затем полный прогон всех проверок; фикс замечаний.
