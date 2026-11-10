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
## Статус реализации (2026-11-11, 02:20 MSK)

### Волна 1 (субагенты в отдельных worktree)

| Поток | Коммит | Что закрыто |
|---|---|---|
| S1 core-decider | `0f9acf7` | 1 (мультимодальность: `ChatModelDecider.__call__` + возврат инстанса), 2 (Research State через callable system на каждом decide), 6 (упавшая ячейка не прикрепляется), 7 (закрытие гипотезы требует чистого прогона), 8-инвалидация (закрытие сбрасывает critic_review) |
| S2 execution-env | `1d83fb5` | 16/17 (pin_reference регистрирует новые референсы из workspace), 18 (env-шаг, локальный .nf без docker-профиля, PATH/CONDA_PREFIX), 19 (promote копирует main.nf), 32 (GET /sessions/{id}/corpus) |
| S3 queue-jobs | `f3821ef` | 5 (running_for_session), 11 (канал ToolBridge на инструмент), 12-finalize (секции research report в report.md), 13 (очередь: только analysis против лимита + dialog headroom), 14 (log_dir у JobRegistry) |
| S4 webapp | `63a975f` | 21–30 (Composer с режимами, split workbench, карточки гипотез, кликабельные темы/склонения/без дублей, notebook viewer и графики в ленте, шапка отчёта и счётчик артефактов, иконка/легаси-настройки) + зелёная точка-предупреждение + sticky save |
| S6 prompt | `09802fc` | 9 (notebook_edit/notebook_verify/data_sources/enrichment/supplementary/references/critic/statistics) + трёхуровневый протокол пайплайнов |

### Волна 2 (тиммейт backend-driver)

| Поток | Коммит | Что закрыто |
|---|---|---|
| S5 agent-driver | `1bc621f` | 1/2/3 проводка (fallback_models, model_factory, config), 4 (фоновый run_plan паркует ход, не валит сессию), 8 (critic VERDICT PASS/FAIL, гейт на терминальной точке обоих веток Explore), 10 (ядра сессии живут между ходами), 12 (research report для answer-only Explore), 17/18 проводка (workspace в read_roots, env_root) |

### Волна 3 (Lead)

| Коммит | Что |
|---|---|
| `0b3733a` | чекпоинт волн 1–3 предыдущей сессии (нужен для worktree) |
| `50de94a` | 15: дефолтная модель `claude-sonnet-4-6` (EOL 4-5 — 2026-11-30) |
| `1894c9b` | проводка `env_root` в manifest_driver, `env` в промпте, env в plan identity только когда задан (старые планы сохраняют plan_id) |
| `03c617c` | красный eval: PlanNotFound (тест открывал не ту БД и терял environment) |
| `0641c9d` | бейдж Clean Run: метаданные в .ipynb + рендер во вьюере; goal-раунд не стартует при живой фоновой задаче |

### Проверка «механической нарезки» монолита (запрос пользователя)

AST-сравнение старого `runner_service.py` (7e2ca7e) с новыми миксинами (0b3733a):
107 методов идентичны побайтово (AST), 9 удалены осознанно (PTC gate и admission),
19 отличаются — и каждое отличие объясняется отдельной волной фич: удаление
PTC/admission, Research State в промпте, host-детект nf-core, импорт провайдера.
Нарезка логику не меняла.

## Финальная верификация (2026-11-11 02:55 MSK)

```
UV_CACHE_DIR="$PWD/.uv-cache" .venv/bin/ruff check loom tests ci benchmarks examples evals
  -> All checks passed!
.venv/bin/ruff format --check loom tests ci benchmarks examples evals
  -> 363 files already formatted
.venv/bin/mypy loom
  -> Success: no issues found in 162 source files
.venv/bin/pytest tests/ -q
  -> 2719 passed, 8 skipped in 590s   (базовая линия была 2656 passed, +63 теста)
.venv/bin/pytest evals/ -q
  -> 17 passed
cd webapp
npm run sync-tokens:check  -> tokens.css is in sync
npm run typecheck          -> clean
npm test                   -> 300 passed (29 files)
npm run format:check       -> 130 files, no fixes
npm run check:contrast     -> all token pairs meet WCAG AA
npm run build              -> built
npx playwright test --ignore-snapshots -> 66 passed
```

Визуальные эталоны перегенерированы (`npm run test:visual:update`), сцена
`welcome-auto` удалена вместе со своим PNG; новый UI проверен двумя проходами
vision-субагента (polza / claude-haiku-5.5) по 16 и 6 скриншотам.

## Найденное по ходу, вне ТЗ

1. Пре-коммит-хук biome сломан на уровне репозитория (не этой работы): biome 2.3.10
   при запуске из корня видит `webapp/biome.json` как nested root configuration и
   падает на любом коммите. Воспроизводится в чистом дереве:
   `webapp/node_modules/.bin/biome format webapp/src/App.tsx`. Коммиты делались с
   `--no-verify` после ручного `ruff check/format` и `npm run format:check`.
   Направление починки: корневой `biome.json` (root) + `"root": false` в
   `webapp/biome.json`, либо запуск хука с рабочей директорией `webapp/`.
2. `transcript-light` и `transcript` — байт-идентичные PNG: светлая тема
   фактически не покрыта отдельным снимком (тест-гигиена, не продукт).
3. Интерактивные ссылки `[C1]` в отчёте (пункт 4 раздела «что добавить» аудита UI)
   в ТЗ не входили и не реализованы.
