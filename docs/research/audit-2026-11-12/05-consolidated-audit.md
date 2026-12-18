# Loom: консолидированный технический и архитектурный аудит

**Дата:** 2026-11-12 · **Коммит:** `aa0ab13` · **Дерево:** чистое (изменён только этот каталог отчётов)
**Метод:** консорциум из 4 независимых аудиторов + Lead, два круга с взаимной атакой находок.
Каждая находка ниже подтверждена либо воспроизведением (код/команда/живой сервер), либо двумя
независимыми аудиторами. Неподтверждённое помечено как гипотеза и в P-список не входит.

Отчёты по зонам: [00-lead-cross-cutting](00-lead-cross-cutting.md) ·
[01-core-runtime](01-core-runtime.md) · [02-state-server](02-state-server.md) ·
[03-webapp](03-webapp.md) · [04-claims-evidence](04-claims-evidence.md).

---

## Вердикт

**Технически проект в хорошем состоянии, архитектурно — зрелый, но с несколькими реальными
трещинами.** Полный гейт зелёный и честный: ruff/format/mypy проходят, **2992 passed, 9 skipped,
0 failed, покрытие 86.11%** при пороге 82%. Многие «трудные» инварианты действительно держатся, а
не только на словах: HMAC-цепочка аудита ловит подделку строки, песочница не отдаёт секреты через
окружение, path traversal закрыт, аутентификация покрывает 57 из 61 маршрута (4 открытых — по
замыслу), fail-closed bind работает, «нет успеха без exit 0 + outputs + pid» реально исполняется,
а CI запускает настоящий Nextflow на синтетической фикстуре.

**Но есть 5 дефектов P1, которые ломают работу или подрывают доверие к evidence:**

1. **Детектор «нет прогресса» считает вызовы инструментов, а не шаги модели** — один ход с 4
   неудачными параллельными вызовами (штатный режим, `MAX_PARALLEL_TOOL_CALLS = 4`) убивает сессию
   на первом же шаге. Рядом в коде записано противоположное намерение.
2. **Восстановление после жёсткого падения не работает, если процесс подняли быстро** (< 300 с):
   попытка resume одноразовая, lease мёртвого процесса ещё жив, sweeper'а нет → сессия навсегда
   висит в `running`, занимает слот параллелизма, а `/steer` принимается и теряется.
3. **`GET /ready` (без аутентификации) блокирует event loop** синхронным `nextflow -version`
   (до 60 с): замирают и HTTP, и SSE. SPA дёргает `/ready` при каждой загрузке страницы.
4. **Нет валидации `Host`, а loopback-ветка обходит проверки `Origin`/`Sec-Fetch-Site`** →
   DNS-rebinding даёт чужому сайту полный доступ к локальному API (чтение `/export/all`,
   `/settings/llm`, создание сессий), в том числе при заданном пароле.
5. **Заявленная фича не существует:** `GET /pipelines/{name}/estimate` нет на сервере, SPA зовёт
   его, молча ловит 404 и всегда рисует «Нет истории — первый запуск».

**Заявленный функционал работает не весь.** Кроме `estimate`, ложны/устарели ещё четыре
пользовательских заявления: «no auto-cancel / off by default» (таймаут 30 мин включён по умолчанию
и автоматически отклоняет HITL-гейты), «self-healing: missing index and version-mismatch strategies»
(есть только OOM), «R execution is not implemented» (R реализован и gated), «core = production
readiness» (промоушен в core не проверяет ни одного условия готовности). Плюс `make test/eval/lint`
падают в документированном окружении.

---

## P1 — мешает работе, теряет работу или ломает гарантию

### P1-1. NO_PROGRESS считает вызовы, а не шаги → сессия умирает после одного неудачного батча

- **Где:** `loom/agent/loop.py:440` (`idle = 0 if fresh else idle + 1` внутри цикла по вызовам),
  `loop.py:730` (`guard.observe_idle(idle)` — раз на шаг), `guardrails.py:142-170`
  (`halt_at = max(3, no_progress_window + 1) = 4`), `loop.py:594-596` — комментарий
  «the ladder counts steps, not calls».
- **Доказательство (независимо воспроизведено двумя аудиторами):**
  ```
  один ход, 4 упавших параллельных read_file -> stop=no_progress, steps=1,
                                                reason="4 steps in a row produced no new artifacts"
  2 упавших вызова в одном ходе          -> no_progress после 2 шагов
  3 упавших вызова в одном ходе          -> no_progress ("6 steps") после 2 шагов
  ```
- **Проводка в прод:** `auto` → профиль `smart` → `DEFAULT_GUARDRAILS`; `no_progress_window`
  нигде в `loom/server` не переопределяется; лимита на число `tool_calls` в одном ходе нет
  (`model.py:351` берёт все). То есть 4 — это и есть документированный размер гибридного батча.
- **Видимый эффект (хуже, чем «сессия остановилась»):** если финального ответа ещё нет —
  `RuntimeError("agent stopped: 4 steps in a row...")` → статус `failed` и сырой английский текст
  в русском UI; если финальный ответ успел появиться — `done` публикуется **без поля `stop`**,
  и остановка не видна ни в UI, ни в журнале. Recovery-nudge до пользователя не доходит.
- **Контракт пошаговый, а не пошаговый-по-вызовам:** `docs/agent-auto.md:243-249` обещает
  «3 шага» + nudge; комментарий `loop.py:594-596` относится к action-ладдеру, а не к `idle`.
  Тест пошаговость не фиксирует: `test_agent_guardrails.py:71-82` кормит `observe_idle(1,2,3)`
  напрямую, `test_agent_loop.py:670` — один вызов на шаг.
- **Тестовый пробел:** все тесты no-progress используют одиночные решения; батч не покрыт.
- **История:** `idle` и ладдер появились одним коммитом (`e084975`) — это не регрессия, но
  контракт с самого начала не выполнялся.

### P1-2. Восстановление после падения одноразовое: сессия висит в `running` навсегда

- **Где:** `loom/execution/recovery.py:76` (`EXECUTION_LEASE_TTL_S = 300`),
  `store.py:1903-1936` (`claim_execution` отдаёт lease только после истечения TTL или тому же
  owner+boot), `server/orchestration.py:1114-1117` (`lease_held` → просто `return`),
  `api.py:992-993` и `queue/worker.py:163-193,247` (`resume_running_sessions` — **однократно
  при старте**).
- **Что происходит:** процесс убит `kill -9` → рестарт через 10 с → новая boot-identity не может
  забрать живой lease → `resume` возвращается, статус остаётся `running`. Периодического
  sweeper'а нет (`recover_session` — не он, он сам падает на том же claim). Дальше: слот
  `max_concurrent_runs` занят (при дефолте 2 один краш режет ёмкость вдвое), `delete_session`
  блокируется живым lease, `POST /sessions/{id}/resume` → 409, а `POST /sessions/{id}/steer`
  **принимается** (`STEERABLE_STATUSES` включает `running`) и висит в очереди вечно.
- **Расклинить может** только новый рестарт (уже после TTL) или новый submit.
- **Тест маскирует баг:** `tests/test_runner_service.py:874-875` вручную освобождает lease
  («its lease died with it»), поэтому сценарий «рестарт внутри TTL» никогда не проверяется.
- **Воспроизведено на реальном store:** `claim A = True` → `claim B` (рестарт в пределах TTL)
  `= False`, статус остаётся `running` → после истечения `claim C = True`.
- **Против заявления:** docstring lifespan и README обещают «sessions that were running when the
  server died resume from their checkpoints»; в бэклоге это записано как закрытое
  («adopt прогонов мёртвого boot»). Для OOM-killer/`kill -9` — не работает.

### P1-3. `GET /ready` без auth блокирует event loop: замирает весь API и все SSE

- **Где:** `loom/server/api.py:1302-1327` — `async def ready()` вызывает синхронный
  `check_nextflow()` (`runner/nextflow.py:405-426`: `subprocess.run([binary,'-version'], timeout=60)`),
  без `run_in_threadpool` и без кэша.
- **Замер (живой сервер, подставной `nextflow` со сном 3-5 с; два независимых измерения):**
  ```
  /health в покое                          0.013 s
  /health во время одного /ready           2.7-5.0 s     <- loop заблокирован
  3 конкурентных /ready                    9.07 s каждый, /health 8.56 s
  TTFB /events/global во время /ready      4.53 s         <- SSE тоже стоит
  ```
- **Усилитель:** SPA вызывает `/ready` при **каждой** загрузке страницы
  (`webapp/src/store/appStore.ts:1454-1474` из `loadShell`) → каждое открытие UI = спавн JVM +
  стоп-кадр сервера.
- **Смягчает:** compose-healthcheck смотрит `/health`, а не `/ready`, поэтому контейнер не флапает;
  но `/health` тоже `async` и встаёт вместе со всеми.

### P1-4. Нет валидации `Host` + loopback обходит `Origin`/`Sec-Fetch-Site` → DNS-rebinding даёт полный доступ

- **Где:** `api.py:1159` (`if request_is_loopback(request): return` — **до** проверок cookie/Origin),
  `api.py:1163-1180` (проверки есть, но недостижимы на loopback), `auth.py:429-432`
  (`request_is_loopback` = IP клиента), отсутствие `TrustedHostMiddleware`/CORS.
- **Доказательство (живой сервер, дефолтный loopback-режим):**
  ```
  POST /system/drain   с Origin: http://evil.example   -> 200 {"draining":true}
  POST /system/drain   с Sec-Fetch-Site: cross-site     -> 200
  GET  /sessions        с Host: evil.example            -> 200 (данные)
  GET  /audit/verify    с Host: evil.example            -> 200
  GET  /export/all      с Host: evil.example            -> 200 (полный дамп всех сессий)
  ```
- **Две разные проблемы, две разные severity:**
  - **P2 — голый cross-site POST:** 20 POST-ручек без JSON-тела достижимы simple-request'ом без
    preflight (`/system/drain`, `/sessions/{id}/{pause,resume,rewind}`, `/goal/*`,
    `/pipelines/{name}/{approve,promote}`, `/corpus/promote/{id}/approve`, `/uploads*`,
    `/batch/{id}/cancel`, `/auth/logout`). Прочитать ответ нельзя (CORS-мидлвари нет), ущерб —
    maintenance-DoS и вслепую выполненные мутации; идентификаторы — uuid, не угадать.
  - **P1 — DNS-rebinding:** allowlist'а `Host` нет вообще, поэтому после ребиндинга origin
    совпадает и JS **читает** `/sessions`, `/journal`, `/report`, `/data/browse`,
    `/settings/llm`, `/export/all` и создаёт сессии (запуск LLM-кода на хосте). Работает и при
    заданном пароле: loopback-ветка возвращает управление до всякой аутентификации.
- **Минимальная защита:** allowlist `Host` (`localhost`, `127.0.0.1`, `[::1]`, + явный список);
  проверять `Origin`/`Sec-Fetch-Site` для unsafe-методов **до** loopback-return; не считать
  loopback-IP аутентификацией, когда пароль задан.

### P1-5. Заявленная «projection of historical runtime ranges per pipeline» не существует

- **Где:** `webapp/src/api/client.ts:279-280` зовёт `/pipelines/{name}/estimate`;
  `PipelinesView.tsx:167-188` ловит ошибку в `.catch(() => setEstimate(null))`;
  серверных `/pipelines/*` ровно пять (`api.py:1380,1389,1415,1462,1488`) — `estimate` среди них
  нет; в сгенерированном `docs/api-index.md` (98 маршрутов) его тоже нет;
  `store.estimate_for_pipeline()` (`store.py:1455`) не вызывается ниоткуда.
- **Доказательство:** `GET /pipelines/qc-fastq/estimate` → `404 {"detail":"not found"}` (проверено
  и через TestClient, и curl'ом на живом сервере).
- **Влияние:** UI всегда пишет «Нет истории — первый запуск, оценка недоступна» и никогда не
  показывает ресурсы манифеста — даже когда история прогонов есть. Фича мертва целиком: серверной
  модели `PipelineEstimate` в `loom/` нет вообще, `PipelineSummary` не содержит `resources`
  (`webapp/src/types.ts:315-329`), а клиент из коммита `88ea49f` никогда не имел серверной части.
  Ни unit-, ни visual-тесты этого не ловят (сцена не кликает строку пайплайна).
- **Severity:** формально ущерб UI-only (не данные, не безопасность), поэтому допустимо спорить
  между P1 и P2; оставлено P1 как «заявленная фича не существует» — ровно тот вопрос, который
  задавал заказчик аудита.

---

## P2 — заметные дефекты и слабости (сгруппированы)

### Целостность evidence и вердиктов

| # | Находка | Где / доказательство |
|---|---|---|
| P2-1 | **Output-контракт скриптового шага самосертифицируется:** `runner.log`/`trace.txt` (файлы самого раннера) принимаются как «обязательный output»; шаг `succeeded` без единого научного артефакта, и это уходит в crate | `execution/models.py:205-269`, `compiler.py:128-138`, `executor.py:816`, `runner/nextflow.py:177,219`; воспроизведено: `ok=True artifacts=('runner.log',)` при отсутствующем `results/`. Гейт `require_plan_approval` по умолчанию выключен (`config.py:195`) |
| P2-2 | **Conda-окружение шага протекает в параллельный шаг с `env=None`:** `_launched_environment` берёт лок только для env-ветки, `Popen` наследует `os.environ` | `execution/nextflow_runner.py:466-493`, `runner/nextflow.py:222-231`; воспроизведено двумя потоками (шаг B стартовал с PATH шага A); `max_parallel=2` по умолчанию |
| P2-3 | **Два QC-пайплайна меряют одно и то же с разными порогами:** `q30_fraction_min` = 0.8 (`qc-fastq`, core) vs 0.85 (`fastq-qc-local`, optional) — вердикт зависит от выбора пайплайна, а не от данных | `pipelines/qc-fastq/pipeline.yaml`, `pipelines/fastq-qc-local/pipeline.yaml` |
| P2-4 | **`refused` (терминальный) перезаписывается отменой в `cancelled`:** три константы «терминальных статусов» расходятся; статус в RO-Crate (`export.py:491`) и счётчик батча врут, follow-up блокируется | `store.py:686`, `orchestration.py:864`, `batch.py:38` vs `recovery.py:87`, `gc.py:53` |

### Гарантии, которые на самом деле соглашения

| # | Находка | Где / доказательство |
|---|---|---|
| P2-5 | **AST-гарды проверяют имена, не поведение:** прямой `subprocess.run(["nextflow", ...])` и алиасированный `d.run(spec, args)` проходят все гейты молча; «единственная точка запуска Nextflow» — конвенция | `tests/test_single_execution_path.py:185-251`, `tests/test_agent_tool_contract.py:257-278`; проверено на probe-tree |
| P2-6 | **`core` = production-readiness не защищено:** два POST (`/pipelines/requests` → `approve` → `promote`) поднимают пустой черновик в `tier=core, selector_visible` без owner/порогов/проверенных outputs | `registry/on_demand.py:262-280` (проверяет только `status == "approved"`), `api.py:1487-1511`; воспроизведено |
| P2-7 | **`grep` падает `ValueError` на любом совпадении внутри объявленного read-root** — сломана ровно та ручка, которой ищут ген в датасете; пользователь видит TOOL_ERROR | `agent/tools/files.py:327` + `_relative` (`:105-106`) вне `try`; read roots в бою = `data_dir`, `LOOM_DATA_ROOTS`, work_dir, envs (`agent_driver.py:371-381,436`) |
| P2-8 | **`make test` / `make eval` / `make lint` не работают** в документированном окружении (глобальный `python3` без pytest/ruff), хотя AGENTS.md требует `uv run --frozen` | `Makefile:37-45`; проверено: `python3 -m pytest --version` → «No module named pytest» |

### Сервер, эксплуатация, производительность

| # | Находка | Где / доказательство |
|---|---|---|
| P2-9 | **SSE — синхронный генератор:** каждый подписчик занимает поток anyio (~15 с за кадр); `/batch/{id}/cancel` и `/runs/{id}/cancel` блокируют loop до 10 с на прогон (`CANCEL_GRACE_S`) | `api.py:2012-2110`, `api.py:2165,2341` |
| P2-10 | **Очередь SSE-подписчика на сессию не ограничена** (глобальная — `maxsize=256`) | `events.py` |
| P2-11 | **`/audit/verify` на свежей установке отвечает `ok:false` «журнал не проверяем»** — выглядит как тревога, а это отсутствие ключа | `store/audit.py:131-153`, `api.py` audit route |
| P2-12 | **`loom_sessions_total` экспортируется как Prometheus counter, хотя это gauge** | `server/metrics.py` |
| P2-13 | **Инверсия слоёв и циклы пакетов:** `loom.queue` импортирует `loom.server.runner_service`; `registry→explore→provenance→registry`, `agent→provenance→agent`, `server→queue→server` — работают только за счёт ленивых импортов | AST-обход всех `loom/*.py` |

### Фронтенд

| # | Находка | Где / доказательство |
|---|---|---|
| P2-14 | **CI-гейт по axe не гейтит:** `--ignore-snapshots` отключает и `toMatchSnapshot`, а axe в `ui.spec.ts:131` сравнивается снапшотом → в CI без проверки остаются 4 экрана (`login`, `explore-corpus`, `explore-report`, `settings`) и тёмная тема всех 14 сцен. Базлайны честные (0 байт = «нет нарушений») и падают на нарушении, но только без флага | `node_modules/playwright/lib/matchers/expect.js:12533` (`if (ignoreSnapshots) return {pass: !this.isNot}`); `regression.yml:154`; 10 живых axe-проверок остаются (`light.spec.ts`, `interactions.spec.ts:153,710`) |
| P2-15 | **`npm run dev` не проксирует 7 префиксов API** (`/skills`, `/inbox`, `/data`, `/uploads`, `/pilot`, `/export`, `/events`) — в dev-режиме мертвы скиллы, инбокс, загрузки, выбор данных, «скачать всё», глобальный SSE | `webapp/vite.config.ts:16-30` |
| P2-16 | **Контракт «каждый вызов API застаблен» покрывает только `/sessions`:** `API_PATH` без `/uploads|/data|/pilot|/events`, ~35 строк стабов uploads — мёртвый код; тест про data-roots проходит только из-за незастабленного `/pilot` | `tests/visual/support/api.ts:205`, `App.tsx:689` |
| P2-17 | **`replay_gap` не обрабатывается клиентом** (в журнал попадает сырое имя события), `epoch` игнорируется; `DataPicker` объявляет `aria-modal` без focus-trap/возврата фокуса; `streamSession.onClose` может сработать дважды; глобальный Y/N одним нажатием утверждает необратимый гейт | `events.py:474`, `api.py:2059`, `DataPicker.tsx:40`, `sse.ts:207-214` |
| P2-18 | **Линтера нет вообще:** `linter.enabled: false` в обоих `biome.json`, ESLint не установлен → `eslint-disable` в коде инертен | `biome.json`, `webapp/biome.json` |

### Документация против кода (заявлено ≠ сделано)

| # | Заявление | Реальность |
|---|---|---|
| P2-19 | **Неоговорённое истечение HITL-гейтов:** `effect_approval` и `agent_question` попадают в «Ждут меня», но по умолчанию через **30 минут автоматически отклоняются** (`config.py:259`, `orchestration.py:77,384-430`, `worker.py:254`, `docs/agent-auto.md:435`). README об этом молчит в разделе HITL и создаёт впечатление, что ждать можно сколько угодно. **Уточнение после атаки:** фразы README:1116 («no auto-cancel») относятся к graph-гейтам (они действительно не истекают), а README:1528 — к wall-clock лимиту прогона (его правда нет по умолчанию), так что это не прямая ложь, а вводящее в заблуждение умолчание. Данные не теряются → P2 |
| P2-20 | README:171 «Self-healing v0: memory doubling up to 64 GB, **missing index and version-mismatch strategies**» | `DEFAULT_STRATEGIES = (OOMStrategy(),)` — единственная стратегия (`healing/strategies.py:311-315`); классов MissingIndex/VersionMismatch нет |
| P2-21 | README:1167,1538 «R execution is not implemented» | R реализован: `core/utils.py:132-167` (`Rscript`), диспетчер `#!R` (`core/execution.py:399-408`), тесты; по умолчанию gated, как и bash |
| P2-22 | `pyproject.toml` classifier «Python 3.13», `requires-python >=3.11` | CI-матрица только `3.11`/`3.12`; локальный venv — 3.13.15, и полный гейт на нём зелёный (единственное покрытие 3.13) |
| P2-23 | README подаёт `docs/pilot.md` как «pilot contract» | Документ требует артефакты `decision.json / verification.json / data-profile.json / reference.json / attestation.json / claims.json` — ни одного в коде; ссылается на несуществующие `loom/provenance/verify/{digest,structural,rules}.py` и `loom/pilot/`; пакет `loom/provenance/verify/` не импортируется ни одним продовым модулем |
| P2-24 | AGENTS.md:25 «локальные проверки совпадают с CI», список джоб | В CI есть шестая джоба `eval-agent` (`regression.yml:215-235`), локальный чек-лист не запускает ни `pytest evals`, ни `uv lock --check`, ни `npm run sync-tokens:check` |
| P2-25 | README:1009 «Except for GET /health и GET /ready, a credential is required» | Открыты также `/`, `/{path:path}` и `/auth/*` (10 открытых маршрутов в `docs/api-index.md`) — необходимо, но формулировка неточна |

---

## Что работает и проверено (чтобы аудит не выглядел односторонним)

- **Гейт честный:** 2992 passed / 9 skipped / 0 failed; покрытие **86.11%** при пороге 82%;
  ruff+format+mypy чистые; `uv lock --check` OK; 9 скипов все законные (нет Rscript, внешняя
  песочница блокирует sandbox-exec и т.п.).
- **Аутентификация покрывает API:** 61 APIRoute, без `verify_token` только `/`, `/{path:path}`,
  `/health`, `/ready` — ни одной забытой ручки.
- **Fail-closed bind:** `--host 0.0.0.0` без токена/пароля отказывает.
- **Path traversal закрыт:** пробы `--path-as-is` (`/../loom/server/auth.py`, `..%2f..%2fetc%2fpasswd`,
  `/%2e%2e/...`, `/.env`, `/auth.json`) → 404/SPA-шелл, ни один файл не отдан; session-id
  `..%2F..`, `..%00` на пяти файловых ручках → 404.
- **HMAC-цепочка аудита ловит подделку:** `UPDATE audit SET detail='forged' WHERE id=2` →
  `ok=False, broken_at=2, "row 2 does not match its HMAC"`; ключ 0600; удаление новейших строк
  недетектируемо — это честно задокументировано.
- **Песочница не отдаёт секреты:** дочерний env — явный allowlist (`PATH`, `HOME`, `TMPDIR`,
  `MPLCONFIGDIR`, `MPLBACKEND`, …); rlimits; `Path.resolve()` до проверки пути; symlink-escape
  заблокирован (проверено пробой `ws/link -> /outside`).
- **Immutable-план и ledger:** `plan_id`/`plan_hash` пересчитываются при загрузке; терминальные
  состояния финальны; «нет успеха без exit 0 + VERIFIED outputs + pid»; свежий work-dir на попытку;
  один side effect на ключ.
- **Параллельные tool-calls и история диалога:** каждый объявленный вызов получает ответ на всех
  путях выхода; исключение инструмента → `TOOL_ERROR`, неизвестный инструмент не завершает сессию.
- **CI запускает настоящий Nextflow** (job `docker`, `regression.yml:266-275`:
  `loom reproduce examples/synthetic-rnaseq/paper.yaml --profile local` на реальном Nextflow в
  контейнере) — заявление «deterministic synthetic fixture used for real end-to-end tests» верно.
- **README про «curated five-pipeline core» точен:** core-тир ровно 5 (ampliseq-16s-soil, fetchngs,
  qc-fastq, rnaseq-de-rice, sarek), всего 13, из них draft: bacass, funcscan, mlst.
- **`loom doctor` честен:** 3 блокера на этой машине (nextflow, docker, PLACEHOLDER-чексуммы
  референсов) — ровно те ограничения, что записаны в README.
- **Миграции/хранилище:** синтетическая старая БД → v7 с сохранением данных, идемпотентно; WAL,
  savepoint-семантика, `next_session_seq`, атомарность lease — в порядке; SQL-инъекций нет.
- **Фронтенд-гейты (кроме axe):** typecheck 0, vitest 407 тестов, format:check (падает на грязном
  файле — проверено), check:contrast 0, build 0, sync-tokens in sync, playwright 67 passed;
  14 скриншотов совпадают пиксель-в-пиксель.

---

## Как менялись выводы под взаимной атакой (журнал расхождений)

Аудит был двухкруговым: каждый аудитор сначала защищал свои находки, затем атаковал чужие
(и свои) — с требованием «опровергни или понизь severity». Итог:

| Находка | Кто заявил | Что показала атака | Итог |
|---|---|---|---|
| NO_PROGRESS считает вызовы | core-runtime | два независимых воспроизведения (state-server, claims-evidence), контракт `agent-auto.md:243-249` пошаговый, лимита батча нет | **P1 подтверждён** |
| Recovery внутри lease TTL | state-server | sweeper'а нет нигде, попытка однократная; воспроизведено на реальном store; тест маскирует баг | **P1 подтверждён, хуже заявленного** |
| `refused` → `cancelled` | state-server | per-session cancel нет, второго `done` нет, ущерб — ярлык и crate | **P2 → P3** |
| «`/ready` флапает деплой» | state-server | healthcheck смотрит `/health`, флапа нет | **часть REFUTED**, блокировка loop — **P1** |
| Cross-site POST + Host | Lead | без CORS ответ не читается → DoS; но rebinding читает всё | **разделено: P2 (CSRF) / P1 (rebinding)** |
| «axe-гейт фикция, 14 из 22 не проверяются» | webapp | компенсации нет, но `light.spec.ts` покрывает 8 сцен, `interactions` — ещё 2 живых гейта | **P1 → P2**, формулировка сужена |
| «E2E на фикстуре — фейк» | Lead (гипотеза) | CI job `docker` гоняет реальный Nextflow | **REFUTED** |
| «Инверсия SSE обрезает текст» | Lead (гипотеза) | клиент гасит запоздавшие дельты, полный текст приходит durable-событием | **REFUTED**, осталось узкое окно P2 |
| «README врёт про auto-cancel» | claims-evidence | README:1528 про wall-clock прогона, README:1116 про graph-гейты — оба верны; осталось неоговорённое 30-мин истечение двух типов гейтов | **P1 → P2** |
| «`estimate` мёртв» | claims-evidence | альтернативного источника ресурсов нет, серверной модели нет вовсе | **P1 подтверждён (UI-only)** |
| «Conda-env течёт», «grep read-root», «runner.log как output» | core-runtime | подтверждены независимо, достижимость в бою доказана | **P2 ×3 подтверждены** |

Ни одна находка не была принята «на веру»: у каждой в зональных отчётах есть file:line,
команда или воспроизведение, а спорные формулировки понижены честно.

## Приоритетный порядок исправлений

1. **P1-1** (считать `idle` по шагам: инкремент вне per-call цикла + тест на батч) — самый дешёвый
   и самый болезненный по влиянию.
2. **P1-3** (`/ready` → `run_in_threadpool` + TTL-кэш) — 5 строк, снимает глобальные фризы.
3. **P1-4** (Host-allowlist + Origin-проверка до loopback-return) — ~15 строк, закрывает rebinding.
4. **P1-2** (периодический sweeper протухших lease'ов в воркере/сервере — раз в TTL подхватывать
   `running` без живого owner) — восстанавливает обещанный crash-recovery.
5. **P1-5** (реализовать `GET /pipelines/{name}/estimate` поверх существующего
   `store.estimate_for_pipeline` или убрать вызов и заявление).
6. P2 по списку: output-denylist служебных файлов, `refused` в терминальных статусах, `grep`
   read-root, единый источник QC-порогов, денайлист Host, документация (auto-cancel, self-healing,
   R, pilot.md, AGENTS.md), `make` на `uv run`, `--ignore-snapshots` → отдельный axe-гейт.
---

## Статус исправлений (2026-11-12, после аудита)

Работа велась консорциумом из четырёх исполнителей с непересекающимися зонами файлов; каждый фикс
сопровождён регрессионным тестом, который падал на старом коде (TDD), и общий гейт перезапущен
целиком.

| Находка | Статус | Чем закрыта |
|---|---|---|
| **P1-1** NO_PROGRESS считает вызовы | **исправлено** | `idle` теперь инкрементится один раз за ход (`loom/agent/loop.py`); 4 новых теста: батч из 4 неудачных вызовов больше не убивает сессию, 4 пустых шага дают halt, 3 — nudge, смешанный батч не инкрементит |
| **P1-2** recovery одноразовый | **исправлено** | `SessionStore.sessions_with_lapsed_lease()` + `sweep_stalled_sessions()`; тик в `worker_loop` (`RECOVERY_SWEEP_INTERVAL_S=30`) и в lifespan API (для `--no-worker`). Живой чужой lease не трогается. 11 новых тестов, включая end-to-end sweep |
| **P1-3** `/ready` блокирует loop | **исправлено** | `await run_in_threadpool(_nextflow_version_cached, …)` + TTL-кэш 30 с; тест меряет, что `/health` не ждёт позади `/ready` |
| **P1-4** нет Host-валидации, loopback обходит Origin | **исправлено (со второго прохода)** | `_enforce_loopback_origin` вызывается **первой строкой** `verify_token`, до ветки «нет креденшела»: в первом заходе проверка стояла после раннего `return` и в дефолтном `loom serve` (без пароля/токена) не срабатывала — это поймал независимый ревьюер (см. `06-review-of-fixes.md`). Allowlist Host для loopback-пира (+ `LOOM_ALLOWED_HOSTS`), `Origin`/`Sec-Fetch-Site` до loopback-return, `localhost.`, `same-site` и доверенные имена в Origin. 6 тестов, включая конфигурацию **без креденшела** |
| **P1-5** `/pipelines/{name}/estimate` не существует | **исправлено** | новый маршрут + `PipelineEstimateResponse` поверх `store.estimate_for_pipeline` (история) и `spec.resources`; 2 теста |
| P2-1 `runner.log` как output | **исправлено** | `RESERVED_OUTPUT`: служебные файлы раннера отсекаются в `verify_outputs` (только корень work-dir) |
| P2-2 утечка conda-env | **исправлено** | лок берётся и для `env=None` |
| P2-3 пороги QC расходятся | **исправлено** | `q30_fraction_min` сведён к 0.8; новый гард-тест «один ключ метрики — одно значение на тип анализа» |
| P2-4 `refused` → `cancelled` | **исправлено** | единый `TERMINAL_STATUSES` в `loom/store` для cancel/recovery/batch |
| P2-5 AST-гарды по именам | **исправлено** | `process_launch_violations`: `subprocess.run(["nextflow", …])`, алиасы и `os.system` ловятся; probe-тесты на 4 формы |
| P2-6 `core` без readiness-гейта | **исправлено** | `promotion_readiness()` (пороги + плейсхолдеры outputs), 409 без `acknowledge_unverified`, подтверждение пишется отдельной audit-строкой |
| P2-7 `grep` на read-root | **исправлено** | `_display()` отдаёт абсолютный путь вместо `ValueError`; мёртвый дубль кода удалён |
| P2-8 `make test/eval/lint` | **исправлено** | цели переведены на `uv run --frozen` |
| P2-9 SSE — sync-генератор (поток anyio на подписчика) | **отложено осознанно** | требует перевода шины событий на async (сейчас sqlite + `queue.Queue` синхронные). Ограничение задокументировано; очередь подписчика теперь ограничена, так что заклинивший клиент не растит память. Кандидат в отдельную работу |
| P2-10 очередь SSE без `maxsize` | **исправлено** | `_SESSION_QUEUE_SIZE`, drop-oldest, публикатор не блокируется (durable-кадры переигрываются из стора); тест |
| P2-11 `/audit/verify` на свежей установке | **исправлено (со второго прохода)** | поле `empty` + честная причина; `ok` остаётся `false` для пустого журнала. Ревьюер нашёл, что **файловый** журнал с существующим ключом и нулём строк отдавал `ok=true` — вычищенный журнал выглядел чистым; теперь это `ok=false` («строки удалены; удаляйте ключ только для действительно свежей установки»), а пустой **in-memory** журнал по-прежнему `ok=true` (там ключ эфемерный с создания) |
| P2-12 `sessions_total` как counter | **исправлено** | `# TYPE … gauge` |
| P2-13 инверсия `queue → server` | **исправлено частично** | `loom.queue` больше не импортирует сервер в рантайме (только `TYPE_CHECKING`), `DIALOG_HEADROOM` переехал в `loom.core.config`: проверено — импорт очереди не тянет `loom.server`. Вынос Protocol и разрыв цикла `registry↔explore↔provenance` — отдельная работа |
| P2-14 axe-гейт не гейтит | **исправлено** | `ui.spec.ts` сравнивает violations инлайн (`toEqual("")`), 15 снапшотов удалены; гейт доказан падением на инжекте #777/#888 и откатом |
| P2-15 `npm run dev` не проксирует 7 префиксов | **исправлено** | прокси + `/skills /inbox /data /uploads /pilot /export /events` |
| P2-16 контракт стабов | **исправлено** | `API_PATH` расширен, добавлены `/pilot`, `/data/*`, `/events/global`; мёртвые стабы uploads ожили |
| P2-17 replay_gap / epoch / focus-trap / onClose / Y-N | **исправлено** | каждое с тестом; Y/N для необратимых гейтов требует второго нажатия |
| P2-18 линтера нет | **исправлено** | Biome linter `recommended` включён (0 errors), `npm run lint` + шаг в CI |
| P2-19…P2-25 документация | **исправлено** | README/AGENTS/Makefile/pilot.md приведены к коду; 139 ссылок проверены, 0 битых |

### Гейт после исправлений

```
ruff check + format --check   clean (360 files)
mypy loom                     Success (166 files)
pytest tests/ --cov=loom      3034 passed, 9 skipped, 0 failed, coverage 86.17% (порог 82)
pytest evals                  17 passed
uv lock --check               OK
webapp: typecheck 0 · npm test 414 · lint 0 errors · format 0 · contrast OK · build 0
playwright --ignore-snapshots 73 passed (axe теперь настоящий инлайн-гейт)
```

### Что осталось (честно)

- **P2-9** — перевод SSE на async (архитектурная работа, не багфикс).
- **P2-13** — полный разрыв пакетных циклов `registry↔explore↔provenance` и вынос
  `QueueService`-протокола: рантайм-зависимость уже снята, осталась косметика границ.
### Второй проход: независимое ревью исправлений

После первого круга был запущен отдельный субагент-ревьюер ([06-review-of-fixes.md](06-review-of-fixes.md)).
Он нашёл 1 P1 и 5 P2; все закрыты во втором проходе:

| Находка ревью | Что было не так | Исправление |
|---|---|---|
| **P1** P1-4 не работает без креденшела | проверка стояла после раннего return для «нет api_token и нет пароля» — ровно дефолтный `loom serve` | проверка перенесена в начало `verify_token`; тест на конфигурацию без креденшела |
| P2 `/ready` не кэшировал ошибку | 3 неудачные пробы = 3 subprocess, single-flight не было | кэшируются и успех, и ошибка; одна проба за раз (`_ready_probe_inflight`) |
| P2 вычищенный журнал выглядел чистым | файловый журнал без строк, но с ключом → `ok=true` | `ok=false` с объяснением; in-memory остаётся `ok=true` |
| P2 `LOOM_ALLOWED_HOSTS` не спасал same-host прокси | Origin сравнивался только с loopback/Host | доверенные имена участвуют и в проверке Origin |
| P2 SPA не мог промоутить непроверенный пайплайн | кнопка получала 409 и не могла подтвердить | клиент передаёт `acknowledge_unverified`, UI спрашивает подтверждение и повторяет |
| P2 sweep обходил `LOOM_RESUME_ON_START=0` | задача создавалась безусловно | sweep запускается только когда процесс владеет recovery |
| P3 пустой Host, `localhost.`, `Sec-Fetch-Site: same-site` | ложные 403 / пропуск | нормализация абсолютного имени, `same-site` разрешён для loopback-Origin |
| P3 denylist регистрозависим | `RUNNER.LOG` проходил на macOS | сравнение без регистра |
| P3 AST-гард не видел `os.execv` / `asyncio.create_subprocess_exec` | обход «единственной точки запуска» | расширен + probe-тесты |

Осталось от ревью (осознанно, P3): `aria-modal` без focus-trap в `ArtifactsPanel`/`SkillsView`/
`FigureLightbox` (каждый — отдельная ловушка фокуса с визуальным ревью) и то, что отмена
lifespan-sweep не прерывает уже запущенный поток пула (best-effort sweep; худший исход — запись в
лог на закрытом сторе).
