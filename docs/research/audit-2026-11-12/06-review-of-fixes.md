# Ревью исправлений аудита (независимый ревьюер)

Дата: 2026-11-12. Предмет: незакоммиченные изменения (83 файла, +2190/−162) и таблица
«Статус исправлений» в `05-consolidated-audit.md:294-343`. Проверка только чтением кода +
точечные прогоны и мини-репро (скрипты в `/tmp`). Полный pytest не запускался.

## Вердикт

Принимать изменения в текущем виде нельзя: самая тяжёлая находка аудита (P1-4, DNS-rebinding
на loopback-деплое) **не закрыта** — `_enforce_loopback_origin` вызывается только после
раннего `return` для конфигурации «без креденшела», то есть ровно в дефолтном
`loom serve`, и это подтверждено репро (Host: evil.example → 200, cross-origin POST → 201,
`/export/all` читается). Остальное в основном добротное: счётчик idle действительно стал
пошаговым и не задваивается, recovery-sweep корректен по lease-семантике, bounded-очередь SSE
не теряет durable-кадры (проверено 316/316 по порядку), denylist outputs и лок запуска
работают, axe-гейт настоящий. Но два заявления таблицы ложны (`/ready` про кэш ошибок и
`/audit/verify` про «пустой журнал — не ok»), а новая readiness-планка promote сделала
кнопку «Добавить в Core» в SPA нерабочей для непроверенных манифестов. После исправления
P1 и перечисленных P2 набор можно принимать.

## Подтверждённые баги и регрессии

### P1-1. P1-4 закрыт только для деплоя с креденшелом; дефолтный loopback-деплой по-прежнему без Host/Origin-проверки

**Что.** В `verify_token` (`loom/server/api.py:1334-1381`) ранний выход
`if not api_token and record is None: … return` (`api.py:1347-1356`) стоит **до** ветки
`if request_is_loopback(request): _enforce_loopback_origin(...)` (`api.py:1357-1361`).
Значит при дефолтной конфигурации (нет `LOOM_API_TOKEN`, нет файла пароля) ни allowlist
Host, ни проверка Origin/Sec-Fetch-Site не выполняются вообще. Других Host-проверок в
приложении нет (`TrustedHostMiddleware` не подключён; единственный `add_middleware` —
GZip, `api.py:1291`). Это ровно тот сценарий, которому аудит дал **P1 для loopback-деплоя**
(`03-webapp.md:288`: «дефолтный и документированный способ запуска») и рекомендовал
«применять проверку безусловно».

**Доказательство** (`/tmp/repro_nocred.py`, приложение без токена и без пароля,
peer 127.0.0.1):

```
api_token: None auth record: None
no-credential loopback, Host: evil.example   -> 200
no-credential loopback, POST cross-origin     -> 201
no-credential loopback, /export/all evil Host -> 200
```

С credentialed-конфигом те же запросы дают 403 — то есть фикс работает, но не там, где
severity была P1. Новые тесты (`tests/test_api.py:1062-1130`) все создают приложение с
`api_token="s3cret"`, поэтому дефолтный путь не покрыт и регрессия не видна.

**Влияние.** DNS-rebinding: страница `http://evil.example:8000`, переехавшая на 127.0.0.1,
остаётся same-origin для браузера и читает `/sessions`, `/journal`, `/export/all`,
`/settings/llm`, создаёт сессии. Защита отсутствует ровно в состоянии «креденшела нет»:
свежая установка (файла `~/.loom/auth.json` ещё нет) и API-режим без пароля — то самое
состояние, которому аудит и дал P1. После того как оператор задал пароль, loopback-ветка
начинает проверять Host/Origin, и атака закрывается.

**Как воспроизвести.** Собрать приложение `create_app(graph_config(tmp))` без
`api_token` и без auth-файла, `TestClient(app, client=("127.0.0.1", 50000))`,
`GET /sessions` с `Host: evil.example`; `POST /sessions` с `Origin: http://evil.example`.

### P2-1. `/ready`: ошибка пробы не кэшируется — заявление в docstring ложно, single-flight нет

**Что.** `_nextflow_version_cached` (`api.py:1090-1116`) при `RuntimeError` **удаляет**
запись кэша и пробрасывает исключение (`api.py:1108-1113`), хотя docstring утверждает
обратное: «Failures are cached for the same TTL: a monitoring client cannot turn a missing
binary into a probe storm either» (`api.py:1096-1100`). Блокировка `_ready_probe_lock`
дергается только вокруг чтения/записи кэша, не вокруг самой пробы, поэтому и при успехе
холодный кэш + N одновременных запросов = N проб.

**Доказательство** (`/tmp/repro_ready_cache.py`, `check_nextflow` замокан):

```
check_nextflow calls for 3 consecutive failed /ready probes: 3
cache contents: {}
['24.04.0', '24.04.0', '24.04.0'] calls: 1      # успех кэшируется
```

**Влияние.** `/ready` без аутентификации (`api.py:1506`); при «живом, но зависшем»
nextflow (`timeout=60`, `loom/runner/nextflow.py:422-428`) каждый запрос мониторинга
занимает поток общего anyio-пула на срок до 60 с. В том же пуле теперь работает и
`_recovery_sweep_loop` (`api.py:1029-1047`) — шторм проб может задержать recovery, который
этим же изменением и добавлен. Тест `test_ready_probe_is_cached_between_requests` проверяет
только успешный путь.

### P2-2. `/audit/verify` возвращает `ok=true` для вычищенного журнала — заявление P2-11 ложно в этой ветке

**Что.** Ветка «ключ есть, строк нет» возвращает `ok=True`
(`loom/store/store.py:1633-1641`), а ветка «ключа нет» — `ok=False` с комментарием
(`store.py:1569-1588`): «a stripped journal looks identical, which is why the answer never
says "clean"». Таблица (`05-consolidated-audit.md:317`) утверждает: «`ok` остаётся
`false` (пустой журнал — не доказательство целостности)». Для сценария «строки удалены,
ключ остался» (то есть для попытки подчистки журнала) ответ — `ok=True`.

**Доказательство** (`/tmp/repro_audit2.py`: записать audit-строку, затем
`DELETE FROM audit`, затем `verify_audit_chain()`):

```
AuditChainStatus(ok=True, checked=0, broken_at=None, reason='the audit journal is empty',
                 key_present=True, empty=True)
```

**Влияние.** Мониторинг, смотрящий только на `ok`, увидит «цепочка в порядке» после
удаления всего журнала. Поле `empty=true` в ответе есть, но контракт «ok=false для пустого
журнала» не выполнен, и текст заявления неверен. Тест `test_audit_verify_calls_a_fresh_journal_empty_not_broken`
покрывает только ветку без ключа.

### P2-3. `LOOM_ALLOWED_HOSTS` не помогает документированному same-host прокси: Origin сравнивается только с Host и loopback

**Что.** `_enforce_loopback_origin` (`api.py:1148-1186`) для unsafe-методов принимает
запрос, только если `origin_host` loopback **или** `origin_host == host`
(`api.py:1186`); `trusted` (=`LOOM_ALLOWED_HOSTS`) в сравнении Origin не участвует, хотя
комментарий в `config.py:180-192` описывает именно «same-host reverse proxy». Прокси,
переписывающий Host на адрес бэкенда (nginx `proxy_set_header Host $proxy_host`,
Apache `ProxyPreserveHost Off` — типовые дефолты), но сохраняющий браузерный Origin,
получает 403 на **все** мутирующие запросы.

**Доказательство** (`/tmp/repro_proxy.py`, `allowed_hosts=["loom.lab.example"]`):

```
proxy keeps Host=loom.lab.example + Origin=https://loom.lab.example   -> 201
proxy rewrites Host=127.0.0.1:8000 + Origin=https://loom.lab.example   -> 403 cross-site request rejected
```

**Влияние.** Задокументированный сценарий «same-host прокси» работает только при
сохранении Host; в README/конфиге это условие не названо, и оператор, добавивший имя в
`LOOM_ALLOWED_HOSTS`, всё равно получает 403 и не понимает почему.

### P2-4. SPA больше не может промоутировать непроверенный пайплайн: у 409 нет пути acknowledge в UI

**Что.** Маршрут `POST /pipelines/{name}/promote` теперь требует
`acknowledge_unverified` для манифеста с пустыми thresholds/glob-outputs
(`loom/registry/on_demand.py:286-294`, `api.py:1697-1730`), а SPA отправляет POST **без
тела** (`webapp/src/api/client.ts:322-325`, вызов `webapp/src/views/PipelinesView.tsx:203`)
и не имеет никакого UI для подтверждения (`grep -rn acknowledge webapp/src` — совпадений по
промоушену нет). Кнопка «Добавить в Core» для черновика теперь всегда даёт 409 с текстом
«fix the manifest or acknowledge it explicitly», причём второго варианта в интерфейсе нет.

**Доказательство.** `test_promote_refuses_an_unverified_draft` подтверждает 409 без тела;
клиентский код (ссылки выше) тело не отправляет; в `PipelinesView.tsx:505-520` только
`mutate(name,"promote")` и вывод `actionError`.

**Влияние.** Регрессия рабочего операторского сценария: раньше кнопка работала, теперь
нужен curl. Либо нужен чекбокс/диалог «я понимаю риск», либо 409 должен быть только для
совсем пустых манифестов.

### P2-5. Периодический sweep игнорирует `LOOM_RESUME_ON_START=0`

**Что.** Задача создаётся безусловно (`api.py:1067`), вне `if app.state.resume_on_start`
(`api.py:1061`). `_resume_on_start_default` (`api.py:1197-1206`) прямо описывает контракт:
«A deployment that runs a separate `loom worker` must disable this for the API process:
both processes would otherwise re-drive the same sessions and launch duplicate Nextflow runs
on the same work dir». Теперь API-процесс всё равно re-drive'ит протухшие lease'ы через 30 с,
то есть настройка обходится. Аренда делает дубль-прогон маловероятным (claim атомарный),
но заявленная семантика настройки нарушена и в документации не отражена.

### P3-1. `_enforce_loopback_origin` пропускает отсутствующий Host

`if host and not _is_loopback_host(host) …` (`api.py:1167`) — при пустом/отсутствующем
Host проверка молча пропускается. Репро: `GET /sessions` с `Host: ""` → 200. Браузер Host
шлёт всегда, поэтому это не эксплуатируемый обход rebinding, но docstring обещает «Refuse a
loopback request whose Host/Origin names a foreign site», а отсутствие имени не отвергается.

### P3-2. Ложные срабатывания Host-проверки: `localhost.` и `Sec-Fetch-Site: same-site`

- `Host: localhost.` (валидная FQDN-форма) → 403: `_header_host_name` даёт `localhost.`,
  в `_LOOPBACK_HOST_NAMES` его нет, `ip_address` падает. Репро: 403.
- `Origin: http://localhost:5173` + `Sec-Fetch-Site: same-site` → 403, хотя Origin
  loopback и по правилу Origin был бы принят (`api.py:1177-1186`): проверка
  `site not in {"same-origin","none"}` (`api.py:1177-1179`) строже, чем нужно.
  Ломает прямой (не через Vite-прокси) доступ SPA на `:5173` к API на `:8000` — это
  same-site (порт не входит в site), но не same-origin. Репро: 403.

### P3-3. Denylist служебных файлов регистрозависим — обходится на macOS/Windows

`loom/execution/outputs.py:288-295` сравнивает `_relative(match, root)` с
`_RESERVED_RUN_FILES` как строки. На регистронезависимой ФС (APFS по умолчанию, NTFS)
литеральный контракт `RUNNER.LOG` находит `runner.log`, но в множество не попадает.

**Доказательство** (`/tmp/repro_reserved.py`):

```
exact runner.log -> False reserved_output
FS case-insensitive? True
RUNNER.LOG -> True None ('RUNNER.LOG',)
```

Симлинк внутри work-dir `results/out.txt -> ../runner.log` **ловится** (resolve_matches
резолвит путь), `results/trace.txt` проходит — то есть заявленная защита от ложных
срабатываний работает, а от регистра — нет. Копия/хардлинк под другим именем тоже пройдёт
(это ограничение name-based denylist, а не баг).

### P3-4. Отмена lifespan-sweep не останавливает работу в пуле потоков — комментарий обещает больше, чем есть

`lifespan` отменяет задачу и ждёт её (`api.py:1070-1075`) с комментарием «Cancelled
before shutdown so a sweep cannot start a drive on a closing store». Но
`run_in_threadpool` не прерывает уже запущенную функцию: отмена снимает только `await`.
Проверено (/tmp/repro_threadpool_cancel.py): задача отменена, а `slow_sweep` завершился
через 0.5 с уже после отмены. Значит sweep, вошедший в `sweep_stalled_sessions` перед
`service.shutdown()`/`store.close()`, может дослать drive на закрытом store —
исключение уйдёт в отсоединённый поток (RuntimeError из `executor.submit` после shutdown;
`_redrive_running` ловит только `ValueError`, `orchestration.py:685-690`). Окно узкое,
последствия — шум в логах, но гарантия из комментария неверна.

### P3-5. `aria-modal` без focus-trap остался в соседних модалках

DataPicker получил trap/возврат фокуса (`webapp/src/components/DataPicker.tsx:51-84`), но
точно такой же дефект остался в:
- `webapp/src/views/ArtifactsPanel.tsx:118-137` — `aria-modal`, фокус не переносится,
  Tab ходит по фону, фокус не возвращается;
- `webapp/src/views/SkillsView.tsx:144-165, 248-268` — то же;
- `webapp/src/components/transcript/AgentChain.tsx:196-221` — фокус переносится на кнопку
  закрытия, но Tab не заперт.
Аудит формулировал находку только про DataPicker, поэтому формально это «пропущенное место»,
а не недоделка: один и тот же класс дефекта остался в трёх диалогах.

### P3-6. AST-гард «ни один модуль не запускает Nextflow» покрывает не все способы

`process_launch_violations` (`tests/test_single_execution_path.py:360-392`) знает
`subprocess.{run,Popen,call,check_call,check_output}` и `os.{system,popen}`. Не покрыты
`os.execv/execvp/execve`, `os.spawn*/posix_spawn`, `asyncio.create_subprocess_exec`, а
также конкатенация литералов `["next" + "flow"]`. Имя теста
(`test_no_production_module_launches_nextflow_outside_the_execution_layer`) обещает больше,
чем проверяет. Живых нарушений в дереве нет — это пробел гарда, а не текущий баг.

### P3-7. Мелочи

- `_redrive_running` docstring: «A submit that cannot start fails the session»
  (`orchestration.py:670-676`) — `executor.submit` после shutdown бросает
  `RuntimeError`, а ловится только `ValueError`, поэтому сессия не помечается failed.
- Два независимых sweep (worker и lifespan API) могут одновременно выбрать одну сессию;
  второй `_submit` перезапишет `_futures[session_id]` и вызовет
  `self._pause_requested.discard(session_id)` (`orchestration.py:947-952`) — узкая гонка,
  в которой пауза оператора может быть потеряна (нужен одновременно running + отсутствие
  lease + pause в том же окне).
- Biome: `useSemanticElements`, `noStaticElementInteractions`, `noAutofocus` выключены,
  `useExhaustiveDependencies` понижен до warn (`biome.json:19-34`,
  `webapp/biome.json:30-45`). Гейт не бессмыслен (recommended остаётся), но именно класс
  «кликабельный div», который правили в этом же наборе, линтером не гейтится.

## Недоделки и ложные заявления

| Заявление (`05-consolidated-audit.md`) | Что на самом деле |
|---|---|
| P1-4 «исправлено … 4 теста; Vite-dev и curl работают» | Работает только при заданном креденшеле; в дефолтном режиме проверок нет вовсе (P1-1 выше). Тесты используют `api_token="s3cret"`. |
| P1-3 «кэш 30 с, шторма проб нет» | Ошибки не кэшируются, single-flight нет; docstring прямо противоречит коду (P2-1). |
| P2-11 «`ok` остаётся false; пустой журнал — не доказательство» | Для «ключ есть, строк нет» — `ok=true` (P2-2). |
| P2-6 «409 без `acknowledge_unverified`» | Верно на API, но в SPA пути подтверждения нет — операторский сценарий сломан (P2-4). |
| P1-2 «тик в worker_loop и в lifespan API (для `--no-worker`)» | Тик в API создаётся всегда, а не только для `--no-worker`, и обходит `LOOM_RESUME_ON_START=0` (P2-5). |
| P2-1 «`RESERVED_OUTPUT`: служебные файлы отсекаются» | Регистрозависимо; на macOS/NTFS `RUNNER.LOG` проходит (P3-3). |
| P2-17 «focus-trap» | Сделан только в DataPicker; три других `aria-modal` без trap (P3-5). |
| «каждый фикс сопровождён регрессионным тестом, который падал на старом коде» | Из 4 новых тестов idle 3 (`three_idle_steps…`, `four_idle_steps…` и nudge) проходят и на старом коде; различают только два батчевых. |

Отдельно: `README`/конфиг описывают `LOOM_ALLOWED_HOSTS` как решение для same-host прокси,
не упоминая обязательное сохранение Host — при переписывании Host все мутирующие запросы
получают 403 (P2-3).

## Риски и краевые случаи

- **Sweep против только что отменённой/приостановленной сессии.** Отмена защищена:
  `_execute_inner` проверяет `_is_cancelled` (in-memory флаг или статус) до claim'а, а
  `recover_session` отвергает терминальный статус (`recovery.py:178-186`). Пауза защищена
  только тем, что у локального drive живой lease; окно «submit → claim» теоретически
  позволяет sweep'у снять `_pause_requested` (P3-7). Теста на «sweep не поднимает
  cancelled/paused» нет.
- **Живой lease иного владельца.** `sessions_with_lapsed_lease` (`store.py:1924-1946`)
  корректен: `LEFT JOIN` + `l.session_id IS NULL OR l.expires_at <= now`, ISO-строки
  сравниваются лексикографически в одном формате (`_now`/`_expires_at`,
  `schema.py:807-816`). Живой чужой lease не трогается (тест есть).
- **Слоты.** Sweep идёт мимо `run_once`/`_max_concurrent_runs`, но перезапускает сессии,
  которые уже посчитаны в `running` (`worker.py:90-100`), поэтому лимит не превышается.
  Executor получает поток на сессию; при массовом крахе это N потоков разом — ограничения
  на размер этой пачки нет.
- **Bounded SSE-очередь.** Durable-кадры действительно переигрываются: `_next_events`
  опрашивает стор **до** очереди на каждой итерации (`events.py:554-575`), а курсор
  двигают только выданные события. Эфимерные `answer_delta` при drop-oldest теряются —
  это задокументировано и восстанавливается финальным сообщением из журнала.
- **`_LAUNCH_ENV_LOCK`.** Вложенных захватов нет (`_launched_environment` вызывается
  ровно в одном месте, `nextflow_runner.py:954`), `Lock` не реентерабелен, но и не
  нужен; дедлока нет. Лок держится на время `run_pipeline` — а это не только `Popen`:
  `validate_params`, `validate_inputs` (stat файлов), `build_params_file` (запись),
  `mkdir` (`loom/runner/nextflow.py:149-176`). Комментарий «covers validation plus the
  fork» честен, но параллелизм запусков сериализуется на всю валидацию, а не на форк.
- **`/pipelines/{name}/estimate`.** Порядок маршрутов безопасен: `/pipelines/catalog`
  объявлен раньше (`api.py:1594`), `/pipelines/{name}/estimate` (`api.py:1741`)
  трёхсегментный и ни с чем не конфликтует; `GET /pipelines/{name}` нет. Типы совпадают с
  `PipelineEstimate` (`webapp/src/api/types.ts:456-469`): `seconds_*` — float (samples
  уже float), `resources` — int (`ResourcesSpec.cpus/memory_gb: int`,
  `loader.py:146-147`), `resources=None` возможен (`loader.py:172`). История берётся из
  `done`+`failed` (`store.py:1463-1478`) — «finished runs» в ответе честно.
- **`/ready` TTL и установка nextflow.** Успех кэшируется на 30 с: удаление бинаря
  отражается с задержкой до 30 с (приемлемо); ключ кэша — `nextflow_path` (у
  `NextflowConfig` поле есть, `config.py:54`), поэтому смена пути не отдаёт чужой
  результат. Исключение не кэшируется (P2-1).
- **`promotion_readiness`.** Плейсхолдеры ловятся только по `*`/`?`
  (`on_demand.py:289-291`); шаблон вида `{sample}` пройдёт. Непустые, но чужие/битые
  thresholds тоже пройдут — проверяется только «не пусто». Для типа анализа без метрик
  (`metrics_for(...) == []`) порог не требуется — это согласовано с
  `request_pipeline`, который предупреждает так же (`on_demand.py:206-214`).
- **`TERMINAL_STATUSES`.** Единый frozenset (`store.py:60-68`) подставлен в
  `cancel_if_active` через `?`-плейсхолдеры (число и значения из одного объекта) и в
  `batch.cancel_batch`; `refused` теперь терминален везде. `AuditChainStatus` получил
  поле с дефолтом в конце (`audit.py:108-114`) — все конструкторы в коде именованные,
  позиционная совместимость сохранена.

## Тестовые пробелы

1. **Дефолтный (без креденшела) путь `verify_token`** не покрыт ни одним тестом — из-за
   этого P1-1 и остался незамеченным. Нужен тест «без токена и пароля Host: evil.example →
   403».
2. **`/ready` при ошибке пробы** не проверяется (только успешный кэш); именно поэтому
   ложный docstring не поймали.
3. **`/audit/verify` при ключе и пустом журнале** не покрыт (тест проверяет только «ключа
   нет»).
4. **Sweep vs cancelled/paused**: нет теста, что sweep не поднимает только что отменённую
   или приостановленную сессию (есть только «живой чужой lease»).
5. **Отмена lifespan-sweep**: `test_lifespan_retries_a_stalled_session` использует
   мгновенный фейк и проверяет только «после shutdown тиков нет»; гонку с
   `run_in_threadpool` (P3-4) он поймать не может.
6. **Bounded SSE-очередь**: тест проверяет `qsize` и первый payload, но не то, что
   выброшенный durable-кадр доезжает из стора (проверяется только кодом; я проверил
   вручную — 316/316 по порядку).
7. **axe «не вакуумный» тест** (`interactions.spec.ts:405-431`) заново конфигурирует
   `AxeBuilder` вместо вызова `audit()` из `ui.spec.ts`; если сломается именно обвязка
   `ui.spec.ts` (теги/вызов), тест останется зелёным.
8. **Idle-тесты**: `test_three_idle_steps_nudge_and_do_not_halt` и
   `test_four_idle_steps_halt…` проходят и на старом per-call коде — регрессионными для
   P1-1 являются только два батчевых теста.
9. Нет теста на регистронезависимый обход denylist (P3-3) и на `Host: localhost.`/
   `Sec-Fetch-Site: same-site` (P3-2).

## Что проверено и в порядке

- **idle по шагам** (`loop.py:575,729`): единственная точка инкремента; все выходы хода
  либо возвращают/бросают (cancel, `ApprovalRequired`, `QuestionRequired`, loop-halt,
  budget/error) до инкремента, либо доходят до него ровно один раз. Задвоения нет,
  «заморозки» счётчика нет: каждый завершённый ход без свежего артефакта даёт +1, лестница
  halts на 4 при `no_progress_window=3` — nudge достижим (`guardrails.py:142-170`).
- **Recovery sweep**: `sessions_with_lapsed_lease` (NULL/просроченный/живой lease),
  `sweep_stalled_sessions`/`_redrive_running` (in-process guard, идемпотентность,
  `_is_cancelled` + терминальный отказ в `recover_session`), тик в worker и API; тесты
  store/queue/runner_service/api проходят (106 + 142 точечных тестов).
- **`/pipelines/{name}/estimate`**: маршрут, порядок, типы, пустая история, медиана,
  ресурсы; `docs/api-index.md` пересобран (`ci/check_api_docs.py`, 99 маршрутов, файл в
  синхроне).
- **Bounded-очередь событий**: durable-кадры переигрываются, порядок сохранён (репро
  316/316), глобальная очередь не блокирует публикатора.
- **`RESERVED_OUTPUT`**: точные имена отсекаются, `results/trace.txt` проходит, симлинк
  резолвится и ловится (репро).
- **`_LAUNCH_ENV_LOCK` для `env=None`**: вложенности нет, дедлока нет, тест
  `test_a_step_without_an_environment_never_sees_another_steps_prefix` доказывает
  отсутствие утечки префикса.
- **`TERMINAL_STATUSES`/`refused`**, `AuditChainStatus.empty` (совместимость
  конструкторов), метрика `gauge`, `DIALOG_HEADROOM`/`TERMINAL_STATUSES` в
  `loom.core.config`/`loom.store` — импорт `loom.queue` больше не тянет
  `loom.server` (проверено `sys.modules`).
- **axe-гейт**: инлайновый `toEqual("")` настоящий (удалённые снапшоты были пустыми,
  `--ignore-snapshots` больше не маскирует); `interactions.spec.ts` доказывает, что axe
  видит нарушение.
- **HitlCard**: второе нажатие только для `effect_approval`/`verified_without_exit_code`/
  `interrupted_run`, клик по кнопке — мгновенный, `isTypingTarget` и модалки исключены,
  подсказка в `aria-live`; законный одношаговый approve сохранён.
- **DataPicker**: focus-in, Tab-цикл, Escape, возврат фокуса на триггер (тест проходит).
- **appStore/sse**: `replay_gap` обрабатывается до seq-фильтра и не глушится дедупом,
  `epoch` объявляется один раз и только при смене, `onClose` ровно один.
- **Vite proxy**: все 7 добавленных префиксов — реальные маршруты; конфликта с SPA нет
  (вид — локальный state, URL остаётся `/`/`#/s/...`).
- **Документация**: R через `Rscript` действительно под sandbox-политикой
  (`core/utils.py:135-172`, `core/execution.py:398-404`); 30-минутный HITL-таймаут
  (`config.py:282,552-556`); `LOOM_RUN_TIMEOUT_SECONDS` (`config.py:350`); Python 3.13 в
  CI-матрице и `pyproject`; `pilot.md` честно помечает нереализованное как план.
