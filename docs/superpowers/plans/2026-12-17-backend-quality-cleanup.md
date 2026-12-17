# Backend quality, legacy cleanup and P0 hardening — implementation plan

**Goal:** сделать backend Loom инженерно легче и быстрее: убрать мёртвый и legacy-код, закрыть дыры покрытия, разделить fast/slow suite, закрыть P0 по безопасности/сессиям/памяти и привести token accounting в порядок. Деньги, валюту и USD-тарифы **не реализуем**: в Loom остаётся только учёт токенов.

**Architecture:** работа идёт волнами в отдельных git worktree; интеграция — в `.worktrees/backend-quality-cleanup` (ветка `quality/backend-cleanup` от `quality/rails-2026-12-16`). Каждая задача — отдельный коммит с `#plan-N`; тиммейты не коммитят, коммиты делает lead после проверки. Меняем существующие seams, не добавляем новых зависимостей.

**Tech Stack:** Python 3.11–3.13, uv, FastAPI, SQLite/WAL, pytest, coverage, ruff, mypy, Docker, GitHub Actions.

**Spec:** `audit/backend/00-MASTER.md` + отчёты `audit/backend/reports/01…10` + `audit/backend/backlog.csv`.

## Global Constraints

- Никаких новых зависимостей и никаких денежных/валютных полей: только token accounting.
- Не ломать существующие данные: миграции старых БД и старых work dir должны оставаться безопасными; legacy-пути удаляем только с явной обработкой старых данных.
- `-I` в sandbox worker сохраняется; production worker не должен импортировать coverage/тестовые флаги.
- Coverage gate `fail_under=82` и `diff-cover 80` не снижать; цель по трём модулям — ≥85%.
- `LOOM_SANDBOX=0` (in-process escape hatch) удаляется: песочница становится обязательной.
- Быстрые P1 security wins входят в эту итерацию: S19 (CSP/attachment), S20 (0600), S6 (docs), S15 (secret paths), S17 (native mode fail closed, если не ломает операторский сценарий).
- Каждая задача проверяется точечными тестами, затем общими проверками; никаких `TODO: #plan-N` в готовом коде.
- Коммиты — только после отдельного «да» пользователя; тиммейты не коммитят и не пушут.

## Review Focus

- Старые work dir без `launch.json` не должны получить дублирующий запуск после удаления `nextflow.pid` fallback.
- После удаления store savepoint-слоя ни один write-метод не должен коммитить чужую транзакцию и не должен терять данные при исключении.
- `LOOM_SANDBOX=0` больше не должен молча исполнять код в процессе сервера; `SandboxPolicy`/config не должны иметь мёртвого `enabled=False`.
- P0-сессии: отмена и финиш из разных процессов не перезаписывают терминальный статус; два approve на один gate не запускают два драйва.
- SSRF: числовые/hex/octal IP, DNS-имена и редиректы проверяются по всем resolved IP; запрос не уходит на приватный адрес.
- S1: секреты сервера (`*_KEY`, `*_TOKEN`, `LOOM_AUTH_FILE`, `LOOM_UPDATER_TOKEN`) не попадают в env shell/Nextflow и в вывод инструментов.
- Token accounting: usage из всех форм response, не-ASCII оценка, изображения, отрицательные значения; никаких USD.

---

### Task #plan-16 — мёртвый код и мёртвые флаги (вне store/nextflow/execution)

**Files:** `loom/reproduce/plan.py`, `loom/server/runner_common.py`, `loom/core/config.py`, `.env.example`, `docker-compose.yml`, `tests/conftest.py`, `tests/test_config.py`.

**Acceptance:**
- `KNOWN_THRESHOLD_KEYS` и недостижимая ветка `if paper.smoke` удалены.
- `_MAX_INTERVENTIONS_PER_RUN` удалён.
- `LoomConfig.to_dict()` не отдаёт сырой `api_key`; есть `api_key_set` и тест, что секрет не попадает в dict.
- `LOOM_AGENT_LOOP`, `LOOM_PILOT_ADMISSION` удалены из compose/.env/conftest; grep по репозиторию (кроме архива audit/.superpowers) пуст.
- `pytest tests/test_config.py tests/test_reproduce.py -q` зелёный.

### Task #plan-17 — CI/Docker/deps hygiene

**Files:** `pyproject.toml`, `uv.lock`, `Dockerfile`, `.github/workflows/regression.yml`.

**Acceptance:**
- `types-PyYAML>=6,<7`; `uv lock --check` проходит.
- `pysam` не устанавливается дважды; `ARG PYSAM_VERSION` удалён; `pyfaidx` остаётся.
- В CI удалён дублирующий guards-шаг; `guards` timeout 10, `docker` timeout 30; `publish.needs` включает `guards`, `webapp-visual`, `eval-agent`.
- `python ci/check_forbidden_deps.py` зелёный; YAML парсится; Docker build проверяется, если Docker доступен.

### Task #plan-18 — покрытие `loom/core/sandbox_worker.py`

**Files:** `tests/support/worker_coverage_boot.py` (новый), `tests/test_sandbox_native.py`, `tests/test_sandbox_research_env.py`, при необходимости `tests/conftest.py`.

**Acceptance:**
- Coverage дочернего worker измеряется честно: тестовый boot-runner вызывает `coverage.process_startup()` только при `COVERAGE_PROCESS_START`, затем запускает настоящий worker; `-I` и аудит-хук сохраняются.
- In-process тесты на `_Policy.check_path`, `_make_audit_hook`, `_install_import_gate`, trust-хелперы, `_CappedBuffer`, `_capture_plots`, `_preload_scientific_stack`, `_limit_resources`.
- `sandbox_worker.py` ≥85% при `pytest tests/test_sandbox_native.py tests/test_sandbox_research_env.py -q --cov=loom`; production worker не изменён (или изменён только для тестируемости без ослабления изоляции).

### Task #plan-19 — `LOOM_SANDBOX=0` removal + покрытие `loom/core/execution.py`

**Files:** `loom/core/execution.py`, `loom/core/config.py`, `loom/core/sandbox.py`, `loom/core/sandbox_container.py`, `loom/server/system.py`, `loom/server/agent_driver.py`, `loom/server/manifest_driver.py`, `tests/test_execution.py`, `tests/test_sandbox*.py`, `README.md`, `.env.example`.

**Acceptance:**
- In-process `LOOM_SANDBOX=0` путь, `_EXEC_LOCK`, `_current_context`, `_CappedStdout`, matplotlib monkeypatch-хелперы и `make_execute_fn` удалены; исполнение Python всегда идёт через sandbox.
- `SandboxPolicy.enabled` и `config.sandbox_enabled` удалены или перестали быть мёртвым переключателем; `/pilot` отдаёт sandbox как всегда включённый.
- `core/execution.py` ≥85%; тесты на `bind_interpreter`, `set_sandbox_policy`, R-ветку через mock, duplicate plots, `SandboxStartError`.
- `pytest tests/test_execution.py tests/test_sandbox.py -q` зелёный.

### Task #plan-20 — покрытие `loom/core/utils.py` + удаление `run_with_timeout`

**Files:** `loom/core/utils.py`, `loom/core/__init__.py`, `tests/test_utils.py`.

**Acceptance:**
- `run_with_timeout` удалён (после удаления in-process пути он мёртв), экспорт убран.
- Тесты на `_sanitized_env`, `_cleanup_temp_file`, `_sandbox_env`, `_run_subprocess` (fail-closed/wrapped/legacy/FileNotFound/timeout), `run_r_code`, `run_bash_script`, `clean_code_content`.
- `core/utils.py` ≥85%; `pytest tests/test_utils.py -q` зелёный.

### Task #plan-21 — fast/slow suite split

**Files:** `pyproject.toml`, `Makefile`, `.github/workflows/regression.yml`, tests (155 slow markers), `AGENTS.md`/README при необходимости.

**Acceptance:**
- Маркер `slow` + `--strict-markers`; 6 файлов целиком (`test_agent_code_tool`, `test_agent_notebook`, `test_notebook_isolation`, `test_sandbox_research_env`, `test_sandbox`, `test_execution`) и точечные тесты ≥1 с помечены.
- `make test-fast` ≈ 2:26, `make test-slow`, `make test` — полный с coverage.
- CI: fast-матрица 3.11/3.12/3.13; обязательная `full`-джоба на 3.11 с coverage + diff-cover; nightly — полный прогон на всех версиях; `publish` ждёт `full`.
- `pytest tests -q -m "not slow" --no-cov` и `pytest tests -q -m slow --no-cov` зелёные.

### Task #plan-22 — честные тесты: `test_llm_factory` skips + `FakeTransport`

**Files:** `tests/test_llm_factory.py`, `tests/support/` (новый helper), `tests/test_agent_network_tools.py`, `tests/test_agent_biobases.py`.

**Acceptance:**
- 4 skip-on-success теста заменены детерминированными fake-провайдерами; при установленных extras все проходят.
- `FakeTransport` вынесен в общий helper; дубли удалены.
- `pytest tests/test_llm_factory.py tests/test_agent_network_tools.py tests/test_agent_biobases.py -q` зелёный.

### Task #plan-23 — store: dead methods + удаление legacy savepoint-слоя

**Files:** `loom/store/store.py`, `tests/test_store*.py`, `tests/test_upload*` при необходимости.

**Acceptance:**
- 13 мёртвых методов `scheduled_tasks`/`share_links`/`assistant_outputs` удалены; таблицы и каскад сохранены для старых данных.
- Все write-методы переведены на `write_transaction()`; `_rollback_on_error`, `_commit`, `_rollback`, `_enter_legacy_savepoint`, `_exit_legacy_savepoint`, `_savepoints`, `_savepoint_seq` удалены; `write_transaction` не теряет данные при вложенных ошибках.
- `tests/test_store_sequences.py` обновлён под новый контракт; полный `pytest tests/test_store*.py` зелёный.

### Task #plan-24 — `nextflow.pid` legacy fallback removal

**Files:** `loom/execution/nextflow_runner.py`, `loom/runner/nextflow.py`, `loom/execution/outputs.py`, `tests/test_nextflow_step_runner.py`, `tests/test_runner_nextflow.py`, `tests/test_nextflow_cancel.py`, `README.md`.

**Acceptance:**
- `LEGACY_PID`, запись `nextflow.pid`, `detect_run_state` и fallback удалены.
- Старый work dir с `nextflow.pid` без `launch.json` не запускается повторно: консервативно `INTERRUPTED/open_run` (HITL), пока оператор не разберётся.
- `launch.json` — единственный источник liveness; тесты на live/finished/legacy; `pytest tests/test_nextflow_step_runner.py tests/test_nextflow_cancel.py tests/test_runner_nextflow.py -q` зелёный.

### Task #plan-25 — P0 security S1: allowlist env для shell/run_tool

**Files:** `loom/agent/tools/shell.py`, `loom/agent/tools/run_tool.py`, `loom/core/sandbox.py` (при необходимости), тесты shell/run_tool.

**Acceptance:**
- `sandbox_env()` строит env по allowlist (PATH, HOME, TMPDIR, LANG, MPL*, PYTHONNOUSERSITE и т.п.), а не `dict(os.environ)`.
- Все `*_KEY`, `*_TOKEN`, `*_SECRET`, `*_PASSWORD`, `LOOM_AUTH_FILE`, `LOOM_UPDATER_TOKEN` не попадают в env shell/run_tool; канарный тест.
- Shell/run_tool по-прежнему работают в sandbox; `pytest tests/test_shell_sandbox.py tests/test_agent_shell.py tests/test_agent_run_tool.py -q` зелёный.

### Task #plan-26 — P0 security S2: SSRF-safe fetch

**Files:** `loom/agent/tools/network.py`, при необходимости `loom/server/api.py`/`loom/update/*`, тесты `tests/test_agent_network_tools.py`, `tests/test_security_*`.

**Acceptance:**
- Единый `safe_fetch`/валидатор: резолв хоста, проверка каждого resolved IP (`is_private/is_loopback/is_link_local/is_reserved/is_multicast`), numeric/hex/octal literals, каждый redirect-хоп, pinning IP на соединении.
- `2130706433`, `0x7f000001`, `0177.0.0.1`, `metadata.google.internal`, `127.0.0.1`, `169.254.169.254` отклоняются; публичный URL проходит.
- Все сетевые инструменты агента используют один seam; тесты без реальной сети (mock DNS/transport).

### Task #plan-27 — P0 memory fencing B24

**Files:** `loom/agent/memory.py`, `loom/server/agent_driver.py`, тесты памяти/агента.

**Acceptance:**
- Каждая запись памяти в task-промпте обёрнута `wrap_source("memory", id, text)` (как корпус/внешние источники).
- `memory_add` не доступен как READ без одобрения или ограничен; prompt injection из памяти не переклассифицирует инструкции.
- Тест с `IGNORE PREVIOUS INSTRUCTIONS…` в памяти подтверждает fencing.

### Task #plan-28 — P0 sessions: CAS-переходы, durable cancel, HITL claim

**Files:** `loom/store/store.py`, `loom/server/orchestration.py`, `loom/server/runner_service.py`, `loom/server/runner_common.py`, тесты сессий/HITL/очереди.

**Acceptance:**
- `ALLOWED_TRANSITIONS` + условные `UPDATE … WHERE status=?`; терминальные статусы липкие; `update_status` не перезаписывает терминальный.
- `_finish`/`_fail_session` читают durable статус/намерение отмены, а не только процесс-локальный `_cancelled`; отмена в окне финализации не теряется.
- Durable claim HITL gate: два approve на один gate не дают два драйва (один 200, второй 409); approve/cancel не «оживляют» сессию.
- `pytest tests/test_hitl.py tests/test_runner_service.py tests/test_api_control.py tests/test_store*.py -q` зелёный; добавить регрессии B1-B7.

### Task #plan-29 — token accounting accuracy (без денег)

**Files:** `loom/llm/cost.py`, `loom/agent/model.py`, `loom/server/agent_driver.py`, `loom/store/store.py` (только `add_cost` clamp), тесты cost/agent.

**Acceptance:**
- Единый `extract_usage` во всех путях (включая `usage_metadata` с OpenAI-ключами, `.usage`, `response_metadata`, `additional_kwargs`).
- Не-ASCII оценка токенов (`/2` для не-ASCII) в `estimate_tokens`/`estimate_cost`; изображения учитываются или требуют usage; отрицательные токены/секунды в `add_cost` клэмпятся к 0.
- Никаких USD/currency/price-полей и изменений бюджета в валюте.

### Task #plan-30 — quick P1 security wins

**Files:** `loom/server/web_ui.py`, `loom/server/uploads.py`, `loom/core/sandbox.py`, `loom/core/sandbox_worker.py`, `loom/server/api.py`, тесты.

**Acceptance:**
- S19: артефакты отдаются с `Content-Disposition: attachment`, `CSP: sandbox`, `X-Content-Type-Options: nosniff`.
- S20: chunked upload создаёт `.part` с `0o600` (итоговый файл 0600).
- S6: `/docs`, `/redoc`, `/openapi.json` закрыты при password-only auth.
- S15: sandbox read roots не расширяются до `$HOME`; `auth.json`, `*.db`, `.ssh/`, `.gnupg/`, `.aws/` в deny; тесты.
- S17: `LOOM_SANDBOX_NATIVE=on` без container/рабочей OS-обёртки fail closed (если не ломает операторский сценарий; иначе явно задокументировать и оставить тест).
- Точечные тесты зелёные.

### Task #plan-31 — Nextflow/pre-command env allowlist (S1)

**Files:** `loom/runner/nextflow.py`, `loom/execution/nextflow_runner.py`, тесты `test_runner_nextflow.py`, `test_nextflow_step_runner.py`, `test_step_env_launch.py`, `test_execution_plan.py`, `test_remote_profiles.py`, `test_reproduce.py`.

**Acceptance:**
- `build_run_env()` — единый allowlist (PATH/HOME/TMPDIR/LANG/LC_ALL/NXF_*/JAVA_* + явные env-переменные шага), секреты (`*_KEY`, `*_TOKEN`, `*_SECRET`, `*_PASSWORD`, `LOOM_AUTH_FILE`) отбрасываются.
- `run_pipeline` и pre-command `Popen` получают явный `env=`; глобальный `os.environ` не мутируется; env шага (PATH/CONDA_PREFIX) передаётся явно.
- Тесты: канарные секреты не попадают в Nextflow/pre-command; env=<name> работает.

### Task #plan-32 — SSRF-дыра в `pin_reference`/`registry.fetch`

**Files:** `loom/agent/tools/network.py` (`open_public_url`), `loom/registry/fetch.py` (`safe_download`), `loom/agent/tools/references.py`, `tests/test_reference_ssrf.py`, `tests/test_reference_registration.py`.

**Acceptance:**
- `pin_reference` с http(s)-локатором валидирует URL через `resolve_public_url` и скачивает через SSRF-safe `safe_download` с pinning IP; приватные/внутренние URL отклоняются без сетевого вызова; `file://`/локальные файлы работают.
- Тесты на numeric/hex/octal/IPv4-mapped/`metadata.google.internal`/redirects; `safe_download` соблюдает лимит размера.

## Verification

```bash
cd .worktrees/backend-quality-cleanup
.venv=/Users/vitalypesnev/Projects/loom/.venv/bin
$ .venv/python -m pytest tests/ -q --cov=loom --cov-report=xml
$ .venv/python -m pytest tests/ -q -m "not slow" --no-cov
$ .venv/python -m pytest tests/ -q -m slow --no-cov
$ .venv/ruff check loom tests ci benchmarks examples
$ .venv/ruff format --check loom tests ci benchmarks examples
$ .venv/mypy loom
uv lock --check
python ci/check_forbidden_deps.py
./scripts/diff-cover.sh origin/main
```

Перед завершением — `git diff --check`, обзор диффа, независимое ревью, финальный отчёт на русском.
