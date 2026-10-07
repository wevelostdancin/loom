# Техническая спека MVP: платформа воспроизводимых агро/биотех-анализов

> Версия 1.1. Дополнение к [product-plan.md](product-plan.md) v3.1.
> Изменения v1.1: **batch/queue API + queue worker** (сценарий «много анализов
> от заказов»); **механика вызова Nextflow** (runner — единственный путь, LLM
> не пишет bash); **HITL-узлы графа** (явные approve_* узлы, reject flow);
> streaming Nextflow→SSE (polling trace); eval selector 20–30 примеров;
> session store schema; error handling strategy; cost endpoint; health/ready;
> analysis_type enum; формат реестра референсов; schema evolution; Nextflow
> config; логирование и уведомления; проверка nest-asyncio в spike.
> Имя репозитория: loom (ранее в плане — agro-agent).

---

## 1. Структура репозитория

```
loom/                              # свой репо (extract из Biomni, без его git-истории)
├── LICENSE                        # Apache-2.0
├── NOTICE                         # attribution: core based on Biomni (snap-stanford)
├── pyproject.toml                 # голая основа (§3.4)
├── loom/                          # пакет ядра
│   ├── core/
│   │   ├── graph.py               # LangGraph-цикл + HITL-узлы (§4)
│   │   ├── execution.py           # Python/R/Bash, timeout, обрезка вывода, графики
│   │   ├── self_critic.py         # узел self-critic
│   │   ├── config.py              # конфигурация (§3.4: nextflow_profile, nextflow_path)
│   │   ├── utils.py               # run_with_timeout и хелперы
│   │   └── prompts/               # system prompt (agro/biotech, шаблоны)
│   ├── llm/
│   │   └── factory.py             # get_llm(): Anthropic/OpenAI/Gemini/Ollama/Custom
│   ├── mcp/
│   │   └── client.py              # add_mcp / make_mcp_wrapper / create_mcp_server
│   ├── selector/
│   │   ├── classifier.py          # LLM-классификация задачи → пайплайн
│   │   └── fallback.py            # топ-3 при низкой уверенности
│   ├── registry/
│   │   ├── loader.py              # валидация pipeline.yaml / analysis.yaml (pydantic)
│   │   ├── index.py               # индекс реестра для selector
│   │   └── enums.py               # централизованный enum analysis_type (§6.4)
│   ├── runner/
│   │   ├── nextflow.py            # ЕДИНСТВЕННЫЙ путь запуска Nextflow (§5)
│   │   ├── params.py              # валидация параметров, запрет смешивания референсов
│   │   └── stream.py              # polling trace → события (§8)
│   ├── queue/
│   │   ├── worker.py              # queue worker, max_concurrent_runs (§9)
│   │   └── store.py               # очередь (sqlite таблица, §11)
│   ├── healing/
│   │   ├── strategies.py          # OOM / missing index / version mismatch
│   │   └── interventions.py       # классификация вмешательств
│   ├── provenance/
│   │   ├── etl.py                 # Nextflow trace → RO-Crate
│   │   ├── verdict.py             # вычисление вердикта
│   │   └── report.py              # Markdown-отчёт
│   ├── notifications/
│   │   └── webhooks.py            # Slack/Telegram по событиям (§13)
│   └── server/
│       ├── api.py                 # FastAPI (§7)
│       ├── sessions.py            # сессии, durable state (§11)
│       └── events.py              # SSE-стриминг
├── pipelines/                     # ПЛАГИНЫ: один пайплайн = одна папка
│   ├── rnaseq-de-rice/
│   │   ├── pipeline.yaml
│   │   ├── Dockerfile (или ссылка на nf-core контейнер)
│   │   └── README.md
│   └── ampliseq-16s-soil/
│       └── pipeline.yaml
├── references/
│   └── registry.yaml              # реестр референсов (§6.5)
├── web/
│   └── gradio_demo.py             # MVP UI поверх HTTP API (+ batch dashboard, §10)
├── cli/
│   └── main.py                    # typer: reproduce run <analysis.yaml>, reproduce batch
├── benchmarks/
│   ├── synthetic/                 # генератор + задачи
│   └── eval_selector/             # 20–30 пар «задача → пайплайн» (§7)
├── ci/
│   └── regression.yml
└── tests/
```

---

## 2. Extract ядра из Biomni

### 2.1 Карта переноса

| Целевой модуль | Источник в Biomni | Действие |
|---|---|---|
| `core/graph.py` | [a1.py:1381-1469](../biomni/agent/a1.py:1381) (generate), [1606-1643](../biomni/agent/a1.py:1606) (workflow) | Рефакторинг + **добавление HITL-узлов** (§4) |
| `core/execution.py` | [a1.py:1471-1553](../biomni/agent/a1.py:1471) + `run_python_repl`/`run_r_code`/`run_bash_script` из [utils.py](../biomni/utils.py) | Рефакторинг; маркеры `#!R`/`#!BASH` — как есть |
| `core/self_critic.py` | [a1.py:1579-1604](../biomni/agent/a1.py:1579) | Перенос узла |
| `core/prompts/` | [a1.py:1098-1143](../biomni/agent/a1.py:1098) | **Переписать**: «biomedical assistant» → «agro/biotech research assistant»; убрать PROTOCOL GENERATION-блок ([a1.py:1152-1155](../biomni/agent/a1.py:1152)); секции ресурсов заменить на реестр пайплайнов |
| `llm/factory.py` | [llm.py](../biomni/llm.py) `get_llm()` | Перенос; проверить зависимости от langchain-обёрток |
| `mcp/client.py` | [a1.py:350-588](../biomni/agent/a1.py:350), [a1.py:1995](../biomni/agent/a1.py:1995) | Вынести в отдельный модуль; stdio-only (HTTP/SSE — v2.0) |
| `core/config.py` | [config.py](../biomni/config.py) | Перенос; удалить `protocols_io_access_token`, `use_tool_retriever`; добавить `registry_path`, `nextflow_profile`, `nextflow_path` |
| `core/utils.py` | [utils.py](../biomni/utils.py) | Перенос частично; `langchain_to_gradio_message` ([utils.py:724](../biomni/utils.py:724)) — не переносить |

**Не переносится:** Gradio-демо ([a1.py:2627-3001](../biomni/agent/a1.py:2627)),
история/PDF ([a1.py:2061-2538](../biomni/agent/a1.py:2061)), retrieval
([a1.py:1646-1757](../biomni/agent/a1.py:1646) — переписывается как selector),
S3-автоскачивание ([a1.py:168-173](../biomni/agent/a1.py:168)), весь слой
tool/env_desc/know_how/protocols/eval/task/schema_db/biomni_env/tutorials,
[react.py](../biomni/agent/react.py), qa_llm/env_collection/function_generator.

### 2.2 Развязка зависимостей (проверяется в spike)

| Проверка | Критерий успеха |
|---|---|
| Импорты ядра из Biomed-слоя | `rg "from biomni.(tool|model|know_how)" core/ llm/ mcp/` — 0 вхождений после extract |
| Зависимость от полного langchain | Цикл запускается с `langgraph` + `langchain-core`, без остального langchain |
| **`nest-asyncio`** | **Найти, где используется в Biomni ([a1.py:380](../biomni/agent/a1.py:380) — внутри add_mcp). Определить: часть ядра или Biomed-слоя? Можно ли переписать на чистый async? Если нельзя — тащить, но зафиксировать как ТЕХДОЛГ extract, а не нормальную зависимость** |
| `MemorySaver` | Заменить на `SqliteSaver` (durable) — MVP sqlite, v1.0 Postgres |
| `thread_id=42` захардкожен ([a1.py:1774](../biomni/agent/a1.py:1774)) | Параметризовать: `thread_id = session_id` |

### 2.3 Порядок extract (по одному модулю, каждый с тестом)

1. `config.py` → `core/config.py`
2. `llm.py` → `llm/factory.py`
3. `utils.py` (частично) → `core/utils.py`
4. `execution` → `core/execution.py`
5. `graph` + `self_critic` → `core/graph.py`, `core/self_critic.py`
6. `mcp` → `mcp/client.py`
7. Новый `core/prompts/`
8. Интеграционный тест: «посчитай статистику по CSV» без Biomed-слоя

### 2.4 pyproject.toml (голая основа)

```toml
[project]
name = "loom"
dependencies = [
    "langgraph>=0.2",
    "langchain-core>=0.3",      # только сообщения; если хватит — убрать
    "pydantic>=2",
    "fastapi>=0.115",
    "httpx",
    "typer",
    "pyyaml",
    "mcp",
    # "nest-asyncio" — ТОЛЬКО если spike покажет неизбежность (техдолг, §2.2)
]
[project.optional-dependencies]
web = ["gradio>=5,<6"]
dev = ["pytest", "pytest-asyncio", "ruff"]
```

Запрещены (CI-проверка): scanpy, biopython, cobra, biom-format и прочий
Biomed-стек. LLM-провайдеры — опциональные extras.

### 2.5 Конфигурация Nextflow (config.py)

```python
@dataclass
class NextflowConfig:
    nextflow_path: str | None = None  # если не в PATH; иначе автодетект
    profile: str = "docker"  # docker | singularity | conda (HPC-сервер лабы)
    work_dir: str = "./work"
    max_concurrent_runs: int = 2  # лимит параллельных прогонов (§9)
```

**Fail-fast**: при старте сервера `/ready` проверяет `nextflow -version`
(или `nextflow_path`); если не найден — понятная ошибка до первой сессии,
а не в момент вызова.

---

## 3. Ядро агента: интерфейсы

```python
# core/graph.py
class AgentState(TypedDict):
    messages: list[BaseMessage]
    next_step: str | None
    hitl_pending: dict | None  # что ждёт утверждения (§4)


def build_graph(
    llm,
    system_prompt: str,
    execute_fn,  # из core/execution.py
    run_pipeline_fn,  # из runner/nextflow.py (§5) — единственный путь запуска
    checkpointer,  # SqliteSaver (MVP)
    hitl_config: HitlConfig,  # какие утверждения включены
    self_critic: bool = False,
) -> CompiledGraph: ...


def run(graph, session_id: str, prompt: str) -> Iterator[dict]:
    """Стриминг шагов; thread_id = session_id."""
```

```python
# core/execution.py
def execute(code: str, timeout_s: int = 600) -> ExecutionResult:
    """Маркеры: #!R → Rscript, #!BASH → bash, иначе python.
    ExecutionResult: output (обрезка 10K), plots (base64), exit_code."""
```

---

## 4. HITL: узлы графа и reject flow

Biomni-цикл (`generate → execute → end`) **не рассчитан на interrupt-resume**,
поэтому extract включает добавление явных HITL-узлов:

```
START → select_pipeline → [approve_pipeline_choice?] → plan
      → [approve_plan?] → prepare_params → [approve_params?]
      → run_pipeline (runner/, §5) → interpret → [approve_conclusion?] → END
      ↺ execute (клей-код) → generate (обычный цикл Biomni внутри узлов)
```

| Узел | interrupt_before | Когда срабатывает |
|---|---|---|
| `approve_pipeline_choice` | да | Только если confidence selector < порога (fallback топ-3) |
| `approve_plan` | да | Если `hitl.approve_plan: true` в analysis.yaml |
| `approve_params` | да | Если `hitl.approve_params: true` |
| `approve_conclusion` | да | Если `hitl.approve_conclusion: true` |

**Семантика:**
- `interrupt_before` на узле = граф останавливается ПЕРЕД узлом; состояние
  в чекпоинте; `GET /sessions/{id}/pending` возвращает, что ждёт утверждения.
- **Approve**: `POST /sessions/{id}/approve` с `type` + `content` → граф
  продолжается с этого узла (LangGraph resume по thread_id).
- **Reject**: `POST /sessions/{id}/reject` с `type` + `comment` → комментарий
  подмешивается как HumanMessage → граф возвращается на предыдущий шаг
  (select/plan/params), цикл повторяется с учётом комментария. **Не с нуля** —
  с чекпоинта.

```json
POST /sessions/{id}/approve
{ "type": "params", "content": {"min_quality": 25, "contrast": "stress_vs_control"} }

POST /sessions/{id}/reject
{ "type": "plan", "comment": "Не тот контраст, попробуй stress_vs_drought" }
```

---

## 5. Вызов Nextflow: runner — единственный путь

**LLM не пишет bash-строку для запуска пайплайна.** Механика:

```python
# runner/nextflow.py — единственный путь запуска
def run_pipeline(request: PipelineRunRequest) -> RunHandle:
    """request: {pipeline: str, params: dict, inputs: dict, reference: dict}
    1. Валидация params по схеме из pipeline.yaml (pydantic) — НЕ regex по bash.
    2. Проверка референса: ровно одна версия, есть в реестре.
    3. Сборка команды: nextflow run <pipeline> -profile <profile> -params-file <tmp.yaml>
       (параметры — через params-file YAML, не через строку bash → нет инъекций).
    4. Запуск subprocess, возврат RunHandle(run_id, work_dir, trace_path).
    """
```

| Вопрос | Решение |
|---|---|
| Через `execute("#!BASH nextflow ...")`? | **Нет** — риск инъекций, нет валидации |
| Через tool/MCP? | Нет — прямой вызов из `runner/`; LLM возвращает структуру `{pipeline, params}` |
| HITL «утвердить параметры» | **До** формирования команды: агент предлагает params → HITL → `runner/` валидирует и собирает команду |
| Валидация параметров | pydantic по схеме `pipeline.yaml.parameters` |
| Трекинг процесса | По trace-файлу (§8), не по PID |

Таким образом «LLM не пишет произвольный код» выполняется буквально: для
пайплайнов LLM возвращает структурированный объект; произвольный код — только
«клей» через `execute()` в контейнерной песочнице.

---

## 6. Реестр пайплайнов и схемы

### 6.1 `pipeline.yaml` — полная schema (pydantic-модель)

```yaml
# pipelines/rnaseq-de-rice/pipeline.yaml
schema_version: 1
name: rnaseq-de-rice
version: 1.0.0
description: >
  Дифференциальная экспрессия RNA-seq у риса: QC, выравнивание,
  подсчёт, DESeq2, GSEA. На базе nf-core/rnaseq.
analysis_type: rnaseq_de            # ЗНАЧЕНИЕ ИЗ ЦЕНТРАЛИЗОВАННОГО ENUM (§6.4)
organism_scope: [Oryza_sativa]
input_types: [fastq, counts_matrix]
reference_required: true
nextflow:
  pipeline: nf-core/rnaseq
  revision: "3.14.0"                # пиннутая версия
parameters:
  - name: min_quality
    type: int
    default: 20
    range: [0, 40]
    description: Минимальное качество рида
  - name: paired_end
    type: bool
    default: true
  - name: contrast
    type: str
    required: true
    description: Контраст для DE
thresholds:                         # пороги вердиктов (§12), placeholder
  overlap_de_genes: 0.8
  log2fc_correlation: 0.9
expected_outputs:
  - name: de_genes_table
    path: results/differential/*.tsv
    format: tsv
  - name: multiqc_report
    path: results/multiqc/*.html
resources:
  cpus: 8
  memory_gb: 32
```

Правила:
- Заполняет **доменный эксперт**; валидация — `registry/loader.py`.
- `analysis_type` — только значения из enum (§6.4), не свободный текст.
- `nextflow.revision` пиннут.
- **Schema evolution policy**: loader принимает `schema_version == current`;
  при появлении v2 — обязательная миграция при загрузке (`registry/migrations/`),
  старые версии без миграции отклоняются с понятной ошибкой.

### 6.2 `analysis.yaml` — описание конкретного прогона

```yaml
schema_version: 1
pipeline: rnaseq-de-rice            # или null → решает selector
session: sess_2026_10_06_001
inputs:
  fastq_dir: /data/lab/rice_stress/raw/
  samplesheet: /data/lab/rice_stress/samples.csv
reference:
  organism: Oryza_sativa
  assembly: IRGSP-1.0
  source: Ensembl Plants            # 4 ключа, см. §6.5
  source_release: "release 59"
parameters:
  contrast: stress_vs_control
ground_truth:
  de_genes_table: /data/lab/rice_stress/expected_de.tsv
  source: "DOI:10.xxxx/xxxxx"
hitl:
  approve_plan: true
  approve_params: true
  approve_conclusion: true
follow_up: null                     # pipeline chaining: MVP = null (§6.6)
```

### 6.3 Ограничение MVP: один пайплайн на сессию

Цепочки (RNA-seq DE → GSEA → pathway) — реальность, но в MVP **одна сессия =
один пайплайн**. Архитектурное место для chaining: поле `follow_up` в
`analysis.yaml` (список следующих пайплайнов с маппингом артефактов). В v1.0 —
передача артефактов между пайплайнами; provenance связывает crate'ы цепочки.

### 6.4 `analysis_type` — централизованный enum

```python
# registry/enums.py
class AnalysisType(str, Enum):
    RNASEQ_DE = "rnaseq_de"
    METAGENOMICS_16S = "metagenomics_16s"
    VARIANT_CALLING = "variant_calling"
    GWAS = "gwas"
    # расширяется по карте разнообразия; пайплайн ссылается только на enum
```

Selector сопоставляет задачу с `analysis_type` из enum — детерминированно,
без вариантов написания (`rnaseq-de` vs `rnaseq_de` невозможны).

### 6.5 Реестр референсов — формат с source_release

Единого формата версий у источников нет (Ensembl Plants — «release 59»,
Phytozome — «v7», NCBI — дата). Формат реестра:

```yaml
# references/registry.yaml
- organism: Oryza_sativa
  assembly: IRGSP-1.0
  source: Ensembl Plants
  source_release: "release 59"
  source_date: "2024-03"            # опционально
  sha256: <hash>
  annotation_quality: high
```

`analysis.yaml` ссылается на 4 ключа: `(organism, assembly, source, source_release)`.

---

## 7. Pipeline selector (MVP)

```python
# selector/classifier.py
def select_pipeline(task: str, registry_index) -> Selection:
    """LLM-классификация: task + описания pipeline.yaml → (pipeline, confidence).
    confidence = self-consistency: 3 выборки LLM, доля согласия."""
```

| Параметр | Значение MVP |
|---|---|
| Механизм | LLM-классификация по `name + description + analysis_type + input_types` |
| Уверенность | Self-consistency: 3 прогона, согласие ≥ 2/3 → высокая |
| Fallback | Согласие < 2/3 → топ-3 кандидата → выбор человеком (HITL) |
| Масштаб | До ~20 пайплайнов; дальше — embedding retrieval (v1.0+) |

**Eval selector: 20–30 примеров** (не 10 — с двумя пайплайнами 10 примеров
эквивалентны бинарной классификации и ничего не измеряют). Состав:
- По 8–10 на каждый тип MVP (RNA-seq DE, 16S);
- **Пограничные**: «RNA-seq после обогащения», «метатранскриптомика»;
- **Неоднозначные**: «анализ микробиома» (16S или shotgun?);
- **Требующие уточнения**: «дифференциальная экспрессия» (какой организм? какие данные?);
- **Negative-примеры**: задача, для которой нет пайплайна → должна попадать в fallback.

**CI-гейт: accuracy ≥ 0.8** (не 9/10 — слишком жёстко и не покрывает edge cases).

---

## 8. Streaming Nextflow → SSE

Nextflow не даёт real-time API. Зафиксировано:

| Вариант | Решение |
|---|---|
| **Polling trace-файла** | **Да**: `runner/stream.py` читает `trace.txt` раз в **5 сек**, отдаёт дельты строк как SSE-события |
| Парсинг `nextflow.log` | Нет — хрупко между версиями |
| Nextflow Tower API | Нет — лишняя инфраструктура |

SSE-события для Nextflow = дельты trace (процесс запущен/завершён, %CPU, RSS).
События агента (план, выбор пайплайна, вердикт) — напрямую из графа.

---

## 9. Batch и queue (сценарий «много анализов от заказов»)

**Архитектурное решение: сессия — единица работы, batch — контейнер сессий.**
Один queue worker с ограничением `max_concurrent_runs` (по CPU/RAM, из config).

### 9.1 Batch API

| Метод | Путь | Назначение |
|---|---|---|
| POST | `/batch` | Принять список `analysis.yaml` → `batch_id` |
| GET | `/batch/{id}` | Статус batch: сколько done/running/failed/pending |
| GET | `/batch/{id}/items` | Список элементов с их session_id |
| POST | `/batch/{id}/cancel` | Отменить оставшиеся (running — через nextflow cancel) |

### 9.2 Queue worker

```python
# queue/worker.py
def worker_loop():
    """1. Взять pending-сессию из очереди (FIFO, приоритет: interactive > batch).
    2. Если running_count < max_concurrent_runs — запустить граф сессии.
    3. HITL внутри batch-сессии: если hitl.approve_* = false в analysis.yaml —
       прогон полностью автономен; иначе batch-элемент ждёт утверждения
       (статус waiting_hitl), уведомление в Slack/Telegram (§13).
    4. По завершении — вердикт, RO-Crate, webhook, статус done/failed."""
```

| Параметр | MVP |
|---|---|
| Очередь | sqlite-таблица `queue` (§11) |
| Параллелизм | `max_concurrent_runs = 2` (конфигурируемо) |
| Приоритет | interactive-сессии выше batch |
| Retry batch-элемента | 1 автоматический (self-healing), потом failed + уведомление |
| Batch dashboard | Gradio: список заказов, статусы, drill-down в сессию |

Это добавляет ~2 недели к Этапу 1, но отвечает на главный вопрос
«сколько анализов в день мы можем прогнать».

### 9.3 Полный список HTTP API (FastAPI)

| Метод | Путь | Назначение |
|---|---|---|
| POST | `/sessions` | Создать сессию → `session_id` |
| POST | `/sessions/{id}/task` | Отправить задачу (естественный язык или analysis.yaml) → запускает граф |
| GET | `/sessions/{id}/events` | SSE-стриминг шагов (план, выбор пайплайна, исполнение, вердикт) |
| GET | `/sessions/{id}/pending` | Текущая HITL-точка (из таблицы `hitl_pending`) |
| POST | `/sessions/{id}/approve` | Утвердить: `{"type": "plan"\|"pipeline_choice"\|"params"\|"conclusion", "content": {...}}` |
| POST | `/sessions/{id}/reject` | Отклонить: `{"type": "...", "comment": "..."}` → комментарий как HumanMessage → граф повторяет шаг с чекпоинта, не с нуля |
| GET | `/sessions/{id}/report` | Отчёт (Markdown) + ссылка на RO-Crate в MinIO |
| GET | `/sessions/{id}/cost` | Стоимость: токены по провайдеру, cost_usd, compute_seconds (из таблицы `costs`) |
| POST | `/batch` | Принять список `analysis.yaml` → `batch_id` (§9.1) |
| GET | `/batch/{id}` | Статус batch: done/running/failed/pending |
| GET | `/batch/{id}/items` | Элементы batch с их session_id |
| POST | `/batch/{id}/cancel` | Отменить оставшиеся (running — через nextflow cancel) |
| GET | `/pipelines` | Список реестра (для UI и selector-отладки) |
| GET | `/health` | Liveness: приложение живо |
| GET | `/ready` | Readiness: `nextflow -version` (или nextflow_path), MinIO `GET /minio/health/live`, конфиг LLM (ключ задан). LLM-провайдер не пинается (дорого) — только конфиг |

---

## 10. Gradio-демо (MVP веб-интерфейс)

| Компонент | Функция |
|---|---|
| `gr.ChatInterface` (streaming) | Чат на естественном языке; этапы через `/sessions/{id}/events` |
| Панель этапов | План → выбор пайплайна → параметры → прогон → вердикт |
| HITL-карточки | «Утвердить / Отклонить» для: выбора пайплайна (топ-3), плана, параметров, вывода |
| Карточка вердикта | Вердикт + пороги + лог вмешательств + ссылка на RO-Crate + **стоимость сессии** |
| **Batch dashboard** | Список заказов, статусы (pending/running/waiting_hitl/done/failed), drill-down |
| История сессий | Прогоны из MinIO |

Оценка: чат + streaming — 2–3 дня; HITL-карточки — 1–2 недели; batch dashboard — 3–5 дней.

---

## 11. Session store (sqlite, WAL) — схема

```sql
-- LangGraph-чекпоинты (создаёт SqliteSaver)
CREATE TABLE checkpoints (...);          -- thread_id = session_id

-- Метаданные сессий
CREATE TABLE sessions (
  session_id TEXT PRIMARY KEY,
  batch_id TEXT,                         -- NULL для интерактивных
  source TEXT,                           -- interactive | batch | cli
  task_text TEXT,                        -- задача на естественном языке
  analysis_yaml TEXT,                    -- если подана
  status TEXT,                           -- pending|running|waiting_hitl|done|failed|cancelled
  created_at TEXT, updated_at TEXT
);

-- Очередь
CREATE TABLE queue (
  session_id TEXT PRIMARY KEY,
  priority INTEGER,                      -- interactive выше
  enqueued_at TEXT
);

-- Pending HITL
CREATE TABLE hitl_pending (
  session_id TEXT,
  type TEXT,                             -- pipeline_choice|plan|params|conclusion
  content TEXT,                          -- JSON: что утверждается
  created_at TEXT
);

-- Вердикты (аудит)
CREATE TABLE verdicts (
  session_id TEXT,
  verdict TEXT,
  thresholds TEXT,                       -- JSON
  interventions_count INTEGER,
  created_at TEXT
);

-- Ссылки на артефакты
CREATE TABLE artifacts (
  session_id TEXT,
  kind TEXT,                             -- report|ro_crate|trace|outputs
  minio_key TEXT
);

-- Стоимость
CREATE TABLE costs (
  session_id TEXT,
  llm_provider TEXT,
  input_tokens INTEGER, output_tokens INTEGER,
  cost_usd REAL,
  compute_seconds REAL
);
```

---

## 12. Вердикт

```python
# provenance/verdict.py
def compute_verdict(ground_truth, outputs, thresholds, interventions) -> Verdict:
    """Placeholder-метрики MVP; калибровка — v1.0."""
```

| Вердикт | Условие |
|---|---|
| reproduced | пороги достигнуты; вмешательства только infra/cosmetic |
| reproduced_with_interventions | пороги достигнуты; были parametric |
| requires_human_confirmation | были structural |
| not_reproduced_explained | пороги не достигнуты; причина объяснена |
| not_reproduced_unexplained | пороги не достигнуты; причина не найдена → diagnostic report (v1.0) |

Placeholder-метрики MVP (из `pipeline.yaml.thresholds`):
- RNA-seq DE: overlap DE-генов ≥ 0.8 И корреляция log2FC ≥ 0.9;
- 16S: совпадение таксонов (род) ≥ 0.8.

Калибровка (v1.0): hypergeometric test, bootstrap-CI, genomic inflation λ +
QQ-plot, UniFrac/Bray-Curtis.

---

## 13. Error handling, логирование, уведомления

### 13.1 Error handling strategy

| Ситуация | Действие |
|---|---|
| Ошибка, покрытая self-healing (OOM, missing index, version mismatch) | Стратегия §healing → вмешательство логируется → `-resume` |
| **Нестандартная ошибка пайплайна** | **1 retry агента** (перечитать лог, попробовать альтернативный параметр) → если снова падение → **HITL: manual review** (статус waiting_hitl, уведомление) |
| Падение сервера | Сессии восстанавливаются из чекпоинта; batch-элементы — resume с места |
| Nextflow не найден | Fail-fast на `/ready`, до старта сессий |
| LLM недоступен | Retry с backoff (3 попытки) → сессия в waiting_hitl с ошибкой |

### 13.2 Логирование

| Что | Где | Retention |
|---|---|---|
| События агента (шаги, решения) | sqlite `sessions` + лог-файл сервера | лог-файл: 30 дней ротация |
| Логи Nextflow | work_dir прогона → MinIO после завершения | постоянно (в составе RO-Crate) |
| Вмешательства self-healing | RO-Crate + отчёт | постоянно |
| Стоимость | sqlite `costs` | постоянно |

### 13.3 Уведомления (webhooks)

| Событие | Канал |
|---|---|
| Batch-элемент завершён (done/failed) | Slack/Telegram |
| Batch-элемент waiting_hitl | Slack/Telegram (с ссылкой на утверждение) |
| Вердикт not_reproduced_unexplained | Slack/Telegram (красный флаг) |
| Интерактивная сессия | Не уведомляем (пользователь в чате) |

---

## 14. Provenance: ETL trace → RO-Crate

### 14.1 Маппинг

| Nextflow trace поле | RO-Crate entity |
|---|---|
| `process`, `tag` | `CreateAction` (один на процесс) |
| `container` | `SoftwareApplication` (с версией из образа) |
| `input`/`output` файлы | `File` (с sha256) |
| `params` | `PropertyValue` / параметр `CreateAction` |
| `realtime`, `peak_rss`, `%cpu` | метрики `CreateAction` |
| референс из analysis.yaml | `File` + `Dataset` с версией и хэшем |
| вмешательства self-healing | `Action` с `intervention_type` (§healing) |

### 14.2 Профиль crate (MVP)

```
ro-crate-metadata.json
  @context: ro-crate + schema.org + bioschemas
  root: Dataset (прогон)
    - hasPart: File (входы, выходы, отчёт)
    - mentions: CreateAction[] (процессы Nextflow)
    - instrument: SoftwareApplication[] (контейнеры, версии)
    - object/agent: PropertyValue (параметры, референс+версия+хэш)
  + interventions.jsonld (лог self-healing)
  + verdict.jsonld (вердикт + пороги из pipeline.yaml)
```

Валидация: python-пакет `rocrate`, round-trip тест.

---

## 15. Синтетический бенчмарк и CI

| Уровень | Генератор | Что проверяет | CI-гейт |
|---|---|---|---|
| Тривиальный | counts-матрица с вложенным эффектом | Пайплайн DESeq2 находит те же гены | всегда |
| Средний | polyester/RSEM-sim FASTQ (доменный эксперт, итеративно) | Пайплайн + агент end-to-end | по готовности |

CI (`ci/regression.yml`): тривиальный бенчмарк + eval selector (20–30 примеров,
accuracy ≥ 0.8) на каждый PR, затрагивающий `core/`, `selector/`, `prompts/`.

---

## 16. Storage

| Что | Где | Ключ |
|---|---|---|
| Код, пайплайны, schema | Git | — |
| Результаты прогонов, RO-Crate, отчёты | MinIO `reproduce-runs` | `runs/{session_id}/{date}/...` |
| Контейнеры | Локальный registry | пиннутые теги |
| Референсы | MinIO `references` + `references/registry.yaml` в git | organism/assembly/source/source_release |

Backup MinIO — v1.0 (задача: версионирование бакета + снапшоты).

---

## 17. Тестирование

| Слой | Тесты |
|---|---|
| `core/` | Парсинг тегов, retry, timeout, маркеры R/Bash — unit |
| `registry/` | Валидация схем, enum analysis_type, schema evolution — unit + golden |
| `selector/` | Eval 20–30 примеров — CI-гейт accuracy ≥ 0.8 |
| `runner/` | Валидация параметров (pydantic), запрет смешивания референсов, сборка params-file — unit |
| `queue/` | FIFO, приоритеты, max_concurrent_runs, cancel — unit |
| `provenance/` | ETL round-trip, классификация вмешательств, вердикт — unit |
| `e2e/` | Синтетический бенчмарк; batch из 3 analysis.yaml — CI |
| Интеграционный | «посчитай статистику по CSV» без Biomed-слоя — после extract |

---

## 18. Безопасность и доступ (MVP)

- Аутентификация API: **нет** (внутренний контур лабы); v1.0 — простая token-auth,
  если появится доступ извне.
- Песочница произвольного кода: контейнеры Nextflow; `execute()` — в том же
  контуре, без доступа наружу.
- Секреты (API-ключи LLM): env-переменные сервера, не в git.

---

## 19. Открытые вопросы (решить в spike / Этапе 0)

1. Запускается ли LangGraph-цикл Biomni на чистом `langgraph` + `langchain-core`? (spike)
2. **Откуда `nest-asyncio` в Biomni ([a1.py:380](../biomni/agent/a1.py:380)) — ядро или Biomed-слой? Можно ли убрать?** (spike)
3. Какая версия nf-core/rnaseq и nf-core/ampliseq пиннуется; локальный registry контейнеров доступен?
4. Формат samplesheet для 16S — согласовать с доменным экспертом при заполнении pipeline.yaml.
5. Порог уверенности selector (2/3 self-consistency) — проверить на eval 20–30.
6. MinIO: выделенный сервер или контейнер рядом с Nextflow?
7. Docker vs Singularity на сервере лабы — определить `nextflow_profile` до Этапа 1.

---

## 20. Что НЕ входит в MVP (зафиксировано)

- Кастомный веб-клиент, R SDK, миграция Snakemake/Bash/Jupyter (v1.0)
- Durable workflow на Postgres (v1.0; MVP — sqlite)
- Калибровка порогов, diagnostic report (v1.0)
- Воспроизведение чужих статей, реестр дефолтов инструментов (v1.0)
- Pipeline chaining с передачей артефактов (v1.0; MVP — поле `follow_up` как место)
- Embedding retrieval в selector (v1.0+, при росте реестра)
- Backup MinIO, token-auth API (v1.0)
- Полиплоиды, оборудование, MCP HTTP/SSE (v2.0)
- Любой Biomed-код Biomni (не переносится)