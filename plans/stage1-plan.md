# Технический план Этапа 1 (MVP) — loom

> Версия 1.1. Детализация [tech-spec-mvp.md](tech-spec-mvp.md) v1.1 и
> [product-plan.md](product-plan.md) v3.1 до уровня рабочих пакетов, файлов,
> интерфейсов и критериев приёмки. Базируется на фактическом состоянии кода
> после Этапа 0 (см. §1).
> Изменения v1.1 (по ревью): WP1 и WP2 развязаны — WP2 стартует первым с
> явным pipeline в analysis.yaml, WP1 параллельно; graceful shutdown Nextflow
> в WP2; таблица events с seq для SSE в WP3; реалистичная оценка 14–18 нед;
> порядок немедленного запуска (§3.1); WP8 стартует рано, не в конце.

---

## 1. Текущее состояние после Этапа 0 (факт, не план)

### 1.1 Реализовано и покрыто тестами

| Компонент | Файлы | Состояние |
|---|---|---|
| Ядро агента | [loom/core/graph.py](../loom/core/graph.py) — LangGraph-цикл с HITL-узлами и reject-flow; [loom/core/execution.py](../loom/core/execution.py); [loom/core/self_critic.py](../loom/core/self_critic.py); [loom/core/prompts/](../loom/core/prompts/system.py) | Готово |
| LLM / MCP | [loom/llm/factory.py](../loom/llm/factory.py), [loom/mcp/client.py](../loom/mcp/client.py); `nest-asyncio` убран (зафиксировано в [pyproject.toml](../pyproject.toml)) | Готово |
| Реестр | [loom/registry/loader.py](../loom/registry/loader.py), [loom/registry/index.py](../loom/registry/index.py), [loom/registry/enums.py](../loom/registry/enums.py), [loom/registry/references.py](../loom/registry/references.py); первый пайплайн [pipelines/rnaseq-de-rice/pipeline.yaml](../pipelines/rnaseq-de-rice/pipeline.yaml); [references/registry.yaml](../references/registry.yaml) | Готово |
| Runner | [loom/runner/nextflow.py](../loom/runner/nextflow.py) — единственный путь запуска, без shell, params-file; [loom/runner/params.py](../loom/runner/params.py) — pydantic-валидация, запрет смешивания референсов | Готово |
| Сервер | [loom/server/api.py](../loom/server/api.py) — работают `/health`, `/ready`, `/pipelines`, `POST /sessions` + enqueue, `GET .../pending`; стабы: `task`, `events` (heartbeat), `approve`/`reject`, `report`, `cost`, batch (501) | Каркас |
| Store | [loom/server/store.py](../loom/server/store.py) — все 6 таблиц §11; [loom/server/checkpointer.py](../loom/server/checkpointer.py) — SqliteSaver | Готово |
| CLI | [loom/cli/main.py](../loom/cli/main.py) — `run` scaffold, `validate`, `pipelines`, `serve` | Каркас |
| CI | [ci/check_forbidden_deps.py](../ci/check_forbidden_deps.py); пример синтетики [benchmarks/synthetic/example_analysis.yaml](../benchmarks/synthetic/example_analysis.yaml) | Частично |

### 1.2 Пустые пакеты-заглушки (объём Этапа 1)

`loom/selector/`, `loom/healing/`, `loom/provenance/`, `loom/notifications/`,
`loom/queue/`, `web/`, `benchmarks/eval_selector/` (только `.gitkeep`),
`ci/regression.yml` отсутствует.

---

## 2. Рабочие пакеты Этапа 1

Сводка:

| WP | Название | Оценка | Зависит от |
|---|---|---|---|
| WP1 | Selector: LLM-классификация + fallback | 1.5–2 нед | — |
| WP2 | Связка графа с сервером: реальное исполнение + HITL wiring + graceful shutdown | 2–2.5 нед | — |
| WP3 | SSE-стриминг: trace polling + события графа + events table | 1–1.5 нед | WP2 |
| WP4 | Self-healing v0 + классификация вмешательств | 2–3 нед | WP2 |
| WP5 | Provenance: вердикты + RO-Crate + отчёт | 3–4 нед | WP2, WP4 |
| WP6 | Cost-трекинг | 0.5–1 нед | WP2 |
| WP7 | Queue worker + batch API | 2 нед | WP2 |
| WP8 | Gradio-демо | 2–3 нед | WP3, WP5 |
| WP9 | Eval selector + CI-гейт | 1 нед | WP1 |
| WP10 | Webhooks | 0.5 нед | WP7 |

---

### WP1. Selector (1.5–2 нед)

**Цель**: задача на естественном языке → пайплайн из реестра + уверенность;
при низкой уверенности — топ-3 для HITL.

**Файлы:**

- `loom/selector/classifier.py`:
  ```python
  @dataclass
  class Selection:
      pipeline: str | None  # имя из реестра или None при fallback
      confidence: float  # доля согласия self-consistency
      candidates: list[str]  # топ-3 при низкой уверенности
      rationale: str  # краткое обоснование LLM (в отчёт)


  def select_pipeline(task: str, index: RegistryIndex, llm) -> Selection: ...
  ```
  Механика: промпт с `name + description + analysis_type + input_types` всех
  пайплайнов реестра; **3 независимых выборки** LLM; согласие ≥ 2/3 → высокая
  уверенность; иначе fallback. Ответ LLM — строго JSON
  `{"pipeline": "...", "rationale": "..."}` (парсинг с retry, невалидный JSON
  = голос «против»).
- `loom/selector/fallback.py`: формирование топ-3 (по совпадению
  `input_types`/`analysis_type` из задачи, затем по порядку реестра) и
  структура для `hitl_pending` (`type: "pipeline_choice"`).
- `loom/selector/__init__.py`: публичный экспорт.

**Интеграция**: узел `select_pipeline` в [loom/core/graph.py](../loom/core/graph.py)
заполняет `AgentState.hitl_pending` при низкой уверенности; при
`hitl_config.approve_pipeline_choice` — interrupt_before всегда.

**Важно**: WP1 НЕ блокирует WP2. Граф в WP2 стартует с явным
`pipeline: rnaseq-de-rice` в `analysis.yaml` — путь без классификации.
Selector подключается к готовому графу последним шагом WP1; до этого узел
`select_pipeline` при явном пайплайне просто прокидывает его дальше.

**Тесты** (`tests/test_selector.py`): фейковый LLM с фиксированными ответами —
согласие 3/3, 2/3, 1/3; невалидный JSON; пустой реестр; negative-задача
(нет подходящего пайплайна → fallback).

---

### WP2. Связка графа с сервером (2–2.5 нед, включая graceful shutdown)

**Цель**: `POST /sessions/{id}/task` реально запускает граф; HITL
approve/reject работает через API; CLI `loom run` исполняет анализ.

**Изменения:**

1. `loom/server/runner_service.py` (новый) — сервис исполнения сессии:
   - сборка графа: `build_graph(llm, system_prompt, execute_fn, run_pipeline_fn,
     checkpointer, hitl_config, self_critic)` — параметры из `analysis.yaml`
     (`hitl.approve_*`) или дефолты;
   - фоновый запуск: `asyncio.create_task` / thread executor; статусы в
     [loom/server/store.py](../loom/server/store.py):
     `pending → running → waiting_hitl | done | failed`;
   - при `interrupt_before`: запись в `hitl_pending` (type, content JSON),
     статус `waiting_hitl`;
   - события шагов графа → in-process очередь для WP3.
2. [loom/server/api.py](../loom/server/api.py):
   - `POST /sessions/{id}/task` — persist задачи, запуск сервиса;
   - `POST .../approve` — тело `{"type": ..., "content": {...}}`; валидация
     type против `hitl_pending`; `graph.stream(None, config)` (resume);
   - `POST .../reject` — тело `{"type": ..., "comment": "..."}`;
     `graph.update_state(reject_comment=...)` + resume; комментарий
     превращается в HumanMessage внутри approve-узла (уже реализовано в
     [loom/core/graph.py](../loom/core/graph.py));
   - `GET .../pending` — из `hitl_pending` (уже работает, дополнить content).
3. [loom/cli/main.py](../loom/cli/main.py): `loom run` — реальный прогон
   (синхронный, без сервера): сборка графа, стриминг шагов в stdout, отчёт в
   конце.
4. Конфиг: расширение [loom/core/config.py](../loom/core/config.py) —
   `hitl_defaults`, `selector_confidence_threshold` (0.67), `max_agent_retries`.

**Ключевые решения:**
- Один процесс FastAPI исполняет графы (MVP); изоляция — через
  `max_concurrent_runs` в WP7.
- `thread_id = session_id` — resume по чекпоинту после рестарта сервера
  (§13.1: сессии восстанавливаются из чекпоинта).

**Graceful shutdown Nextflow (рестарт сервера посреди прогона):**

Без этого resume узла запустит Nextflow **второй раз** на тех же данных:
чекпоинт сохранён до входа в `run_pipeline`, а процесс в фоне продолжает
работать. Митигация (~20–30 строк, входит в оценку WP2):

- `run_id` и `work_dir` сохраняются в состояние сессии **до** вызова
  `run_pipeline` — чекпоинт фиксирует запуск;
- перед запуском — проверка `work_dir` на живой прогон (`.nextflow.log` /
  `nextflow.pid`): если процесс running — подключение через `-resume`,
  а не новый запуск;
- при resume узел `run_pipeline` идёт по ветке «подключиться к существующему
  run_id», а не «запустить новый».

**Тесты**: e2e с фейковым LLM и фейковым runner — полный цикл
task → plan → params → run → interpret → verdict (с явным pipeline, без
selector); approve/reject через TestClient; рестарт сервера → resume сессии
из чекпоинта **без второго Nextflow-процесса** (graceful shutdown).

---

### WP3. SSE-стриминг (1–1.5 нед, включая events table)

**Цель**: живой поток событий в UI: шаги агента + прогресс Nextflow.

**Файлы:**

- `loom/runner/stream.py`:
  ```python
  def tail_trace(
      trace_path: Path, stop: Callable[[], bool], interval_s: float = 5.0
  ) -> Iterator[TraceEvent]:
      """Polling trace.txt раз в 5 сек (§8); дельты строк → TraceEvent."""
  ```
  События: процесс запущен/завершён, %cpu, rss, elapsed. Парсинг
  `nextflow.log` — запрещён (хрупко).
- [loom/server/store.py](../loom/server/store.py): **новая таблица `events`**
  с монотонным `seq` (session_id, seq, kind, payload JSON, created_at) —
  события пишутся из узлов графа и `tail_trace`; переживают рестарт сервера
  и переподключение UI.
- `loom/server/events.py`: гибрид — чтение из `events` (история, replay по
  `Last-Event-ID`) + in-process очередь для low-latency live-событий.
  SSE-заголовок `id: <seq>` на каждом событии; при reconnect клиент шлёт
  `Last-Event-ID`, сервер продолжает с `seq > last`.
- [loom/server/api.py](../loom/server/api.py): `GET .../events` —
  StreamingResponse из шины; формат SSE: `event: <kind>\ndata: <json>`.
  Виды событий: `stage`, `agent_step`, `pipeline_progress`, `hitl_pending`,
  `verdict`, `error`, `done`.

**Тесты**: unit `tail_trace` на временном trace-файле (дельты, stop);
интеграционный — SSE-поток TestClient содержит события всех видов; replay
по `Last-Event-ID` после разрыва; события переживают рестарт сервера
(читаются из таблицы `events`).

---

### WP4. Self-healing v0 (2–3 нед)

**Цель**: типовые сбои Nextflow лечатся автоматически; каждое вмешательство
классифицируется и логируется.

**Файлы:**

- `loom/healing/strategies.py`:
  ```python
  class Strategy(Protocol):
      def matches(self, failure: FailureContext) -> bool: ...
      def apply(self, run: PipelineRunRequest) -> PipelineRunRequest | None: ...


  # Реализации: OOMStrategy (снизить memory/threads + -resume),
  # MissingIndexStrategy (скачать/построить индекс),
  # VersionMismatchStrategy (пиннуть версию).
  ```
  `FailureContext` строится из stderr/trace прогона (паттерны: exit code,
  «Killed», «OOM», «Reference not found»).
- `loom/healing/interventions.py`:
  ```python
  class InterventionType(str, Enum):
      INFRASTRUCTURAL = "infrastructural"  # не понижает вердикт
      COSMETIC = "cosmetic"  # не понижает
      PARAMETRIC = "parametric"  # понижает до reproduced_with_interventions
      STRUCTURAL = "structural"  # требует подтверждения человека
  ```
  Каждая стратегия объявляет свой тип; лог вмешательства:
  `{type, strategy, before, after, timestamp}` → состояние сессии → WP5.
- Интеграция в [loom/runner/nextflow.py](../loom/runner/nextflow.py): после
  неуспешного прогона — цикл стратегий (макс. 2 вмешательства на прогон);
  после исчерпания — 1 retry агента (перечитать лог, альтернативный параметр,
  §13.1) → затем `waiting_hitl` (manual review).

**Тесты**: паттерны failure → стратегия выбирается; OOM → параметры
понижаются; лимит вмешательств; классификация типов.

---

### WP5. Provenance: вердикты + RO-Crate + отчёт (3–4 нед)

**Цель**: каждый прогон завершается вердиктом, RO-Crate и Markdown-отчётом.

**Файлы:**

- `loom/provenance/verdict.py`:
  ```python
  def compute_verdict(ground_truth, outputs, thresholds,
                      interventions) -> Verdict
  ```
  Placeholder-метрики MVP: RNA-seq DE — overlap DE-генов ≥ 0.8 И корреляция
  log2FC ≥ 0.9; 16S — совпадение таксонов (род) ≥ 0.8. Пять вердиктов §12
  (reproduced / reproduced_with_interventions / requires_human_confirmation /
  not_reproduced_explained / not_reproduced_unexplained). Каркас калибровки:
  интерфейс `Metric` + registry метрик (полная калибровка — v1.0).
- `loom/provenance/etl.py`: Nextflow trace → RO-Crate (маппинг §14.1:
  process/tag → CreateAction, container → SoftwareApplication, файлы → File
  с sha256, params → PropertyValue, вмешательства → Action с
  intervention_type). Валидация пакетом `rocrate`, round-trip тест.
  Зависимость `rocrate` — в optional extras `provenance`.
- `loom/provenance/report.py`: Markdown-отчёт — вердикт, пороги, метрики,
  лог вмешательств, стоимость (WP6), ссылки на артефакты.
- [loom/server/api.py](../loom/server/api.py): `GET .../report` — из стаба
  в реальный отчёт; запись вердикта в таблицу `verdicts`, артефактов в
  `artifacts` ([loom/server/store.py](../loom/server/store.py)).

**Storage**: MVP — локальная папка `runs/{session_id}/` (MinIO — после
решения открытого вопроса №3; интерфейс `ArtifactStore` с реализациями
`LocalStore` / `MinioStore`, чтобы замена не трогала остальной код).

**Тесты**: verdict на синтетических ground_truth/outputs (все 5 исходов);
ETL round-trip; генерация отчёта (golden-файл).

---

### WP6. Cost-трекинг (0.5–1 нед)

- Обёртка LLM в [loom/llm/factory.py](../loom/llm/factory.py): подсчёт
  input/output токенов на вызов (callback или подсчёт по usage в ответе);
  запись в таблицу `costs` ([loom/server/store.py](../loom/server/store.py)).
- `compute_seconds` — время узлов графа.
- [loom/server/api.py](../loom/server/api.py): `GET .../cost` — агрегат по
  сессии: токены по провайдеру, cost_usd, compute_seconds.
- Прайс-лист: `loom/core/config.py` → `cost_per_mtok: dict[str, float]`
  (по моделям); для Ollama — 0.
- Замер бюджета прогона на синтетике (цель < $10, §6 product-plan).

**Тесты**: подсчёт токенов на фейковом LLM; агрегация эндпоинта.

---

### WP7. Queue worker + batch (2 нед)

**Цель**: «много анализов от заказов»: batch из analysis.yaml, ограничение
параллелизма, приоритеты.

**Файлы:**

- `loom/queue/worker.py`:
  ```python
  def worker_loop(store, service, config) -> None:
      """FIFO из таблицы queue; priority: interactive 0 < batch 10;
      running_count < max_concurrent_runs (из LoomConfig);
      HITL в batch-сессии: если approve_* = false — автономно;
      иначе waiting_hitl + webhook (WP10)."""
  ```
  Запуск: отдельный поток/процесс рядом с FastAPI (`loom serve` стартует
  worker автоматически; флаг `--no-worker`).
- `loom/queue/batch.py`: `POST /batch` — список analysis.yaml → создание
  сессий с `batch_id`, enqueue; `GET /batch/{id}` — агрегат статусов;
  `/items` — элементы с session_id; `/cancel` — pending → cancelled,
  running → nextflow cancel через [loom/runner/nextflow.py](../loom/runner/nextflow.py).
- [loom/server/api.py](../loom/server/api.py): 4 batch-эндпоинта из 501-стабов.
- Retry batch-элемента: 1 автоматический (self-healing WP4) → failed +
  уведомление.

**Тесты**: FIFO и приоритеты; лимит параллелизма; cancel; retry; batch из
3 analysis.yaml (e2e, §17).

---

### WP8. Gradio-демо (2–3 нед)

**Цель**: аспирант формулирует задачу словами, утверждает план/параметры,
получает отчёт — без разработчика.

**Файл**: `web/gradio_demo.py` (запуск: `loom ui` или `python web/gradio_demo.py`;
общается только через HTTP API — никакого прямого импорта ядра).

| Компонент | Функция | Оценка |
|---|---|---|
| `gr.ChatInterface` (streaming) | Чат; этапы через `GET .../events` (WP3) | 2–3 дня |
| Панель этапов | select → plan → params → run → verdict | 1–2 дня |
| HITL-карточки | Утвердить/Отклонить: пайплайн (топ-3), план, параметры, вывод → `approve`/`reject` | 1–2 нед |
| Карточка вердикта | Вердикт + пороги + вмешательства + RO-Crate + стоимость | 2–3 дня |
| Batch dashboard | Список заказов, статусы, drill-down в сессию | 3–5 дней |
| История сессий | Прогоны из artifact store | 1–2 дня |

**Тесты**: smoke — приложение поднимается; интеграционные — через API
(TestClient), UI-логика отдельно от Gradio-обёртки.

---

### WP9. Eval selector + CI-гейт (1 нед)

- `benchmarks/eval_selector/` — **20–30 пар «задача → пайплайн»** (§7
  tech-spec; не 10 — с двумя пайплайнами 10 примеров ничего не измеряют):
  - по 8–10 на каждый тип MVP (rnaseq_de, metagenomics_16s);
  - пограничные: «RNA-seq после обогащения», «метатранскриптомика»;
  - неоднозначные: «анализ микробиома» (16S или shotgun?);
  - требующие уточнения: «дифференциальная экспрессия» (какой организм?);
  - negative: задача без пайплайна → должна попадать в fallback.
- Формат: YAML-файлы `task` + `expected` (pipeline | fallback).
- `benchmarks/eval_selector/run_eval.py`: прогон selector на наборе,
  accuracy, отчёт по категориям.
- `ci/regression.yml`: тривиальный синтетический бенчмарк + eval selector;
  **гейт accuracy ≥ 0.8** на PR, затрагивающих `core/`, `selector/`,
  `prompts/`. LLM-зависимые тесты — по флагу (нужен API-ключ), в CI —
  записанные фикстуры + отдельный nightly-прогон с живым LLM.

**Тесты**: сам раннер eval (на фейковом LLM); гейт-скрипт.

---

### WP10. Webhooks (0.5 нед)

- `loom/notifications/webhooks.py`: события → Slack/Telegram:
  batch-элемент done/failed; waiting_hitl (со ссылкой на утверждение);
  вердикт not_reproduced_unexplained (красный флаг). Интерактивные сессии —
  не уведомляем.
- Конфиг: `LoomConfig.webhooks: {slack_url, telegram_token, telegram_chat}`
  (env-переменные, не в git).
- Отправка — из queue worker (WP7) и сервиса сессий (WP2); retry 3 с
  backoff; недоступность webhook не валит сессию.

**Тесты**: фейковый HTTP-эндпоинт (respx/httpx MockTransport) — события,
retry, изоляция сбоев.

---

## 3. Порядок работ и вехи

```mermaid
flowchart LR
  WP2[WP2 graph-server] --> WP3[WP3 SSE]
  WP2 --> WP4[WP4 healing]
  WP4 --> WP5[WP5 provenance]
  WP2 --> WP6[WP6 cost]
  WP2 --> WP7[WP7 queue batch]
  WP3 --> WP8[WP8 gradio]
  WP5 --> WP8
  WP1[WP1 selector] --> WP9[WP9 eval CI]
  WP7 --> WP10[WP10 webhooks]
```

WP1 и WP2 **независимы и могут идти параллельно**: WP2 работает с явным
`pipeline` в `analysis.yaml` без классификации; selector подключается к
готовому графу в конце WP1. Если разработчик один — WP2 первым (он
критичнее); если два — параллельно.

| Веха | Содержание | Проверяемый результат |
|---|---|---|
| **M1** (нед 1–3) | **WP2 первым** + WP1 параллельно | Сквозной прогон через API с явным pipeline в analysis.yaml: план → параметры → запуск runner → интерпретация; approve/reject работают; рестарт сервера не плодит двойные Nextflow-прогоны; selector подключается к готовому графу |
| **M2** (нед 4–7) | WP3 + WP4 + WP5 | SSE-поток в UI-заглушку; OOM лечится автоматически с логом вмешательства; вердикт + RO-Crate + отчёт |
| **M3** (нед 8–11) | WP6 + WP7 + WP9 + WP10; WP8 стартует раньше — сразу после WP3 и чернового WP5 | Batch из 3 analysis.yaml; Gradio-демо (ранний релиз аспирантам — источник фидбека); eval accuracy ≥ 0.8 в CI; webhooks |

**Критерий выхода из MVP** (§3.3 product-plan, проверяемый):
1. Аспирант в Gradio-демо формулирует задачу на естественном языке,
   утверждает план и параметры, получает отчёт с вердиктом — без
   разработчика, < 1 часа работы человека;
2. Реестр ≥ 2 пайплайнов разных типов; selector корректен на eval ≥ 20
   примеров (accuracy ≥ 0.8).

### 3.1 Порядок запуска (немедленный, эта неделя)

1. **Baseline (полдня, доменный эксперт)** — [plans/baseline-survey.md](baseline-survey.md).
   Не сделан; блокирует §4 (сколько пайплайнов упаковывать) и WP1 (размер
   реестра). Если покажет < 3 дней или 15+ типов — план пересматривается
   до значительных инвестиций.
2. **WP2 старт (разработчик, приоритет)** — связка графа с сервером на одном
   пайплайне `rnaseq-de-rice`, явный pipeline в `analysis.yaml`, без selector.
   Цель — end-to-end через API к концу недели 2. WP2 — самый рискованный
   пакет (LangGraph interrupt-resume в связке с сервером): сломается —
   узнаем на неделе 2, а не на неделе 8.
3. **WP1 параллельно** (второй разработчик, либо доменный эксперт помогает
   с промптами) — selector с fallback и топ-3.
4. **WP8 Gradio — не в конце**: старт, как только WP3 (SSE) работает и WP5
   даёт черновые отчёты. Демо на аспирантах — источник фидбека, который
   может изменить приоритеты.
5. Если M1 не достигается к концу недели 3 — пересмотр; если достигается —
   WP3/WP4/WP5/WP6/WP7 параллельно по силам.

---

## 4. Параллельные работы доменного эксперта (не код)

| Работа | Оценка | К вехе |
|---|---|---|
| Упаковка анализа №1 — RNA-seq DE (уровни 0–3) | 3–4 нед | M2 |
| Упаковка анализа №2 — 16S, `pipelines/ampliseq-16s-soil/` (можно урезанно, уровни 0–1) | 2–3 нед | M3 |
| Генератор синтетики среднего уровня (FASTQ, polyester/RSEM-sim) | итеративно | M3 |
| Пороги-placeholder в `pipeline.yaml` обоих пайплайнов | 1–2 дня | M2 |
| Примеры для eval selector (совместно с разработчиком) | 3–5 дней | M3 |

**≥ 2 разных типа анализа — обязательное условие выхода из MVP** (валидация
plugin-архитектуры).

**Узкое место**: суммарно 5–7 недель работы доменного эксперта. При 0.5 FTE
упаковка займёт 10–14 недель — дольше разработки. Это не повод пересматривать
план, но повод не удивляться в месяце 3: критический путь MVP может пройти
через доменного эксперта, а не через разработчика.

---

## 5. Опциональные срезы (если нужно быстрее)

| Срез | Экономия | Последствие |
|---|---|---|
| ETL RO-Crate → v1.0 (provenance на уровне trace) | −2–3 нед | Артефакт к статье — в v1.0 |
| HITL-кнопки в Gradio → v1.0 (HITL через CLI) | −1–2 нед | Демо теряет главный UX |
| Webhooks → v1.0 | −0.5 нед | Batch без уведомлений |
| 16S урезанный (уровни 0–1) | −1–2 нед | Меньше воспроизводимость 16S |

Со всеми срезами: ~9–11 недель вместо 11–15. Plugin-архитектура валидируется
в любом случае.

---

## 6. Открытые вопросы (решить до/в начале Этапа 1)

1. **Порог уверенности selector** (2/3 self-consistency) — подтвердить на
   eval-наборе (WP9); при необходимости скорректировать.
2. **Docker vs Singularity** на сервере лабы → `nextflow_profile` в
   [loom/core/config.py](../loom/core/config.py).
3. **MinIO**: выделенный сервер или контейнер рядом с Nextflow? До решения —
   WP5 работает через `LocalStore` (интерфейс `ArtifactStore` готовит замену).
4. **Версии nf-core/rnaseq и nf-core/ampliseq** для пиннинга; доступность
   локального registry контейнеров.
5. **Формат samplesheet для 16S** — согласовать с доменным экспертом при
   заполнении `pipeline.yaml`.
6. **Прайс-лист LLM** для WP6 — какие модели в контуре лабы.

---

## 7. Что НЕ входит в Этап 1 (зафиксировано, §20 tech-spec)

- Кастомный веб-клиент, R SDK, миграция Snakemake/Bash/Jupyter (v1.0)
- Durable workflow на Postgres (v1.0; MVP — sqlite)
- Калибровка порогов, diagnostic report (v1.0)
- Воспроизведение чужих статей, реестр дефолтов инструментов (v1.0)
- Pipeline chaining с передачей артефактов (v1.0; место — `follow_up` в
  `analysis.yaml`)
- Embedding retrieval в selector (v1.0+, при росте реестра > ~20 пайплайнов)
- Backup MinIO, token-auth API (v1.0)
- Полиплоиды, оборудование, MCP HTTP/SSE (v2.0)

---

## 8. Риски Этапа 1 и митигации

| Риск | Митигация |
|---|---|
| Selector деградирует после правок промптов | Eval 20–30 + CI-гейт accuracy ≥ 0.8 (WP9) |
| Self-healing маскирует реальные проблемы | Классификация вмешательств (WP4) + понижение вердикта (WP5) |
| LangGraph interrupt-resume хрупок в связке с сервером | WP2 — первый сквозной тест до остальных WP; откат — HITL через CLI (срез) |
| Упаковка пайплайнов съедает сроки доменного эксперта | Уровни 0–3 параллельно с WP; 16S можно урезать |
| Рестарт сервера посреди Nextflow-прогона → двойной запуск на тех же данных | Graceful shutdown в WP2: run_id в state до вызова, проверка work_dir, подключение через -resume |
| Бюджет прогонов > $10 | Cost-трекинг с M1-замером (WP6); self-critique по флагу |
| MinIO не готов к M2 | Интерфейс `ArtifactStore`, MVP на `LocalStore` |

---

## 9. Реалистичная оценка

11–15 недель чистой разработки (WP1–WP10) при 1.0 FTE — нижняя граница.
С интеграционными издержками, отладкой, ревью и отпусками — **реалистично
14–18 недель**: один разработчик, основная задача — MVP к концу месяца 4–5.
Параллельная упаковка доменным экспертом (§4) при 0.5 FTE — 10–14 недель и
может стать критическим путём. Опциональные срезы (§5) сокращают разработку
до ~11–13 недель реалистично.

Дальнейшая полировка документа новой информации не даст: следующий шаг —
Baseline (§3.1, п.1) и WP2 (§3.1, п.2). Если baseline и WP2 покажут
неожиданное — возврат к плану; если нет — M1 к концу недели 3, MVP к концу
месяца 4–5.