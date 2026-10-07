# План исправлений по аудиту v2 (обновлён по итогам повторного аудита)

Дата: 2026-10-07. Основа: полный аудит проекта + повторный аудит (2026-10-07).
Дополнение: системный аудит v3 (2026-10-07) — см. раздел „Аудит v3“ в конце документа (новые задачи T12–T15).
Документ фиксирует задачи **T4–T8** (нумерация сохранена для обратной совместимости),
статус выполненных **T1–T3** и новые задачи **T9–T11**, добавленные по итогам повторного аудита.

Общие правила для всех задач:

- Правки и поиск по коду — через **MCP serena** (symbolic tools / `replace_regex`), если доступен.
- Запуск кода и тестов — **только локальный venv**: `.venv/bin/python -m pytest ...`
  (venv уже создан в корне проекта).
- Хирургические изменения: ничего сверх описанного объёма, без рефакторингов и смены стиля.
- Каждая задача завершается зелёным прогоном затронутых тестов + итоговой сводкой
  (файлы:строки, что изменено, результат тестов).

---

## Статус выполненных задач

### T1 — Токен-аутентификация API ✅

- `LoomConfig.api_token` + env-override `LOOM_API_TOKEN` ([loom/core/config.py](../loom/core/config.py)).
- Bearer-проверка (`Authorization: Bearer <token>`) на всех роутах, кроме `/health` и `/ready`;
  токен не задан → dev-режим без auth ([loom/server/api.py](../loom/server/api.py)).
- `.env.example`, README, 5 новых тестов в [tests/test_api.py](../tests/test_api.py). 22 passed.

Подтверждено повторным аудитом 2026-10-07.

### T2 — Изоляция исполнения кода ✅

- `ExecutionContext` с per-session namespace/plots вместо глобального `_persistent_namespace`
  ([loom/core/execution.py](../loom/core/execution.py)); фабрика `make_execute_fn(session_id, contexts)`,
  реестр контекстов в `SessionRunnerService`, чистка при терминальном статусе.
- Потокобезопасный stdout: общий `_EXEC_LOCK` с `acquire(timeout=...)`, «отравленный» контекст
  пересоздаётся после таймаута.
- Bash/R: `_sanitized_env()` (без `*KEY*/*TOKEN*/*SECRET*/*PASSWORD*`), построчная проверка
  `set -e`, реальный `subprocess.run(timeout=...)`, чистые сообщения об ошибках без
  `traceback.print_stack()` ([loom/core/utils.py](../loom/core/utils.py)).
- `run_with_timeout`: убран хак `PyThreadState_SetAsyncExc`; для bash/R таймаут через subprocess.
- Полный набор: 369 passed, 5 skipped.

Подтверждено повторным аудитом 2026-10-07.

### T3 — Баги generate-ноды графа ✅

- Починен regex think-блока (открывающим тегом в паттерне стоял закрывающий — блок никогда
  не распознавался) ([loom/core/graph.py:172](../loom/core/graph.py:172)).
- Незакрытый `<think>` теперь обрезается до конца текста (вместо дописывания закрывающего тега).
- Ошибки LLM-вызова больше не валят ноду: `state["error_count"]` + `state["last_error"]`,
  терминация только по последовательным сбоям; сброс счётчика при успешном generate и
  успешном (в т.ч. healed) запуске пайплайна ([loom/server/runner_service.py:424](../loom/server/runner_service.py:424)).
- 56 passed (test_graph, test_healing, test_runner_service).

Подтверждено повторным аудитом 2026-10-07.

---

## Статус задач T4–T8 (повторный аудит)

| Задача | Статус | Комментарий |
|--------|--------|-------------|
| T4 | ❌ не выполнено | Код и тесты в исходном состоянии; [tests/test_healing.py](../tests/test_healing.py) закрепляет старое (неверное) поведение OOM — при выполнении T4 их нужно обновить |
| T5 | ❌ не выполнено | Все 7 подпунктов не начаты |
| T6 | ❌ не выполнено | Код и тесты в исходном состоянии |
| T7 | ❌ не выполнено | Код и тесты в исходном состоянии |
| T8 | ⚠️ частично | pytest 377 passed / 5 skipped, ruff чисто; smoke-прогон не зафиксирован |

---

## T9 — Критичные дефекты (приоритет 1, выполнить ДО T4–T8)

Повторный аудит (2026-10-07) выявил 4 критичных дефекта вне исходного плана. Они блокируют
корректность основного сценария (прогон → вердикт → отчёт) и должны быть закрыты раньше T4–T8.

### T9.1 — `outputs` никогда не заполняется → вердикт всегда not_reproduced

- **Файлы:** [loom/core/graph.py](../loom/core/graph.py) (поле `outputs` объявлено, ~строка 79)
  и [loom/server/runner_service.py](../loom/server/runner_service.py) (~1145 — читается,
  но ни одна нода не пишет).
- **Сценарий воспроизведения:** любой успешный прогон с `ground_truth` → `compute_verdict`
  получает пустой dict → все метрики `None` → `not_reproduced_unexplained`.
- **Фактическое поведение:** вердикт всегда `not_reproduced`, даже при полном совпадении метрик.
- **Ожидаемое поведение:** interpret-нода извлекает метрики из `expected_outputs` и пишет
  `state["outputs"]`; вердикт вычисляется по фактическим метрикам.
- **Влияние:** основной продукт (воспроизводимость анализа) фактически не работает end-to-end.
- **Первопричина:** поле `outputs` объявлено в state, но извлечение метрик не реализовано
  ни в одной ноде графа.
- **Исправление:** реализовать извлечение в interpret (или отдельной ноде) и запись
  в `state["outputs"]`.
- **Проверка:** интеграционный тест task→done с `ground_truth` → verdict `reproduced`.
- **Сложность:** M. **Риск:** средний.

### T9.2 — `validate_crate(crate_dir)` вызывается ПОСЛЕ удаления temp-каталога

- **Файл:** [loom/server/runner_service.py](../loom/server/runner_service.py) (~1204;
  `with tempfile.TemporaryDirectory()` закрывается на ~1200).
- **Сценарий воспроизведения:** при установленном `rocrate` `validate_crate` бросает
  `FileNotFoundError` (не `RuntimeError`) → исключение выходит из `_finalize_provenance_inner`
  → генерация отчёта (строки ~1209–1222) не выполняется → `GET /report` всегда 404.
- **Фактическое поведение:** отчёт не генерируется; дефект сейчас замаскирован отсутствием
  `rocrate` в venv.
- **Ожидаемое поведение:** валидация выполняется внутри with-блока, пока каталог существует;
  любая ошибка валидации не срывает генерацию отчёта.
- **Влияние:** полная потеря provenance-отчёта при наличии `rocrate` в окружении.
- **Первопричина:** `validate_crate` вынесен за пределы контекстного менеджера tempdir.
- **Исправление:** перенести `validate_crate` внутрь with-блока; ловить `Exception`
  (не только `RuntimeError`) с `logger.warning`.
- **Проверка:** тест с monkeypatch `validate_crate` → `GET /report` = 200.
- **Сложность:** XS. **Риск:** низкий.

### T9.3 — SSE-поток не завершается для отменённых сессий

- **Файл:** [loom/server/api.py](../loom/server/api.py) (~416): `is_terminal()` проверяет
  только `{"done", "failed"}`, не `"cancelled"`.
- **Сценарий воспроизведения:** `POST /batch/{id}/cancel` → статус `cancelled` → открытый
  `GET /sessions/{id}/events` крутит keep-alive вечно.
- **Фактическое поведение:** SSE-соединение не закрывается после терминального статуса
  `cancelled`.
- **Ожидаемое поведение:** SSE-генератор завершается при `cancelled`, как и для
  `done`/`failed`.
- **Влияние:** утечка соединений и воркеров на клиенте и сервере.
- **Первопричина:** неполный набор терминальных статусов в `is_terminal()`.
- **Исправление:** добавить `"cancelled"` в `is_terminal`.
- **Проверка:** тест — отменить сессию, убедиться, что SSE-генератор завершается.
- **Сложность:** XS. **Риск:** низкий.

### T9.4 — Интерактивная сессия преждевременно помечается failed воркером

- **Файлы:** [loom/server/api.py](../loom/server/api.py) (~354 — `create_session` ставит
  в очередь) и [loom/queue/worker.py](../loom/queue/worker.py) (~99 — нет `analysis_yaml`
  → `failed`).
- **Сценарий воспроизведения:** `POST /sessions {"task_text": "..."}` → сессия в очереди;
  воркер декиует её до `POST /task` → `failed`.
- **Фактическое поведение:** гонка `create_session`/воркер приводит к ложному `failed`.
- **Ожидаемое поведение:** сессия без `analysis_yaml` остаётся `pending` до `submit_task`.
- **Влияние:** интерактивный сценарий неработоспособен при активном воркере.
- **Первопричина:** `create_session` энкьюит сессию, которую воркер не может исполнить.
- **Исправление:** энкьюить в `submit_task` (совместимо с T5.1), а не в `create_session`;
  либо воркер пропускает сессии без `analysis_yaml`.
- **Проверка:** тест — создать сессию, дать воркеру цикл, статус остаётся `pending`.
- **Сложность:** S. **Риск:** средний (затрагивает тесты API/queue).

---

## T4 — Self-healing стратегии (аудит №5, №6)

**Статус:** ❌ не выполнено (подтверждено аудитом 2026-10-07).

**Файлы:** [loom/healing/strategies.py](../loom/healing/strategies.py), [tests/test_healing.py](../tests/test_healing.py)

1. **OOMStrategy работает наоборот** (`apply`, ~строка 148): при OOM (exit 137, «Killed»,
   «Java heap space») стратегия **уменьшает** `memory_gb`/`cpus` вдвое — OOM означает
   нехватку памяти, уменьшение лимитов гарантированно усугубляет failure, и обе попытки
   self-healing уходят впустую.
   - Исправление: при OOM **увеличивать** ресурсы — `memory_gb = min(cap, memory_gb * 2)`,
     `cpus` не трогать (или тоже удваивать с cap). Cap задать константой
     (например `_MAX_MEMORY_GB = 64`), чтобы не улетать в бесконечный рост.
     Если `resources is None` — создать `ResourcesSpec(cpus=1, memory_gb=4)` как разумный
     базовый уровень для retry.
   - Обновить docstring (сейчас он описывает «halve»).
2. **MissingIndexStrategy — слишком широкий паттерн** (`PATTERNS`, ~строка 174): голое
   `"index"` матчится почти любым логом → ложные вмешательства.
   - Исправление: убрать голое `"index"`, оставить специфичные: `"reference not found"`,
     `"bwa index"`, `"bowtie2-build"`, `"salmon index"`, добавить `"index not found"`,
     `"no such file or directory"` — только в комбинации с контекстом индекса
     (простой вариант: список специфичных фраз без одиночного слова).
3. Тесты: обновить существующие кейсы OOM (ожидание — ресурсы растут, а не падают);
   добавить негативный кейс: лог со словом «index» в постороннем контексте
   (например `column index out of range`) НЕ должен матчить MissingIndexStrategy.
   Примечание: [tests/test_healing.py](../tests/test_healing.py) сейчас закрепляет старое
   (неверное) поведение OOM — обновление тестов обязательно.
4. Прогон: `.venv/bin/python -m pytest tests/test_healing.py tests/test_runner_service.py -q`.

Критерий приёмки: OOM-фейл → ресурсы удваиваются (до cap); постороннее слово «index»
не триггерит вмешательство; все тесты зелёные.

---

## T5 — Надёжность сервера (аудит №7, №8, №9, №10, №15, №16 + утечки)

**Статус:** ❌ не выполнено (подтверждено аудитом 2026-10-07; все 7 подпунктов не начаты).

**Файлы:** [loom/server/api.py](../loom/server/api.py), [loom/server/runner_service.py](../loom/server/runner_service.py),
[loom/server/store.py](../loom/server/store.py), [loom/server/checkpointer.py](../loom/server/checkpointer.py),
[loom/queue/batch.py](../loom/queue/batch.py), [loom/provenance/artifacts.py](../loom/provenance/artifacts.py)

1. **Обход лимита конкурентности (№7)**: `POST /sessions/{id}/task` вызывает
   `service.start_session()` напрямую, минуя очередь — `nextflow.max_concurrent_runs`
   учитывается только в `run_once` воркера.
   - Вариант (минимальный дифф): в `submit_task` вместо прямого `start_session` —
     `store.enqueue(session_id, priority=INTERACTIVE_PRIORITY)` и пусть воркер диспетчерует
     (он уже умеет: читает `analysis_yaml` из store, стартует сессию). Статус сессии остаётся
     `pending` до старта — это честнее, чем мгновенный `running`.
   - Альтернатива (если тесты завязаны на мгновенный старт): проверка лимита внутри
     `start_session` (счётчик `running` из store) с понятной ошибкой 409/429.
     Выбрать вариант с меньшим диффом в тестах и задокументировать выбор.
2. **Гонка approve/reject (№9)**: `_check_pending → clear_pending → _submit` не атомарны —
   два параллельных approve оба проходят проверку и дважды запускают `graph.stream(None, ...)`
   на одном `thread_id`.
   - Исправление: per-session `threading.Lock` в `SessionRunnerService`
     (`self._session_locks`, dict session_id → Lock, чистить при терминальном статусе);
     approve/reject/start_session берут лок на всю последовательность
     check → clear → update_status → _submit. Плюс повторная проверка статуса сессии:
     резюмить только из `waiting_hitl`.
3. **cancel_session не чистит hitl_pending (№10)**: отмена сессии в `waiting_hitl` оставляет
   запись в таблице — `GET /pending` продолжает отдавать pending для отменённой сессии.
   - Исправление: в `cancel_session` добавить `self.store.clear_pending(session_id)`.
4. **Утечки ресурсов (№8)**:
   - `_futures` и `_step_log` растут бесконечно. Чистка: в `_finish` и в error-ветке
     `_execute_inner` — `self._futures.pop(session_id, None)` (после `future.done()`),
     `_step_log` чистить вместе с `_exec_contexts` в `_cleanup_session` (существующие тесты
     читают `service.steps()` после done — если чистка их ломает, чистить `_step_log`
     лениво/по TTL или обновить тесты, сохранив намерение).
   - `make_checkpointer` создаёт новое sqlite-соединение при каждом `_build_graph`
     (каждый старт/resume) и никогда не закрывает. Исправление: один `SqliteSaver`
     на сервис — лениво создать в `__init__`/первом использовании
     (`self._checkpointer`), переиспользовать во всех `_build_graph`; закрыть в
     `shutdown()` (у SqliteSaver есть `.conn` — `conn.close()`). Инжектированный
     checkpointer (тесты) не трогать.
5. **Deprecated `@app.on_event("startup")` (№15)**: мигрировать на lifespan-контекст
   (`asynccontextmanager` + `FastAPI(lifespan=...)`) — resume_interrupted остаётся в startup-фазе.
6. **O(N) скан сессий в batch (№16)**: `_batch_sessions` делает `store.list_sessions()`
   (вся таблица) + фильтр в Python.
   - Исправление: добавить в `SessionStore` метод `get_sessions_by_batch(batch_id)`
     (`SELECT * FROM sessions WHERE batch_id = ? ORDER BY created_at ASC`) и использовать
     его в `_batch_sessions`.
7. **Мелочь**: `LocalStore.put_file` читает весь файл в память — заменить на потоковое
   копирование (`shutil.copyfile` в целевой путь после `_path(key)` + mkdir).
8. **Утечка `_cancelled` (повторный аудит)** ([loom/server/runner_service.py](../loom/server/runner_service.py) ~751):
   `_cancelled.add` вызывается для pending/waiting_hitl, но `_finish` — единственное место
   `discard` (~1097) — для них не вызывается → множество растёт бесконечно.
   - Исправление: не добавлять в `_cancelled` для не-running, либо чистить в `cancel_session`.
9. **Глобальный `_graph_lock` (повторный аудит)** ([loom/server/runner_service.py](../loom/server/runner_service.py) ~1015):
   сериализует ВСЕ сессии → `max_concurrent_runs` фактически не работает.
   - Исправление: per-session lock (согласовано с п.2 T5 про гонку approve/reject)
     или документировать как ограничение MVP.
10. Тесты: test_api (submit_task через очередь/лимит), test_runner_service (гонка —
    параллельные approve: второй должен получить 409-ошибку ValueError; cancel чистит
    pending; checkpointer переиспользуется), test_queue (batch-запрос), test_provenance
    (put_file). Прогон: `.venv/bin/python -m pytest tests/test_api.py tests/test_runner_service.py tests/test_queue.py tests/test_provenance.py tests/test_checkpointer.py -q`.

Критерий приёмки: интерактивные сессии уважают `max_concurrent_runs`; двойной approve
невозможен; cancel убирает pending; соединений SqliteSaver — одно на сервис;
`/batch/{id}` не сканирует всю таблицу; lifespan вместо on_event; `_cancelled` не растёт
бесконечно; конкурентность сессий не сериализуется глобальным локом.

---

## T6 — Nextflow runner (аудит №11)

**Статус:** ❌ не выполнено (подтверждено аудитом 2026-10-07).

**Файлы:** [loom/runner/nextflow.py](../loom/runner/nextflow.py), [tests/test_runner_nextflow.py](../tests/test_runner_nextflow.py)

1. **PID-reuse в `detect_run_state`** (~строка 196): после перезагрузки `os.kill(pid, 0)`
   может попасть на переиспользованный pid чужого процесса → «live», хотя Nextflow мёртв
   → некорректный `-resume`.
   - Исправление: вместе с pid проверять, что процесс действительно nextflow:
     macOS/Linux-совместимо — `subprocess.run(["ps", "-p", str(pid), "-o", "command="], ...)`
     и искать "nextflow" в командной строке (регистронезависимо). Если ps недоступен или
     вывод пуст → «finished». Задокументировать эвристику.
2. **Дочерние процессы переживают cancel** (~строка 276): SIGTERM уходит только launcher'у.
   - Исправление: запускать Nextflow с `start_new_session=True` в `subprocess.Popen`
     (отдельная process group), а в `cancel()` — `os.killpg(os.getpgid(pid), SIGTERM)`
     с fallback на `process.terminate()` при ошибке. На Windows-совместимость не
     заморачиваться (проект таргетит macOS/Linux), но fallback оставить.
3. Тесты: (a) `detect_run_state` с pid живого процесса, чья команда не nextflow → «finished»;
   (b) mock-тест cancel: killpg вызывается (monkeypatch os.killpg / psutil не нужен);
   (c) существующие тесты не ломаются (Popen с start_new_session — проверить, что тесты
   с фейковым nextflow это переживают).
4. Прогон: `.venv/bin/python -m pytest tests/test_runner_nextflow.py tests/test_runner_service.py -q`.

Критерий приёмки: чужой процесс с переиспользованным pid не считается «live»;
cancel терминирует всю группу процессов.

---

## T7 — LLM-консистентность + CLI + мелочи (аудит №13, №14, №17, №20)

**Статус:** ❌ не выполнено (подтверждено аудитом 2026-10-07).

**Файлы:** [loom/llm/factory.py](../loom/llm/factory.py), [loom/llm/cost.py](../loom/llm/cost.py),
[loom/server/api.py](../loom/server/api.py), [loom/cli/main.py](../loom/cli/main.py),
[loom/mcp/client.py](../loom/mcp/client.py), [web/gradio_demo.py](../web/gradio_demo.py)

1. **Расхождение автоопределения провайдера (№13)**: `_llm_config_status` в api.py и
   `detect_provider` в cost.py используют разный порядок префиксов (для `gpt-oss-*` api
   скажет OpenAI, factory выберет Ollama).
   - Исправление: единая функция `detect_provider(model, source)` в [loom/llm/cost.py](../loom/llm/cost.py)
     (порядок как в factory: `gpt-oss` → Ollama раньше `gpt-` → OpenAI); `_llm_config_status`
     в api.py использует её вместо своей копии логики.
2. **AzureOpenAI env-переменные (№14)**: factory читает `OPENAI_ENDPOINT`/`OPENAI_API_KEY`.
   - Исправление: каноничные `AZURE_OPENAI_ENDPOINT`/`AZURE_OPENAI_API_KEY` с fallback
     на старые имена (обратная совместимость) + предупреждение в лог при использовании fallback.
3. **CLI `loom run` использует `spec.session` как thread_id (№17)**: повторный запуск того же
   analysis.yaml продолжит старый чекпоинт; параллельные запуски конфликтуют.
   - Исправление: генерировать уникальный session id на каждый запуск
     (`f"{spec.session}-{uuid.uuid4().hex[:8]}"`), `spec.session` — как префикс/метка.
     Обновить тесты test_cli, если они завязаны на точный id.
4. **Мелочи (№20)**:
   - `discover_tools` в mcp/client.py глотает все исключения молча → добавить
     `logger.warning("MCP discovery failed for %s: %s", name, exc)`.
   - gradio `_pump`: после события `done` не выходит из цикла сразу → двойной fetch
     вердикта; добавить `return` после yield с verdict (или break из цикла событий).
5. **Тайминг-небезопасное сравнение токена (повторный аудит)** ([loom/server/api.py](../loom/server/api.py) ~297):
   `authorization != f"Bearer {api_token}"` → использовать `hmac.compare_digest`.
6. Прогон: `.venv/bin/python -m pytest tests/test_llm_factory.py tests/test_cost.py tests/test_cli.py tests/test_api.py tests/test_mcp_client.py tests/test_ui.py -q`.

Критерий приёмки: один источник правды для провайдера; Azure env каноничны с fallback;
каждый `loom run` — чистый прогон; сравнение токена — constant-time; мелочи закрыты.

---

## T8 — Полный прогон и фикс регрессий

**Статус:** ⚠️ частично (подтверждено аудитом 2026-10-07: pytest 377 passed / 5 skipped,
ruff чисто; smoke-прогон не зафиксирован).

1. `.venv/bin/python -m pytest tests/ -q` — весь набор зелёный.
2. `.venv/bin/python -m ruff check loom web tests` (если ruff настроен в pyproject) — чисто.
3. Smoke (зафиксировать результаты в сводке):
   - `.venv/bin/python -m loom.cli.main --help`;
   - `loom validate pipelines/rnaseq-de-rice/...` (если применимо);
   - быстрый `create_app()` + TestClient `/health`;
   - интеграционный сценарий task→done с `ground_truth` → verdict `reproduced`
     (проверка T9.1 на реальном пути);
   - `GET /report` после успешного прогона = 200 (проверка T9.2).
4. Зафиксировать в итоговой сводке: полный список изменённых файлов, результаты прогонов,
   оставшиеся известные ограничения (process-based executor — v1.0, MinIO — v1.0,
   глобальный `_graph_lock` — если оставлен как ограничение MVP, и т.п.).

---

## T10 — Средние находки (приоритет 3)

Список средних дефектов из повторного аудита. Оценка: сложность M суммарно,
риск низкий–средний.

1. **Azure env-переменные (T7.2)**: [loom/llm/factory.py](../loom/llm/factory.py) ~171 —
   `OPENAI_ENDPOINT`/`OPENAI_API_KEY` → каноничные `AZURE_OPENAI_*` с fallback +
   предупреждение в лог.
2. **discover_tools молча глотает исключения**: [loom/mcp/client.py](../loom/mcp/client.py) ~296 →
   `logger.warning`.
3. **Gradio `_pump` двойной fetch вердикта**: [web/gradio_demo.py](../web/gradio_demo.py) ~190 —
   после `done` нет `return`, затем терминальный refresh ~202 повторно тянет отчёт.
4. **O(N) скан сессий в batch**: [loom/queue/batch.py](../loom/queue/batch.py) ~59 → метод
   `get_sessions_by_batch` в store.
5. **LocalStore.put_file читает весь файл в память**: [loom/provenance/artifacts.py](../loom/provenance/artifacts.py) ~96 →
   `shutil.copyfile`.
6. **Deprecated `@app.on_event("startup")`**: [loom/server/api.py](../loom/server/api.py) ~302 →
   lifespan.
7. **Гонка дублирования событий в EventBus**: [loom/server/events.py](../loom/server/events.py) ~207 —
   дедуп по seq (пропускать `event.seq <= last_seq`).
8. **Утечка `_ACTIVE_RUNS`**: [loom/runner/nextflow.py](../loom/runner/nextflow.py) ~183 —
   если `wait()` не вызван, handle остаётся; try/finally в `default_runner_fn`.
9. **SessionStore.close() не вызывается при shutdown**: [loom/server/store.py](../loom/server/store.py) ~434;
   `create_app` не закрывает store.
10. **Selector-путь: provenance без thresholds** ([loom/server/runner_service.py](../loom/server/runner_service.py) ~1143 —
    `_load_context` возвращает `pipeline=None` → `thresholds={}` → вердикт всегда
    `not_reproduced`); резолвить выбранный пайплайн из `state["pipeline"]`.
11. **`_llm_config_status` маппит AzureOpenAI на `OPENAI_API_KEY`**: [loom/server/api.py](../loom/server/api.py) ~58 —
    согласовать с T7.2.

---

## T11 — Низкие находки (приоритет 4, необязательные)

Краткий список. Оценка: XS–S, риск низкий.

1. `LoomConfig.to_dict` не включает `db_path`/`api_token`/`artifact_root`
   ([loom/core/config.py](../loom/core/config.py) ~153).
2. `get_cost_summary` включает псевдо-провайдера `"compute"` в `by_provider`
   ([loom/server/store.py](../loom/server/store.py) ~341).
3. Agent-retry дублирует failure-лог в messages при `max_agent_retries > 1`
   ([loom/server/runner_service.py](../loom/server/runner_service.py) ~408).
4. `run_pipeline` не задаёт cwd и не закрывает log-handle явно
   ([loom/runner/nextflow.py](../loom/runner/nextflow.py) ~164).
5. `CostTrackingLLM.__getattr__` может рекурсировать до инициализации `_inner`
   ([loom/llm/cost.py](../loom/llm/cost.py) ~260).
6. `_finalize_provenance_inner` повторно вызывает `_load_context`
   ([loom/server/runner_service.py](../loom/server/runner_service.py) ~1136).
7. `create_session` допускает task_text-only, а `submit_task` его отвергает (422) —
   несогласованность UX ([loom/server/api.py](../loom/server/api.py) ~344 vs ~366).

---

## Пробелы тестового покрытия

Выявлены повторным аудитом; закрываются в рамках соответствующих задач:

- нет теста на завершение SSE при `cancelled` (T9.3);
- нет интеграционного теста `outputs` → verdict (T9.1);
- нет теста пути с установленным rocrate (T9.2 — существующий
  [tests/test_provenance.py](../tests/test_provenance.py) `test_round_trip_with_rocrate`
  использует `importorskip` и не покрывает `_finalize_provenance_inner`);
- нет теста конкурентного approve (T5);
- нет теста гонки `create_session` + воркер (T9.4);
- нет теста process-group cancel и pid-reuse (T6);
- нет теста `get_sessions_by_batch` (T10) и потокового `put_file` (T10).

---

## Порядок выполнения и оценки

| Этап | Задачи | Приоритет | Оценка | Риск |
|------|--------|-----------|--------|------|
| A | T9 (критичные дефекты) | 1 | ~1–2 дня | средний |
| B | T4 → T5 → T6 → T7 (важные) | 2 | ~3–5 дней | средний |
| C | T10 (улучшения) | 3 | ~2–3 дня | низкий–средний |
| D | T11 (необязательные) | 4 | ~1 день | низкий |
| E | T8 (финальный прогон) | — | XS | низкий |

Каждый этап завершать зелёным прогоном затронутых тестов + новыми регрессионными тестами.

---

## Вне скоупа (осознанно отложено)

- Process-based изоляция Python-исполнения (полная защита от LLM-кода) — v1.0.
- MinIO artifact store — v1.0 (§16).
- Мультипроцессный доступ к sqlite (один connection per process) — документированное
  ограничение MVP.
- Полная проверка reference-mixing против path-реестра — ждёт реального reference store.

---

## Аудит v3 — системный аудит (2026-10-07)

Полный аудит системы: архитектура, планы vs код, безопасность, надёжность, тестирование, CI, границы модулей. Находки, НЕ покрытые T1–T11, вынесены в новые задачи T12–T15. Выводы подтверждены ссылками `файл:строка`.

### A. Расхождения планов и фактического состояния

| # | Расхождение | Доказательство | Влияние |
|---|---|---|---|
| A1 | Критерий выхода MVP недостижим: в реестре ОДИН пайплайн вместо ≥ 2 разных типов | [pipelines/rnaseq-de-rice/pipeline.yaml](../pipelines/rnaseq-de-rice/pipeline.yaml) — единственный; 16S отсутствует | Selector не на чем валидировать; plugin-архитектура не проверена |
| A2 | Реальные прогоны заблокированы: референс с `sha256: PLACEHOLDER` | [references/registry.yaml](../references/registry.yaml:14); [loom/runner/params.py](../loom/runner/params.py:179) `check_reference` бросает ValueError при PLACEHOLDER | Ни один прогон rnaseq-de-rice не стартует до заполнения хэша |
| A3 | Baseline не проведён (план называет его блокирующим) | [plans/baseline-survey.md](baseline-survey.md) — незаполненный шаблон; [plans/stage1-plan.md](stage1-plan.md:410) | Размер реестра и приоритет упаковки не обоснованы |
| A4 | WP9 не начат: eval selector пуст, `ci/regression.yml` отсутствует | [benchmarks/eval_selector/](../benchmarks/eval_selector/.gitkeep) — только .gitkeep; в [ci/](../ci/check_forbidden_deps.py) только check_forbidden_deps.py | Нет защиты от деградации selector; нет CI-гейта accuracy ≥ 0.8 |
| A5 | WP10 не начат: notifications пуст | [loom/notifications/__init__.py](../loom/notifications/__init__.py) — пустой пакет | Batch без уведомлений (§13.3) |
| A6 | Документации нет: папки docs/ не существует; README ссылается только на планы | [README.md](../README.md) | Онбординг затруднён |
| A7 | MinIO не реализован (осознанно, §16) — только LocalStore | [loom/provenance/artifacts.py](../loom/provenance/artifacts.py:64) | Результаты не переживают машину/переезд |

### B. Новые задачи

### T12 — Разблокировать реальные прогоны (приоритет 1, блокирует всё)

- **Файлы:** [references/registry.yaml](../references/registry.yaml), [pipelines/](../pipelines)
- **Содержание:** (1) доменный эксперт заполняет реальные `sha256` референсов; (2) добавляется второй пайплайн другого типа (16S, `pipelines/ampliseq-16s-soil/`, уровни 0–1 допустимы) — обязательное условие критерия выхода MVP ([plans/product-plan.md](product-plan.md:291)).
- **Проверка:** `loom validate` обоих пайплайнов; интеграционный прогон с заполненным референсом.
- **Сложность:** L (в основном работа доменного эксперта). **Риск:** высокий (внешняя зависимость).

### T13 — CI-пайплайн + eval selector (WP9, приоритет 2)

- **Файлы:** `ci/regression.yml` (новый), `benchmarks/eval_selector/run_eval.py` (новый), 20–30 YAML-пар «задача → пайплайн».
- **Содержание:** гейт accuracy ≥ 0.8 на PR, затрагивающих `core/`, `selector/`, `prompts/`; тривиальный синтетический бенчмарк; LLM-зависимые тесты по флагу (записанные фикстуры в CI).
- **Проверка:** CI зелёный на PR; гейт падает при деградации selector.
- **Сложность:** M. **Риск:** средний.

### T14 — Границы модулей и сопровождаемость (приоритет 3)

- **Файлы:** [loom/server/runner_service.py](../loom/server/runner_service.py), [loom/cli/main.py](../loom/cli/main.py), [loom/core/graph.py](../loom/core/graph.py), [loom/llm/](../loom/llm/factory.py), [loom/server/api.py](../loom/server/api.py), [loom/core/config.py](../loom/core/config.py), [loom/server/store.py](../loom/server/store.py)
- **Содержание:**
  1. `runner_service.py` (~1253 строк) — god-модуль: смешивает оркестрацию, self-healing, provenance-финализацию, cost-обёртку. Декомпозировать: выделить provenance-финализацию и healing-оркестрацию в отдельные модули.
  2. CLI зависит от server-слоя: [loom/cli/main.py](../loom/cli/main.py:138) импортирует `build_session_graph`/`resolve_reference` из `loom.server.runner_service` — выделить application-слой (`loom/app/`), CLI и API — тонкие адаптеры.
  3. Мёртвые заглушки `_stub_*` в [loom/core/graph.py](../loom/core/graph.py:330) удалить.
  4. Три копии автоопределения провайдера ([loom/server/api.py](../loom/server/api.py:209), [loom/llm/cost.py](../loom/llm/cost.py:135), [loom/llm/factory.py](../loom/llm/factory.py:70)) — уже покрыто T7.1, здесь фиксация как системный долг.
  5. `LoomConfig.to_dict` не включает `db_path`/`api_token`/`artifact_root` ([loom/core/config.py](../loom/core/config.py:153)).
  6. `get_cost_summary` включает псевдо-провайдера `"compute"` в `by_provider` ([loom/server/store.py](../loom/server/store.py:341)).
- **Проверка:** тесты не ломаются; импорт CLI не тянет FastAPI.
- **Сложность:** M. **Риск:** средний.

### T15 — Наблюдаемость и эксплуатация (приоритет 3)

- **Содержание:**
  1. Структурное логирование (JSON) + request-id в API.
  2. `/metrics` (Prometheus): счётчики сессий по статусам, длительность прогонов, ошибки LLM.
  3. Dockerfile + docker-compose (API + worker) — сейчас сборка/деплой не описаны вовсе (нет Dockerfile, нет CI-workflow, `uv.lock` в .gitignore).
  4. Зафиксировать документированные ограничения: одно sqlite-соединение на процесс ([loom/server/store.py](../loom/server/store.py:105)), `exec()` LLM-кода без песочницы ([loom/core/execution.py](../loom/core/execution.py:135)) — process-based executor v1.0.
- **Проверка:** `/metrics` отдаёт метрики; контейнер поднимается и `/health` = 200.
- **Сложность:** M. **Риск:** низкий.

### C. Целевая архитектура (варианты)

- **Вариант A (эволюционный, MVP):** сохранить слои; выделить application-слой; per-session locks вместо глобального `_graph_lock` (см. T5.9); connection-per-thread для sqlite; единый `detect_provider`; process-based executor.
- **Вариант B (v1.0):** Postgres для durable workflow, MinIO для артефактов, отдельный worker-процесс, очередь с backpressure, webhooks, eval-гейт в CI, калибровка порогов.

### D. Сводный порядок выполнения (обновление §«Порядок выполнения»)

| Этап | Задачи | Приоритет | Оценка | Риск |
|------|--------|-----------|--------|------|
| A | T9 (критичные дефекты) | 1 | ~1–2 дня | средний |
| B | T4 → T5 → T6 → T7 (важные) | 2 | ~3–5 дней | средний |
| B2 | T12 (референсы + второй пайплайн, параллельно с доменным экспертом) | 2 | ~2–4 нед (эксперт) | высокий |
| C | T10 + T13 (CI/eval) | 3 | ~3–4 дня | низкий–средний |
| C2 | T14 + T15 (сопровождаемость, эксплуатация) | 3 | ~3–5 дней | средний |
| D | T11 (необязательные) | 4 | ~1 день | низкий |
| E | T8 (финальный прогон) | — | XS | низкий |

### E. Ограничения аудита v3

Тесты не запускались в ходе аудита (отсутствие инструмента исполнения команд в режиме исследования); численность тестов (377 passed / 5 skipped) взята из статуса T8 выше. Рекомендуется подтвердить прогоном `.venv/bin/python -m pytest tests/ -q`.
