# Аудит кода Loom — 2026-10-25

**Охват:** весь репозиторий (237 файлов в git, ~45 400 строк кода и тестов; Python 3.11+, React 18 + TS SPA, Docker/compose, CI).
**Метод:** 5 параллельных ревьюеров по подсистемам (ядро агента, сервер/очередь, SPA, доменные модули, тесты/CI/деплой), затем ручная перепроверка всех P0/P1 по указанным строкам. README-разделы «Known limitations» и «Roadmap» намеренно не пересказываются — ниже только то, чего там нет.

## Базовые гейты (прогнаны на этом дереве)

| Проверка | Результат |
|---|---|
| `ruff check` + `ruff format --check` | чисто, 126 файлов |
| `mypy loom` | чисто, 68 файлов |
| `pytest tests/ -q` | **792 passed, 4 skipped**, 91.9 с |
| `tsc --noEmit` / `vitest run` / `biome format` | чисто / **87 passed** / чисто |

То есть формальное качество высокое: типы, линт и тесты держатся. Проблемы ниже — не «грязный код», а дыры в контрактах, жизненном цикле и доверии к собственным артефактам.

---

# P0 — ломает основной сценарий или делает провенанс ложным

## P0-1. Референсные данные вообще не доезжают до Nextflow на основном пути, а sha256 ни с чем не сверяется

- **Где:** [loom/app/references.py:19](loom/app/references.py#L19) · [loom/runner/params.py:186](loom/runner/params.py#L186) · для контраста [loom/reproduce/run.py:170](loom/reproduce/run.py#L170)
- **Что:** `loom.app.references.resolve_reference` — это `load_references` + `find_reference`: возвращает *метаданные* записи и не скачивает/не проверяет данные. `build_params_file` кладёт в params.yaml только `{organism, assembly, source, source_release, sha256}`. Единственное место, где `ReferenceEntry.params` (например `fasta: genome.fa`) превращается в реальные `--fasta`, — бумажный путь `reproduce/run.py:177`, и туда оно приходит из *проверяющего* `loom.registry.references.resolve_reference`. В графовом/HTTP-пути (`session_graph.py:440-446`: `inputs=dict(analysis.inputs)`) файлы референса не передаются вообще.
- **Почему важно:** оба реестровых пайплайна требуют референс; сейчас их блокирует literal `PLACEHOLDER`, и `check_reference` ([params.py:331](loom/runner/params.py#L331)) проверяет только этот литерал. Документированный рецепт «вписать 64-hex sha256» снимает блок — после чего nf-core не получает ни `--fasta`, ни SILVA: либо падение через часы на отсутствующем пути, либо тихий откат на собственный референс пайплайна (другой ассембли). Отчёт при этом утверждает «прогон против GRCh38, sha256=…», хотя байты не сверялись ни разу.
- **Как чинить:** (S) в `build_params_file`: если `reference.params` непуст, а соответствующих ключей нет в `inputs` — падать с «reference data plane not resolved»; (M) в `app/references.py` использовать проверяющий `resolve_reference` (как CLI) и передавать абсолютные пути в `PipelineRunRequest.inputs`, а фактически использованные пути/хеш писать в провенанс.

## P0-2. Два процесса поднимают одни и те же «зависшие» сессии — в штатной раскладке compose

- **Где:** [loom/server/api.py:434](loom/server/api.py#L434) (lifespan) · [loom/queue/worker.py:139](loom/queue/worker.py#L139) · [loom/server/runner_service.py:251](loom/server/runner_service.py#L251) · [docker-compose.yml:31](docker-compose.yml#L31), [:57](docker-compose.yml#L57)
- **Что:** и `lifespan` API, и `loom worker` безусловно вызывают `resume_running_sessions()`, который берёт **все** строки `status='running'` и `_submit`-ит их. Защита — только локальный словарь процесса (`self._futures`, [runner_service.py:264](loom/server/runner_service.py#L264)). В БД нет ни владельца, ни lease/heartbeat. Compose ровно двухпроцессный: `api` (`--no-worker`) + `worker` на одном `/data/loom.db`.
- **Почему важно:** старт стека или `docker compose restart api` → API видит running-сессии воркера, у себя их не находит и поднимает вторую графовую нитку на тот же `thread_id`. Дальше `resume = detect_run_state(work_dir) != "none"` ([session_graph.py:450](loom/app/session_graph.py#L450)) для живого чужого прогона тоже true → второй Nextflow `-resume` в тот же work dir. Итог: двойной расход CPU/GPU и токенов, два писателя в один чекпоинт и события (MAX(seq)+1 в двух процессах).
- **Как чинить:** (S) `create_app(..., resume_on_start=...)` / `LOOM_RESUME_ON_START=0` для сервиса `api` (recovery принадлежит воркеру); (M) колонки `owner`/`heartbeat_at` в `sessions` + heartbeat из `_tail_trace` и выборка только «протухших» строк.

---

# P1 — тихо ломает сессию, деньги или доверие к отчёту

## P1-1. Ошибка инициализации графа оставляет сессию в `running` навсегда — без события и без лога
**Где:** [loom/server/runner_service.py:638](loom/server/runner_service.py#L638) — `_load_context`/`_build_graph` стоят **до** `try:` (641); `_execute` (624-628) оборачивает только в `try/finally`.
Исключение уходит в `Future`, которую никто не читает. Триггер массовый: `loom serve` без ключа провайдера (`ChatOpenAI(...)` → `openai.OpenAIError`, не `ValueError`), недоступный `db_path`, исчезнувший из реестра пайплайн на resume. Статус остаётся `running`: SSE не закрывается, `POST /task` → 409, а `worker.run_once` считает её в лимите ([worker.py:89](loom/queue/worker.py#L89)) — после 2 таких сессий очередь стоит до рестарта. **Фикс (S):** поднять `try:` на 638, чтобы уже существующий `except` публиковал `error` и ставил `failed`.

## P1-2. Провайдер по умолчанию не установлен, а `/ready` при этом зелёный
**Где:** [loom/core/config.py:54](loom/core/config.py#L54) (`llm = "claude-sonnet-4-5"`) · [.env.example:7](.env.example#L7) · [Dockerfile:93](Dockerfile#L93), [112](Dockerfile#L112) (только `--extra llm-openai`) · [loom/llm/factory.py:190](loom/llm/factory.py#L190) · [loom/server/api.py:348](loom/server/api.py#L348).
`_llm_config_status` проверяет только переменную окружения, но не наличие `langchain_anthropic`. Сценарий из README (`cp .env.example .env` → вписать `ANTHROPIC_API_KEY` → `docker compose up`) даёт health/ready OK и `ImportError` на первой задаче. **Фикс (S):** добавить `--extra llm-anthropic` (или `--all-extras`) в Dockerfile и `SYNC_EXTRAS`; в `/ready`/`doctor` добавить `importlib.util.find_spec` рядом с проверкой env.

## P1-3. Провал прогона не оставляет провенанса, а модель видит его как успех
**Где:** [loom/server/runner_service.py:748](loom/server/runner_service.py#L748) — при `exit_code != 0` только `error` + `failed`, `_finalize_provenance` не вызывается вовсе (ни trace, ни RO-Crate, ни report.md, ни строки `verdicts`). Параллельно [loom/app/session_graph.py:492](loom/app/session_graph.py#L492): сообщение об отказе и `manual_review` заперты внутри `if healed and exit_code != 0`, а финальное наблюдение всегда `status="ok"` ([:559](loom/app/session_graph.py#L559)) — модель видит «run ok, exit_code: 1».
**Почему важно:** разбирать нужно именно провалы; сейчас после «healed, но всё равно failed» остаётся work dir, на который ничто не ссылается. Плюс агент гадает по противоречивому наблюдению и жжёт раунды.
**Фикс (S):** вызывать финализацию и на failure-ветке (ветка «нет ground_truth» уже доказывает, что артефакты пишутся без метрик); вынести failure-наблюдение из-под `if healed` и рендерить статус по факту.

## P1-4. Гейт `manual_review` не имеет ни одного корректного исхода
**Где:** [loom/app/session_graph.py:459](loom/app/session_graph.py#L459) (незапиненный референс), [:528](loom/app/session_graph.py#L528) (исчерпан healing), [loom/core/agent_graph.py:351](loom/core/agent_graph.py#L351), [loom/server/runner_service.py:748](loom/server/runner_service.py#L748).
`_manual_review_node` только чистит `hitl_pending`; судьбу решает `run_result.exit_code`:
1) незапиненный референс → `run_result` не выставлен → после approve `exit_code=0` → **`done`** и вердикт/отчёт для прогона, которого не было;
2) исчерпанный healing → `exit_code != 0` остаётся навсегда → после approve **`failed`** и `GET /report` → 404, то есть одобрение человеком ничего не меняет (ветки назад в `run_pipeline` нет).
**Фикс (M):** развести типы pending (`reference_unpinned` / `run_failed`), писать в state явное решение и уважать его в `_finish`; для unpinned — либо повторный запуск с выбранным референсом, либо честный `failed`.

## P1-5. HITL-гейт, снятый в другой вкладке или из CLI, навсегда блокирует композер
**Где:** [webapp/src/store/appStore.ts:556](webapp/src/store/appStore.ts#L556) — pending переживает любой не-`hitl_pending` кадр; гасится только своим успешным approve ([:704](webapp/src/store/appStore.ts#L704)); [webapp/src/App.tsx:470](webapp/src/App.tsx#L470) подменяет композер, пока гейт не null.
Утвердили в первой вкладке → во второй карточка висит до F5, отправить задачу нельзя, а Y уходит в 409 «no pending approval…» с английским текстом сервера. **Фикс (S):** гасить pending кадром `stage`/`agent_step` (на паузе гейта граф их не публикует) + `refreshDetail()` в catch у `answerPending`.

## P1-6. Отмена не кооперативна: отменённая сессия всё равно запускает Nextflow
**Где:** [loom/server/runner_service.py:296](loom/server/runner_service.py#L296) — `cancel_session` умеет только SIGTERM по уже зарегистрированному `run_id`, а регистрация происходит в `traced` непосредственно перед `runner_fn` ([:561](loom/server/runner_service.py#L561)), то есть после всех LLM-узлов. Флаг `_cancelled` читается только в `_finish`.
Cancel сразу после сабмита → API отвечает `cancelled`, слот освобождён, а граф через минуты доходит до `run_pipeline_node` и запускает многчасовой прогон, который уже нечем остановить. **Фикс (M):** проверять отмену между узлами и в `traced` сразу после регистрации.

## P1-7. SIGTERM не эскалируется, handle теряется — процесс становится неубиваемым
**Где:** [loom/runner/nextflow.py:409](loom/runner/nextflow.py#L409) — `cancel` посылает SIGTERM группе и **безусловно** `_ACTIVE_RUNS.pop(...)`; единственная эскалация SIGTERM→SIGKILL живёт в ветке `except subprocess.TimeoutExpired` внутри `wait()` ([:480](loom/runner/nextflow.py#L480)), а граф вызывает `wait(handle)` без таймаута. Игнорирующая SIGTERM JVM (D-state на NFS) остаётся жить, повторный cancel — no-op. **Фикс (S):** один хелпер `_terminate() = SIGTERM → wait(grace) → killpg(SIGKILL)` для `cancel` и timeout-ветки; handle держать в реестре до `poll() is not None`.

## P1-8. Тесты негерметичны: пишут 46 МБ в рабочее дерево и в боевую `./loom.db`
**Где:** [tests/conftest.py:44](tests/conftest.py#L44) — фикстура только удаляет переменные, но не подменяет пути; дефолты остаются `./loom_work`, `./loom.db`, `./runs` ([config.py:26](loom/core/config.py#L26), [:105](loom/core/config.py#L105), [:113](loom/core/config.py#L113)); `TestClient(create_app())` в [test_api.py:103](tests/test_api.py#L103) открывает БД в корне репозитория.
В дереве: 3363 записи в `loom_work/` (29 МБ), 2198 каталогов в `runs/runs/` (17 МБ), обновлённый `loom.db-shm`. Git чист только благодаря `.gitignore` — проблема в мусоре на каждый прогон и в возможности столкнуться с живым `loom serve` (`database is locked`). **Фикс (S):** одна autouse-фикстура: `LOOM_DB_PATH`, `LOOM_ARTIFACT_ROOT`, `LOOM_NEXTFLOW_WORK_DIR` → `tmp_path` (все три config уже читает).

## P1-9. Единственный слой, проверяющий отрисовку и доступность, не может упасть
**Где:** [.github/workflows/regression.yml:78](.github/workflows/regression.yml#L78) — джоб `webapp` делает sync-tokens/format/tsc/vitest/build, но не запускает ни `npm run test:visual` (`@axe-core/playwright`, `wcag2a/aa/22aa`), ни `npm run check:contrast`. Ни в pre-commit, ни в CI.
Следствие уже есть: поля поиска без видимого фокуса (см. P2-6) при зелёном CI. **Фикс (S):** добавить `check:contrast` (секунды, чистый node) и джоб с `npx playwright install --with-deps chromium`; при дороговизне — минимум `-g axe`.

## P1-10. `exec()` без предела захвата: один блок кладёт процесс и блокирует исполнение во всех сессиях
**Где:** [loom/core/execution.py:129](loom/core/execution.py#L129) — вывод копится в обычный `StringIO` без лимита, а `MAX_OUTPUT_CHARS=10 000` применяется уже после возврата ([:273](loom/core/execution.py#L273)). `run_with_timeout` поток не останавливает ([utils.py:160](loom/core/utils.py#L160)), и он продолжает держать `_EXEC_LOCK` до конца `exec`.
`while True: print("x")` → рост RSS до OOM и 30-секундные отказы у всех сессий после таймаута (глобальный стоп-мир, при том что остальные узлы графа работают). **Фикс (S):** `StringIO`-подкласс с кэпом (head+tail); **M:** процессный исполнитель с `terminate()`.

---

# P2 — чинить в ближайших итерациях

## Ядро агента и деньги
- **R-код наследует полный `os.environ`, хотя bash его чистит.** [utils.py:73](loom/core/utils.py#L73) (`subprocess.run(["Rscript", ...])` без `env`), [utils.py:142](loom/core/utils.py#L142) (`env=_sanitized_env()`). `#!R system("env")` печатает `ANTHROPIC_API_KEY`/`LOOM_API_TOKEN` в observation → в промпт провайдера и в отчёт. Фикс: один аргумент + тест по образцу bash-ового.
- **Один 429/5xx в селекторе убивает сессию.** [selector/classifier.py:185](loom/selector/classifier.py#L185): `llm.invoke` без `try` (до 6 вызовов). Ниже по графу деградация продумана, здесь — нет. Фикс: `try/except → abstention`, что естественно уводит в top-3 HITL.
- **`self_critic` единственный LLM-вызов без прунинга и без `try`.** [self_critic.py:62](loom/core/self_critic.py#L62): сырая `state["messages"]`; длинная сессия → context-length → `failed` уже после успешного пайплайна.
- **Нет `recursion_limit`.** `grep recursion_limit` по `loom/` пуст; ветка `think_match → generate` ([agent_graph.py:206](loom/core/agent_graph.py#L206)) не инкрементирует ни один счётчик. Ответ, обрезанный между ` think`-тегами, зацикливает платный вызов до лимита LangGraph.
- **Ошибка `exec` уничтожает stdout и не даёт traceback.** [execution.py:137](loom/core/execution.py#L137): `output = f"Error: {e!s}"` затирает захваченное. Плюс `_is_error` — префиксная эвристика: `Error rate: 0.01` даёт `exit_code=1`. Фикс: `f"{captured}\n{exc!r}\n{traceback.format_exc(limit=5)}"`.
- **`plots` копится и копируется на каждое исполнение, но никем не читается.** [execution.py:171](loom/core/execution.py#L171), [:263](loom/core/execution.py#L263) — `ExecutionResult.plots` не использует ни один узел. Квадратичные сравнения мегабайтных base64-строк ради мёртвых данных.

## Self-healing
- **`"no such file or directory"` в `MissingIndexStrategy.PATTERNS`** ([healing/strategies.py:258](loom/healing/strategies.py#L258)) — срабатывает на самый частый отказ (опечатка в пути) и делает полный перезапуск Nextflow; `apply` при этом лишь ставит не читаемый раннером маркер. Фикс: матчить фразу только рядом с индексным токеном и пропускать no-op «лечение».
- **`build_failure_context` читает лог целиком, чтобы оставить 4 КБ** ([strategies.py:102](loom/healing/strategies.py#L102)) и вызывается в цикле до 4-5 раз. Фикс: чтение хвоста через `seek`.

## Сервер и SSE
- **SSE теряет события между replay и подпиской.** [events.py:181](loom/server/events.py#L181): replay → затем `subscribe`. Пропущенный `hitl_pending`/`done` после реконнекта UI не увидит. Фикс: `subscribe()` до replay (дедуп по `seq` уже есть) — 3 строки.
- **SSE — синхронный генератор:** каждый `next()` держит поток anyio-пула почти всё время; 40 открытых стримов исчерпывают пул, и `/sessions`, `/approve` перестают отвечать. Плюс 2 sqlite-запроса на 0,5 с на клиента под глобальным локом стора. Фикс: async-генератор + `asyncio.Queue`.
- **Живой поток теряет `created_at`:** [webapp/src/lib/sse.ts:78](webapp/src/lib/sse.ts#L78) хардкодит `null`, сервер его не передаёт ([events.py:69](loom/server/events.py#L69)). Часы и длительности шагов появляются только после F5 — живой экран и replay расходятся.
- **`Last-Event-ID` без ограничения** → значение > 2^63−1 даёт `OverflowError` и 500 ([api.py:684](loom/server/api.py#L684)); query-параметр при этом ограничен.
- **`POST /batch` не транзакционен и не ограничен:** 2 коммита на элемент, без отката; `analysis_yamls` без `max_length`. Сбой на N-м элементе оставляет живые сессии, о которых клиент не знает.
- **`/docs`, `/redoc`, `/openapi.json` открыты без токена** ([api.py:456](loom/server/api.py#L456)) при заявленном «всё, кроме /health и /ready, за токеном»; `/ready` отдаёт имя отсутствующей переменной окружения — разведка для нашедшего порт.
- **Нет таймаута прогона и `shutdown` ждёт вечно:** `default_runner_fn` вызывает `wait(handle)` без `timeout_s`, `shutdown()` — `executor.shutdown(wait=True)` без отмены. Подвисший Nextflow занимает слот навсегда; `docker stop` не завершается, а дочерний процесс (`start_new_session=True`) переживает родителя.
- **Плейсхолдер-токен проходит fail-closed проверку:** `require_secure_bind` принимает любой непустой токен ([api.py:122](loom/server/api.py#L122)), а `.env.example` содержит `LOOM_API_TOKEN=change-me-to-a-long-random-string`. `cp .env.example .env && docker compose up` поднимает :8000 с опубликованными учётными данными. Фикс: отбраковка `change-me*` и длины < 24.

## Домен: валидация и провенанс
- **Две расходящиеся валидации параметров:** [registry/loader.py:257](loom/registry/loader.py#L257) отвергает *любой* недекларированный ключ (игнорируя `passthrough_params`), [runner/params.py:60](loom/runner/params.py#L60) его уважает — `loom run` падает на тех analysis.yaml, которые HTTP-путь принимает. Плюс `range` молча игнорируется для нечисловых типов.
- **Пространство ключей params-файла не валидируется:** `name`/`maps_to` — свободные строки, дубли схлопываются, `maps_to: outdir` перебивает явный outdir ([params.py:185](loom/runner/params.py#L185)); `nextflow.pipeline`/`revision` без паттерна попадают в argv. Фикс: `pattern` + `model_validator` на зарезервированные ключи.
- **`manifest_dir` мёртв:** [finalize.py:93](loom/provenance/finalize.py#L93) читает ключ, который никто не пишет, fallback — `Path.cwd()`. `expected_results` резолвятся относительно каталога запуска сервера: либо «файл не найден → вердикта нет», либо вердикт по чужому файлу из cwd.
- **«Ни одной вычислимой метрики» = `not_reproduced_unexplained`** ([verdict.py:366](loom/provenance/verdict.py#L366)): ключи `pipeline.thresholds` нигде не валидируются, опечатка навсегда пишет негативный вердикт. Нужно отдельное «not evaluated» либо падение загрузки реестра.
- **RO-Crate ссылается на несуществующие файлы:** `@id = data/<basename>` ([etl.py:89](loom/provenance/etl.py#L89)), файлы в крейт не копируются, одинаковые basename схлопываются, sidecar'ы `interventions.jsonld`/`verdict.jsonld` теряются, а `validate_crate` — опциональная зависимость, падение которой только WARNING.
- **MCP-клиент без единого таймаута** ([mcp/client.py:174](loom/mcp/client.py#L174)): `thread.join()` без таймаута, `ClientSession` без `read_timeout_seconds`, результат склеивается без лимита. Пока не подключён к графу — но чинить до подключения.
- **`wait()` обещает `TimeoutError`, а выпускает `subprocess.TimeoutExpired`** ([nextflow.py:486](loom/runner/nextflow.py#L486)); `reproduce()` ловит только `(RuntimeError, TimeoutError)` → трейсбек вместо `exit_code=1`.
- **`detect_run_state` смешивает live и finished:** `resume = state != "none"` ([session_graph.py:450](loom/app/session_graph.py#L450)) запускает второй Nextflow на живом чужом прогоне; докстринг функции сам называет это недопустимым. Нужны три ветки.
- **Кэш референсов:** квитанция пишется после `rename` ([references.py:257](loom/registry/references.py#L257)) — сбой между ними ведёт к удалению валидного дерева и повторному скачиванию гигабайтов; лимита на размер распаковки нет.

## SPA
- `reportLoading` навсегда включён при переключении сессии во время загрузки отчёта: [appStore.ts:661](webapp/src/store/appStore.ts#L661) сбрасывает флаг только если сессия всё ещё текущая, а `openSession` ([:465](webapp/src/store/appStore.ts#L465)) его не сбрасывает → вечный скелетон и disabled «Обновить». Фикс: одна строка.
- Композер очищает поле до подтверждения: [Composer.tsx:43](webapp/src/components/Composer.tsx#L43) — при 422/401/сети текст задачи (до нескольких КБ yaml) теряется безвозвратно.
- Нет видимого фокуса в полях поиска (WCAG 2.4.7 AA): глобальное `:focus-visible` ([app.css:72](webapp/src/styles/app.css#L72)) перебивается `.search input { outline: none }` ([app.css:212](webapp/src/styles/app.css#L212), специфичность 0,1,1) и `.palette-input input` ([shell.css:390](webapp/src/styles/shell.css#L390)). Это ровно `⌘K`, поиск анализов/истории/реестра.
- Каждый SSE-кадр пересобирает весь fold и весь транскрипт, массив `events` не ограничен (журнал режется на 5000, живой поток — нет): на длинном прогоне O(N) на кадр + ререндер всего шелла. Фикс: кэп событий в состоянии (2 строки) и/или инкрементальный fold.
- Легаси `web/` дублирует семантику графа и HITL: `web/ui/graph_model.py:55` vs `webapp/src/lib/events.ts:63` уже разошлись (`cached` отсутствует, `manual_review` без русского заголовка). Каждое изменение графа правится трижды.

## Инфраструктура и тесты
- **Dockerfile: root, без HEALTHCHECK, с dev-зависимостями и тестами в runtime-образе** ([Dockerfile:93](Dockerfile#L93), [112](Dockerfile#L112), нет `USER`). При этом claim «тесты запускаются внутри образа» ни один шаг CI не проверяет.
- **Compose: work dir Nextflow не на volume** — комментарий обещает `/data`, но `LOOM_NEXTFLOW_WORK_DIR` не задан → `/app/loom_work` в writable-слое; после рестарта `detect_run_state` даёт `"none"` и прогон начинается с нуля вместо `-resume`.
- **CI-гард «no biomni imports» молча проходит:** `grep ... loom/ tests/ cli/` ([regression.yml:131](.github/workflows/regression.yml#L131)), а `cli/` в git отсутствует (0 файлов) → grep exit 2 → ветка «OK». Ловит только импорт с нулевого столбца и только `biomni`, тогда как `FORBIDDEN` содержит 8 имён и применяется лишь к `pyproject.toml`.
- **Бюджет зависания:** `pytest timeout = 1800` на один тест ([pyproject.toml:119](pyproject.toml#L119)), ни одного `timeout-minutes` в workflow → класс багов, который уже ловили (SSE), стоит до 30 минут на тест.
- **Матрица CI не содержит Python 3.12**, который стоит в образе: `["3.11", "3.13"]` vs `FROM python:3.12-slim`.
- **`loom serve` и `loom worker` — команды, которые реально работают в проде, — не покрыты тестами** (ни одного `runner.invoke(["worker"])`, единственный `serve`-тест — отказ на 0.0.0.0).
- **Нестабильный SSE-тест:** `time.sleep(0.3)` в фейковом раннере ([tests/test_events.py:293](tests/test_events.py#L293)) — проверка, что `pipeline_progress` доходит до шины, гоняется с фоновым poller'ом.

---

# Что можно удалить (ponytail-audit)

Теги: `delete` — удалить, `yagni` — абстракция без второго пользователя, `shrink` — та же логика короче.

- `delete: LoomConfig.to_dict()` — 32 строки, используются только собственными тестами; и это потенциальная утечка `api_key` при первом же подключении к API. [loom/core/config.py:218](loom/core/config.py#L218). → −32 строки, −3 теста.
- `delete: ExecutionResult.plots + _capture_matplotlib_plots + monkey-patch show/savefig` — никто не читает `.plots`; ради мёртвых данных собираются мегабайты base64 и делаются линейные поиски. [loom/core/execution.py:147](loom/core/execution.py#L147), [:171](loom/core/execution.py#L171), [:263](loom/core/execution.py#L263). → −70 строк.
- `delete: мёртвые пропсы GraphView и «—»-факты NodeInspector` — `onFindInReport`, `compact`, `sessionKey` не передаются; кнопка «Найти в отчёте» недостижима. → −25 строк.
- `shrink: дубли CSS` — 24 селектора объявлены и в `app.css` (829), и в `shell.css` (1048); `shell.css` импортируется последним и перебивает, правка в первом файле молча не работает. Оставить по одному владельцу. → −~120 строк.
- `delete: --extra dev и COPY tests/benchmarks/ci` из runtime-образа (если тесты в образе не нужны — а CI этого не проверяет). → −5 строк Dockerfile, −50+ МБ образа.
- `delete: cli/` из гарда в workflow (путь не существует) — перенести проверку в `ci/check_forbidden_deps.py`, где уже есть список 8 имён.
- **Решение, не удаление:** легаси Gradio-клиент (`web/`, ~1800 строк + зависимость gradio/plotly) дублирует SPA и уже разошёлся с ней. Либо заморозить (не тянуть туда новые узлы/типы), либо вынести топологию графа в один JSON.

**net: −250…−300 строк, −1 крупная зависимость (gradio/plotly) при отказе от легаси-UI.**

---

# Что предлагаю делать по порядку

**Фаза 1 — «провенанс не врёт» (P0, ~1-2 дня):**
1. Reference data plane: один проверяющий резолвер для CLI и графа; fail-closed, если `reference.params` не попали в `inputs`; фактически использованный хеш — в провенанс.
2. Финализация провенанса на failure-ветке + явное «not evaluated» вместо негативного вердикта без метрик.

**Фаза 2 — «сессия всегда приходит к терминальному статусу» (~2-3 дня):**
3. `try` вокруг `_load_context`/`_build_graph`; `LOOM_RESUME_ON_START=0` для api; три ветки `detect_run_state`.
4. Кооперативная отмена между узлами + `_terminate()` с эскалацией SIGKILL; таймаут прогона и отмена в `shutdown`.
5. Корректные исходы `manual_review` (п. P1-4).

**Фаза 3 — «первый запуск из README работает» (~1 день):**
6. `--extra llm-anthropic` (или `--all-extras`) + проверка пакета в `/ready`/`doctor`; отбраковка плейсхолдер-токена; `LOOM_NEXTFLOW_WORK_DIR=/data/loom_work` в compose; hermetic-фикстура для тестов.

**Фаза 4 — «UI не расходится с реальностью» (~2 дня):**
7. Гашение HITL-гейта по потоку, `reportLoading`, сохранение текста в композере, `created_at` в SSE, кэп `events`.
8. Сфокусированное кольцо для поисковых полей; `check:contrast` + axe в CI.

**Фаза 5 — гигиена (~1 день):** `shrink`/`delete` из списка выше, `timeout-minutes`, 3.12 в матрице, валидация `thresholds`/`maps_to`, тесты на `serve`/`worker`.

---

# Проверка и границы аудита

**Проверено вручную по строкам (не только по отчётам ревьюеров):** `loom/core/execution.py`, `loom/core/utils.py`, `loom/core/config.py`, `loom/core/self_critic.py`, `loom/core/agent_graph.py:195-360`, `loom/app/references.py`, `loom/app/session_graph.py:430-570`, `loom/server/api.py:100-140, 340-380, 440-600`, `loom/server/store.py:1-340`, `loom/server/runner_service.py:615-795`, `loom/server/web_ui.py:60-290`, `loom/server/events.py`, `loom/runner/params.py:150-230, 320-350`, `loom/runner/nextflow.py` (Popen/argv/cancel), `loom/healing/strategies.py:90-130, 240-320`, `loom/selector/classifier.py:175-215`, `loom/queue/worker.py:80-170`, `loom/mcp/client.py` (P1-подтверждение таймаутов), `webapp/src/store/appStore.ts:455-500, 540-590, 640-665`, `webapp/src/components/Composer.tsx`, `webapp/src/styles/app.css`/`shell.css` (фокус), `tests/conftest.py`, `tests/test_events.py:293`, `.github/workflows/regression.yml`, `Dockerfile`, `docker-compose.yml`, `.env.example`, `references/registry.yaml`.

**Чем проверялось поведение:** `ruff`, `mypy`, `pytest` (792 passed), `tsc`, `vitest` (87 passed), `biome` — всё запущено на этом дереве.

**Не проверено:** живой прогон Nextflow и реальный запуск SPA/Playwright (аудит read-only, состояние репозитория не менялось); поведение конкретных релизов nf-core/rnaseq и ampliseq без обязательных параметров; семантика установленного `rocrate` на крейте с висящими `@id`; конкурентные записи `SqliteSaver` в один `thread_id`; `web/gradio_demo.py` целиком (1006 строк) и вопрос санитайзинга markdown в Gradio — отдельная потенциально более острая тема, чем дублирование графа.

---

# Что уже исправлено (2026-10-25)

Все фазы, кроме отмеченных ниже как «осталось», применены в этом дереве. Гейты после изменений: **800 passed, 4 skipped** (pytest), **91 passed** (vitest), `ruff`/`biome` чисто, `mypy` чисто, `tsc --noEmit` чисто, контраст токенов проходит, production build собирается.

## Фаза 1 — провенанс
- **Reference data plane подключён:** новый [`resolve_reference_inputs`](loom/app/references.py) находит и верифицирует файлы референса по `locator`/sha256; [`_build_graph`](loom/server/runner_service.py) подмешивает абсолютные пути в `analysis.inputs` (конфликт с пользовательским input — ошибка). [`build_params_file`](loom/runner/params.py) теперь fail-closed, если объявленные `reference.params` не доехали до параметров запуска.
- **Провал оставляет провенанс:** [`_finish`](loom/server/runner_service.py) вызывает финализацию и на failure-ветке; [`finalize_provenance`](loom/provenance/finalize.py) пишет trace/crate/report, ставит вердикт «not reproduced (explained)» с exit code; при полном отсутствии вычислимых метрик вердикт больше не подделывается.
- **Ключи `thresholds` валидируются** при загрузке pipeline.yaml против метрик его `analysis_type` ([`loader.py`](loom/registry/loader.py)).

## Фаза 2 — терминальный статус и отмена
- Ошибка `_load_context`/`_build_graph` больше не теряется в `Future`: `try` охватывает сборку графа, [`_fail_session`](loom/server/runner_service.py) ставит `failed` (или `cancelled`, если отмена пришла раньше) и публикует событие.
- **Двойной resume закрыт:** `create_app(resume_on_start=...)` + `LOOM_RESUME_ON_START`; compose выключает его для `api` (recovery принадлежит worker'у).
- **Три состояния work dir:** `live` теперь запрещает второй запуск, `finished` → `-resume`, `none` → чисто ([session_graph.py](loom/app/session_graph.py)).
- **Отмена кооперативна:** проверка перед запуском Nextflow и на входе в прогон; SIGTERM → watchdog daemon → SIGKILL; handle остаётся в реестре до выхода процесса; `shutdown` сначала отменяет живые прогоны ([nextflow.py](loom/runner/nextflow.py), [runner_service.py](loom/server/runner_service.py)).
- **Опциональный таймаут прогона:** `LOOM_RUN_TIMEOUT_SECONDS` (по умолчанию без лимита — реальные геномные прогоны идут часами). `wait()` больше не выпускает `subprocess.TimeoutExpired` вместо `TimeoutError`.

## Фаза 3 — первый запуск из README
- `--extra llm-anthropic` в Dockerfile и `SYNC_EXTRAS` CI; `/ready` проверяет importable-пакет провайдера и отдаёт `missing_package:*`.
- Плейсхолдер-токен из `.env.example` больше не проходит fail-closed проверку bind'а (`change-me*` / < 24 символов).
- `LOOM_NEXTFLOW_WORK_DIR=/data/loom_work` в обоих сервисах compose — рестарт находит маркеры и цепляется через `-resume`.
- **Тесты герметичны:** autouse-фикстура уводит `LOOM_NEXTFLOW_WORK_DIR`/`LOOM_ARTIFACT_ROOT` в `tmp_path`; `create_app()` без конфига больше не открывает `./loom.db`.

## Фаза 4 — SPA
- HITL-гейт гаснет, когда поток показывает прогресс после паузы ([`nextPendingSeed`](webapp/src/store/appStore.ts)) — одобрение в соседней вкладке/CLI больше не блокирует композер до F5.
- `reportLoading` сбрасывается при смене сессии; композер сохраняет текст при ошибке (`sendTask` → boolean).
- `created_at` теперь едет в SSE (`ts:` кадр) и в клиенте — живой экран совпадает с replay; живой журнал ограничен 5 000 событиями.
- Видимое кольцо фокуса у полей поиска (WCAG 2.4.7): `.search:focus-within`, `.palette-input:focus-within`.
- CI: `check:contrast` в job `webapp` + новый job `webapp-visual` с axe (`--ignore-snapshots`).

## Фаза 5 — гигиена (выполнено)
- R-код получает sanitized env, как bash; селектор переживает транзиентный сбой провайдера; self-critic ограничен прунингом и не валит сессию; ветка «ответ только с think» считается ошибкой парсинга; `recursion_limit=200`.
- `exec`: stdout-буфер с жёстким кэпом (OOM-guard), ошибка сохраняет напечатанное и добавляет traceback; признак `[stdout truncated]`.
- Self-healing: убрано голое `no such file or directory`, лог читается хвостом через `seek`; SSE подписывается до replay; `Last-Event-ID` ограничен; `/docs`/`/openapi.json` выключены при включённом токене.
- Параметры pipeline: паттерны для `name`/`maps_to`/`nextflow.pipeline`/`revision`, запрет дублей `maps_to` и зарезервированных `outdir`/`reference`.
- Batch: создание N сессий одной транзакцией, лимит 1 000 на запрос; MCP-клиент получил таймауты и лимит результата.
- Инфраструктура: pytest timeout 180 с, `timeout-minutes` у job'ов, матрица 3.11/3.12 (как в образе), Dockerfile без dev-extras и тестов, non-root `USER`, `HEALTHCHECK`; единый guard зависимостей и импортов; SSE-тест синхронизируется по событию, а не по `sleep`.

## Осталось (осознанно не трогал в этом проходе)
- Удаления из ponytail-раздела: `LoomConfig.to_dict` (+3 теста), захват matplotlib-плотов (`ExecutionResult.plots` покрыт тестами — это продуктовое решение), мёртвые пропсы `GraphView`, дубли 24 CSS-селекторов, `window.confirm` в BatchView, `aria-controls` у таблиста.
- `manifest_dir` для `expected_results` (нужен каталог манифеста в API сервиса), `@id`/копирование файлов в RO-Crate, квитанция кэша референсов, `PRAGMA user_version`-миграции.
- Дублирующий валидатор параметров в `loom/registry/loader.py` (CLI-путь всё ещё расходится с `params.validate_params` при `passthrough_params`).
- Тесты `loom serve`/`loom worker` целиком; решение по легаси Gradio-клиенту `web/`.
- Поведенческое изменение, о котором стоит помнить: живой Nextflow в work dir теперь **блокирует** повторный запуск (сессия падает с внятной ошибкой), а не стартует второй процесс. После рестарта это безопасно (pid мёртв → `finished`), но при «осиротевшем» живом прогоне оператору нужно дождаться/убрать процесс.
