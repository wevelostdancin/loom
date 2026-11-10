# План: полный автономный научный цикл (инженерная автономность + научная строгость)

Дата: 2026-11-10. Ветка: feat/agent-foundation. Базовая линия: 2577 passed, 8 skipped.

## Цель

Снять инфраструктурные ограничения (асинхронный compute с авто-пробуждением, manage_goal,
OS-песочница, nf-core) и поднять научную строгость (Research State, статистический гейт
гипотез, изолированные ядра ноутбуков с Restart&Run All, critic-субагент, реальные био-базы),
затем расчистить легаси и закрепить evals с ground truth.

## Волна 1 (параллельно, непересекающиеся файлы)

| # | Поток | Файлы (только эти) | Результат |
|---|-------|--------------------|-----------|
| T1 | Async compute + auto-wake | loom/agent/jobs.py, loom/agent/tools/pipeline.py, loom/agent/tools/run_tool.py, loom/agent/tools/tasks.py, loom/server/runner_service.py, tests/test_agent_jobs.py, tests/test_agent_pipeline_tool.py, tests/test_agent_run_tool.py | run_plan/run_tool с background=true; внешние job-ы в JobRegistry; on_finished будит сессию; pending-wake факт |
| T2 | manage_goal | loom/agent/goals.py, NEW loom/agent/tools/goal.py, NEW tests/test_agent_goal_tool.py | set/checkpoint/complete/blocked/status; blocked останавливает драйвер |
| T3 | Sandbox + runtime | loom/core/sandbox.py, loom/core/sandbox_worker.py, loom/core/config.py, NEW loom/execution/container_runtime.py, NEW tests/test_sandbox_native.py, NEW tests/test_container_runtime.py | native-режим (ctypes/multiprocessing/asyncio) под OS-песочницей; детект nextflow/docker/singularity/сети |
| T4 | Bio sources | loom/agent/tools/network.py, NEW loom/agent/tools/biobases.py, NEW tests/test_agent_biobases.py | supplementary PMC, references, GEO/ENA, Enrichr/STRING |
| T5 | Corpus science | loom/corpus/service.py, loom/agent/tools/corpus.py, NEW loom/agent/research_state.py, NEW tests/test_corpus_statistics.py, NEW tests/test_research_state.py | обязательные статистики при закрытии гипотезы; рендер Research State |
| T6 | Evals | NEW evals/test_ground_truth_scenarios.py, evals/fixtures/** | 3 детерминированных ground-truth сценария |

## Волна 2 (Lead, после Волны 1)

- T7: изолированное ядро на ноутбук + notebook_restart_run_all + запрет attach без чистого прогона.
- T8: delegate(mode="critic") — холодный контекст, чеклист статистики.
- T9: FREE_GUARDRAILS (repeated_result/no_progress), MAX_STEPS_CAP, recon-инструменты.

## Волна 3 (Lead)

- T10: удаление pilot/decision/chains, PTC gate, мёртвых healing-стратегий, сжатие promote.py,
  разрезание runner_service.py на orchestrator/driver/manifest.

## Инварианты

- Проверки: ruff check/format, mypy loom, pytest (целевые), полный прогон в конце.
- Никаких глобальных pip install; uv --frozen; .venv проекта.
- Правки только в своей зоне; runner_service.py — только Lead.
- Коммиты не делать без указания.

## Статус реализации (2026-11-10)

### Сделано и проверено

| # | Что | Где | Тесты |
|---|-----|-----|-------|
| T1 | `run_plan(background=true)` / `run_tool(background=true)`: внешние job-ы в `JobRegistry`, `finish()` идемпотентен; `on_finished` будит сессию, занятая сессия паркует wake в факт `job_wake` и дренит на терминальной точке; `read_job` отдаёт `elapsed_s`, поэтому ожидание живой работы — прогресс | jobs.py, tools/pipeline.py, tools/run_tool.py, runner_service.py, store.py | test_agent_jobs, test_agent_pipeline_tool, test_agent_run_tool, test_agent_async_wake |
| T2 | `manage_goal` (set/checkpoint/complete/blocked/status); `blocked` останавливает драйвер; критерии и чекпоинты в `goal_state`; регистрация и промпт | goals.py, tools/goal.py, runner_service.py | test_agent_goal_tool, test_agent_goals |
| T3 | `SandboxPolicy.native_extensions` (auto/on/off): под OS-обёрткой/контейнером воркер разрешает ctypes/multiprocessing/asyncio/subprocess, сеть и границы workspace остаются; `container_runtime.detect()` и `pipeline_state`; nf-core больше не забанен хардкодом, причина называет отсутствующий компонент | core/sandbox.py, sandbox_worker.py, config.py, execution/container_runtime.py, runner_service.py | test_sandbox_native, test_container_runtime, test_pipeline_state_runtime |
| T4 | `literature action=supplementary` (PMC ZIP → workspace/suppl, path-traversal/размеры/шифрование), `action=references` (обратный граф); `data_sources` (GEO/SRA/ENA/download с sha256), `enrichment` (Enrichr/STRING) | tools/network.py, tools/biobases.py | test_agent_biobases, test_agent_literature, test_agent_network_tools |
| T5 | Статистический гейт закрытия гипотезы (test, n, effect_size, p_value|padj, confounders_checked, negative_control) + evidence; `Research State` с fingerprint для кэша промпта; инъекция в системный промпт каждый ход | corpus/service.py, corpus/models.py, tools/corpus.py, agent/research_state.py, runner_service.py | test_corpus_statistics, test_research_state, test_research_state_prompt |
| T6 | 4 ground-truth пробы (батч-эффект, инверсия контраста, silent join drop, integrity truth) | evals/test_ground_truth_scenarios.py, evals/fixtures | evals |
| T7 | Изолированное ядро на каждый ноутбук (run_python — отдельный scratch), `fresh=true` и `notebook_verify` = Restart & Run All, `clean_run` в результате и заметке, eviction при >3 ядрах | tools/notebook.py, tools/code.py, runner_service.py | test_notebook_isolation, test_agent_notebook |
| T8 | `delegate(mode="critic")`: холодный контекст, статистический чеклист, без записи в корпус и без run_plan, с run_python для пересчёта; вердикт пишется в факт `critic_review`; Explore не может закрыть цель без ревью | tools/research.py, subagent.py, tools/goal.py, runner_service.py | test_agent_critic |
| T9 | FREE_GUARDRAILS: repeated_action 6/12, repeated_result 4/8, no_progress 4/8; `MAX_STEPS_CAP` 12→24; recon получает sandboxed `run_python` | guardrails.py, tools/research.py, subagent.py | test_agent_critic, test_agent_guardrails |

### Отложено (осознанно, отдельная волна)

T10 — архитектурная расчистка. Не начата: это удаление/переписывание ~4–5 тыс. строк
(`pilot`, `decision`, `chains`, PTC gate, `promote.py`, разрез `runner_service.py`) с
переписыванием десятков тестов. Делать это в конце длинной сессии без отдельного
прогона и ревью — значит сломать зелёный main. План:

1. `chains`: убрать `loom/chains/` и `compile_chain`; преднастроенный воркфлоу = сохранённый
   `PlanProposal`. Файлы: `loom/chains/*`, `loom/execution/compiler.py`, `loom/server/api.py`,
   `loom/server/runner_service.py`, `loom/provenance/{finalize,report_sections}.py`, `tests/*chain*`.
2. `pilot`/`decision`: `export_session` → `loom/provenance/export.py`, `inbox_items` → `store.py`,
   затем удалить `loom/pilot/`, `loom/decision/`, `loom/server/pilot.py`, `pilot_admission`.
3. PTC gate: удалить `_PtcGate`/`_wait_for_ptc_approval`, оставить `on_approval=None` (отказ
   с понятным сообщением); `agent_approval_llm` — удалить.
4. `healing`: оставить OOM-удвоение памяти и `nextflow -resume`; остальные стратегии удалить.
5. `promote.py` 1005 строк → ~150: агент готовит `SKILL.md`/manifest в workspace, promote
   атомарно копирует проверенный по sha256 файл после одобрения.
6. `runner_service.py` 5.5k строк → `SessionOrchestrator` + `AgentSessionDriver` +
   `ManifestSessionDriver`.
7. `nextflow.py` + `nextflow_runner.py` → один `NextflowStepRunner`.

Каждый пункт — отдельный коммит с полным прогоном `ruff/mypy/pytest --cov`.

## Верификация (финальная, 2026-11-10 23:32 MSK)

```
uv run --frozen ruff check loom tests evals        -> All checks passed!
uv run --frozen ruff format --check loom tests evals -> 357 files already formatted
uv run --frozen mypy loom                          -> Success: no issues found in 165 source files
uv run --frozen pytest tests/ -q --cov=loom --cov-fail-under=82
                                                   -> 2731 passed, 8 skipped in 554s
                                                      coverage 86.50% (порог 82%)
uv run --frozen pytest evals -q                    -> 15 passed, 2 failed (обе падают и на HEAD:
                                                      admission_decision=None и PlanNotFound в
                                                      evals/test_task_scenarios.py — пре-существующие)
```

Найденный по ходу дефект тестовой гигиены: полный прогон накапливает >1024 открытых fd, и
`select.select` в двух e2e-хелперах песочницы падал с `ValueError: filedescriptor out of range`.
Исправлено на `select.poll` (не ограничен FD_SETSIZE); утечка fd в наборе остаётся отдельной
задачей гигиены (не влияет на продукт).

## Что осознанно не сделано

- T10 (расчистка) — см. выше, отдельная волна.
- `webapp/` не менялся, поэтому фронтовые проверки не запускались (typecheck/test/build не
  затронуты); API-контракты не менялись.
- Коммиты не делались: рабочее дерево содержит изменения и 18 новых файлов.

## Волна 3 (T10) — выполнена

| Пункт | Что сделано | Было -> стало |
|---|---|---|
| **PTC gate** | Удалены `_PtcGate`, `_wait_for_ptc_approval`, `_ptc_approval_hook`, `_expire_ptc_gate`, `_clear_ptc_gate_locked`, `_answer_ptc`, ожидание в approve/reject, shutdown-wake. `CodeTools` больше не получает `on_approval`: `tools.*` с ASK внутри `run_python` получает честный отказ вместо зависшего ожидания. Удалён `agent_approval_llm` (отдельный LLM-вызов ради одной фразы о риске) и `LOOM_AGENT_APPROVAL_LLM` | -152 строк в runner, -1 env |
| **chains** | Удалён пакет `loom/chains/`, `ChainSpec`/`ChainStep`, `compile_chain` (compiler/service/__init__), поле `analysis.chain` и его валидатор, ветки в api/runner/provenance, данные `pipelines/chains/`, 3 тест-файла; identity-тесты переписаны на `compile_agent_proposal` | -182 строки пакета, -~250 строк ветвлений |
| **pilot/decision** | `loom/pilot/` и `loom/decision/` удалены. `validate_data_dir`/`validate_analysis_inputs` -> `loom/intake/roots.py`; `inbox_items` -> `loom/server/inbox.py`; `build_export` -> `loom/provenance/export.py`; роутер -> `loom/server/system.py` (`build_system_router`, без неиспользуемого `/estimate`). Удалены `admission_decision`, `pilot_admission`, `_admit`/`_pause_for_admission`/`_refuse_admission`; evals переведены на профиль (blocking risks). Удалены `Envelope`, `SequenceCompatibility`, `Decision.sequence_compatibility` | -784 строки пакетов, -~200 строк admission |
| **healing** | `strategies.py` 683 -> 327: остался только `OOMStrategy` (exit 137/104, удвоение с потолком 64 GB). Семантические ошибки (контиги, samplesheet, индекс, версия) больше не «лечатся» фиктивно — `match_strategy` возвращает None, `failure_payload` честно говорит `unknown`. Мёртвые `param_adjustments`/`index_commands` удалены из `execution/service.py` | -356 строк |
| **promote** | `corpus/promote.py` 1005 -> 300: агент сам пишет `SKILL.md`/`pipeline.yaml` и передаёт текст; `create_proposal` валидирует и пишет только строку БД с sha256; `approve_proposal` перепроверяет digest и путь и пишет атомарно | -705 строк |
| **runner_service** | 5 468 -> 128 строк: `runner_common.py` (helpers + типовой шов `_RunnerBase`), `orchestration.py` (54 метода: потоки, lease, HITL, жизненный цикл), `agent_driver.py` (26: тулы, промпты, цикл, research state), `manifest_driver.py` (44: analysis.yaml, plan, QC, provenance). Фасад реэкспортирует исторические имена | -5 340 строк в одном файле |

Проверки волны 3: `ruff check/format` и `mypy loom` зелёные; полный прогон — см. ниже.

## Финальная верификация (после T10)

```
uv run --frozen ruff check loom tests evals        -> All checks passed!
uv run --frozen ruff format --check loom tests evals -> 348 files already formatted
uv run --frozen mypy loom                          -> Success: no issues found in 162 source files
uv run --frozen pytest tests/ -q --cov=loom --cov-fail-under=82
                                                   -> 2656 passed, 8 skipped in 615s
                                                      coverage 85.93% (порог 82%)
uv run --frozen pytest evals -q                    -> 16 passed, 1 failed (пре-существующий
                                                      PlanNotFound в test_task_scenarios.py, падает и на HEAD)
cd webapp && npm run typecheck                     -> ok
npm test                                           -> 288 passed (26 files)
npm run format:check                               -> 126 files checked, ok
npm run check:contrast                             -> All token pairs meet WCAG AA
npm run build                                      -> built
npx playwright test --ignore-snapshots             -> 62 passed
```

Итог по коду: `git diff --stat` — 81 файл, +2 892 / −11 254 строки (net −8 362), плюс 27 новых файлов.
Коммиты не делались.
