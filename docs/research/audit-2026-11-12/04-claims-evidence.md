# Аудит: заявления против реальности + полный прогон гейта

**Аудитор:** claims-evidence (task-4)
**Дата:** 2026-11-12
**Дерево:** `aa0ab13b88c1502f4b26285135017b544c7f3282`, `git status --porcelain` пуст (проверено до запуска гейта)
**Режим:** только чтение; изменён единственный файл — этот отчёт.

## Вердикт

Полный гейт зелёный и честный по цифрам: ruff/format/mypy проходят, pytest — **2992 passed, 9 skipped, 0 failed**, покрытие **86.11%** при пороге 82% (643.61 s). Заявленные «пять core-пайплайнов» реально пять и реально `tier=core, status=approved`; RO-Crate 1.1, HMAC-цепочка аудита, export-zip, reference-pinning, SSE-replay, resumable uploads — проверены и работают. После второго круга (см. «Круг 2») картина уточнена. Одно пользовательское заявление **ложно**: «Projection of historical runtime ranges per pipeline» не работает вообще — SPA зовёт несуществующий маршрут `/pipelines/{name}/estimate`, панель навсегда показывает «Нет истории». Второе моё обвинение (авто-отмена) понижено до **P2**: README:1528 говорит о wall-clock cap прогона (`LOOM_RUN_TIMEOUT_SECONDS`, по умолчанию «no limit»), а README:1116-1117 — о четырёх graph-гейтах, которые действительно не истекают; 30-минутное истечение касается только `effect_approval`/`agent_question` и просто не оговорено. Дополнительно **подтверждены два чужих P1**: NO_PROGRESS-ладдер считает вызовы, а не шаги, и recovery после жёсткого падения блокируется lease TTL 300 с. Плюс «core = production-readiness promise» ничем не защищено: два POST переводят пустой черновик в selector-visible core. Остальное — расхождения доков с кодом (self-healing, R, Makefile, pilot.md), не ломающие рантайм.

---

## Баги

### P1-1. `GET /pipelines/{name}/estimate` не существует — «projection of historical runtime ranges per pipeline» не работает

**Что:** README (Features) заявляет «Projection of historical runtime ranges per pipeline» (README.md:221). SPA зовёт этот эндпоинт на каждое выделение пайплайна, сервер его не имеет.

**Где/доказательство:**
- `webapp/src/api/client.ts:279-280` — `estimate: (name) => request<PipelineEstimate>("/pipelines/" + encodeURIComponent(name) + "/estimate")`.
- `webapp/src/views/PipelinesView.tsx:167-188` — `useEffect` вызывает `api.estimate(selected.name)`, а `.catch(() => setEstimate(null))` **молча** прячет ошибку.
- `webapp/src/views/PipelinesView.tsx:462-471` — при `estimate === null` панель всегда печатает «Нет истории — первый запуск, оценка недоступна»; `:479-483` — «Ресурсы манифеста: не указаны» (тот же объект estimate).
- Серверных маршрутов `/pipelines/*` ровно пять: `loom/server/api.py:1380` (`/pipelines`), `:1389` (`/pipelines/catalog`), `:1415` (`/pipelines/requests`), `:1462` (approve), `:1488` (promote). В `docs/api-index.md` (98 маршрутов, сгенерирован из кода) `estimate` отсутствует: `grep -n estimate docs/api-index.md` → пусто.
- Данные для фичи в хранилище есть, но никем не читаются: `loom/store/store.py:1455 estimate_for_pipeline()` — `grep -rn estimate_for_pipeline` даёт **единственное** совпадение (само определение).

**Влияние:** заявленная фича не существует; UI постоянно врёт «первый запуск» даже при истории, а строка ресурсов манифеста не показывается никогда. Ошибка не видна ни в unit-, ни в visual-тестах: сцена `pipelines` (`webapp/tests/visual/ui.spec.ts:59`, `light.spec.ts:14`) только ждёт текст «rnaseq-de», не выделяя строку; в стабе `webapp/tests/visual/support/api.ts` маршрут попал бы в `unhandled` (404) только при клике.

**Как воспроизвести (проверено фактически через `fastapi.testclient.TestClient` на реальном `create_app`):**
```
GET /pipelines/qc-fastq/estimate -> status: 404
content-type: application/json
body: {"detail":"not found"}
GET /pipelines                 -> status: 200, entries: 14
```
(SPA-fallback `/{path:path}` не маскирует: `pipelines` входит в `_API_PREFIXES`, `loom/server/web_ui.py:88-111,1043-1054`.) В UI: Пайплайны → выбрать любой пайплайн → «Нет истории — первый запуск».

### P1-2 (круг 2: PARTIAL → P2). README: «no timer-driven escalation and no auto-cancel» — неполно, а не ложно

> **Исправление после второго круга:** утверждение README:1528 «Auto-cancel on timeout is opt-in and off by default» относится к wall-clock cap прогона (`LOOM_RUN_TIMEOUT_SECONDS`, default `None`/«no limit», README:792, `loom/core/config.py:84`) и **верно**. README:1116-1117 стоит в секции четырёх **graph**-гейтов, которые действительно не истекают (`EXPIRABLE_HITL_TYPES` их не содержит). Ложным остаётся только неоговорённое умолчание: `effect_approval`/`agent_question` тоже паркуют сессию в `waiting_hitl`/«Ждут меня» и истекают через 30 минут. Severity понижена до **P2** (оператор удивится авто-reject'у, данные не теряются). Ниже — исходная формулировка, сохранённая для истории.

**Что:** README дважды утверждает отсутствие авто-отмены:
- README.md:1116-1117: «There is no timer-driven escalation and no auto-cancel: a waiting run stays waiting until a human decides.»
- README.md:1528: «Auto-cancel on timeout is opt-in and off by default.»

Код делает ровно наоборот: по умолчанию **30 минут**, и очередь автоматически отклоняет незакрытые гейты.

**Где/доказательство:**
- `loom/core/config.py:259`: `agent_approval_timeout_minutes: int = 30` (не 0).
- `loom/server/orchestration.py:77`: `EXPIRABLE_HITL_TYPES = frozenset({"effect_approval", "agent_question"})`.
- `loom/server/orchestration.py:384-430`: `expire_stale_pending()` через `self.reject(...)` закрывает просроченные гейты, пишет `warning` с кодом `approval_timeout` и audit-строку.
- `loom/queue/worker.py:196-254`: `_expire_stale_pending(service)` вызывается в цикле воркера, первый проход — сразу при старте.
- Тесты фиксируют это поведение: `tests/test_approval_timeout.py:26-27` (`AFTER_TIMEOUT_S = 31 * 60`, «past the default 30-minute timeout»), `:75` и далее.
- Внутреннее противоречие: `docs/agent-auto.md:435` прямо документирует «по умолчанию 30, `0` — выключено». То есть README противоречит и коду, и собственной документации.

**Влияние:** оператор, оставивший effect-approval или вопрос агента без ответа, через 30 минут получит автоматический **reject**: прогон продолжится с отказом, а в журнале появится «истёк таймаут ожидания оператора». Для платформы, продающей «a paused run cannot be forgotten», это важное расхождение: поведение есть, но заявлено обратное. Recovery-гейты (interrupted_run, verified_without_exit_code, QC, admission) действительно не истекают — это единственная часть заявления, которая верна.

**Как воспроизвести:** `tests/test_approval_timeout.py` (зелёные) + `grep -n 'agent_approval_timeout_minutes' loom/core/config.py`; либо поднять сессию с effect-approval и подождать 31 мин / вызвать `service.expire_stale_pending(now=time.time()+31*60)`.

### P2-1. «Self-healing: missing index and version-mismatch strategies» — таких стратегий нет

**Что:** README.md:171 «Self-healing v0: memory doubling up to 64 GB, missing index and version-mismatch strategies»; README.md:100-101 «common failures (out of memory, missing index, version mismatch) are retried automatically».

**Доказательство:** `loom/healing/strategies.py:311-315` — `DEFAULT_STRATEGIES: tuple[Strategy, ...] = (OOMStrategy(),)`; комментарий рядом: «Strategy loop order (WP4): OOM only. A second deterministic strategy would have to prove its remedy from the log tail». Классов MissingIndex/VersionMismatch нет: `grep -rn 'class .*Strategy' loom/healing/` → только `Strategy` (Protocol) и `OOMStrategy`. `loom/healing/__init__.py:6-8` подтверждает: OOM — «the only failure with a deterministic remedy». README сам себе противоречит: строкой 150 заявляет «the one deterministic repair (OOM memory doubling)».

**Влияние:** пользователь ожидает авто-лечение отсутствующего индекса/несовпадения версий; на деле такой сбой уходит агенту/человеку. Классификация и память о сбоях (`healing/patterns.py`) есть, детерминированного ремонта — нет. P2 (док).

### P2-2. Core-тир не защищён: два POST продвигают пустой черновик в selector-visible core

**Что:** README.md:1191-1193: «A pipeline is production-ready only when it has an owner, a pinned reference (where applicable), calibrated thresholds, verified expected outputs and a known-good run»; `tests/test_pipeline_manifests.py:42-45`: «Core is a production-readiness promise». Промоушен ничего из этого не проверяет.

**Доказательство:** `loom/registry/on_demand.py:262-280 promote_pipeline()` проверяет только `spec.status == "approved"` и делает `model_copy(update={"tier": "core"})`; маршрут `loom/server/api.py:1487-1511` — тонкая обёртка. Воспроизведено в temp-реестре:

```
request_pipeline(root, "nf-core/rnaseq", organism_scope=["Solanum_lycopersicum"])
approve_pipeline(root, "rnaseq")   # tier=optional, thresholds={}
promote_pipeline(root, "rnaseq")   # tier=core, selector_visible=True, thresholds={}
RegistryIndex(root).entries() -> ['rnaseq']
```

То есть core-пайплайн с пустыми thresholds и placeholder expected_outputs (`results/multiqc/*.html`) становится кандидатом селектора агента. Проверка `test_core_registry_is_curated_and_selector_ready` смотрит только на закоммиченные `pipelines/*/pipeline.yaml`, а не на путь промоушена.

**Влияние:** «curated core» — это соглашение, а не инвариант: любой approved-draft (в т.ч. созданный через `POST /pipelines/requests`) можно поднять в core одним запросом, и агент начнёт его выбирать. P2 (архитектурная слабость/ложная гарантия).

### P2-3. `make test`, `make eval`, `make lint` не работают в документированном окружении

**Что:** README (Repository layout) рекламирует `Makefile # init / up / down / logs / check / open / test / lint`, `docs/evals.md:10` советует `make eval` как первую команду. Цели используют глобальный `python3`, а AGENTS.md требует `uv run --frozen`.

**Доказательство:** `Makefile:37-45` — `python3 -m pytest -q`, `python3 -m pytest evals -q`, `python3 -m ruff ...`. На этой машине (контракт из глобального AGENTS.md: `python3 → ~/miniforge3/bin/python3`):
```
$ python3 -m pytest --version
/Users/vitalypesnev/miniforge3/bin/python3: No module named pytest
$ python3 -m ruff --version
/Users/vitalypesnev/miniforge3/bin/python3: No module named ruff
```
То есть `make test`/`make eval`/`make lint` падают; в окружении, где pytest случайно установлен глобально, они проверяли бы не тот интерпретатор/зависимости (тихая ложноположительная проверка). `make hooks` при этом корректен (`uv run --frozen pre-commit`).

**Влияние:** документированные команды не работают; риск «зелёного» локального прогона не на том окружении. P2.

### P2-4. README: «R execution is not implemented» — исполнение R реализовано

**Что:** README.md:1167 и README.md:1538-1539: «R execution is not implemented». В коде есть полноценный путь Rscript.

**Доказательство:** `loom/core/utils.py:132-167` (`run_r_code` → `["Rscript", temp_file]` под тем же sandbox policy), `loom/core/execution.py:399-408` (диспетчер `#!R`), `loom/core/execution.py:6` (docstring «`#!R` → Rscript»), тесты `tests/test_execution.py:100-114` (пропускаются только из-за отсутствия Rscript). Проверено: `execute("#!R\ncat('hello')")` доходит до R-ветки и возвращает `Error running R code: execution is disabled by the sandbox policy` — т.е. путь есть и fail-closed по умолчанию (`allow_shell=False`), а не отсутствует.

**Влияние:** неверное утверждение о поверхности исполнения кода (в сторону «меньше, чем есть»). Практический риск низкий: по умолчанию R запрещён так же, как bash; но заявление в разделе «Code sandbox and QC» неверно и противоречит соседней фразе «Bash/R are disabled by default». P2.

### P2-5. Python 3.13 заявлен классификатором, но CI его не тестирует

**Доказательство:** `pyproject.toml:12` — classifier `Programming Language :: Python :: 3.13`; `requires-python = ">=3.11"`; матрица CI `.github/workflows/regression.yml:40` — `["3.11", "3.12"]`; README Requirements: «CI also tests 3.11» (про 3.13 молчит). Локальный `.venv` — **3.13.15**, и полный гейт на нём зелёный (это единственное фактическое покрытие 3.13).

**Влияние:** «поддерживается 3.13» не проверяется в CI; регрессия на 3.13 пройдёт незамеченной. P2 (риск).

### P2-6. `docs/pilot.md` (нормативная спека) описывает артефакты и модули, которых нет; `loom/provenance/verify/` — мёртвый код

**Доказательство:**
- `docs/pilot.md:77` требует артефакты `decision.json + verification.json + data-profile.json + reference.json + attestation.json + claims.json`; `grep -rn 'verification.json\|decision.json\|attestation.json\|claims.json' loom/ --include='*.py'` → **ни одного** совпадения.
- `docs/pilot.md:1052,1070` ссылается на `loom/provenance/verify/{digest,structural,rules}.py` и `loom/pilot/export.py`, `loom/pilot/share.py`; каталога `loom/pilot/` нет, `digest.py` нет.
- Пакет `loom/provenance/verify/` (multiqc/rules/structural) не импортируется ни одним продовым модулем: `grep -rn 'provenance.verify' loom/` → только `__init__.py` и docstring `cli/provenance_cmd.py:1`. `build_verification`/`evaluate_rules` вызываются только из `tests/test_verify.py`. README (Documentation) подаёт pilot.md как «the pilot contract».

**Влияние:** нормативный документ пилота описывает несуществующую систему; «self-checks for explore runs (D7)» не подключены ни к одному прогону. P2 (доки/мёртвый код), но важно для оценки готовности пилота: часть контракта не реализована.

### P2-7. AGENTS.md и CI расходятся: `eval-agent` не упомянут, локальный чек-лист его не запускает

**Доказательство:** `AGENTS.md:25`: «джобы `quality`, `guards`, `webapp`, `webapp-visual`, `docker`» — в CI есть шестая джоба `eval-agent` (`.github/workflows/regression.yml:215-235`, `pytest evals -q`), её нет в списке. Локальный чек-лист `AGENTS.md:14-23` не содержит ни `pytest evals`, ни `uv lock --check`, ни `npm run sync-tokens:check` — три вещи, которые CI проверяет. Сам README (CI table, строки 1447-1454) перечисляет `eval-agent` корректно.

**Влияние:** «локальные проверки совпадают с CI» (AGENTS.md:25) — неверно; правка, ломающая evals, пройдёт локальный чек-лист. P2 (процесс).

### Косметика

- README.md:1269 «Compose probes `/health` only» — у `worker` healthcheck `pgrep -f '[l]oom worker'` (`docker-compose.yml:145-146`), т.е. не `/health`; смысл (readiness не пробуется) верен.
- README.md:1009-1011 «Except for GET /health and GET /ready, a credential is required» — открыты также `/`, `/{path:path}`, `/auth/*` (`docs/api-index.md`, 10 open-маршрутов). Это необходимо, но формулировка неточна.
- `.github/workflows/regression.yml:67` комментарий «baseline ~83.5%» — реальный локальный baseline 86.11%.
- В реестре 14 манифестов: 5 core + 6 approved optional (annotate-*, fastq-*-local, pan-genome-roary) + 3 draft. README перечисляет только core и говорит «The current core is deliberately small» — optional-пайплайны не описаны нигде, кроме generic «Adding a pipeline».
- `loom/registry/catalog.py:9-11` сам признаёт, что версии каталога — снимок «latest release known when this file was written»; заявление README «their known release» честно, но данные могут отставать от upstream.

---

## Архитектурные слабости

1. **Мёртвые фичи в хранилище.** `SessionStore.estimate_for_pipeline` (store.py:1455) — без вызовов; таблица `share_links` и `create_share_link/find_share_link/list_share_links/revoke_share_links` (schema.py:288-296, store.py:1473-1511) не используются ни одним маршрутом (README честно говорит «no public share links», но код и схема миграций тянут неиспользуемую поверхность).
2. **Мёртвый пакет проверок.** `loom/provenance/verify/` (≈200 строк + 400 строк тестов) не подключён к продовому пути — см. P2-6. Либо это будущая фича, либо её надо удалить.
3. **«Guarantee by convention».** Промоушен в core без проверки readiness (P2-2) — единственный барьер между черновиком и агентом-селектором это человеческое «approve», а его же и можно вызвать через API.
4. **Покрытие критичных модулей ниже среднего** (см. таблицу ниже): `core/sandbox_worker.py` 40%, `core/execution.py` 55%, `core/utils.py` 56%. Часть — артефакт измерения: `sandbox_worker.py` исполняется как subprocess, а coverage не настроен на subprocess (`pyproject.toml` не задаёт `concurrency`/`patch`), поэтому 40% ≠ «не тестируется». Но `core/execution.py` (диспетчер Python/bash/R, таймауты) и `core/utils.py` (запуск subprocess, очистка секретов) — реальные дыры в самом чувствительном месте.
5. **Дублирование reference-логики.** `loom/references/pin.py` (CLI pin) и `loom/registry/references.py` (загрузка/resolve) плюс `loom/app/references.py` — три слоя вокруг одного реестра; работает, но README-схема репозитория упоминает только `references/`.

---

## Заявленный функционал: что реально работает / что нет

| Заявление | Где | Статус |
|---|---|---|
| «curated five-pipeline core (QC, data retrieval, RNA-seq, variant calling, 16S)» | README:20-21, 939-951 | **Работает**: `RegistryIndex()` → ровно 5 selector-visible: ampliseq-16s-soil, fetchngs, qc-fastq, rnaseq-de-rice, sarek; 0 ошибок загрузки |
| synthetic fixture «used for real end-to-end tests» | README:20-22, 1412-1422 | **Частично**: реальный Nextflow-пайплайн с расчётом из FASTQ (`examples/synthetic-rnaseq/registry/synthetic-rnaseq/main.nf`), но pytest его не запускает (только консистентность, `tests/test_synthetic_pipeline_fixture.py:3-5`); реальный прогон — только docker-джоба CI, локально не проверяемо (нет Nextflow/JVM/Docker) |
| RO-Crate 1.1 | README:102, 197, 1133 | **Работает**: context/conformsTo 1.1 (`provenance/etl.py:46-52`), round-trip через `rocrate` 0.16.0 (тест `test_agent_provenance.py:394-410`, не скипается), независимый stdlib-валидатор `crate_check.py` |
| HMAC-цепочка аудита, `loom audit verify` | README:199-200, 1348-1358 | **Работает**: проверено на temp-DB — 3 строки verify ok; подмена detail → `broken_at=2`, «row 2 does not match its HMAC»; удаление ключа → `key missing`, не «clean»; ключ mode 0600 |
| Export zip с report/verdict/session/analysis/audit/RO-Crate/trace/README/manifest | README:1142-1145 | **Работает** по коду: `provenance/export.py:311-417` (все перечисленные члены + `journal/events.jsonl`, `workspace/`, SHA-256 manifest); audit-строка `session.export` есть (`server/system.py:181`) |
| `loom gc` только work-dirs завершённых прогонов, dry-run, `--days 7`, `--envs` | README:980, 1146-1153 | **Работает**: `gc.py:174-278` (terminal statuses, symlink/open-run protection), CLI `main.py:900-945` |
| Reference pinning: PLACEHOLDER блокирует запуск, `loom references` exit 1 | README:1201-1220 | **Работает**: `loom references` → 3/3 UNPINNED, exit 1; `--verify` → 6 PROBLEM, exit 1; `check_reference` отказывает на PLACEHOLDER (`runner/params.py:341-350`); 64-hex валидируется (`registry/references.py:86-101`) |
| SSE replay `Last-Event-ID`/`?after=`, keep-alive, `retry: 3000` | README:170, docs/api.md:452-489 | **Работает**: `server/api.py:2047-2103`, `events.py:453` |
| Resumable uploads с offset | README:211-213 | **Работает**: `server/uploads.py:265-325` (offset mismatch → 422 с «resume from N») |
| /metrics, JSON logs, X-Request-ID | README:222, 1272-1283 | **Работает**: `server/metrics.py`, `server/api.py:1274-1290`, 3 метрики как заявлено |
| /ready проверяет Nextflow/LLM/SQLite, /health всегда 200 | README:1263-1270 | **Работает**: `server/api.py:1300-1310`, `ReadyResponse` |
| Browser auth: setup/login/cookie/токен-ссылка/403/429 | README:1337-1345 | Не мой срез (state-server), но маршруты и `open/secure`-разметка в api-index совпадают с описанием |
| HITL: «paused run cannot be forgotten; no auto-cancel» | README:1113-1118 | **Ложно** в части auto-cancel (P1-2); inbox/«Ждут меня» существует |
| Self-healing: OOM + missing index + version mismatch | README:100-101, 171 | **Ложно** (P2-1) |
| Historical runtime ranges per pipeline | README:221 | **Не работает** (P1-1) |
| R execution не реализован | README:1167, 1538 | **Ложно** (P2-4) |
| `make test/eval/lint` | README:1500, docs/evals.md:10 | **Не работает** в документированном окружении (P2-3) |
| CI: quality/webapp/webapp-visual/guards/eval-agent/docker, все `uses` на SHA | README:1442-1460 | **Работает как заявлено**: 6 джоб, все 15 `uses:` — 40-hex SHA; `eval-agent` отсутствует только в AGENTS.md (P2-7) |
| `docs/api-index.md` генерится и проверяется в CI | README:1035-1037 | **Работает**: `python ci/check_api_docs.py --check` → OK, 98 routes; guard делает реальный AST-обход |
| `uv.lock` в синхроне, `uv lock --check` | README:1388-1391 | **Работает**: `uv lock --check` → exit 0, 138 packages |
| `.env.example` только плейсхолдеры | README:1365 | **Верно**: все ключи закомментированы, реальных секретов нет |
| `loom doctor` проверяет nextflow/java/docker/references/papers/SPA/sandbox/git/auth, exit 1 при блокере | README:976, 568-576 | **Работает**: на этой машине `ok:false`, exit 1 (нет nextflow/docker, references unpinned) |
| `analysis.yaml`: обязательны schema_version/session/inputs, unknown keys отвергаются, `follow_up` только null | README:1041-1045 | **Работает**: проверено CLI — unknown key → exit 1, `follow_up` non-null → «follow_up must be null in MVP», без inputs → exit 1 |
| `loom reproduce` exit 0/1/2 | README:1235-1236 | **Работает** по коду: `reproduce/run.py:283-294, 354-431` |
| `loom pipeline new` наследует пин и валиден сразу | README:1184-1193 | **Работает**: scaffold в temp-dir унаследовал `nf-core/rnaseq@3.14.0`, `loom validate` → ok |
| Corpus: гипотеза закрывается только с evidence + статистикой | README:178-181 | **Работает** и строже: `corpus/service.py:428-520`, требуется test/n>0/effect/p/confounders/negative_control |
| Skills: pin/require, required нельзя выключить | README:208-210 | **Работает**: `agent/skills_service.py:145-217` (409 на попытку) |
| Data picker containment (symlinks/`..`) | README:1099 | **Работает**: `intake/roots.py:69-160` (`resolve` + `relative_to`), относительные inputs не проверяются осознанно (docstring) |
| Object storage/MinIO не реализован | README:1138, 1510 | **Верно**: `ReadyResponse.minio = "not_configured" # TODO` |
| Shell off by default, fail-closed | README:228, 1163-1166 | **Верно**: `allow_shell=False`; локально `sandbox_available()==False` (sandbox-exec блокирован внешней песочницей) → bash-тест честно скипается |
| «No outbound notifications» | README:1527 | **Верно**: smtp/slack/webhook в `loom/` отсутствуют |

---

## Полный прогон гейта (реальные цифры)

Команды ровно как в AGENTS.md, `UV_CACHE_DIR=$PWD/.uv-cache`, дерево чистое.

| Проверка | Результат | Время |
|---|---|---|
| `ruff check loom tests ci benchmarks examples` | **All checks passed!** (exit 0) | 0.18 s |
| `ruff format --check …` | **360 files already formatted** (exit 0) | 0.03 s |
| `mypy loom` | **Success: no issues found in 166 source files** | 1.35 s (кэш) |
| `pytest tests/ -q --cov=loom --cov-fail-under=82` | **2992 passed, 9 skipped, 901 warnings, 0 failed**; coverage **86.11%** (порог 82) | **643.61 s (10:43)** |
| `uv lock --check` | exit 0, 138 packages | 0.02 s |
| `pytest evals -q` (джоба eval-agent) | **17 passed** | 14.21 s |
| `python ci/check_forbidden_deps.py` | OK | — |
| `python ci/check_api_docs.py --check` | OK, 98 routes | — |

**9 скипов — все законные, ни одного «немого»:**
1-4. `test_llm_factory.py:71,106,115,147` — `langchain-anthropic/openai installed` (тесты «пакета нет» в полном окружении не применимы).
5. `test_execution.py:92` — «no working platform sandbox for shell»: на этой машине `sandbox_available()==False`, потому что `/usr/bin/sandbox-exec` блокирован внешней песочницей аудита (`sandbox-exec: sandbox_apply: Operation not permitted`, exit 71). Это environment-артефакт, не баг Loom.
6-7. `test_execution.py:101,108` — нет `Rscript`.
8. `test_export_paths.py:112` — ФС не хранит non-UTF-8 имя.
9. `test_runner_nextflow.py:329` — нет `/proc`/`ps` для чтения cmdline.

**Покрытие: самые слабые файлы** (из отчёта coverage, 129 файлов):

| Файл | Покрытие | Комментарий |
|---|---|---|
| `loom/core/sandbox_worker.py` | 40% | subprocess-воркер; coverage не патчит subprocess → артефакт измерения, но и прямой юнит-охват только helpers |
| `loom/core/execution.py` | 55% | диспетчер Python/bash/R, таймауты — реальная дыра |
| `loom/core/utils.py` | 56% | запуск subprocess, очистка секретов — реальная дыра |
| `loom/agent/tools/knowledge.py` | 64% | 8 из 22 строк не исполнены |
| `loom/cli/references_cmd.py` | 71% | CLI pin/verify |
| `loom/cli/main.py` | 73% | CLI в целом |
| `loom/core/sandbox_container.py` | 73% | container-бэкенд песочницы |
| `loom/llm/factory.py` | 74% | провайдеры |
| `loom/server/runner_common.py` | 74% | общий раннер |
| `loom/intake/formats.py` | 75% | парсеры форматов |
| `loom/provenance/finalize.py` | 78% | финализация провенанса |
| `loom/reproduce/run.py` | 80% | reproduce-драйвер |

Итого по пакету: **27698 stmts, 3258 miss, 8582 branch, 1392 brpart, 86%**.

---

## Что проверено и в порядке (охват)

- Полный гейт (ruff/format/mypy/pytest+cov) — зелёный, цифры выше.
- `uv lock --check`, `ci/check_forbidden_deps.py`, `ci/check_api_docs.py --check`, `pytest evals`.
- Реестр программно: 14 манифестов, 0 ошибок, 5 selector-visible core, 3 draft не runnable, local .nf существуют.
- Контрактный тест манифестов: tier/status явные, ревизии не из UNPINNED, params не коллидируют с runner, expected outputs адресуемы.
- Аудит-цепочка: чистая верификация, детект подмены строки, детект отсутствия ключа, mode 0600.
- Reference: unpinned → CLI exit 1, `--verify` 6 проблем, 64-hex валидация, extraction с защитой от traversal (`registry/fetch.py:98-128`), fingerprint кэша (`registry/references.py:307-363`).
- `analysis.yaml`: unknown keys, follow_up, отсутствие inputs — всё отвергается.
- `loom pipeline new` → валидный манифест с унаследованным пином; `request_pipeline` → draft с warnings.
- HITL/corpus/skills/data-roots/upload-resume/metrics/SSE/readiness — код и маршруты соответствуют описанию.
- CI: 6 джоб, все actions на 40-hex SHA, coverage-гейт 82, api-index sync, pip-audit, synthetic pipeline через реальный Nextflow.
- Тесты герметичны: внешних URL нет (все example.invalid/localhost), conftest изолирует `LOOM_*` и провайдерские ключи; «флаки»-источники (`time.sleep`) — единицы и с фиксированными допусками.
- Моки не фиктивны там, где это важно: fake Nextflow реально исполняет стадии фикстуры, RO-Crate валидируется настоящим `rocrate`.

---

## Открытые вопросы к другим аудиторам

1. **core-runtime:** `core/execution.py:55%` и `core/utils.py:56%` — это реальные непротестированные ветки (R/bash subprocess, таймауты, очистка секретов) или покрытие искажено? Я не нашёл тестов на `run_r_code`-ветку без Rscript, кроме скипа.
2. **state-server:** `/metrics` помечен `secure`, `/` и `/auth/*` — open. Совпадает ли это с фактической проверкой зависимостей в рантайме (api-index строится AST-обходом, а не импортом)?
3. **webapp:** почему `api.estimate` не имеет ни unit-, ни visual-теста, хотя AGENTS.md требует stub на каждый эндпоинт? Считаете ли вы `PipelinesView` «мёртвой панелью» (всегда null estimate) или есть другой источник данных?
4. **state-server:** `SessionStore.estimate_for_pipeline` и `share_links` — есть ли у вас доказательства, что они используются вне `loom/` (скрипты, webapp)? Я нашёл ноль вызовов.
5. **core-runtime:** README:1116 обещает «no auto-cancel», а `expire_stale_pending` работает по умолчанию. Согласны, что это поведенческий дефект документации, а не кода (код покрыт тестами и выглядит намеренным)?

---

## Мои гипотезы для атаки

1. **Гипотеза:** `/pipelines/{name}/estimate` не существует ни в одном коммите, и фича «historical runtime ranges» была удалена/не влита — то есть это не «сломалось», а никогда не работало. Проверьте `git log -S estimate_for_pipeline -- loom/ webapp/`.
2. **Гипотеза:** `make test`/`make eval`/`make lint` были зелёными только у автора, у которого `python3` указывал на venv; в CI они не запускаются, поэтому расхождение невидимо. Проверьте историю Makefile и CI.
3. **Гипотеза:** `expire_stale_pending` включали осознанно (тесты и docs/agent-auto.md), а README просто не обновили — значит править надо README, а не код. Проверьте, есть ли issue/PR, где таймаут включён.
4. **Гипотеза:** `loom/provenance/verify/` — остаток будущего пилота (D7), и его 400 строк тестов создают ложное впечатление, что «самопроверка explore» реализована. Проверьте, упоминается ли `verification` в отчётах/RO-Crate, которые реально пишутся.
5. **Гипотеза:** `sandbox_worker.py` 40% — не дыра, а артефакт: тесты гоняют его subprocess'ом, а `coverage` не настроен на subprocess; если включить `COVERAGE_PROCESS_START`, покрытие вырастет выше 80%. Проверьте прогоном с `coverage run --concurrency=multiprocessing` или `sitecustomize`.
6. **Гипотеза:** заявление «five-pipeline core» верно только по флагу `tier`; из пяти реально исполнимых без внешних данных — `qc-fastq` (self-contained) и `fetchngs` (нужна сеть), а `rnaseq-de-rice`/`sarek`/`ampliseq-16s-soil` заблокированы unpinned-референсами, т.е. «core» ≠ «готов к запуску». Проверьте, считается ли это нарушением README:1191-1193 или осознанным состоянием MVP.


---

## Круг 2: атака чужих и своих находок

### 1. core-runtime P1: NO_PROGRESS считает вызовы, а не шаги — **CONFIRMED, P1**

- Контракт пошаговый: `docs/agent-auto.md:243-249` — «`no_progress_window = 3` **шага** без новых артефактов/фактов -> сначала одна попытка восстановления». Текст halt'а тоже про шаги: `loom/agent/guardrails.py:110-117` («{count} steps in a row…»).
- Реализация считает вызовы: `loom/agent/loop.py:440` — `idle = 0 if fresh else idle + 1` на **каждый tool-call**; `:631,664,674` — ещё `idle += 1` на ошибку/отказ; сброса на границе хода нет; `observe_idle(idle)` вызывается раз в ход (`:730`).
- Комментарий `loop.py:594-596` («the ladder counts steps, not calls») к NO_PROGRESS **не относится**: он про action-ладдер (`observe_action` только для `turn.calls[0]`, `:598`). Для idle он ложен — это и есть источник путаницы.
- **Эмпирика:** один ход с 4 параллельными `read_file` по несуществующим путям → `run_loop(no_progress_window=3)` даёт **`stop: no_progress, steps: 1`** (ModelDecision с `tool_calls=4×read_file`, реестр `WorkspaceFiles`). По контракту должно быть 3 шага + nudge; `Guardrails.for_run` даёт `halt_at=4` (`guardrails.py:186-196`), т.е. ровно один батч из 4 вызовов.
- **Тест пошаговую семантику не фиксирует:** `tests/test_agent_guardrails.py:71-82` кормит `observe_idle(1,2,3)` напрямую (unit порогов, а не проводки), `tests/test_agent_loop.py:670-686` — один вызов на шаг. «Лжи» в тесте нет, есть непокрытая проводка.
- **Регрессия?** `idle` и ладдер появились одним коммитом (`e084975`), т.е. пошагового поведения до этого не было; но заявленный контракт пошаговый → по правилу «контракт vs реализация» это **P1**, по влиянию — преждевременная остановка на 1–2 шага раньше (доступно любому ходу с ≥4 параллельными холостыми вызовами).

### 2. state-server P1-1: recovery блокируется lease TTL — **CONFIRMED, P1**

- `EXECUTION_LEASE_TTL_S = 300.0` (`loom/execution/recovery.py:76`); `claim_execution` заменяет lease только если он истёк или owner/boot совпадает (`loom/store/store.py:1931-1933`).
- При провале claim `_execute_inner` **молча** `return` (`loom/server/orchestration.py:1114-1117`) — статус остаётся `running`.
- Resume однократный: `loom/server/api.py:992-993` (lifespan) и `loom/queue/worker.py:247`; sweeper'а `running`-сессий нет (`worker_loop` крутит только pending-очередь `:257` и approval-свип `:254`).
- **Воспроизведено на реальном store:** `claim A(ttl=300) -> True`; «рестарт» вторым `SessionStore`: `claim B -> False`, `status == "running"`; после ручного истечения lease `claim C -> True`. Т.е. в окне <300 с после жёсткого падения сессия висит до следующего рестарта/вмешательства.
- **Тест маскирует баг:** `tests/test_runner_service.py:874-875` перед «рестартом» делает `store.release_execution(...)` с комментарием «The old server is dead: its lease died with it» — при жёстком падении lease **не** освобождается.
- README обещает обратное: «the queue is durable, so a running session resumes after the restart» (README:415-416), «durable recovery re-drives them» (README:519), а «restart worker re-claims **queued** sessions» (README:714-715) — про `running` не говорит. Уточнение: второй рестарт после ≥300 с сессию поднимет, т.е. «навсегда» — только без повторного рестарта.

### 3. Моя P1-2 (auto-cancel) — **PARTIAL, P2** (понижено, см. правку в секции P1-2)

- README:1528 — про wall-clock cap прогона (`LOOM_RUN_TIMEOUT_SECONDS`, default «no limit»: README:792, `config.py:84`), а не про HITL; утверждение верно, моя ссылка была неверной.
- README:1116-1117 — про четыре graph-гейта; `EXPIRABLE_HITL_TYPES = {effect_approval, agent_question}` (`orchestration.py:77`) их не содержит, они действительно не истекают.
- Остаётся реальное, но ограниченное расхождение: `effect_approval`/`agent_question` тоже попадают в `waiting_hitl`/«Ждут меня» и истекают через 30 мин (`config.py:259`, `orchestration.py:384-430`, `worker.py:254`; `docs/agent-auto.md:435`). Формулировка «a waiting run stays waiting until a human decides» без оговорки вводит в заблуждение, но не ложь о graph-гейтах. Ущерб: неожиданный авто-reject эффект-approval; данные не теряются → **P2**.

### 4. Моя P1-1 (estimate) — **CONFIRMED, P1**, фича мертва полностью, а не деградирует

- Альтернативного источника нет: `PipelineSummary` (`webapp/src/api/types.ts:315-329`) не содержит `resources`; ресурсы рисуются только из `estimate.resources` (`PipelinesView.tsx:479-483`), история — только из `estimate` (`:462-471`). Других вызовов `api.estimate` нет.
- Backend-модели `PipelineEstimate` в `loom/` нет вовсе (`grep PipelineEstimate loom/` → пусто); клиент добавлен коммитом `88ea49f`, серверная часть не появлялась ни в одном коммите.
- «Нет истории» честно только для чистой установки; при наличии истории данные для оценки есть (`store.py:1455`), но эндпоинт всё равно 404 → надпись ложна при данных.
- Severity: **P1** как «заявленный функционал отсутствует»; ущерб UI-only (данные/провенанс не затронуты), по влиянию можно спорить в сторону P2 — оставляю P1 с этой оговоркой.
