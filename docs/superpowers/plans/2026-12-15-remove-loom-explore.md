# Удаление Loom Explore Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: superpower-executing-plans (inline, этот сеанс). Шаги с чекбоксами.

**Goal:** убрать из Loom исследовательский слой Loom Explore (корпус, темы, гипотезы, research state/report, литературу, режим Explore), оставить execution core, и поправить мелкие находки ревью.

**Architecture:** три атомарные задачи: backend-удаление с контрактным тестом; удаление Explore-UI; попутные исправления ревью. Данные старых БД не удаляются.

**Tech Stack:** Python 3.11+, FastAPI, SQLite, pytest, React/TypeScript/Vitest, Playwright.

**Spec:** `docs/superpowers/specs/2026-12-15-remove-loom-explore-design.md`

## Global Constraints

- Новых зависимостей нет.
- `ruff check`, `ruff format --check`, `mypy loom`, `pytest tests/ -q`, webapp typecheck/test/format:check/contrast/build.
- Данные старых БД не дропать; `SCHEMA_VERSION` не понижать.
- `loom/explore/models.py` и `loom/intake/*` НЕ трогать (data-first intake).
- Trust-контракт `mode` (`reproduce`/`explore`) НЕ трогать.
- Коммиты: `test|refactor|fix(scope): #plan-N ...`, `git add` только явными путями.
- Пользователь дал явное «делай все»: гейты Г2–Г4 и коммиты согласованы.

## Review Focus

- Старая сессия с `agent_mode='explore'` / `hitl_profile='free'` не должна ломать загрузку.
- Свежая БД после удаления schema-объектов открывается и проходит все main-тесты.
- `wrap_source`/`SOURCE_CLOSE` продолжают работать для network/web_fetch после удаления `sources/`.
- `make test` действительно применяет coverage-гейт из pyproject (fail_under читается coverage).
- `_script_pipeline` больше не обходит pydantic-валидацию, но локальный скрипт по-прежнему запускается.

---

## Task 1 — backend: убрать corpus/research слой и режим Explore (#plan-1)

**Files (delete):** `loom/corpus/*`, `loom/agent/tools/{corpus,cite,promote}.py`, `loom/agent/research_state.py`, `loom/agent/tools/sources/*`; тесты corpus/research/promote/literature/sources/critic; `evals/test_explore_scenario.py`.

**Files (modify):** `loom/store/schema.py`, `loom/store/store.py`, `loom/store/__init__.py`, `loom/server/{api,agent_driver,runner_common,web_ui,runner_service,orchestration,system}.py`, `loom/agent/{memory,subagent,policy}.py`, `loom/agent/tools/{network,research,notebook,biobases,pipeline}.py`, `loom/core/config.py`, `loom/provenance/{finalize,report_sections}.py`, `loom/agent/tools/fence.py` (new — перенос `wrap_source`/`SOURCE_CLOSE`/`SOURCE_OPEN`/`_fence_text`).

**Steps:**
- [x] Добавить `tests/test_explore_removed.py` (контракт удаления) — красный.
- [x] `pytest tests/test_explore_removed.py -q` → FAIL.
- [x] Удалить модули/тесты, поправить импорты и API, schema без corpus DDL/FTS/миграций, `agent_mode`/`free`/DiskBudget/explore-лимиты убрать; литературу и `sources/` убрать, fence перенести.
- [x] `pytest tests/test_explore_removed.py -q` → PASS; точечные тесты main-контуров зелёные.
- [x] Коммит: `test(explore): #plan-1 ...` и `refactor(explore): #plan-1 ...`.

## Task 2 — webapp: убрать Explore UI (#plan-2)

**Files:** `webapp/src/App.tsx`, `components/{Composer,Header,Sidebar}.tsx`, `api/{client,types}.ts`, `lib/mode.ts`, `store/appStore.ts`, `lib/transcript/group.ts`, `components/transcript/AgentChain.tsx`, `components/InspectorPanel.tsx`, `lib/events.ts`; удалить `views/ExploreSessionPanel.*`, `lib/corpus.*`, `views/explorePanel.test.ts`, `views/hypotheses.test.tsx`, `components/Composer.topic.test.tsx`; visual-тесты и stub API.

**Steps:**
- [x] Новый тест `webapp/src/lib/mode.removed.test.ts`: в `lib/mode` нет `AGENT_MODES`/`isExploreSession` — красный.
- [x] `npm test -- mode.removed` → FAIL.
- [x] Удалить UI/типы/методы API и переключатель Auto/Explore; оставить trust-метки «Авторитетно»/«Без вердикта».
- [x] `npm run typecheck && npm test && npm run build` → PASS.
- [x] Коммиты `test(webapp): #plan-2 ...`, `refactor(webapp): #plan-2 ...`.

## Task 3 — попутные исправления ревью (#plan-3)

**Files:** `loom/core/config.py`, `loom/execution/nextflow_runner.py`, `loom/registry/loader.py`, `loom/server/{agent_driver,runner_common}.py`, `loom/provenance/...` docstring, `pyproject.toml`, `Makefile`, `.github/workflows/regression.yml`, `AGENTS.md`, `README.md`.

**Steps:**
- [x] `tests/test_review_fixes.py`: env `LOOM_PRE_COMMAND_TIMEOUT_S` → config; `NextflowSpec(pipeline=<abs path>)` валиден; у `LoomConfig` нет `agent_fallback_enabled`; pyproject `fail_under == 82` — красный.
- [x] `pytest tests/test_review_fixes.py -q` → FAIL.
- [x] Удалить мёртвый `agent_fallback_enabled`/`LOOM_AGENT_FALLBACK`; добавить `pre_command_timeout_s` и проброс до runner; `_script_pipeline` через валидируемый конструктор; coverage `fail_under=82` в pyproject + `make test --cov=loom`, убрать дубль из CI; README-формулировка SQLite; docstring INVALID.
- [x] `pytest tests/test_review_fixes.py -q` → PASS; целевые проверки; коммит `test: #plan-3 ...`, `fix: #plan-3 ...`.

## Финальная проверка

- Полный `pytest tests/ -q`, ruff, mypy, evals; webapp проверки; Docker-стенд + Playwright-сценарий + UX-осмотр в Safari.
- Свежий код-ревью субагентом (deepseek high) всего диффа; исправить Critical/Important.

## Итог

- Полный pytest: 2808 passed, 8 skipped, coverage 85.62% (порог 82 из pyproject); evals: 16 passed.
- ruff/format/mypy — чисто; webapp typecheck/test (414)/format:check/contrast/build — зелёные; Playwright visual 68 passed.
- Docker compose (api+worker+updater) поднят и проверен через Playwright MCP и Safari CUA; UX-ревью скриншотов.
- Свежий код-ревью (deepseek high): 0 Critical; Important/Minor исправлены в d759080 (domain_insight в FACT_KINDS, skills без literature, docs, JSON 404 для /corpus, legacy free→smart, hash fallback, pre_command propagation).
- Legacy-события corpus_summary в старых журналах остаются читаемыми (d69d82a).
