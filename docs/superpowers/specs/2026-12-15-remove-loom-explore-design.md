# Удаление Loom Explore из Loom — дизайн

Дата: 2026-12-15. Статус: согласовано пользователем («делай все»).

## Зачем

Исследовательский слой Loom Explore (corpus, темы, гипотезы, research state/report,
литературное чтение, режим сессии Explore) теперь живёт отдельным продуктом Lise
(`/Users/vitalypesnev/Projects/lise`). Lise README прямо говорит, что корпусная схема и
provenance выросли из Apache-2.0 explore-слоя Loom. Дублировать его в Loom больше не нужно:
Loom остаётся платформой воспроизводимого выполнения (ExecutionPlan → Nextflow → verdict →
RO-Crate → audit), а не исследовательским ассистентом.

## Что остаётся (главный функционал)

- `loom/explore/models.py` и `loom/intake/*` — data-first приёмка данных (DataProfile,
  ReferenceChoice, Decision, Verification): это часть контура пайплайнов, не research-слой.
- Trust-контракт `mode`: `reproduce` (авторитетный verdict) / `explore` (без verdict).
- ExecutionPlan/PlanService, Nextflow runner, registry, healing, RO-Crate, audit, auth.
- Агентская сессия: чат, HITL `smart`/`manual`, `run_plan`/`read_run`, `run_python`/`bash`,
  `notebook_*`, `run_tool`, `env_info`/`ensure_environment`, biobases, `data_sources`,
  `enrichment`, `profile_data`, `pin_reference`, skills, memory, goals, uploads, SPA.
- Данные существующих БД не удаляются: таблицы corpus_* и колонка sessions.agent_mode
  остаются в старых базах, просто перестают читаться. Свежие БД их не создают.

## Что удаляется

1. **Corpus-слой:** `loom/corpus/*`, `loom/agent/tools/{corpus,cite,promote}.py`,
   `loom/agent/research_state.py`, corpus-API (`/corpus/*`, `/sessions/{id}/corpus`,
   `/sessions/{id}/topic`, `/sessions/{id}/report/research`, promotions), Pydantic-модели,
   DDL corpus_* + FTS + миграции v5/v6, corpus-факты, corpus-aware память,
   `render_research_report` и его хвост в finalize.
2. **Режим сессии Explore:** `agent_mode` (auto/explore) как понятие — из API, store, schema,
   webapp, config; профиль HITL `free`, DiskBudget и explore-лимиты
   (`LOOM_EXPLORE_REQUIRE_APPROVAL`, disk_budget_mb, download_limit_mb);
   `_EXPLORE_SYSTEM_PROMPT`; темы; `ExploreSessionPanel`, `lib/corpus.ts`, переключатель
   Auto/Explore и выбор темы в композере, вкладки corpus/hypotheses.
3. **Литературное чтение:** инструмент `literature` (search/read/cited/supplementary/references)
   и `loom/agent/tools/sources/*` (кроме общих fence-хелперов `wrap_source`/`SOURCE_CLOSE`,
   которые переносятся в `loom/agent/tools/fence.py` и остаются для сетевых инструментов).
   Из research-делегирования убираются corpus-инструкции и critic-гейт гипотез; сам `delegate`
   (recon/research/critic) остаётся общим инструментом Auto.
4. **Тесты/evals** удалённых поверхностей, упоминания в README/docs/api.md/agent-auto.md.

## Совместимость и решения

- Старая сессия с `agent_mode='explore'` или `hitl_profile='free'` читается как обычная
  агентская сессия: неизвестный профиль падает на `smart`, колонка agent_mode игнорируется.
  Миграции данных нет.
- `SCHEMA_VERSION` не понижается; удалённые миграции v5/v6 просто не выполняются — старые
  таблицы остаются как есть (данные не теряем).
- Публичные формы ответов, где было `agent_mode`, теряют это поле; это осознанный breaking
  change для внутреннего API, версия не бампается.
- `loom/explore` как пакет data-first остаётся; слово Explore в trust-контракте остаётся.

## Попутные исправления по ревью

- Удалить мёртвый `agent_fallback_enabled` / `LOOM_AGENT_FALLBACK` (потребитель удалён в 5f6f4e8).
- `_PRE_COMMAND_TIMEOUT_S` → настройка `pre_command_timeout_s` / `LOOM_PRE_COMMAND_TIMEOUT_S`.
- `_script_pipeline`: валидируемый конструктор вместо `model_construct`; `NextflowSpec`
  принимает абсолютный путь локального скрипта.
- Coverage gate 82 — один источник правды в `pyproject.toml` (`[tool.coverage.report] fail_under`),
  `make test` идёт с `--cov=loom`, CI не дублирует число.
- README: поправить формулировку про SQLite (есть пул read-only соединений);
  docstring `mark_verification`: INVALID — намеренный операторский/recovery-путь без owner-check.

## Проверка

- `tests/test_explore_removed.py` — контракт удаления (красный до правок): модули не
  импортируются, маршруты 404, инструментов нет, `HITL_PROFILES` без `free`, свежая БД без
  corpus-таблиц, старая БД с ними открывается.
- `tests/test_review_fixes.py` — конфиг pre-command timeout, абсолютный путь NextflowSpec,
  отсутствие agent_fallback, fail_under в pyproject.
- `pytest tests/ -q`, ruff, mypy; webapp `npm run typecheck && npm test && npm run format:check &&
  npm run check:contrast && npm run build`, Playwright.
- Реальный запуск: Docker compose (или локальный сервер), Playwright-сценарий главного
  экрана/сессии, проверка отсутствия Explore-вкладок; Safari через computer use — UX-осмотр.
