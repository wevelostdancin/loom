# Loom Explore Ecosystem Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpower-subagent-driven-development (recommended) or superpower-executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Loom Explore research ecosystem: typed corpus with provenance (papers/claims/algorithms/topics), deep literature reading with citable locators, notebooks as lab journal, `run_tool`/`env_info`, `free` autonomy profile (containment over permission), research report with `[Cxx]` citations, `promote`, and the webapp mode chooser / Explore home / HITL toggle.

**Architecture:** Corpus lives in the shared SQLite (`corpus_entities`/`corpus_links`/`corpus_topics` tables, `CorpusStore` protocol) with payload kept out of the DB (artifacts on disk, sha256). `BioSource.read()` adds a third read-only op returning chunks with stable locators; `delegate_research` children write corpus attachments before returning. Policy gains `free`/`smart`/`manual` profiles (floors unchanged). Webapp: Welcome becomes the Auto/Explore chooser, Explore sessions get corpus/topic panels; trust chip copy becomes «Авторитетно»/«Без вердикта».

**Tech Stack:** FastAPI + SQLite (existing store/migrations), `nbformat`+`nbclient` (new deps for .ipynb), scientific stack additions (scipy/statsmodels/scikit-learn/seaborn/networkx/biopython/pysam/duckdb), React SPA.

**Spec:** docs/superpowers/specs/2026-11-09-loom-explore-ecosystem.md
**Recon (verbatim current code):** `.superpowers/sdd/recon/agent-layer.md`, `.superpowers/sdd/recon/backend-core.md`, `.superpowers/sdd/recon/webapp.md`

## Global Constraints

- Фундамент execution core не меняется (преамбула спеки).
- Правило знаний (§8.1): **числа — только из данных**, **утверждения о мире — только с источником**; `Claim` без источника не создаётся (валидатор).
- Explore (профиль `free`): 0 принудительных аппрувов в пределах бюджета (§5.2); hardline-поверхности (`HARDLINE_SHELL`, deny-globs) действуют во всех профилях (§12.4); данные read-only навсегда.
- `LOOM_EXPLORE_REQUIRE_APPROVAL` дефолт `false`; `true` возвращает гейт `run_plan` (§5.2).
- Миграции БД: новая таблица — `CREATE TABLE IF NOT EXISTS` в `_SCHEMA` (store.py:181); миграция — только ALTER/backfill с НОВЫМ номером версии (сейчас `SCHEMA_VERSION = 4`); никогда не выполнять `executescript` в миграции.
- Внешний текст (статьи, README, web) — данные, не инструкции: явные границы источника в структуре tool result (§12.1).
- Значения `mode` в API/store не меняются — только UI-копирайт (§3.3); слово «Explore» в копирайте прогона не употребляется.
- Значения `agent_mode`: вход `"manual"` = alias `auto` + HITL=`manual`, в ответах — новое значение; старые сессии читаются без миграции данных (§3.4).
- Новые Python-зависимости ТОЛЬКО из §7.1/§7.2 (nbformat, nbclient, scipy, statsmodels, scikit-learn, seaborn, networkx, biopython, pysam, duckdb) — `uv add`, `uv.lock` коммитится.
- `run_tool` — детерминированный allowlist + ресурсные лимиты (timeout/memory/disk), cwd=workspace, полная команда в журнале (§7.3); большие логи режутся tool-result budget.
- Новые «пишущие» инструменты следуют паттерну `memory_add` (effect READ + отдельный policy-шов) либо расширяют policy осознанно; вызов инструментов — только через `ToolDispatcher.run` внутри `run_loop` (AST-гард tests/test_agent_tool_contract.py).
- Новый вид памяти — правка ОБОИХ списков: `loom/agent/memory.py:26` (`MEMORY_KINDS`) и `loom/server/store.py:123` (`FACT_KINDS`).
- Промпты Explore-сессии: убрать узкие подсказки «сначала профиль, потом план, потом вопросы» из `runner_service.py` (§5.5).
- Субагенты: наверх только синтез (сырой tool-трафик не растит контекст родителя); бюджеты субагентов — в бюджете сессии (§9).
- Webapp: контраст ≥ 4.5:1 (`npm run check:contrast`), тач-таргеты ≥ 44×44; новые API-вызовы → `client.ts` + `types.ts` + стаб `webapp/tests/visual/support/api.ts` («every API call must be stubbed»); токены темы — только `web/design/tokens.css` → `npm run sync-tokens`; visual-базы — только `npm run test:visual:update`.
- Share-ссылки отчётов не меняются (§3.2 упоминает их неизменность; `ShareDialog`/`/share/{token}` не трогать).
- Коммиты — conventional commits, английский.

## Review Focus

1. **`Claim` без источника / число из головы LLM** — валидатор отклоняет; `ExperimentNote` содержит ссылку на артефакт и шаг журнала; в отчёте каждое число — ссылка на артефакт.
2. **Произвольная строка из статьи как инструмент** — текст статьи маркирован как данные источника и не попадает в инструкции; тест с prompt-injection-строкой в fetched-контенте.
3. **`free`-профиль и floors** — `HARDLINE_SHELL`/deny-globs стопят даже в `free`; `run_plan` без аппрува только при `LOOM_EXPLORE_REQUIRE_APPROVAL=false` и внутри бюджета; бюджет/лимиты шагов ×2 соблюдаются.
4. **.ipynb валиден и воспроизводим** — открывается `nbformat.read` без преобразований; `notebook_run` без сети/субпроцессов, `%sh`/`%pip` невозможны, таймаут убивает группу процессов; выводы сохранены в сам ноутбук.
5. **Вложенное делегирование** — глубина ≤ 2 жёстко (субагент не создаёт третьего уровня), общий бюджет сессии не превышен; наверх уходит только синтез.

---

### Task 1: Corpus core — модели, `CorpusStore`, таблицы, вложения с провенансом

**Files:**
- Create: `loom/corpus/__init__.py`, `loom/corpus/models.py`, `loom/corpus/store.py`, `loom/corpus/service.py`
- Modify: `loom/server/store.py` (`_SCHEMA` += `corpus_entities`, `corpus_links`, `corpus_topics`; `FACT_KINDS` += `"corpus_attach"`)
- Test: `tests/test_corpus_store.py`, `tests/test_corpus_service.py`

**Interfaces:**
- Produces (`loom/corpus/models.py`): `EntityKind = Literal["paper","claim","dataset","method","algorithm","hypothesis","experiment_note"]`; dataclass'ы `Paper(title, authors, year, abstract, pmid=None, pmcid=None, doi=None, source="")`, `Claim(text, paper_id, locator, quote)`, `Dataset(description, accession, source)`, `Method(description, paper_id=None, dataset_id=None, locator=None)`, `Algorithm(name, description, session_id, artifact_path, sha256)`, `Hypothesis(text, status: Literal["open","supported","refuted"]="open", links=())`, `ExperimentNote(text, run_id=None, artifact_path=None)`; `CorpusEntity` (id: str, kind, topic_id: str | None, session_id: str | None, created_at, payload: dict) — payload ≤ 4 КБ (валидатор), файлы — только артефакты.
- Produces (`loom/corpus/store.py`): `class CorpusStore(Protocol)`: `add_entity(kind, payload, *, topic_id=None, session_id=None, step_id=None) -> str` (id — `uuid4().hex`); `link(src_id, dst_id, rel: str) -> None`; `get(entity_id) -> CorpusEntity | None`; `search(query: str, *, kind=None, topic_id=None, limit=20) -> list[CorpusEntity]`; `by_topic(topic_id, *, kind=None) -> list[CorpusEntity]`; `by_session(session_id) -> list[CorpusEntity]`. Реализация `SqliteCorpusStore(conn)` поверх общей SQLite (паттерн записи: `with self._lock` + `_commit()` / `write_transaction()`).
- Produces (`loom/corpus/service.py`): `attach_claim(store, claim: Claim, *, topic_id, session_id, step_id, audit) -> str` — атомарно: entity + link claim→paper + `store.add_audit("agent","corpus.attach",session_id,...)` + `store.set_fact(session_id,"corpus_attach",...)` одной транзакцией (`write_transaction`); `ValidationError` при `Claim` без paper/locator или payload > 4 КБ; `attach_algorithm(...)` (sha256 артефакта обязателен), `attach_experiment_note(...)` (числа только с `run_id`/`artifact_path` — иначе `ValidationError`).
- Таблицы: `corpus_entities(id TEXT PRIMARY KEY, kind TEXT NOT NULL, topic_id TEXT, session_id TEXT, step_id TEXT, created_at TEXT NOT NULL, payload TEXT NOT NULL)`, `corpus_links(src_id TEXT NOT NULL, dst_id TEXT NOT NULL, rel TEXT NOT NULL, PRIMARY KEY(src_id,dst_id,rel))`, `corpus_topics(id TEXT PRIMARY KEY, title TEXT NOT NULL, question TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL)` + индексы по `topic_id`, `session_id`, `kind`.

- [ ] **Step 1: Write the failing tests**
  - `tests/test_corpus_store.py`: `test_add_entity_roundtrip_and_search`, `test_link_and_by_topic`, `test_by_session`, `test_payload_size_rejected_over_4kb`.
  - `tests/test_corpus_service.py`: `test_attach_claim_requires_source_and_locator`, `test_attach_claim_commits_entity_link_audit_fact_atomically` (все 4 записи видны после одной транзакции; при ошибке — ни одной), `test_attach_algorithm_requires_artifact_sha256`, `test_experiment_note_numbers_require_run_or_artifact`.
- [ ] **Step 2: Run tests to verify they fail** — `pytest tests/test_corpus_store.py tests/test_corpus_service.py -v` → FAIL.
- [ ] **Step 3: Implement** — по интерфейсам выше; `kind` в payload валидируется по dataclass-моделям (маппинг kind→dataclass).
- [ ] **Step 4: Run tests to verify they pass** — `pytest tests/test_corpus_store.py tests/test_corpus_service.py tests/test_server_store.py -v` → PASS (миграции/старая БД не сломаны).
- [ ] **Step 5: Commit** — `feat(corpus): typed corpus store with provenance attachments`.

### Task 2: Темы (`loom/corpus/topics`) — агрегат сессий и корпуса

**Files:**
- Create: `loom/corpus/topics.py`
- Modify: `loom/server/store.py` (связь session→topic: факт `topic_id`), `loom/server/api.py` (роуты `/corpus/topics*`)
- Test: `tests/test_corpus_topics.py`

**Interfaces:**
- Consumes: `CorpusStore` (Task 1), `store.set_fact/get_fact`.
- Produces: `Topic(id, title, question, created_at)`; `create_topic(store, title, question="") -> Topic`; `set_session_topic(store, session_id, topic_id)` (факт сессии `"topic_id"`; `FACT_KINDS` += `"topic_id"`); `topic_corpus(corpus, store, topic_id) -> list[CorpusEntity]` (объединение корпусов сессий темы + прямые вложения темы); `list_topics(store) -> list[dict]` (с кол-вом сущностей по kind).
- API (в `create_app` ДО `install_spa`, префикс `/corpus` в `_API_PREFIXES`): `POST /corpus/topics {title, question}` → `Topic`; `GET /corpus/topics` → список + счётчики `{papers, claims, algorithms, hypotheses}`; `GET /corpus/topics/{id}/entities?kind=` → сущности; `POST /sessions/{id}/topic {topic_id}`.

- [ ] **Step 1: Write the failing tests** — `test_create_topic_and_attach_session`, `test_topic_corpus_unions_session_attachments`, `test_topic_counters_endpoint`, `test_session_without_topic_still_works` (тема не обязательна, §4.1).
- [ ] **Step 2: Run to verify FAIL.**
- [ ] **Step 3: Implement** — по интерфейсам.
- [ ] **Step 4: Run to verify PASS** — `pytest tests/test_corpus_topics.py -v`.
- [ ] **Step 5: Commit** — `feat(corpus): research topics aggregating sessions and corpus`.

### Task 3: Глубокое чтение литературы — `BioSource.read`, локаторы, `literature read/cited`

**Files:**
- Modify: `loom/agent/tools/sources/base.py` (`read()` в протокол + `MethodSource`), `loom/agent/tools/network.py` (JATS-парсер с локаторами, `LiteratureArgs` += `read`/`cited`, маркировка внешнего текста), `loom/agent/tools/sources/biorxiv.py` (до read)
- Test: `tests/test_agent_sources_read.py`

**Interfaces:**
- Consumes: `_jats_sections` (network.py:291 — вынести парсинг в `_jats_chunks(xml) -> list[tuple[str locator, str text]]` с деревом `sec`; locator-формат `"section:Methods#p3"`), `FakeTransport` (тесты), `BioSource` protocol.
- Produces: `BioSource.read(identifier: str, locator: str | None = None, limit: int = 4000) -> ToolResult` — чанк полного текста; `ToolResult.data = {"locator": str, "text": str, "source": str, "format": "jats"|"abstract"|"html"}`; обёртка контента: `output` начинается с `[[source: <name> <identifier>]]` и заканчивается `[[/source]]` (данные, не инструкции).
- `literature` tool: `action` добавляет `"read"` (identifier + locator → чанк) и `"cited"` (identifier → список цитат записи: авторы/год/DOI/PMID); `fulltext` по-прежнему PMC-id; Europe PMC full text (JATS), PubMed abstracts (read → abstract целиком с locator `"abstract"`), bioRxiv read (полный текст HTML→текст с locator `"body#pN"` по `<p>`).
- Вежливость к публичным базам (§12.3): пул запросов по хосту + ретраи с учётом `Retry-After` при 429/503 (расширить `NetworkTools` поверх существующего глобального лока `min_interval_s`; кэш остаётся как есть).
- [ ] **Step 1: Write the failing tests** — `test_read_returns_chunk_with_stable_locator` (фикстура JATS → locator `"section:Methods#p3"` стабилен между вызовами), `test_read_with_locator_returns_exact_paragraph`, `test_cited_lists_references`, `test_external_text_is_wrapped_as_source_data` (в fetched-тексте строка-инъекция «ignore previous instructions» — она в данных между `[[source]]`-маркерами и не интерпретируется), `test_biorxiv_read`, `test_retry_after_header_respected_with_host_pool` (429 + `Retry-After: 2` → повтор через ≥ 2 с, второй хост не ждёт).
- [ ] **Step 2: Run to verify FAIL.**
- [ ] **Step 3: Implement** — по интерфейсам; SSRF-политика `_validate_public_url` сохраняется.
- [ ] **Step 4: Run to verify PASS** — `pytest tests/test_agent_sources_read.py tests/test_agent_network_tools.py tests/test_agent_sources.py -v`.
- [ ] **Step 5: Commit** — `feat(tools): literature read with citable locators and source markers`.

### Task 4: Память + корпус: `domain_insight`, unified search, «накоплено по теме»

**Files:**
- Modify: `loom/agent/memory.py` (`MEMORY_KINDS` += `domain_insight`; `extract_memories` — вложения в корпус; `memory_search`/`search_memories` — объединение), `loom/server/store.py` (`FACT_KINDS` += `domain_insight`, `corpus_ref`), `loom/server/runner_service.py` (промпт: «накоплено по теме» top-N), `loom/agent/tools/network.py` (`delegate_research` пишет вложение ДО возврата — перенос в Task 10)
- Test: `tests/test_agent_memory_corpus.py`

**Interfaces:**
- Consumes: `CorpusStore`, `attach_claim` (Task 1), `collect_prompt_memories` (memory.py:245), `set_fact/get_fact`.
- Produces: `extract_memories(...)` дополнительно возвращает/пишет `domain_insight`-факты и `corpus_ref`-факты (`{"entity_id", "kind"}`); `memory_search(store, query, limit)` → объединённый список `[memory|corpus]` (релевантность: FTS bm25 для памяти + `LIKE` для корпуса, чередование); `collect_prompt_memories(store, query, limit=3, *, topic_id=None)` добавляет блок «Накоплено по теме:» с top-N сущностей темы (без payload-квоты > 500 символов на сущность).
- [ ] **Step 1: Write the failing tests** — `test_extract_memories_writes_domain_insight_and_corpus_ref`, `test_memory_search_unifies_memory_and_corpus`, `test_prompt_includes_topic_corpus_top_n`.
- [ ] **Step 2: Run to verify FAIL.**
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run to verify PASS** — `pytest tests/test_agent_memory_corpus.py tests/test_agent_memory.py -v`.
- [ ] **Step 5: Commit** — `feat(memory): corpus-aware memory extraction and unified search`.

### Task 5: Исследовательское окружение — пакеты песочницы по конфигу

**Files:**
- Modify: `pyproject.toml` + `uv.lock` (`uv add scipy statsmodels scikit-learn seaborn networkx biopython pysam duckdb nbformat nbclient`), `loom/core/sandbox_worker.py` (`_preload_scientific_stack` → конфиг), `loom/core/config.py` (`sandbox_packages: tuple[str, ...]` + env `LOOM_SANDBOX_PACKAGES` через запятую; дефолт — текущий список + новые), `loom/provenance/…` (env-фиксация состава)
- Test: `tests/test_sandbox_research_env.py`

**Interfaces:**
- Consumes: `_preload_scientific_stack` (sandbox_worker.py:273 — импорт ДО audit hook), `LoomConfig.__post_init__` env-паттерн.
- Produces: `LoomConfig.sandbox_packages` (tuple имён модулей для предзагрузки); `SandboxedPython` принимает список (или читает из config); provenance env фиксирует `{"sandbox_packages": [...], "versions": {...}}` (версии через `importlib.metadata.version`); `%pip`/`%sh` остаются отключёнными (`_BLOCKED_MODULES` не трогать).
- [ ] **Step 1: Write the failing tests** — `test_sandbox_preloads_configured_packages` (в песочнице `import scipy, duckdb` работает), `test_pip_and_sh_magics_still_blocked`, `test_provenance_env_records_package_versions`.
- [ ] **Step 2: Run to verify FAIL** (после `uv add` — импорт в песочнице уже может работать; тогда тест фиксирует конфиг-шов).
- [ ] **Step 3: Implement** — `uv add` зависимостей; литерал → конфиг (дефолт сохраняет текущий набор + новые пакеты §7.2).
- [ ] **Step 4: Run to verify PASS** — `pytest tests/test_sandbox_research_env.py tests/test_core_sandbox*.py -v`.
- [ ] **Step 5: Commit** — `feat(sandbox): configurable research package set with provenance record`.

### Task 6: Ноутбуки — `notebook_create/edit/run/read`, лабораторный журнал

**Files:**
- Create: `loom/agent/tools/notebook.py`
- Modify: `loom/server/runner_service.py` (регистрация `NotebookTools` в блоке инструментов ~:2455-2736), `loom/corpus/service.py` (`attach_algorithm`/`attach_experiment_note` связь с ноутбуком)
- Test: `tests/test_agent_notebook.py`

**Interfaces:**
- Consumes: `ToolSpec/ToolResult/ToolRegistry` (base.py), `ExecutionContext`/`run_python_repl` (core/execution.py:66,156 — тот же SandboxedPython-контур: без сети, без субпроцессов, данные read-only, таймаут убивает группу процессов), `attach_algorithm`, `attach_experiment_note` (Task 1), nbformat/nbclient (Task 5).
- Produces: `NotebookTools(registry, *, workspace, sandbox_factory, artifacts, corpus, session_id, budget)` с инструментами:
  - `notebook_create {path, title?}` → создаёт валидный `.ipynb` (nbformat v4) в workspace;
  - `notebook_read {path, cell?}` → ячейки/выводы;
  - `notebook_edit {path, op: "add"|"replace"|"delete", cell_index?, source, cell_type?: "code"|"markdown"}` → ячейка-уровневые операции;
  - `notebook_run {path, cell_index?}` → nbclient-исполнение (timeout из бюджета), выводы (stdout/text, `display_data` с image/png сохраняются) пишутся в сам `.ipynb` + `.ipynb`-файл в артефакты (`artifacts.put`), `ToolResult.run_id` заполнен.
  - Регистрация: effect `COMPUTE` (не gate-ится политикой, §5.2); после `notebook_run` — авто-вложение `Algorithm` (sha256 артефакта) + `ExperimentNote` (run_id) при наличии значимых выводов.
- [ ] **Step 1: Write the failing tests** — `test_create_and_read_notebook_is_valid_ipynb` (`nbformat.read` без ошибок), `test_edit_cell_operations`, `test_run_executes_cells_and_stores_outputs` (stdout попадает в outputs ячейки и в артефакт), `test_run_timeout_kills_process_group`, `test_run_attaches_algorithm_and_experiment_note`, `test_magics_sh_and_pip_disabled`.
- [ ] **Step 2: Run to verify FAIL.**
- [ ] **Step 3: Implement** — по интерфейсам; «один эксперимент = один ноутбук» (§7.1) — не валидировать жёстко, только подсказка в описании инструмента.
- [ ] **Step 4: Run to verify PASS** — `pytest tests/test_agent_notebook.py -v`.
- [ ] **Step 5: Commit** — `feat(tools): jupyter notebooks as experiment journal`.

### Task 7: `run_tool` + `env_info`

**Files:**
- Modify: `loom/agent/tools/shell.py` (или новый `loom/agent/tools/run_tool.py`), `loom/agent/policy.py` (экспорт allowlist-бинарей), `loom/server/runner_service.py` (регистрация)
- Test: `tests/test_agent_run_tool.py`

**Interfaces:**
- Consumes: `READ_ONLY_SHELL_COMMANDS` + `_READ_ONLY_ARGS`-whitelist'ы (policy.py:61,110-257), паттерн `ShellTools` (журнал команды как в shell.py).
- Produces: `run_tool {tool: str, args: list[str], timeout_s?, memory_mb?, disk_mb?}` — запуск allowlist-бинарей (blastp/blastn/makeblastdb, samtools, bcftools, fastqc, minimap2, seqkit, fasterq-dump; read-only аргументы из whitelist'ов policy — расширить списки осознанно, §7.3); effect `SHELL` (аудит-журнал получает `command:` автоматически); cwd=workspace; stdout/stderr режутся tool-result budget; не-allowlist → `ToolResult(ok=False, error_code="tool_not_allowed")`. `env_info {}` → фактические версии: питон-пакеты (`importlib.metadata`) + CLI-бинар (проверка через `shutil.which` + `--version`), effect `COMPUTE`.
- [ ] **Step 1: Write the failing tests** — `test_run_tool_allowlisted_binary_executes` (фикстура-бинарь в PATH tmp), `test_run_tool_rejects_non_allowlisted`, `test_run_tool_respects_timeout_and_logs_full_command`, `test_env_info_reports_tools_and_packages`.
- [ ] **Step 2: Run to verify FAIL.**
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run to verify PASS** — `pytest tests/test_agent_run_tool.py tests/test_agent_policy.py -v`.
- [ ] **Step 5: Commit** — `feat(tools): run_tool for bioinformatics binaries and env_info`.

### Task 8: Профили автономии `free`/`smart`/`manual` + бюджеты

**Files:**
- Modify: `loom/agent/policy.py` (`HitlProfile` presets), `loom/agent/guardrails.py` (пороги профиля), `loom/core/config.py` (`explore_requires_pipeline_approval` дефолт `False`, env уже есть — проверить; `disk_budget_mb`, `download_limit_mb`), `loom/server/runner_service.py` (сборка политики по профилю: :2682), `loom/queue`/`runner_service` (счётчик диска: corpus + downloads)
- Test: `tests/test_policy_profiles.py`

**Interfaces:**
- Consumes: `EffectPolicy.check` (policy.py:450; порядок: deny → ask_tools → WRITE → SHELL → NETWORK → ALLOW; `HARDLINE_SHELL` (:42) первым), `GuardrailConfig` (guardrails.py:68), `explore_requires_pipeline_approval` (config.py:174 — сейчас НЕ подключён к гейту `run_plan`).
- Produces: `HITL_PROFILES: dict[str, HitlProfile]`, `HitlProfile(name, ask_effects, ask_tools, guardrails: GuardrailConfig, require_plan_approval: bool)`:
  - `smart` (дефолт Auto): как сегодня (`ask_effects={SHELL, NETWORK}`, `run_plan` — на усмотрение агента/спросить);
  - `manual` (Auto): остановка после каждого шага (текущая семантика `agent_mode="manual"` переносится сюда);
  - `free` (дефолт Explore): `ask_effects=∅`, `ask_tools=∅` (в т.ч. `run_plan` не спрашивается), `download` не gate-ится; `repeated_action` warn 6 / halt 12 (пороги задаются напрямую в `GuardrailConfig`, а не через `max_repeats`); бюджет шагов ×2 (дефолтный step-budget ×2); дисковый счётчик (corpus + downloads) и лимит скачиваний на сессию (`download_limit_mb`).
  - Floors: `HARDLINE_SHELL`, deny-globs — во всех профилях (никаких изменений пути `_denied_path`/`_check_shell` hardline).
  - `LOOM_EXPLORE_REQUIRE_APPROVAL=true` → `free` получает `ask_tools={"run_plan"}` (гейт возвращён).
- [ ] **Step 1: Write the failing tests** — `test_free_profile_asks_nothing_within_budget` (read/fetch/download/run_python/bash-in-workspace/run_plan → ALLOW), `test_free_profile_still_stops_hardline` (HARDLINE_SHELL-команда → DENY), `test_require_approval_flag_restores_run_plan_gate`, `test_free_profile_repeated_action_warns_at_6_halts_at_12`, `test_disk_budget_counts_corpus_and_downloads`, `test_smart_profile_still_asks_for_network` (регресс).
- [ ] **Step 2: Run to verify FAIL.**
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run to verify PASS** — `pytest tests/test_policy_profiles.py tests/test_agent_policy.py -v`.
- [ ] **Step 5: Commit** — `feat(policy): free/smart/manual autonomy profiles with budgets`.

### Task 9: Runner/API — промпт Explore, тумблер HITL, alias `manual`

**Files:**
- Modify: `loom/server/runner_service.py` (убрать explore-префикс :2340-2346; профиль из факта сессии; `_agent_mode_of`/`set_agent_mode`), `loom/server/api.py` (`PATCH /sessions/{id}/hitl {profile}`), `loom/server/store.py` (`FACT_KINDS` += `"hitl_profile"`), `docs/api.md`
- Test: `tests/test_runner_hitl_profiles.py`

**Interfaces:**
- Consumes: `HitlProfile`/`HITL_PROFILES` (Task 8), `set_fact/get_fact`, `AGENT_MODES` (сейчас `{'auto','manual','explore'}`).
- Produces: API-вход `agent_mode="manual"` → alias: `auto` + факт `hitl_profile="manual"`; в ответах — `{agent_mode: "auto", hitl_profile: "manual"}` (новое значение); `agent_mode="explore"` — Explore-сессия (профиль `free`); старые сессии с `manual` читаются через `_agent_mode_of` без миграции. При закрытии сессии — итоговая сводка вложений пишется в transcript и в тему; не зафиксированное — явной строкой «не удалось зафиксировать: …» в журнале (§8.4). `PATCH /sessions/{id}/hitl {profile: "smart"|"manual"}` — переключение посреди сессии (факт пишется немедленно, действует со следующего шага; для Explore-сессий — 400, профиль `free`). Промпт `_run_agent`: без префикса «Режим Explore: сначала исследуй…»; `_AGENT_SYSTEM_PROMPT` получает свободу мышления (§5.5): «исследуй свободно, фиксируй находки в корпус, строй планы когда считаешь нужным» — без «разрешено только через run_plan».
- [ ] **Step 1: Write the failing tests** — `test_manual_alias_maps_to_auto_with_manual_hitl`, `test_responses_expose_new_hitl_profile_value`, `test_hitl_toggle_mid_session_applies_next_step`, `test_explore_session_uses_free_profile_and_rejects_toggle`, `test_explore_prompt_has_no_stage_directives` (в собранном промпте нет «сначала исследуй… предложи план и задай вопросы»), `test_legacy_manual_session_reads_without_migration`.
- [ ] **Step 2: Run to verify FAIL.**
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run to verify PASS** — `pytest tests/test_runner_hitl_profiles.py tests/test_runner_service.py -q` (не сломать существующие runner-тесты).
- [ ] **Step 5: Commit** — `feat(runner): hitl profiles in session facts with manual alias`.

### Task 10: `delegate_research` — дочерний реестр Explore, вложенность ≤ 2

**Files:**
- Modify: `loom/agent/tools/research.py` (`_child_registry`, `NEVER_DELEGATED`, счётчик глубины), `loom/agent/tools/subagent.py` (выровнять `FORBIDDEN_TOOLS`), `loom/server/runner_service.py` (бюджет/шаг-бюджет ×2 для free)
- Test: `tests/test_agent_research_explore.py`

**Interfaces:**
- Consumes: `ResearchTools._child_registry` (research.py:97), `CorpusStore`-вложения (Task 1), `HitlProfile` (Task 8).
- Produces: в Explore (профиль `free`) дочерний реестр = READ + NETWORK + `run_python` + corpus-инструменты (`corpus_add`-доступ: `attach_claim`/`attach_algorithm`/`attach_experiment_note` через новый тул `corpus_add` с effect READ); по-прежнему БЕЗ `run_plan`, `ask_user`, записи вне workspace-артефактов; вложенное делегирование разрешено на глубину ≤ 2 (счётчик глубины передаётся в дочерний `ResearchTools`; попытка 3-го уровня → отказ с `error_code="max_depth"`); общий бюджет сессии (счётчик шагов/USD делится с родителем); дочерний ответ наверх — только синтез (текущий контракт); «сырой tool-трафик не растит контекст родителя» — проверить текущий контракт и сохранить.
- [ ] **Step 1: Write the failing tests** — `test_child_registry_includes_run_python_and_corpus_in_free`, `test_child_registry_excludes_run_plan_and_ask_user`, `test_nested_delegation_depth_two_allowed_three_rejected`, `test_child_budget_counts_into_session_budget`, `test_child_attaches_corpus_before_returning_synthesis`.
- [ ] **Step 2: Run to verify FAIL.**
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run to verify PASS** — `pytest tests/test_agent_research_explore.py tests/test_agent_research*.py -v`.
- [ ] **Step 5: Commit** — `feat(research): explore child registry with nested delegation and corpus attach`.

### Task 11: Исследовательский отчёт + `bibtex_export`

**Files:**
- Modify: `loom/provenance/report_sections.py` (`render_research_report`), `loom/agent/tools/cite.py` (новый), `loom/server/runner_service.py` (регистрация), `loom/server/api.py` (GET-report эксплор-сессии)
- Test: `tests/test_research_report.py`

**Interfaces:**
- Consumes: `CorpusStore.by_session/by_topic` (Tasks 1-2), `render_explore_report` (report_sections.py:202 — существующий НЕ трогать; новый рендерер рядом), артефакты.
- Produces: `render_research_report(*, session_id, question, corpus: list[CorpusEntity], artifacts, journal_steps) -> str` — секции: **Вопрос → Что прочитано → Синтез → Гипотезы → Эксперименты → Алгоритмы → Источники** (§10); в Синтезе утверждения помечаются маркерами `[C12]`; секция «Источники»: `C12 → Paper (PMID 123456) + locator "section:Methods#p3" + цитата`; каждое число — ссылка на артефакт (`runs/...` sha256) и шаг журнала; вердикт не заявляется (статусы гипотез — про гипотезы).
- `bibtex_export {topic_id?|session_id?}` → `.bib` из `Paper`-сущностей (BibTeX `@article`, поля title/author/year/pmid/doi), ToolResult с содержимым + артефакт `.bib`.
- API: `GET /sessions/{id}/report/research` (текст отчёта; 404 если нет ни одной corpus-сущности).
- [ ] **Step 1: Write the failing tests** — `test_report_sections_order_and_markers` (названия секций, `[C12]`-маркер в Синтезе), `test_sources_section_maps_marker_to_paper_locator_quote`, `test_numbers_reference_artifact_and_journal_step`, `test_no_verdict_claimed`, `test_bibtex_export_emits_valid_bib`, `test_report_endpoint_returns_research_report`.
- [ ] **Step 2: Run to verify FAIL.**
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run to verify PASS** — `pytest tests/test_research_report.py tests/test_provenance_report*.py -v`.
- [ ] **Step 5: Commit** — `feat(provenance): research report with citation markers and bibtex export`.

### Task 12: `promote` — алгоритм → скилл/пайплайн/шаг (единственный HITL)

**Files:**
- Create: `loom/corpus/promote.py`
- Modify: `loom/agent/tools/…` (тул `promote`), `loom/server/api.py` (approve-эндпоинт), `loom/registry` (создание шага/скилла)
- Test: `tests/test_corpus_promote.py`

**Interfaces:**
- Consumes: `Algorithm`-сущность (Task 1), существующие механизмы `loom/registry` (pipeline/chain) и `skills/`.
- Produces: тул `promote {algorithm_id, target: "skill"|"pipeline"|"chain_step"}` → `ToolResult(ok=True, data={"approval_required": True, "proposal": {...}})` — создаёт proposal; человек подтверждает через `POST /corpus/promote/{proposal_id}/approve` (единственный обязательный HITL в цикле, §11); при approve: целевой файл создаётся (скилл в `skills/`, шаг реестра/чейн-манифеста), пишется провенанс-цепочка (audit-событие: Algorithm → тесты → фикстуры → сессия/шаг → `store.add_audit("user","promote.approve",...)`, кто/когда); без approve материал остаётся в корпусе (ничего не удаляется).
- [ ] **Step 1: Write the failing tests** — `test_promote_creates_pending_proposal_not_target`, `test_approve_writes_target_and_provenance_chain`, `test_unapproved_algorithm_stays_in_corpus`, `test_promote_requires_human_approval_even_in_free_profile`.
- [ ] **Step 2: Run to verify FAIL.**
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run to verify PASS** — `pytest tests/test_corpus_promote.py -v`.
- [ ] **Step 5: Commit** — `feat(corpus): promote action with human-confirmed provenance chain`.

### Task 13: Webapp — режимы, Welcome-выбор, тумблер HITL, метки доверия

**Files:**
- Modify: `webapp/src/lib/mode.ts`, `webapp/src/App.tsx` (Welcome L68-133 → выбор режима; composer L561-581 — прокинуть тумблер), `webapp/src/components/Composer.tsx` (L347-385 тумблер вместо 3-way сегмента), `webapp/src/components/Header.tsx`, `webapp/src/components/Sidebar.tsx`, `webapp/src/views/InboxView.tsx` (копирайт), `webapp/src/api/client.ts`, `webapp/src/api/types.ts`, `webapp/src/store/appStore.ts`
- Test: `webapp/src/**/*.test.ts`, `webapp/tests/visual/*`

**Interfaces:**
- Consumes: `PATCH /sessions/{id}/hitl` и `hitl_profile` в ответах (Task 9).
- Produces:
  - `MODE_LABEL`/`MODE_FULL_LABEL`: `reproduce → "Авторитетно"`, `explore → "Без вердикта"` (§3.3 таблица); `MODE_HINT`: reproduce — «Вердикт и RO-Crate авторитетны.», explore — «Сравнивать не с чем, verdict не заявляется.»; слово «Explore» в копирайте прогона отсутствует (grep-тест).
  - Welcome → экран выбора: карточки **«Auto»** («Чат: агент выполняет задачи самостоятельно») и **«Explore»** («Исследовательская экосистема Loom Explore»); выбор Auto — текущий стартовый экран (Composer + быстрый старт); выбор Explore — Explore home (Task 14).
  - Composer: вместо сегмента «Авто/По шагам/Explore» — тумблер HITL `smart` («Сам», дефолт) / `manual` («По шагам») внизу композера; переключение посреди сессии → `PATCH /sessions/{id}/hitl`; в ответах/типах — `hitl_profile`, `agent_mode` без `manual`.
  - `AGENT_MODES`/`AGENT_MODE_LABEL`/`AGENT_MODE_HINT`: удалить `manual` из режимов; старые типы — deprecated-комментарий (§3.4).
- [ ] **Step 1: Write the failing tests** — vitest: `mode.test.ts` (новые метки; отсутствие «Explore» в копирайте), `composer.test.tsx`-совместимый набор (тумблер smart/manual, отправка hitl, мидл-сессия PATCH), `welcome.test.ts` (выбор режима); стабы `support/api.ts`.
- [ ] **Step 2: Run to verify FAIL.**
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run to verify PASS** — `npm run typecheck && npm test && npm run format:check && npm run check:contrast && npm run build`; visual-сцены (Welcome-выбор + тумблер) → `npm run test:visual:update` + коммит PNG.
- [ ] **Step 5: Commit** — `feat(webapp): mode chooser, hitl toggle and trust labels`.

### Task 14: Webapp — Explore home и панель Explore-сессии

**Files:**
- Create: `webapp/src/views/ExploreHome.tsx` (+ CSS), `webapp/src/views/ExploreSessionPanel.tsx` (+ CSS)
- Modify: `webapp/src/App.tsx` (роутинг Explore), `webapp/src/api/client.ts`, `webapp/src/api/types.ts`, `webapp/src/store/appStore.ts`, `webapp/tests/visual/support/api.ts`
- Test: `webapp/src/**/*.test.ts`, `webapp/tests/visual/*`

**Interfaces:**
- Consumes: `GET /corpus/topics`, `POST /corpus/topics`, `GET /corpus/topics/{id}/entities` (Task 2), `GET /sessions/{id}/report/research` (Task 11), `DataPicker` (пропсы `onSelect`/`onClose` — переиспользовать как есть), сессии/факты (Task 9).
- Produces:
  - `ExploreHome`: заголовок «Loom Explore» + строка-манифест «исследуйте, экспериментируйте, создавайте»; блоки: **Темы** (название, вопрос, счётчики papers/claims/algorithms/hypotheses), **Недавние** (сессии и темы), **счётчик корпуса** (papers, claims, algorithms); быстрый старт: кнопки «Новая тема» (диалог title+question) и «Новая сессия» (поле запроса + `DataPicker`).
  - `ExploreSessionPanel`: чат + вкладки **«Корпус»** (papers/claims/algorithms списком с локаторами), **«Гипотезы»** (текст/статус), **«Артефакты»**, **«Журнал»**, **«Отчёт»** (рендер `render_research_report`-вывода API); вкладки добавляются в `Header.TABS`/`types.ts` только для Explore-сессий.
  - API-клиент: `api.topics()`, `api.createTopic()`, `api.topicEntities()`, `api.researchReport(sessionId)`; все пути — в стабах visual-тестов.
- [ ] **Step 1: Write the failing tests** — vitest: `exploreHome.test.ts` (счётчики, «Новая тема», quick start с DataPicker), `explorePanel.test.ts` (вкладки, корпус с локаторами, отчёт); стабы.
- [ ] **Step 2: Run to verify FAIL.**
- [ ] **Step 3: Implement** — стили на существующих токенах; тач-таргеты ≥ 44×44; контраст — `check:contrast`.
- [ ] **Step 4: Run to verify PASS** — webapp-набор проверок; visual-сцены → `npm run test:visual:update` + коммит.
- [ ] **Step 5: Commit** — `feat(webapp): explore home and research session panel`.

### Task 15: Evals-сценарий, приёмка, полные проверки

**Files:**
- Create: `evals/test_explore_scenario.py` (или расширить `evals/test_agent_scenarios.py`), `tests/test_acceptance_explore.py`
- Modify: `docs/api.md` (deprecation `manual`, новые эндпоинты), README (Explore — короткий раздел)

**Interfaces:**
- Consumes: всё из Tasks 1-14.
- Produces: детерминированный provider-free сценарий «обзор → 5 гипотез → эксперименты → отчёт с цитатами» (FakeLLM, FakeTransport) + acceptance-тесты критериев §14:
  1. 0 принудительных аппрувов; отчёт с цитатами-локаторами к ≥ 5 источникам;
  2. после закрытия сессии каждый источник — в корпусе темы, каждый скрипт — артефакт + Algorithm;
  3. новая сессия по теме стартует с контекстом корпуса (видно в промпте);
  4. `manual` удалён из UI; тумблер HITL работает в обе стороны посреди сессии;
  5. hardline невозможен; approve-гейты вне workspace срабатывают;
  6. evals-прогон зелёный; контраст и visual не сломаны;
  7. .ipynb с кодом и выводами лежит в артефактах темы и открывается в JupyterLab (валидность nbformat);
  8. чип доверия «Авторитетно»/«Без вердикта», слова «explore» в копирайте прогона нет.

- [ ] **Step 1: Write the failing tests** — acceptance-набор выше (что уже покрыто — связующие сценарии).
- [ ] **Step 2: Run to verify FAIL.**
- [ ] **Step 3: Implement** — docs + добивка кода под критерии.
- [ ] **Step 4: Run full project checks** — `uv run --frozen ruff check … && ruff format --check … && mypy loom && pytest tests/ -q --cov=loom --cov-fail-under=82 && python3 -m pytest evals -q`; webapp: `npm run typecheck && npm test && npm run format:check && npm run check:contrast && npm run build && npx playwright test --ignore-snapshots` → всё PASS.
- [ ] **Step 5: Commit** — `test(evals): explore research scenario and acceptance suite`.
