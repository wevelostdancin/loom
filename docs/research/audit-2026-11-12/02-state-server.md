# Аудит: состояние и сервер (loom/store, loom/queue, loom/events.py, loom/server, auth)

Аудитор: state-server (task-2). Только чтение; ни один файл исходников не изменён.
Команды: `.venv/bin/python` (Python 3.13), точечный pytest. Полный прогон — у claims-evidence (task-4).

## Вердикт

Хранилище и HTTP-слой написаны заметно аккуратнее среднего: WAL + явные транзакции, allowlist вместо
конкатенации SQL, миграции идемпотентны (проверено на синтетической «допотолочной» БД), path traversal
закрыт в загрузках/артефактах/workspace, HMAC-цепочка аудита работает и честно отказывается
достраиваться поверх незапечатанной строки. Но два P1 реальны: (1) восстановление после *жёсткого*
падения процесса молча не срабатывает, если перезапуск произошёл в пределах 300-секундного lease —
сессия навсегда остаётся `running` и навсегда занимает слот конкурентности; (2) `GET /ready` —
неаутентифицированная ручка — запускает `nextflow -version` синхронно внутри async-обработчика и
замораживает event loop на секунды (измерено). Плюс три P2, где документация обещает больше, чем код:
терминальный статус `refused` перезаписывается отменой, cross-site/Host-проверка не применяется на
loopback-пути (а loopback — это единственный путь, куда ходит браузер без пароля), а `/audit/verify`
на свежей установке отвечает «журнал не проверяем».

## Баги

### P1-1. Восстановление после жёсткого падения теряется навсегда, если перезапуск случился в пределах lease TTL

**Что.** Сессия, оставшаяся `running` после SIGKILL/OOM/power-loss, не перезапускается новым процессом:
lease мёртвого процесса жив ещё до 300 с, `claim_execution` нового владельца возвращает False,
`_drive_session` молча выходит, а стартовое восстановление — единственная попытка. Сессия остаётся
`running` навсегда (до следующего перезапуска уже после истечения TTL), без терминального статуса, без
отчёта/вердикта, и постоянно занимает слот `max_concurrent_runs`.

**Где.**
- `loom/execution/recovery.py:76` — `EXECUTION_LEASE_TTL_S = 300.0`;
- `loom/store/store.py:1921-1936` — `claim_execution` берёт lease только если `expires_at <= now` **или**
  тот же `owner_instance_id`+`boot_id`; новый процесс имеет новый pid и новый `boot_id`
  (`loom/server/runner_service.py:113-114`);
- `loom/execution/recovery.py:168-170` — `return RecoveryResult(False, "lease_held")`;
- `loom/server/orchestration.py:1114-1117` — `if not claimed: logger.info(...); return` (никакого retry);
- `loom/server/api.py:993` — `resume_running_sessions()` вызывается только в lifespan, т.е. один раз;
- `loom/server/orchestration.py:638-664` — `resume_running_sessions` возвращает id в списке «resumed»,
  хотя drive завершился мгновенно;
- `loom/queue/worker.py:76-86` — занятость слота считается по `status='running'`, т.е. залипшая сессия
  блокирует планировщик;
- `loom/store/store.py:1860-1864` — живой lease блокирует и `delete_session`.

**Доказательство (воспроизведено).** Сервисный уровень, реальный store и реальный `SessionRunnerService`:

```
store.claim_execution("s1", "oldhost:111", "bootOLD", 300.0)   -> True   # процесс убит
svc.resume_running_sessions()                                  -> ['s1'] # «восстановлена»
status after startup recovery                                  -> running
open futures                                                   -> {'s1': True}  # drive сразу вышел
store.claim_execution("s1", <new owner>, <new boot>, 300.0)    -> False  # lease мёртвого жив
```
Хранилище отдельно: `boot A claims: True`, `boot B claims immediately after restart: False`,
`boot C claims after TTL: True`.

**Влияние.** Заявление в `loom/server/api.py` (docstring lifespan) и в README «sessions that were running
when the server died resume from their checkpoints» ложно для самого частого сценария падения (OOM-kill,
kill -9, пропажа питания): перезапуск контейнера/процесса обычно происходит за секунды, т.е. **всегда**
внутри TTL. Сессия висит «выполняется», SSE-поток по ней никогда не закрывается (не терминальна), слот
конкурентности занят. N таких падений → планировщик не запускает ничего.

**Как воспроизвести.** См. скрипт выше (создать сессию, `update_status running`, `claim_execution` от
«старого» owner/boot, затем `SessionRunnerService(store, cfg).resume_running_sessions()`).
Точечных тестов на этот сценарий нет: `tests/test_agent_recovery.py:782` фиксирует ровно обратное
поведение для *живого* чужого владельца, а случай «владелец мёртв, но TTL не истёк» не покрыт.

**Направление починки (не делал).** Периодический sweeper «running без живого lease → resume»; либо
reclaim lease, чей `boot_id` заведомо не наш и heartbeat старше N; либо release всех lease в
`SessionRunnerService.shutdown` (сейчас `shutdown` их не освобождает — `orchestration.py:692-723`).

### P1-2. `GET /ready` блокирует event loop синхронным `nextflow -version` (и ручка открыта без аутентификации)

**Что.** `async def ready()` вызывает `check_nextflow(...)`, который делает `subprocess.run([...], timeout=60)`.
Пока идёт запуск JVM Nextflow, заморожен весь ASGI-loop: остальные запросы, SSE-кадры, heartbeat'ы.
Результат не кэшируется — каждый вызов снова стартует JVM.

**Где.** `loom/server/api.py:1304-1315` (`async def ready` → `check_nextflow(app.state.config.nextflow)`),
`loom/runner/nextflow.py:422-428` (`subprocess.run(..., timeout=60)`). Ручка без `dependencies=secure`
(`api-index.md:38`, `docs/api.md:151` — «open»).

**Доказательство (измерено).** Подменил пробу на `sleep(1)` и выполнил 3 конкурентных `/ready` + `/health`
через `httpx.ASGITransport`:

```
3x /ready + 1x /health elapsed: 3.05s (parallel would be ~1.0s, serialized ~3.0s)
```
Т.е. запросы сериализовались: loop занят. В реальности вместо 1 с — старт JVM (~1–3 с), при проблемах с
бинарником — до `timeout=60`.

**Влияние.** Любой, кто дотянется до порта (loopback — без пароля; см. P2-2), может поставить сервер в
ступор одним запросом; штатный мониторинг, дергающий `/ready` каждые 10 с, делает это постоянно.
SSE-потоки в это время не отдают ни кадра (heartbeat 15 с), UI выглядит зависшим.

### P2-1. `refused` — терминальный статус, но отмена его перезаписывает в `cancelled`

**Что.** Три независимых «набора терминальных статусов» расходятся: `SESSION_STATUSES` и `gc` считают
`refused` терминальным, а `cancel_if_active`/`cancel_session`/`cancel_batch` — нет. Отмена отказанной
сессии понижает её до `cancelled`.

**Где.** `loom/store/store.py:684-688` (`WHERE status NOT IN ('done','failed','cancelled')`),
`loom/server/orchestration.py:864`, `loom/queue/batch.py:38`. Для контраста:
`loom/store/schema.py:44-46`, `loom/gc.py:53`, `loom/server/api.py:2083-2090` (SSE: refused терминален),
`tests/test_store.py:423` «refused_is_a_terminal_lifecycle_state».

**Доказательство (воспроизведено).**
```
status after refused: refused
cancel_if_active on refused -> cancelled | stored: cancelled
```

**Влияние.** Отказ (например, отказ admission-политики, уже записанный в журнал как
`done {"status":"refused"}`) в строке сессии/списке/экспорте превращается в «оператор отменил»: теряется
различие между «система отказала» и «человек остановил». Прямо противоречит `docs/api-index.md:133` и
docstring'у `web_ui.cancel_session` («terminal sessions are returned unchanged (idempotent)»), а также
завышает счётчик отменённых в `POST /batch/{id}/cancel`.

### P2-2. Cross-site и Host-проверки не применяются на loopback-пути: cross-site POST принимается, DNS-rebinding даёт полный доступ

**Что.** `verify_token` выходит на loopback **до** проверки `Sec-Fetch-Site`/`Origin` (`api.py:1159`
против `1166-1179`). Host-заголовок не проверяется нигде (`TrustedHostMiddleware` в репозитории нет).
Поскольку браузер оператора ходит на `127.0.0.1`, любая веб-страница может отправить cross-site POST, а
страница с DNS-rebinding получает весь API.

**Где.** `loom/server/api.py:1156-1180`; отсутствие Host-allowlist: `grep -rn 'TrustedHost\|trusted_host\|
allowed_hosts' loom/ → пусто`; `loom/server/auth.py:429-432` (`request_is_loopback` = только адрес пира).

**Доказательство (воспроизведено).**
```
# пароль настроен (~/.loom/auth.json), cookie не отправляем
GET /sessions, client=127.0.0.1, Host: evil.example        -> 200 {"items":[],...}
GET /audit,    client=127.0.0.1, Host: evil.example        -> 200 {"items":[]}
POST /system/drain, client=127.0.0.1, Origin: http://evil.example,
     Sec-Fetch-Site: cross-site                            -> 200 {"draining":true,...}
# для контраста: тот же запрос с не-loopback пира + валидная cookie
POST /system/drain, client=203.0.113.9, Origin: evil       -> 403 cross-site request rejected
```
`POST /system/drain` не требует тела и не требует id — его отправляет обычная HTML-форма с любого сайта,
пока Loom запущен на машине оператора.

**Влияние.** (а) Drive-by перевод сервера в maintenance-режим (отказ в обслуживании до перезапуска).
(б) DNS-rebinding (страница атакующего → её домен резолвится в 127.0.0.1) даёт чтение всех сессий/экспортов
и создание сессий, т.е. запуск LLM-сгенерированного кода на хосте — при том, что `docs/api.md:47-56`
обсуждает только reverse-proxy вариант и не упоминает Host/rebinding. Замечу: «loopback без пароля» —
осознанное решение (spec §3.2), но дыра в том, что «loopback» выводится только из адреса пира, без
Host/Origin.

### P2-3. Отмена батча выполняется в async-обработчике и блокирует loop до 10 с на каждый прогон

**Что.** `POST /batch/{batch_id}/cancel` — `async def`, внутри цикл по сессиям → `service.cancel_session` →
`cancel_work_dir` → `_wait_until_dead(meta, grace_s)` с `CANCEL_GRACE_S = 10.0` (SIGTERM, ожидание,
SIGKILL). На батче из N живых прогонов loop стоит до N×10 с. То же у `POST /sessions/{id}/runs/{run_id}/cancel`.

**Где.** `loom/server/api.py:2341` (`async def post_batch_cancel`), `loom/queue/batch.py:157-161`,
`loom/server/orchestration.py:866-890`, `loom/execution/nextflow_runner.py:386`,
`loom/runner/nextflow.py:451` (`CANCEL_GRACE_S = 10.0`), `api.py:2165` (`async def cancel_run`).
Замечу: `web_ui.cancel_session` сделан `def` (пул потоков) — т.е. в одном месте проблему знали.

**Доказательство.** Путь по коду + константа; **измерить не удалось**: в этой песочнице `ps` запрещён
(`PermissionError: Operation not permitted: 'ps'`), из-за чего `process_start_time` возвращает None,
liveness = «unknown» и kill-путь не исполняется. Т.е. это доказанный путь исполнения, но не измеренная
задержка. Побочно: на машине без `ps` (и без `/proc`) отмена живого прогона всегда отвечает 409
«could not be confirmed dead» — для macOS-разработки это неприятно, но в целевой Linux/Docker-среде не
проявляется.

### P2-4. `/audit/verify` на свежей установке отвечает `ok: false` («журнал не проверяем»)

**Что.** `verify_audit_chain` сначала требует ключ, потом смотрит строки. Пустой журнал на новом инстансе
→ ключа ещё нет → `ok=False, key_present=False, reason="the audit key ... is missing").

**Где.** `loom/store/store.py:1560-1568` (ключ проверяется до `rows`), `loom/server/system.py:249-259`.

**Доказательство (воспроизведено).**
```
fresh store verify: AuditChainStatus(ok=False, checked=0, broken_at=None,
  reason='the audit key .../e.db.audit-key is missing: the journal cannot be verified', key_present=False)
after one audit row: AuditChainStatus(ok=True, checked=1, ..., '1 audit row(s) verified')
```

**Влияние.** Первый запуск показывает «журнал нельзя проверить», хотя проверять нечего; оператор/монитор
не может отличить «пусто» от «подделано/непроверяемо». (SPA эту ручку не использует — только API/CLI.)

### P2-5. `loom_sessions_total` экспортируется как Prometheus counter, хотя это gauge

**Где.** `loom/server/metrics.py:36-37` (`# TYPE loom_sessions_total counter`), значения —
текущее число сессий в статусе: `loom/store/store.py:2484-2489` (`SELECT status, COUNT(*) ... GROUP BY`).

**Влияние.** Counter обязан быть монотонным; при переходе сессии из `running` в `done` значение
`{status="running"}` уменьшается, и `rate()/increase()` в Prometheus посчитает это reset'ом и выдаст
мусор. Метрика должна быть `gauge`.

### P2-6. Очередь SSE-подписчика на сессию не ограничена (глобальная — ограничена)

**Что.** `EventBus.subscribe` создаёт `queue.Queue()` без `maxsize` и `_fan_out` кладёт в неё блокирующим
`put`; глобальная очередь при этом ограничена 256 и явно аргументирована в docstring'е («клиент, который
перестал читать, не должен растить процесс»). Клиент может перестать читать: спящий ноутбук, backpressure
прокси, отключение, которое сервер заметит не сразу (генератор блокируется в `_next_events` до 15 с).

**Где.** `loom/events.py:391-396` (без `maxsize`), `264-265` (blocking `q.put`), для контраста
`286-292` и `174` (`_GLOBAL_QUEUE_SIZE = 256`), `531-552` (`_next_events` ждёт до 15 с).

**Влияние.** Память процесса растёт на все durable-события плюс coalesced `answer_delta` кадры за время
«залипания». Для одного оператора это единицы-десятки МБ, но асимметрия выглядит незамеченной, а не
осознанным компромиссом.

### P2-7. SSE — синхронный генератор: каждый поток занимает поток anyio на ~15 с за кадр

**Что.** `StreamingResponse` с синхронным генератором идёт через `iterate_in_threadpool`
(по одному `run_sync` на кадр), а `_next_events` внутри одного `next()` ждёт до
`HEARTBEAT_INTERVAL_S = 15` с. Т.е. каждый открытый SSE-поток почти постоянно держит воркер anyio
(по умолчанию лимит 40). Ограничения на число одновременных потоков нет.

**Где.** `loom/server/api.py:2092-2108` (sync `sse()`), `.venv/.../starlette/responses.py:241`
(`iterate_in_threadpool`), `loom/events.py:531-552`.

**Влияние.** ~40 открытых потоков (вкладки + `/events/global`) исчерпывают лимитер, и все синхронные
ручки (`web_ui`, `uploads`, `system`) встают. В связке с P2-2 это доступно удалённой странице через
`new EventSource(...)`. Для пилота «один оператор, 1–3 вкладки» — не боль, но архитектурно это
бомба замедленного действия, и правится async-генератором.

## Архитектурные слабости

1. **Полная перестройка FTS на каждом открытии store.** `loom/store/store.py:178-184`: `memories_fts
   rebuild` + бэкфилл `agent_messages_fts` под `BEGIN IMMEDIATE` при каждом старте процесса. На большой
   базе это O(n) записи в WAL на каждый запуск (api и worker — дважды).
2. **Ретенции событий нет, а машинерия под неё есть.** `earliest_event_seq`/`truncated`/`replay_gap`
   (`loom/events.py:407-435`, `90-93`) не срабатывают никогда: события удаляются только вместе с сессией
   (`store.py:1810-1827`), `loom/gc.py` их не трогает. При этом `EventBus.replay` → `get_events`
   (`store.py:2319-2335`) идёт **без LIMIT**: весь журнал сессии материализуется в память на каждый коннект
   и на каждый поллинг `_next_events`. Т.е. «защита от потери при реконнекте» — мёртвый код, а
   неограниченное чтение — живое.
3. **Синхронный SQLite/подпроцессы внутри async-обработчиков.** `/ready` (P1-2) — крайний случай, но
   `create_session`, `post_batch`, `add_audit` тоже пишут в SQLite на loop'е. Стиль смешанный: часть
   ручек `def` (правильно), часть `async def` с блокирующей работой. Нет правила, которое это ловит.
4. **Claim в `dequeue` — не `BEGIN IMMEDIATE`, а отложенная транзакция.** `store.py:2053-2073`:
   `SELECT` (снимок) → `DELETE` (апгрейд до записи). Под конкурирующим писателем SQLite может вернуть
   `SQLITE_BUSY_SNAPSHOT`; `run_once` это ловит и логирует, так что вреда нет, но docstring «One
   transaction» обещает больше, чем есть: атомарность держится на `rowcount == 0`, а не на транзакции.
5. **Многопользовательской модели нет вообще** (и это заявлено как пилот): нет колонки владельца, нет
   фильтрации по пользователю, `actor` — только атрибуция, «never authentication» (`system.py:31`).
   Единственный барьер — непредсказуемый `uuid4().hex` (`api.py:1639`). Любой аутентифицированный
   (или loopback) клиент читает и отменяет чужие прогоны; вопрос «права на чужой run» не имеет ответа в
   коде — только в доке.
6. **Ошибка аудита после действия.** `add_audit` вызывается *после* мутации (например
   `api.py:2135-2140` approve): при 503 от журнала действие уже произошло, клиент видит ошибку и может
   повторить. Не баг, но стоит знать при разборе «почему 503, а гейт уже снят».

## Заявленный функционал: что реально работает / что нет

**Работает (проверено):**
- Схема и миграции. Синтетическая «допотолочная» БД (без `schema_version`, старые `session_facts`,
  `audit`, `costs.cost_usd`) открывается: версия 7, данные сохранены (`session_facts` → revision 1),
  `cost_usd` удалён, колонки `mode/data_dir/actor/pipeline_name/agent_mode/manifest_dir/runtime`
  добавлены, повторное открытие идемпотентно, `journal_mode=wal`.
- Отказ открывать БД новее поддерживаемой (`store.py:294-297`) — fail closed.
- `next_session_seq` — только внутри транзакции, таблица выбирается enum'ом (`store.py:422-446`).
- SQL-инъекций нет: единственные f-string в SQL — имена таблиц/колонок из констант
  (`store.py:339,1827`, `schema.py:674,692,772`).
- Path traversal: `sanitize_name` + realpath-контейнмент + `O_NOFOLLOW` + проверка ключа по таблице
  артефактов + `Content-Security-Policy: sandbox` для workspace-файлов
  (`uploads.py:80-135`, `web_ui.py:888-963`, `system.py:56-71`).
- Индекс API совпадает с кодом: `python ci/check_api_docs.py --check` → «OK ... (98 routes)».
- SSE в happy path: порядок монотонный, дублей нет, `Last-Event-ID`/`?after=` работают, эфемерные
  `answer_delta` не двигают курсор за пределы durable (`events.py:437-515`; измерено вживую).
- Аудит: HMAC-цепочка проверяется, `add_audit` отказывается достраиваться поверх незапечатанной строки,
  ключ создаётся `O_EXCL` 0600, `seal` — только явной командой (`store/audit.py`, `store.py:1513-1707`).
- Lease: чужой живой владелец не может быть вытеснен (измерено), release — только своим owner+boot.
- Батч создаётся одной транзакцией; `cancel_if_active` не воскрешает `done/failed/cancelled`.
- `delete_session` отказывает при открытом RunRecord/живом lease; аудит-строки не удаляются.
- `deletion_blockers` даёт коды, а не прозу; `/uploads/complete` идемпотентен; `/uploads/chunk`
  сверяет offset и cap; `promote` разрешён только `pending`-сессии.
- Точечные тесты зоны: `test_store.py test_events.py test_queue.py test_store_sequences.py
  test_store_readers.py test_store_fts.py test_auth_login.py` → **163 passed**.

**Не работает / обещает больше, чем делает:**
- «Сессии, которые были `running` при падении, восстанавливаются с чекпоинта» — ложно в пределах lease TTL
  (P1-1).
- «Терминальные сессии cancel возвращает без изменений (идемпотентно)» — ложно для `refused` (P2-1).
- «Cross-site запрос (несовпадение Origin/Host или Sec-Fetch-Site) отклоняется 403» (`docs/api.md:87-89`) —
  формально выполняется (проверено: 403 с не-loopback пира), но на loopback-пути — единственном,
  куда браузер ходит без credential'а, — проверки нет вовсе (P2-2). Как «защита от cross-site» это
  читается шире, чем работает.
- «`/audit/verify` — проверка журнала» — на пустом журнале отвечает «не проверяем» (P2-4).
- Ретенция событий / `replay_gap` — реализованы в API, но недостижимы: событий никто не удаляет.

## Что проверено и в порядке (охват)

- `loom/store/schema.py` целиком: версии, порядок и идемпотентность миграций, DDL, FTS-триггеры,
  allowlist `SequenceTable`, `_expires_at` (не положительный TTL → ValueError).
- `loom/store/store.py`: соединения (writer + пул read-only, retired), WAL/synchronous, `write_transaction`
  и savepoint-семантика, `_rollback_on_error`, все `@_rollback_on_error`-методы на предмет «оставить
  открытую транзакцию», `dequeue`/`claim_task_and_enqueue`/`cancel_if_active`/`update_status`,
  `claim/heartbeat/release_execution`, `delete_session`, аудит-цепочка, `get_events*`/`max_event_*`,
  поиск (FTS + LIKE с экранированием), `list_sessions_page`.
- `loom/store/audit.py` целиком (формат, гонка создания ключа, seal, границы доказуемости).
- `loom/queue/worker.py`, `loom/queue/batch.py`: приоритеты, слоты, recovery-хуки, политика ошибок.
- `loom/events.py`: publish/ephemeral/fan-out, replay+live merge, дедуп, heartbeat, глобальный стрим и
  его rowid-курсор (включая rewind после delete).
- `loom/server/auth.py` целиком: scrypt, timing-equal dummy, cookie HMAC, mtime-реактивность AuthState,
  exclusive setup, rate limiter, loopback-детект.
- `loom/server/api.py`: app factory, middleware, `verify_token`, /health, /ready, /metrics, /system/*,
  /settings/llm, /sessions (создание/задача/сообщения/pause/resume/steer/rewind/goal), SSE-ручки,
  approve/reject, runs cancel/accept, /batch/*, /skills, /corpus/*.
- `loom/server/system.py`, `uploads.py`, `uploads_api.py`, `inbox.py`, `metrics.py`,
  `loom/intake/roots.py` (browse/validate_data_dir/validate_analysis_inputs).
- Сверка `docs/api-index.md` (генератор + CI-проверка) и `docs/api.md` (auth-раздел, коды ответов,
  SSE-контракт) с кодом.

## Открытые вопросы к другим аудиторам

1. **task-1 (core runtime):** существует ли где-то периодический sweeper, который дотягивает сессию,
   застрявшую в `running` после `lease_held`? Я нашёл только стартовые вызовы
   (`api.py:993`, `worker.py:177`) — если есть ещё путь, P1-1 снимается.
2. **task-1:** `SessionRunnerService.shutdown` (`orchestration.py:692-723`) не освобождает lease. Это
   осознанно (lease должен переживать рестарт для adoption) или недосмотр? От ответа зависит, как чинить P1-1.
3. **task-3 (webapp):** закрывает ли SPA `EventSource` при терминальном статусе сессии? Сервер закрывает
   поток (`api.py:2092` + `retry: 3000`), и нативный `EventSource` будет переподключаться каждые 3 с
   вечно — это удвоит P2-7.
4. **task-3:** сколько одновременных SSE-потоков открывает SPA на одну сессию (сессия + глобальный + ?)
   и закрывает ли их при уходе со страницы.
5. **task-4 (claims):** где-нибудь в README/docs обещано «перезапуск посреди прогона продолжает прогон»
   без оговорки про 5 минут? И обещана ли многопользовательская изоляция (я её в коде не нашёл вообще).
6. **task-4:** `/ready` заявлен как «readiness probe» — ожидается ли, что его будут дёргать часто
   (health-check в compose/K8s)? Если да, P1-2 — не риск, а гарантированная деградация.

## Мои гипотезы для атаки

1. **Никакого автоматического повтора для сессии, чей стартовый recovery получил `lease_held`, не
   существует.** Опровергнуть можно, найдя sweeper/таймер, который через N секунд снова пробует
   `_submit`. Я искал `resume_running_sessions`, `_recover`, `claim_execution` — только стартовые вызовы.
2. **`refused` — единственный терминальный статус, забытый во всех трёх «наборах терминальных», и ни один
   тест не проверяет отмену отказанной сессии.** (`tests/test_store.py:423` проверяет только фильтр
   списка; `test_api_control.py:527` — только закрытие SSE.)
3. **На loopback-пути нет ни Host-, ни Origin-проверки, поэтому DNS-rebinding даёт полный API, а
   cross-site POST на `/system/drain` проходит.** Проверять: `TrustedHostMiddleware` в зависимостях
   приложения отсутствует; `verify_token` выходит на строке 1159 до проверок 1166-1179.
4. **`/ready` — единственная неаутентифицированная ручка с блокирующим подпроцессом в async-обработчике,
   и каждый её вызов стоит одного старта JVM.** Если кто-то найдёт кэш версии Nextflow или фоновый прогрев —
   гипотеза падает.
5. **`loom_sessions_total` как counter — не косметика: на графике `rate()` будет выглядеть как серия
   ресетов.** Проверять: `metrics.py:36-37` + `metrics_snapshot` считает текущее распределение.
6. **Неограниченная очередь SSE-подписчика на сессию — не осознанный компромисс, а пропущенная симметрия
   с глобальной очередью**: в коде нет ни комментария, ни теста, обосновывающего разницу.

---

## Круг 2: атака чужих находок

Метод: по каждой — независимое чтение кода + собственное воспроизведение. Вердикт: CONFIRMED / PARTIAL / REFUTED.

### 1. «NO_PROGRESS считает вызовы, а не шаги» (01-core-runtime) — **CONFIRMED, и хуже заявленного**

`idle = 0 if fresh else idle + 1` стоит **внутри цикла по вызовам** (`loom/agent/loop.py:440`), а
`guard.observe_idle(idle)` и легаси-порог вызываются **раз на ход** (`loop.py:730`, `736`). Дефолты:
`no_progress_window=3` (`loop.py:210`), `DEFAULT_GUARDRAILS.no_progress = (warn 2, halt 3)`
(`guardrails.py:75`), `for_run` поднимает halt до `max(3, window+1) = 4` (`guardrails.py:166`);
сервер окно не переопределяет (`agent_driver.py:1001-1030`), а профиль auto/smart берёт
`DEFAULT_GUARDRAILS` (`policy.py:599`). `MAX_PARALLEL_TOOL_CALLS = 4` (`loop.py:46`) — ровно порог halt.

Воспроизведено (scripted decider, 4 `read_file` по несуществующим путям в ОДНОМ ходе):
```
ONE turn, 4 failing parallel calls -> stop: no_progress | reason: 4 steps in a row produced no new artifacts
  steps budget consumed: 1
  2 failing calls in one turn -> no_progress (4 steps in a row) after 2 step(s)
  3 failing calls in one turn -> no_progress (6 steps in a row) after 2 step(s)
```
Т.е. один неудачный ход с 4 параллельными вызовами убивает прогон на **первом** шаге (ни nudge, ни
recovery — halt срабатывает до легаси-блока). Намерение разработчика прямо записано рядом:
`loop.py:594-596` — «The ladder counts steps, not calls: a batch of identical calls is one step»
(и `observe_action` действительно вызывается только для `turn.calls[0]`). Значит `idle` — единственный
счётчик, который считает вызовы. **Severity: P1 подтверждён** (ложный halt, потеря работы модели,
неверная причина в отчёте), и достижимость выше, чем «нереалистично»: батчи по 2–4 вызова — штатный
режим цикла.

### 2. «Output-контракт скриптового шага самосертифицируется (runner.log)» — **CONFIRMED механизм, severity остаётся P2**

Механизм подтверждён: `verify_outputs` проверяет только объявленные глобы и ничего не отсекает
(`loom/execution/outputs.py:300-311`); фильтра служебных файлов нет нигде (`grep runner.log|trace.txt|
params.yaml|.nextflow.log` по `loom/` — только писатели, ни одного исключения в верификаторе).
Воспроизведено на рабочем каталоге, где лежат файлы, созданные самим рантаймом
(`runner/nextflow.py:177,219`):
```
contract glob='runner.log'   -> ok=True artifacts=('runner.log',)
contract glob='trace.txt'    -> ok=True artifacts=('trace.txt',)
```
Достижимость в боевом режиме: да. `run_plan` компилирует и сразу исполняет proposal
(`agent/tools/pipeline.py:214-243`), outputs объявляет модель (`ProposalStep.outputs`,
`execution/models.py:479-481`), а единственный гейт — `require_plan_approval` — по умолчанию **выключен**:
`explore_requires_pipeline_approval: bool = False` (`core/config.py:195`) и именно он добавляет
`run_plan` в `ask_tools` (`policy.py:645-648`).

Почему всё же **P2, а не P1**: (а) раннер всё равно обязан выйти с кодом 0 (`executor.py:797-809`);
(б) постоянный след — `promote` скрипта в реестр — проходит человеческий approve
(`corpus/promote.py`, `/corpus/promote/{id}/approve`). Итог: шаг может «успешно» закрыться без
единого научного артефакта, а в crate/journal попадёт `runner.log` как output шага — это подмена
доказательства, но не подделка вердикта.

### 3. «grep падает ValueError на read-root» — **CONFIRMED, P2**

`files.py:327` строит `self._relative(path)` **вне** try/except, а `_relative` = `path.relative_to(self.root)`
(`files.py:105-106`) → ValueError для любого файла под read root. Воспроизведено:
```
grep with a RELATIVE workspace path: True
grep on read root RAISED: ValueError : '.../loom-audit-data-.../samples.tsv' is not in the subpath of '.../loom-audit-ws-...'
```
Достижимость: read roots в бою — это `data_dir`, `LOOM_DATA_ROOTS`, nextflow work_dir и `envs`
(`agent_driver.py:371-381,436`), а абсолютные пути там разрешены дизайном (`_read_path`, `files.py:108-115`).
Что видит пользователь: не 500 — `turn_execute` ловит `Exception` и превращает в
`ToolResult(ok=False, error_code=TOOL_ERROR)` (`loop.py:372-379`), т.е. модель получает наблюдение
«grep failed: ... is not in the subpath of ...» и продолжает. Сломана ровно та ручка, которой ищут ген
в датасете; в UI это выглядит как ошибка инструмента. P2 (не крах, но постоянный обход read roots).

### 4. Находка Lead'а: cross-site POST / Host: evil.example — **CONFIRMED, severity PARTIAL**

Подтверждаю измерения Lead'а и добавляю: с `Host: evil.example` и пиром 127.0.0.1 отвечают 200
`/sessions`, `/audit/verify` и — важнее — **`/export/all`** (полный дамп всех сессий). Форма
(`application/x-www-form-urlencoded`, без тела) на `/system/drain` проходит: 200 `{"draining":true}`.

Честная severity для дефолтного локального деплоя — **две разные**:
- **P2** за голый cross-site POST: это simple request без preflight, но чтения нет — в приложении
  **нет CORS-middleware** (проверено: `app.user_middleware` = BaseHTTPMiddleware, GZipMiddleware), поэтому
  браузер не даст прочитать ответ. Ущерб = maintenance-DoS до перезапуска (и любые другие ручки без тела
  и без id), восстановимо.
- **P1** за цепочку DNS-rebinding: после ребиндинга origin совпадает (`http://evil.example:8000`), и JS
  читает всё — включая `/export/all` — и создаёт сессии (запуск LLM-кода). Предусловия: жертва открыла
  страницу + атакующий угадал порт (дефолт `8000` задокументирован). Т.е. P1 заслужен не «cross-site»,
  а «Host не валидируется вовсе»: `TrustedHostMiddleware` нет, а loopback-ветка `verify_token`
  (`api.py:1159`) выходит до Origin/Sec-Fetch-Site-проверок (1166-1179). Минимальная починка: allowlist
  Host/Origin для loopback-мутаций + `TrustedHostMiddleware`.
