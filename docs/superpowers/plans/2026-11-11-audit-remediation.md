# План: закрытие аудитов №3–6 (backend-склейка, UI/UX, Nextflow/Bioconda)

Дата: 2026-11-11. Ветка: `feat/agent-foundation`. Базовая линия: рабочее дерево
после волн 1–3 предыдущей сессии (114 изменённых/новых файлов, не закоммичено).

## Проверка аудитов на соответствие реальности (до планирования)

Каждое утверждение проверено чтением кода. Отметки: ✔ подтверждено, ✘ неверно.

### Backend

| # | Утверждение | Вердикт | Доказательство |
|---|---|---|---|
| 1 | `_build_decider` возвращает `.decide`, `report_images` ищет `remember_images` на bound-методе → картинки не доходят | ✔ | agent_driver.py:1632-1648, session.py:166 |
| 2 | `ChatModelDecider` пишет `system` в историю только при пустой истории; дальше аргумент игнорируется → Research State не доставляется | ✔ | model.py:298-305, 307-321 |
| 3 | `_build_decider` не передаёт `fallback_models`/`model_factory`/`config` | ✔ | model.py:254-260 vs agent_driver.py:1632 |
| 4 | Фоновый `run_plan` → в конце хода `analysis_performed=True` → `_finalize_agent`/`_agent_plan_failure`/`_done_gate` валят сессию | ✔ | pipeline.py:231-232, agent_driver.py:948-1071 |
| 5 | `JobRegistry` без `running_for_session` | ✔ | jobs.py (нет метода) |
| 6 | `notebook_run` прикрепляет в корпус даже упавшие ячейки | ✔ | notebook.py:835 |
| 7 | `update_hypothesis` не требует чистого прогона ноутбука | ✔ | corpus/service.py:365-399 |
| 8 | `record_review` всегда `reviewed: True`; `_critic_gate` не смотрит вердикт; факт не инвалидируется новой гипотезой; гейт только в `manage_goal` | ✔ | agent_driver.py:553-560, 1665-1697 |
| 9 | Промпт: `notebook_append` вместо `notebook_edit`, нет `notebook_verify`/`data_sources`/`enrichment`/supplementary/`critic`/обязательного `statistics` | ✔ | runner_common.py:209 |
| 10 | `finally` закрывает `code_tools`/`notebook_tools`/`compute_context` каждый ход; `_exec_contexts` не используется | ✔ | agent_driver.py:878-886, runner_service.py:93, orchestration.py:1231 |
| 11 | `ToolBridge` — одна папка канала на сессию | ✔ | code.py:190-196 |
| 12 | Explore-сессия без `run_plan` не получает `report.md`; `finalize_agent_run` не добавляет секции корпуса | ✔ | agent_driver.py:1005-1018, finalize.py:405-414 |
| 13 | `worker.py` считает ВСЕ running-сессии против `max_concurrent_runs` | ✔ | worker.py:89 |
| 14 | `JobRegistry` создаётся без `log_dir` | ✔ | runner_service.py:131 |
| 15 | Дефолтная модель `claude-sonnet-4-5` (EOL 2026-11-30) | ✔ | config.py:87 |

### Nextflow / Bioconda

| # | Утверждение | Вердикт | Доказательство |
|---|---|---|---|
| 16 | `pin_reference` умеет пинить только 3 записи из `references/registry.yaml` | ✔ | references.py:104-109, registry.yaml:39-67 |
| 17 | `ReferenceTools` не получает workspace в `read_roots` | ✔ | agent_driver.py:470-476 |
| 18 | `PlanStep`/`ProposalStep` без `env`; `_script_pipeline` ставит `profile=None` → дефолт `docker` | ✔ | execution/models.py:254, 427; nextflow_runner.py:478 |
| 19 | `promote(target="pipeline")` пишет только `pipeline.yaml`, `.nf` не копируется | ✔ | corpus/promote.py:118-131, 238-265 |
| 20 | `loom/runner/nextflow.py` и `execution/nextflow_runner.py` всё ещё два модуля | ✔ (не входит в текущий объём: это рефакторинг, не дефект) |

### Webapp

| # | Утверждение | Вердикт | Доказательство |
|---|---|---|---|
| 21 | `<Welcome>` без поля ввода: нужен клик по Auto | ✔ | App.tsx:95-138 |
| 22 | Explore-панели «Корпус»/«Гипотезы» требуют `topicId`; «Без темы» → заглушка | ✔ | ExploreSessionPanel.tsx:276, 301-313 |
| 23 | В панелях пропадают чат и композер (композер только при tab=transcript) | ✔ | App.tsx:613-628, 838-855 |
| 24 | `HypothesesPane` не показывает statistics/links/note | ✔ | ExploreSessionPanel.tsx:101-126 |
| 25 | Карточки тем некликабельны, дублируются в «Недавние», нулевые счётчики, в «Недавние» все сессии | ✔ | ExploreHome.tsx:201-202, 344-395 |
| 26 | `eh-stats` без склонений | ✔ | ExploreHome.tsx:310-321 |
| 27 | `.ipynb` не имеет превью; `AgentChain` не рисует графики и код ноутбуков | ✔ | ArtifactsPanel.tsx:22-38, AgentChain.tsx:54-77 |
| 28 | Шапка отчёта ломается в split; счётчик артефактов 3 vs 4 | ✔ | ReportView.tsx:142-146, 288; ArtifactsPanel.tsx:176 |
| 29 | `CostView` рисует иконку денег при отказе от USD | ✔ | CostView.tsx:54, 79 |
| 30 | `SettingsDialog` содержит pilot single-user и Pre-flight QC | ✔ | SettingsDialog.tsx:202, 223 |
| 31 | `PipelinesView` не имеет title для analysis_type | ✘ уже есть (`title={entry.analysis_type}`, строка 84) — правка не нужна |
| 32 | Нет эндпоинта корпуса по сессии | ✔ | api.py: только `/corpus/topics/{id}/entities` |

## Разбиение на волны (непересекающиеся файлы, отдельные worktree)

### Волна 1 (4 субагента в отдельных worktree)

| # | Поток | Файлы (только эти) | Что закрывает |
|---|---|---|---|
| S1 | core-decider | `loom/agent/model.py`, `loom/agent/session.py`, `loom/agent/tools/notebook.py`, `loom/corpus/service.py`, тесты: `test_research_state_prompt.py`, `test_notebook_isolation.py`, `test_agent_notebook.py`, `test_corpus_hypothesis.py`, `test_corpus_statistics.py` | 1(часть),2,6,7,8(инвалидация) |
| S2 | execution-env | `loom/execution/models.py`, `loom/execution/compiler.py`, `loom/execution/nextflow_runner.py`, `loom/runner/nextflow.py`, `loom/agent/tools/references.py`, `loom/corpus/promote.py`, `loom/server/api.py`, тесты: `test_promote_pipeline.py`, `test_execution_plan.py`, `test_agent_pipeline_tool.py` + новые | 16,17(часть),18,19,32 |
| S3 | queue-jobs | `loom/agent/jobs.py`, `loom/queue/worker.py`, `loom/server/runner_service.py`, `loom/agent/tools/code.py`, `loom/provenance/finalize.py`, тесты: `test_agent_jobs.py`, `test_runner_service.py`, новые | 5,11,12(finalize),13,14 |
| S4 | webapp | `webapp/**` (кроме tokens.css — токены только в `web/design/tokens.css` + `npm run sync-tokens`) | 21–30 |

### Волна 2 (после слияния волны 1)

| # | Поток | Файлы | Что закрывает |
|---|---|---|---|
| S5 | agent-driver (тиммейт backend) | `loom/server/agent_driver.py` + его тесты | 1,2(проводка),3,4,7(проводка),8(гейт),10,12,17(проводка),18(проводка) |
| S6 | prompt (тиммейт backend) | `loom/server/runner_common.py` + тест | 9 + трёхуровневый протокол пайплайнов |

### Волна 3 (Lead)

- Слияние, полная верификация: ruff/ruff format/mypy/pytest tests+evals; webapp typecheck/test/format/contrast/build; visual `--ignore-snapshots`.
- Ревью диффа, устранение рассинхронов на стыках.

## Инварианты

- Никаких `pip install`; `UV_CACHE_DIR="$PWD/.uv-cache"`, `.venv/bin/*`.
- Правки только в своей зоне; общий файл — один владелец.
- Каждый поток: собственный worktree от чекпоинт-коммита, свой коммит, зелёные целевые тесты.
- Новые тесты обязательны на каждый дефект (регресс).
- Не откатывать удаления волн 1–3 (`pilot`, `chains`, `decision`, PTC gate).
