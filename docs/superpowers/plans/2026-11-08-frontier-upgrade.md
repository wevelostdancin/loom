# Loom Frontier Upgrade Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: superpower-executing-plans (native execution
> chosen by the user: «реализовать все заметки до конца»). Steps use checkbox syntax.

> **Status (2026-11-08, после независимого ревью):** задачи 1–6 и 8–16 реализованы и
> покрыты тестами; задача 7 частична — агент стал рантаймом по умолчанию, но legacy-граф
> остаётся для явных манифестов, chains и `LOOM_AGENT_LOOP=0`. Два осознанных отступления
> от исходных набросков: Task 3 бросает actionable-ошибку ASK из песочницы вместо
> блокирующего аппрува (эскалация — сессионный grant), Task 8 пинит референс инструментом
> `pin_reference` до планирования, а не шагом плана (пиннинг обязан предшествовать
> запечатыванию плана). Legacy-контракт Task 1 сохранён.

**Goal:** закрыть все находки двух аудитов (архитектура/код и UI/UX) и довести Loom до
уровня фронтирных агентных платформ, не потеряв доказательное ядро.

**Architecture:** волны. Сначала бэкенд (инструменты, store, policy/PTC, память, рантайм,
домен), затем дизайн-система и Workbench SPA. Каждая задача — TDD: падающий тест →
минимальная реализация → зелёный прогон → коммит.

**Tech Stack:** Python 3.11/3.12, uv, FastAPI, SQLite (WAL, FTS5), React+TS, Vitest,
Playwright.

**Spec:** docs/superpowers/specs/2026-11-05-agent-foundation-design.md,
docs/superpowers/specs/2026-11-07-agent-platform-design.md,
docs/superpowers/specs/2026-11-07-ui-brief.md (аудиты 2026-11-07/08 в истории сессии).

## Global Constraints

- `uv run --frozen`; новых зависимостей нет без нужды; stdlib/native-first.
- Проверки: ruff check, ruff format --check, mypy loom, pytest --cov-fail-under=82;
  webapp: typecheck, test, format:check, check:contrast, build, playwright --ignore-snapshots.
- Токены темы — только web/design/tokens.css + `npm run sync-tokens`.
- Новый API-эндпоинт → stub в webapp/tests/visual/support/api.ts.
- Коммиты conventional, английский.

## Review Focus

1. Paged `read_file` не должен ломать существующие вызовы без offset/limit.
2. FTS5-миграция на существующей БД (WAL) обязана быть идемпотентной и не терять строки.
3. PTC-аппрув не должен позволять approve из песочницы без HITL-решения оператора.
4. Удаление legacy runtime не должно оставить сессии без пути восстановления.
5. Workbench-инспектор не должен ломать клавиатурную навигацию и visual-бейзлайны.

---

## Волна 1 — инструменты и хранилище

### Task 1: Paged read + edit_file
**Files:** loom/agent/tools/files.py, tests/test_agent_files.py
**Interfaces:** `read_file(path, offset: int | None = None, limit: int | None = None)`;
`edit_file(path, old_string, new_string, replace_all=False)` (effect WRITE).
- [x] Тест: paged read возвращает нумерованный срез; без offset/limit — прежнее поведение
  (raw-файл, один character-бюджет; достигается через `offset/limit: None` в args-модели).
- [ ] Тест: edit заменяет ровно одно вхождение, падает на 0/2 без replace_all.
- [ ] Реализация, зелёный прогон, коммит.

### Task 2: FTS5 памяти и сессий
**Files:** loom/server/store.py, tests/test_store.py
**Interfaces:** `search_memories(query, limit)` → bm25-ранжирование; `search_sessions(query, limit)`.
- [ ] Тест: миграция идемпотентна; ранжирование ставит точное совпадение выше.
- [ ] Тест: snippet и limit соблюдаются.
- [ ] Реализация (FTS5 + триггеры), зелёный прогон, коммит.

### Task 3: Per-call grants и HITL в PTC
**Files:** loom/agent/policy.py, loom/execution/ptc_bridge.py, loom/agent/tools/code.py, tests
**Interfaces:** `EffectPolicy.grant(scope)`; `ToolBridge(approval=Callable[[str, Mapping], bool])`.
- [x] Тест: ASK из песочницы бросает actionable-ошибку; сессионный grant делает вызов
  разрешённым; DENY всегда бросает; grant живёт до конца сессии.
- [ ] Реализация, зелёный прогон, коммит.

### Task 4: Структурированный PTC и parallel
**Files:** loom/execution/ptc_bridge.py, tests/test_ptc_bridge.py
**Interfaces:** `tools.<name>() -> ToolOutput(str)` c `.data`/`.ok`; `tools.parallel(calls)`.
- [ ] Тест: .data/.ok доезжают; parallel сохраняет порядок и изолирует ошибки.
- [ ] Реализация, зелёный прогон, коммит.

## Волна 2 — память и знания

### Task 5: Доменная память с evidence + авто-skill_write
**Files:** loom/agent/memory.py, loom/server/store.py, loom/agent/skills_service.py, tests
**Interfaces:** kinds += domain_insight, dataset_lesson; memories.run_id; `suggest_skill(session_id)`.
- [ ] Тест: извлечение сохраняет evidence (session_id/run_id) и не дублирует.
- [ ] Тест: успешная сессия с healing предлагает skill_write.
- [ ] Реализация, зелёный прогон, коммит.

### Task 6: delegate_research
**Files:** loom/agent/tools/research.py (new), loom/server/runner_service.py, tests
**Interfaces:** `delegate_research(task, sources=None, max_steps=8) -> ToolResult`.
- [ ] Тест: дочерний цикл не видит мутирующих тулов; возвращает синтез и артефакты.
- [ ] Реализация, зелёный прогон, коммит.

## Волна 3 — рантайм и домен

### Task 7: Один execution path (удаление legacy graph) — отдельная волна
**Files:** loom/core/agent_graph.py (delete), loom/app/session_graph.py (delete),
loom/server/runner_service.py, loom/server/store.py, tests

**Почему отдельная волна.** Граф — не мёртвый код: он обслуживает `LOOM_AGENT_LOOP=0`,
явные chain-манифесты и детерминированный `reproduce`, и его тесты
(`test_graph`, `test_checkpointer`, `test_chain_session`, `test_plan_wiring`,
`test_reference_hitl`, `test_qc`, `test_healing`, `test_pilot`,
`test_import_shims`) проверяют реальные HITL/resume-сценарии. Удаление требует
портирования этих путей на PlanService, а не удаления файлов.

**Порядок миграции:**
1. `reproduce`: `loom/reproduce/run.py` уже оркестрирует validate → run → judge;
   заменить graph-драйвер на `PlanService` + существующий finalize, оставить
   `runtime="graph"` только для уже сохранённых строк.
2. Chains: компилировать `ChainSpec` в `ExecutionPlan` при старте сессии и вести
   его через `PlanService`; HITL-гейты становятся plan-level approvals
   (`approve_plan`), а не узлами LangGraph.
3. **Interactive — сделано:** агент стал рантаймом по умолчанию
   (`agent_loop: bool = True`); `session_runtime` отдаёт `graph` только явному
   манифесту (reproduce), chain или legacy-переключателю `LOOM_AGENT_LOOP=0`.
   Осталось: мигрировать старые строки `runtime="graph"` в `agent` после дренажа.
4. Удалить `loom/core/agent_graph.py`, `loom/app/session_graph.py`,
   `make_checkpointer`/SqliteSaver и маркер `graph`; переписать/удалить тесты
   графа на тесты PlanService.
5. Полный прогон, визуальные проверки не затрагиваются, коммит.

- [x] Тест: новая интерактивная сессия не возвращает graph; явный манифест и chain — возвращают.
- [ ] Тест: reproduce и chain идут через PlanService без LangGraph.
- [ ] Удаление файлов и тестов графа, зелёный прогон, коммит.

### Task 8: Reference-шаг плана
**Files:** loom/execution/models.py, loom/execution/compiler.py, loom/execution/service.py,
loom/references/pin.py, tests
**Interfaces:** `PlanStep.kind == "reference"`; `ReferenceStepRunner`.
- [ ] Тест: план с reference-шагом пинит и проверяет sha256 до pipeline-шага.
- [ ] Реализация, зелёный прогон, коммит.

### Task 9: Живой прогресс Nextflow внутри шага
**Files:** loom/runner/stream.py, loom/server/runner_service.py, tests
**Interfaces:** `summarize_progress(events, expected=None) -> StepProgress`
(`completed/failed/current/by_process`); payload шага получает агрегат.
- [ ] Тест: submitted/completed из .nextflow.log дают проценты.
- [ ] Реализация, зелёный прогон, коммит.

### Task 10: Матрица evals
**Files:** evals/test_task_scenarios.py, examples/synthetic-rnaseq (fixtures)
- [ ] 8–10 сценариев: битый FASTQ, OOM+repair, samplesheet-конфликт, аннотация, reproduce.
- [ ] Зелёный `make eval`, коммит.

## Волна 4 — дизайн-система

### Task 11: Precision Bio tokens и шрифты
**Files:** web/design/tokens.css, webapp/public/fonts/*, webapp/index.html, npm run sync-tokens
- [ ] Тёмная графитовая база, тёплая бумажная светлая, bio-teal/jade/sodium акценты.
- [ ] Локальные Inter/JetBrains Mono/Newsreader; check:contrast зелёный; sync-tokens:check.

## Волна 5 — Workbench

### Task 12: 3-панельный Workbench + инспектор + timeline
**Files:** webapp/src/App.tsx, webapp/src/views/InspectorPanel.tsx (new),
webapp/src/components/Transcript.tsx, api/types.ts, visual stubs
- [ ] Правый инспектор (Отчёт/План/Файлы/Метрики), удаление вкладки Наблюдения.
- [ ] Overview timeline bar сессии.
- [ ] typecheck, vitest, visual, коммит.

### Task 13: Кастомные карточки инструментов
**Files:** webapp/src/components/transcript/AgentChain.tsx, tools/*.tsx (new)
- [ ] run_python (код+stdout+график+вложенный PTC), bash-капсула, run_plan DAG,
  papers-карточки, file-pills.
- [ ] vitest + visual, коммит.

### Task 14: Единый live-dock и умный композер
**Files:** webapp/src/components/SessionCards.tsx, Composer.tsx, ui/ (new)
- [ ] Один 32px док Goal+Todo+Jobs; @file и /skill автокомплит.
- [ ] vitest + visual, коммит.

### Task 15: RO-Crate Passport, HITL-гейты, стриминг
**Files:** webapp/src/views/ReportView.tsx, components/HitlCard.tsx,
components/transcript/Turn.tsx, lib/streaming.ts (new)
- [ ] Паспорт воспроизводимости; терминал/diff/план-карточки в HITL;
  инкрементальный markdown-стриминг.
- [ ] vitest + visual, коммит.

## Волна 6 — верификация и docs

### Task 16: Полный прогон и документация
- [ ] ruff/mypy/pytest/webapp/playwright зелёные.
- [ ] README Known limitations/Roadmap, docs/api.md, docs/evals.md обновлены.
