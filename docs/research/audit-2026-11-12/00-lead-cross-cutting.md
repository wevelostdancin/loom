# Аудит: сквозные проверки Lead (безопасность, деплой, архитектура, живые пробы)

Дата: 2026-11-12. Аудитор: Lead. Только чтение; исходники не менялись. Все пробы — на живом
сервере, поднятом из этого checkout (`uv run loom serve`, временные БД/каталоги в /tmp), либо
программно на реальном коде.

## Что проверено и работает (положительные доказательства)

1. **Аутентификация покрывает весь API.** Построил приложение и обошёл дерево маршрутов:
   61 APIRoute, из них без зависимости `verify_token` только 4 — `GET /`, `GET /{path:path}`
   (SPA-шелл) и `GET /health`, `GET /ready`. Ни одной забытой ручки нет.
2. **Fail-closed bind.** `loom serve --host 0.0.0.0` без токена и без пароля отказывает:
   "refusing to bind the API to '0.0.0.0' without authentication".
3. **Path traversal закрыт.** Пробы `--path-as-is`: `/../loom/server/auth.py`, `/..%2f..%2fetc%2fpasswd`,
   `/%2e%2e/...`, `/assets/../../pyproject.toml`, `/.env`, `/auth.json` → 404 или SPA-шелл,
   ни один файл не отдан. Пробы session-id `..%2F..`, `%2e%2e%2f`, `..%00` на
   `/sessions/{id}/{report,export,facts,pending,cost}` → 404 (маршрут не матчится либо
   существование сессии проверяется до файловых операций).
4. **HMAC-цепочка аудита действительно ловит подделку.** Живая проба: 3 строки → verify ok;
   `UPDATE audit SET detail='forged' WHERE id=2` → `ok=False, broken_at=2,
   reason='row 2 does not match its HMAC'`. Ключ создаётся с режимом 0600. Заявление README
   («tamper-evident, not tamper-proof») честное.
5. **Песочница не отдаёт секреты через окружение.** Дочерний процесс стартует с явным allowlist
   env (`PATH`, `HOME`, `TMPDIR`, `MPLCONFIGDIR`, `MPLBACKEND`, `PYTHONNOUSERSITE`,
   `PYTHONDONTWRITEBYTECODE`, `LANG`) — `ANTHROPIC_API_KEY`/`LOOM_API_TOKEN` в песочницу не
   попадают (`loom/core/sandbox.py:252-261`). Плюс rlimits и audit hook; `Path.resolve()`
   перед проверкой пути закрывает symlink-escape.
6. **Гарды репозитория проходят:** `python ci/check_api_docs.py --check` → «OK: docs/api-index.md
   is up to date (98 routes)»; `python ci/check_forbidden_deps.py` → OK.
7. **CI действительно запускает настоящий Nextflow.** Моя гипотеза «e2e на фикстуре — это фейк» была
   ОПРОВЕРГНУТА: job `docker` (.github/workflows/regression.yml:266-275) собирает образ и гоняет
   `loom reproduce examples/synthetic-rnaseq/paper.yaml --profile local` на реальном Nextflow
   внутри контейнера. Локально без Nextflow/Docker этот путь не проверить — но в CI он есть.
8. **README про «curated five-pipeline core» точен:** core-тир ровно 5
   (ampliseq-16s-soil, fetchngs, qc-fastq, rnaseq-de-rice, sarek), всего в реестре 13, из них
   draft: bacass, funcscan, mlst.
9. **`loom doctor` честен:** 3 блокера на этой машине (nextflow, docker, references с
   PLACEHOLDER-чексуммами), и это ровно те ограничения, что записаны в README.
10. **Сторож «единственный путь исполнения» — не декорация.** `tests/test_single_execution_path.py`
    читает AST всего `loom/`, а не мокает рантайм; перечень удалённых модулей и запрещённых
    символов поддержан.

## Находки Lead

### P1-S1. Любой сайт может дёргать локальный API: нет проверки Host и нет Origin-проверки на loopback-пути

**Где:** `loom/server/api.py:1148-1180` (`verify_token`: `if request_is_loopback(request): return`
стоит ДО проверок cookie/Origin), CORS-мидлвари нет.

**Доказательство (живой сервер, loopback, без пароля):**

```
curl -X POST -H 'Origin: http://evil.example' http://127.0.0.1:18471/system/drain
-> 200 {"draining":true,"active_sessions":0}
curl -X POST -H 'Sec-Fetch-Site: cross-site' -H 'Origin: https://evil.example' .../system/drain
-> 200
curl -H 'Host: evil.example' http://127.0.0.1:18471/sessions
-> 200 {"items":[],...}
curl -H 'Host: evil.example' http://127.0.0.1:18471/audit/verify
-> 200
```

**Влияние:** две независимые проблемы.
(а) CSRF на loopback: браузер шлёт simple-request (POST без тела / text/plain) без preflight,
проверки Origin на loopback-пути нет → чужой сайт может выполнить `POST /system/drain`
и `POST /batch/{id}/cancel` (id не угадать, но drain — без параметров).
(б) DNS-rebinding: allowlist'а Host нет, поэтому домен злоумышленника, резолвящийся в 127.0.0.1,
для браузера остаётся same-origin → доступен ВЕСЬ API, включая чтение сессий, отчётов и аудита,
и создание новых сессий. Именно этот сценарий README не покрывает: там сказано «loopback открыт»,
но не сказано «любой сайт может им пользоваться».

**Минимальная защита:** allowlist Host (`localhost`, `127.0.0.1`, `[::1]`, плюс явный
`LOOM_ALLOWED_HOSTS`) и проверка `Origin`/`Sec-Fetch-Site` для небезопасных методов
независимо от loopback (для same-origin SPA это ничего не ломает).

### P1-S2. `GET /ready` блокирует event loop: неаутентифицированный запрос замораживает весь API

**Где:** `loom/server/api.py:1304-1327` — `async def ready()` вызывает синхронный
`check_nextflow()` (`loom/runner/nextflow.py:405-426`: `subprocess.run([binary,'-version'], timeout=60)`),
без кэша и без `run_in_threadpool`.

**Доказательство (живой сервер с подставным `nextflow`, который спит 3 с):**

```
health (idle)                     0.013 s
ready (3 s sleep)                 3.040 s
health во время ready             2.728 s   <- loop заблокирован
3 конкурентных ready             9.065 / 9.065 / 3.031 s
health во время 3x ready          8.560 s   <- весь API стоит 8.5 с
```

**Влияние:** `/ready` — единственная ручка без auth, которая делает дорогую синхронную работу.
С установленным Nextflow каждый вызов — это запуск JVM (1-3 с), в течение которых не отвечает
ничто: ни `/health`, ни SSE-стримы, ни очередь. Мониторинг, дергающий `/ready` каждые 10 с,
превращается в постоянные фризы; один клиент может положить API серией запросов.
Хорошая новость: compose-healthcheck использует `/health`, а не `/ready`
(`docker-compose.yml`), поэтому контейнер не флапает — но README рекомендует проверять
готовность именно через `/ready`.

**Исправление:** `await run_in_threadpool(check_nextflow, ...)` + короткий TTL-кэш результата
(например 30 с) или отдельный дешёвый `/ready` без запуска бинаря.

### P2-A1. Инверсия слоёв: `loom.queue` импортирует `loom.server`, а пакеты образуют циклы

**Доказательство (AST-обход всех `loom/*.py`):**

```
loom.queue.worker -> loom.server.runner_service.SessionRunnerService
loom.queue.batch  -> loom.server.runner_service.SessionRunnerService
```

Пакетный граф (не только эти рёбра): `registry -> explore -> provenance -> registry`,
`agent -> provenance -> agent`, `provenance -> execution -> agent -> provenance`,
`server -> queue -> server`. `loom.store` действительно чист («kernel layer, importing nothing
from loom.server») — это заявление README выполняется.

**Влияние:** очередь (инфраструктура) зависит от серверного слоя, т.е. «ядро» нельзя
переиспользовать без FastAPI-сервиса; циклические пакеты работают только за счёт ленивых
импортов внутри функций, что делает порядок инициализации хрупким и мешает выделению модулей.
Это архитектурный долг, не баг.

### P2-A2. Два QC-пайплайна меряют одно и то же с разными порогами

**Где:** `pipelines/qc-fastq/pipeline.yaml` (`tier: core`, селектор-кандидат) и
`pipelines/fastq-qc-local/pipeline.yaml` (`tier: optional`, шаг синтетической цепочки),
разные реализации (`bin/qc_fastq.py` vs `pipelines/local/fastq_qc.nf`).

**Что не так:** оба объявляют metric key `q30_fraction_min`, но с разными значениями —
**0.8** у `qc-fastq` и **0.85** у `fastq-qc-local`; плюс `qc-fastq` дополнительно объявляет
`duplication_rate_max: 0.5`, которого у второго нет.

**Влияние:** один и тот же FASTQ может получить `qc_pass` по одному пайплайну и `qc_warn`/`qc_fail`
по другому. Для платформы, чья ценность — «verdict как доказательство», это скрытая
несогласованность evidence: вердикт зависит от выбора пайплайна, а не от данных. Нужен один
источник порогов (общий metric-профиль) или явное разделение metric keys.

## Чего я НЕ подтвердил (опровергнутые собственные гипотезы)

- «E2E на синтетической фикстуре — фейк, Nextflow в CI не запускается» — **опровергнуто**
  (job `docker`, regression.yml:266-275).
- «`/docs` и `/openapi.json` открыты наружу» — открыты только когда `api_token` не задан
  (`api.py:1080`), и это loopback-режим; при токене ручки отключаются.
- «`_next_events` (store-first) даёт пользователю обрезанный текст» — **опровергнуто webapp-аудитором**:
  инверсия на проводе есть, но клиент гасит запоздавшие дельты (`appStore.ts:997,1007-1010`),
  полный текст приходит durable-событием `assistant`. Остаётся узкое окно фантомного draft при
  подключении к сессии посреди ответа (P2, см. 03-webapp.md).
- «Двухпользовательская изоляция» — не применимо: модель однооператорная, RBAC нет, README это
  прямо заявляет (`LOOM_ACTOR` — атрибуция, не аутентификация).

### Уточнение к P1-S1: какие ручки достижимы cross-site без preflight

Перебрал дерево маршрутов и `body_field`: **13 POST-ручек не имеют тела**, значит браузер
отправит их как simple-request без preflight (никаких CORS-барьеров):

```
/system/drain                                  /sessions/{id}/goal/pause
/pipelines/{name}/approve                      /sessions/{id}/goal/resume
/pipelines/{name}/promote                      /sessions/{id}/runs/{run_id}/cancel
/sessions/{id}/pause                           /sessions/{id}/runs/{run_id}/accept
/sessions/{id}/resume                          /batch/{id}/cancel
/sessions/{id}/rewind                          /corpus/promote/{proposal_id}/approve
/sessions/{id}/goal/close
```

Остальные 13 POST требуют JSON-тела и отсекаются preflight'ом. Наиболее чувствительные из
достижимых — `/pipelines/{name}/approve|promote` (одобрение/промоушен драфта пайплайна в реестр)
и `/corpus/promote/{id}/approve`. Идентификаторы сессий/батчей — uuid, их не угадать; но
при DNS-rebinding (см. выше, allowlist'а Host нет) атакующий читает `GET /sessions` и получает
их, после чего весь набор становится доступен.
