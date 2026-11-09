# Updates, Login & Launcher Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpower-subagent-driven-development (recommended) or superpower-executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** One-button updates (`GET /system/*` + `scripts/update.sh` + wrapper restart), password login (scrypt + signed cookie) replacing token paste, and bare `loom` launching the server with the browser opened.

**Architecture:** Update pipeline lives in `scripts/update.sh` (single implementation: preflight → backup → drain → ff-only pull → `uv sync`); the server exposes it through `POST /system/update` (drains in-process, then runs the script, then graceful exit so the wrapper restarts). Auth is single-user `~/.loom/auth.json` (scrypt hash) with a signed httpOnly cookie; loopback stays open, non-loopback needs a password session or `Bearer` token. The typer callback runs `serve --open` when no subcommand is given.

**Tech Stack:** FastAPI/typer (stdlib `hashlib.scrypt`, `hmac`, `secrets` — no new Python deps), bash (`scripts/update.sh`, `scripts/loom-serve.sh`), React SPA.

**Spec:** docs/superpowers/specs/2026-11-09-updates-and-login.md
**Recon (verbatim current code):** `.superpowers/sdd/recon/backend-core.md`, `.superpowers/sdd/recon/webapp.md`

## Global Constraints

- Никаких новых Python-зависимостей (спека §3.1: scrypt — stdlib). Webapp — без новых npm-пакетов.
- Никакого автообновления: только кнопка/`loom update`. Никакого merge: расхождение веток → честная ошибка с инструкцией, ничего не трогаем (спека §2.3).
- Fail-closed: preflight любого сомнения — отказ с инструкцией «обновите вручную» (§2.2.1). `require_secure_bind` не ослабляется (§3.2).
- Docker-деплой: кнопка в UI скрыта, вместо неё подсказка с командой (`docker compose build --pull && up -d`) (§2.3).
- Роуты — до `install_spa(app, ...)` (api.py:2160); новый префикс `/system` — в `_API_PREFIXES` (web_ui.py:57-84).
- Новая LOOM_*-переменная: поле в `LoomConfig.__post_init__` + `tests/conftest.py:_ENV_VARS_TO_ISOLATE` + `.env.example`.
- Ответы /auth/* не раскрывают, существует ли пользователь; токен не упоминается в login-форме (§3.2). Пароль/хэш не попадают в `to_dict()`/`/pilot`.
- Bearer-доступ (`Authorization: Bearer <LOOM_API_TOKEN>`) работает как раньше (§3.2). Share-ссылки не меняются.
- Cookie логина: httpOnly, SameSite=Lax, Secure при https; TTL — сессионный или 30 дней («запомнить меня») (§3.1).
- Rate limit логина: 5 попыток/мин на источник, экспоненциальная задержка; 429 + Retry-After (§3.2).
- Токены темы: править только `web/design/tokens.css` → `npm run sync-tokens`. Visual-базы — только `npm run test:visual:update` с коммитом новых PNG.
- Коммиты — conventional commits, английский.

## Review Focus

1. **Незнакомый пользователь vs неверный пароль** — ответы байт-в-байт одинаковы (статус, тело, грубое время ответа); 6-я попытка подряд получает 429 с растущим Retry-After, а не 401.
2. **Парольная сессия при смене пароля / перезапуске сервера** — «запомнить меня» живёт 30 дней и переживает рестарт (HMAC-ключ детерминированно выводится из сохранённого хэша, не из рандома процесса).
3. **Грязное рабочее дерево / расхождение веток / нет origin** — update.sh падает ДО бэкапа и pull, печатает инструкцию, код 1; БД и backups/ нетронуты.
4. **Бэкап БД во время записи** — копия создаётся через sqlite backup API (консистентная), ротация оставляет ровно 5; повреждённая/открытая БД не роняет update.
5. **`loom` без аргументов в контейнере/по SSH** — `LOOM_OPEN_BROWSER=0` и `--no-open` гарантируют отсутствие попытки открыть браузер; ошибочный вызов `webbrowser` не валит сервер.

---

### Task 1: `/system/version` + `/system/update-check`

**Files:**
- Modify: `loom/server/api.py` (новые роуты в `create_app` до `install_spa`), `loom/server/web_ui.py` (`_API_PREFIXES` += `"system"`)
- Create: `loom/server/update.py` (секция git-операций: `local_head`, `remote_head`, `behind_count`)
- Test: `tests/test_system_endpoints.py`

**Interfaces:**
- Produces: `GET /system/version` → `{"version": str, "commit": str | null, "started_at": str, "deploy": "native"|"docker"}`; `GET /system/update-check` → `{"update_available": bool, "behind_count": int, "remote_commit": str | null, "local_commit": str | null, "remote_date": str | null, "checked_at": str, "ui_update_supported": bool}`.
- `loom.server.update.UpdateOps` — dataclass с полями `local_head() -> str | None`, `remote_head() -> str | None`, `behind_count(remote: str) -> tuple[int, str | None]`; заменяемый шов для тестов (поле `app.state.update_ops`).
- Секретов в ответах нет.

- [ ] **Step 1: Write the failing tests** (`tests/test_system_endpoints.py`):
  - `test_version_endpoint_reports_version_commit_and_deploy` — `GET /system/version` → 200; `version == loom.__version__`; `deploy == "native"` (env `LOOM_DEPLOY=docker` → `"docker"`); `started_at` — ISO-время.
  - `test_update_check_reports_available_update_with_count` — фейковый `UpdateOps`: local `aaa`, remote `bbb`, behind `(3, "2026-11-08")` → `update_available=True, behind_count=3, remote_date="2026-11-08"`.
  - `test_update_check_up_to_date` — local == remote → `update_available=False, behind_count=0`.
  - `test_update_check_cached_for_interval` — два вызова подряд → git-функции вызваны один раз; `monkeypatch` clock + `LOOM_UPDATE_CHECK_INTERVAL_S=0` → повторный вызов.
  - `test_system_prefix_answers_json_404_not_spa` — `GET /system/nope` → 404 JSON.
- [ ] **Step 2: Run tests to verify they fail** — `pytest tests/test_system_endpoints.py -v` → FAIL (нет роутов).
- [ ] **Step 3: Implement**
  - `loom/server/update.py`: `UpdateOps` (реальный git через `subprocess.run(["git", ...], timeout=10)`; `remote_head` = `git ls-remote origin main`), `check_for_update(ops, interval_s, now) -> UpdateCheck` с in-memory кэшем.
  - `LoomConfig`: поля `deploy_kind: str = "native"` (env `LOOM_DEPLOY`), `update_check_interval_s: int = 21600` (env `LOOM_UPDATE_CHECK_INTERVAL_S`); `tests/conftest.py:_ENV_VARS_TO_ISOLATE` += `LOOM_DEPLOY`, `LOOM_UPDATE_CHECK_INTERVAL_S`.
  - api.py: `VersionResponse`/`UpdateCheckResponse` (response_model), оба GET-роута с `dependencies=secure` (loopback и так открыт новым порядком `verify_token` из Task 3), `app.state.update_ops = UpdateOps()`.
- [ ] **Step 4: Run tests to verify they pass** — `pytest tests/test_system_endpoints.py -v` → PASS.
- [ ] **Step 5: Commit** — `feat(system): version and update-check endpoints`.

### Task 2: Update pipeline — `scripts/update.sh`, drain, `POST /system/update`, wrapper

**Files:**
- Create: `scripts/update.sh`, `scripts/loom-serve.sh`, `loom/server/update.py` (доп.: `preflight`, `backup_sqlite`, `drain`)
- Modify: `loom/server/api.py` (`POST /system/update`, `POST /system/drain`), `loom/cli/main.py` (`loom update`), `loom/core/config.py` (`backups_dir` под `<artifact_root>/backups`)
- Test: `tests/test_update_pipeline.py`, `tests/test_update_script.py`

**Interfaces:**
- Consumes: `UpdateOps`/`check_for_update` (Task 1).
- Produces: `POST /system/drain` → `{"draining": bool, "active_sessions": int}` (ставить maintenance, дождаться активных прогонов с таймаутом `LOOM_DRAIN_TIMEOUT_S` (дефолт 300) или отменить штатным cancel); `POST /system/update` → `{"ok": bool, "steps": [{"name": str, "ok": bool, "log": str}], "error": str | None}` и затем graceful exit процесса (wrapper перезапускает).
- `scripts/update.sh`: шаги preflight → backup → drain (POST /system/drain на `LOOM_URL`, пропуск с `--skip-drain`) → `git pull --ff-only` → `uv sync --frozen`; фиксирует каждый шаг в stdout; любой сбой — exit 1 до pull. Бэкап: `<artifact_root>/backups/loom-YYYYmmdd-HHMMSS.db` (+ копия `schema_version` одним файлом `.meta`), ротация 5.
- `scripts/loom-serve.sh`: `while true; do loom serve "$@" || true; done` (обёртка рестарта); systemd-пример — в README (Task 7).

- [ ] **Step 1: Write the failing tests**
  - `tests/test_update_pipeline.py`:
    - `test_preflight_rejects_dirty_tree` — tmp git-репо с origin и грязным файлом → `preflight` → `UpdateError` с текстом-инструкцией; `git pull` не выполнялся.
    - `test_preflight_rejects_branch_divergence` — local commit в сторону + remote в сторону → отказ «расхождение веток», инструкция «обновите вручную».
    - `test_backup_creates_consistent_copy_and_rotates_5` — БД с данными (и записью параллельно) → файл бэкапа открывается sqlite3 и содержит строки; после 7 бэкапов в каталоге ровно 5 файлов.
    - `test_drain_waits_for_active_sessions_then_proceeds` — фейковый сервис с 1 активной сессией → drain ждёт/отменяет, флаг maintenance установлен; новые сессии (`create_session` через API) → 503.
    - `test_update_endpoint_runs_script_and_requests_shutdown` — фейковый скрипт (monkeypatch пути) → 200, steps содержат имена шагов; `service.shutdown()` вызван.
  - `tests/test_update_script.py` (запуск настоящего `bash scripts/update.sh` на tmp git-фикстуре с bare-origin):
    - `test_script_pulls_and_syncs_on_clean_repo` — exit 0, лог содержит `pull` и `sync`, HEAD сместился на origin.
    - `test_script_fails_closed_on_dirty_tree` — exit 1, сообщение про ручное обновление, HEAD не сместился, бэкапов нет.
- [ ] **Step 2: Run tests to verify they fail** — `pytest tests/test_update_pipeline.py tests/test_update_script.py -v` → FAIL.
- [ ] **Step 3: Implement**
  - `loom/server/update.py`: `UpdateError(Exception)`; `preflight(repo: Path) -> None`; `backup_sqlite(db: Path, backups_dir: Path, keep: int = 5) -> Path` (через `sqlite3.Connection.backup`, не `cp`); drain-хелпер `drain(service, timeout_s) -> int`.
  - api.py: `POST /system/drain`, `POST /system/update` (оба `dependencies=secure`; update выполняет drain, затем `subprocess.run(["bash", str(scripts/update.sh), "--skip-drain"], capture_output=True)`, собирает `steps` из stdout-строк с префиксами шагов, на успехе планирует `service.shutdown()` + остановку uvicorn в фоне через `threading.Timer(1.0, ...)` с `os.kill(os.getpid(), signal.SIGTERM)` — graceful).
  - cli: `loom update` → `subprocess.run(["bash", "scripts/update.sh"], ...)` (потоковый вывод), exit-код пробрасывает.
  - `scripts/update.sh` — bash, `set -euo pipefail`; шаги с echo-маркерами `::step preflight|backup|drain|pull|sync`; python3-инлайн для backup (`sqlite3` stdlib-модулем); читает `LOOM_DB_PATH`, `LOOM_ARTIFACT_ROOT`, `LOOM_URL` (дефолт `http://127.0.0.1:8000`).
  - `scripts/loom-serve.sh` — тонкий цикл-вокер.
- [ ] **Step 4: Run tests to verify they pass** — оба файла pytest → PASS; `bash -n scripts/update.sh scripts/loom-serve.sh`.
- [ ] **Step 5: Commit** — `feat(update): managed update pipeline with backup, drain and wrapper restart`.

### Task 3: Password auth — `~/.loom/auth.json`, login/logout, loopback rules, rate limit

**Files:**
- Create: `loom/server/auth.py` (scrypt-хэш, auth.json, cookie-подпись, rate limiter)
- Modify: `loom/server/api.py` (`verify_token`, `require_secure_bind`), `loom/server/web_ui.py` (`/auth/*`), `loom/cli/main.py` (`set-password`), `loom/core/config.py` (`auth_file`)
- Test: `tests/test_auth_login.py`

**Interfaces:**
- Consumes: существующие `verify_cookie`/`make_cookie`/`tokens_equal` (web_ui.py:89-257) — не ломать токен-cookie.
- Produces: `loom.server.auth.AuthRecord` (dataclass: `username: str, salt: bytes, hash: bytes`); `load_auth(path: Path) -> AuthRecord | None`; `save_auth(path, record)`; `verify_password(record, password) -> bool` (scrypt n=2**14,r=8,p=1,dklen=32; `hmac.compare_digest`; при неизвестном пользователе — фиктивная верификация того же scrypt для выравнивания времени); `login_cookie_value(record, expires_at) -> str` / `verify_login_cookie(record, value, now) -> bool` (HMAC-SHA256 с ключом = hex хэша пароля; формат `<expires>.<sig>`); `RateLimiter(max_per_minute=5)` (скользящее окно по IP, `Retry-After = 2**(n-5)` сек, cap 300).
- `POST /auth/login` `{username, password, remember: bool=false}` → 200 `{ok:true, open_mode:false}` + Set-Cookie (`httpOnly; SameSite=Lax; Secure` при https; `Max-Age=2592000` при remember, иначе session-cookie); ошибка → всегда 401 `{detail:"invalid credentials"}`; превышен лимит → 429 `{detail:"too many attempts"}` + `Retry-After`.
- `POST /auth/logout` — без изменений (идемпотентен).
- `GET /auth/me` → `{ok, authenticated: bool, open_mode: bool, auth_required: bool, username: str | null}`; `open_mode` = запрос с loopback (вход не нужен), `auth_required` = не-loopback и нет валидной сессии.
- `verify_token` (api.py:962) — новый порядок: (1) loopback-клиент → пропуск; (2) Bearer == api_token (как раньше); (3) login-cookie по auth.json; (4) старая токен-cookie (как раньше); иначе 401.
- `require_secure_bind`: проходит, если usable api_token **или** существует auth.json **или** allow_insecure_bind (§3.2).
- `loom set-password [--username]` — getpass ×2, совпадение, запись auth.json (0600); при старте `loom serve`, если auth.json нет — сгенерировать пароль `secrets.token_urlsafe(12)`, распечатать один раз («одноразово; сменить: loom set-password»).

- [ ] **Step 1: Write the failing tests** (`tests/test_auth_login.py`):
  - `test_password_hash_roundtrip_and_wrong_password` — сохранить/загрузить/верифицировать; неверный пароль → False.
  - `test_login_success_sets_cookie_and_me_reports_authenticated` — TestClient login → cookie в ответе (HttpOnly, SameSite=Lax, Max-Age=2592000 при remember=True); `/auth/me` с cookie → `authenticated=True`.
  - `test_unknown_user_and_wrong_password_are_indistinguishable` — два запроса: статусы, тела и набор заголовков идентичны.
  - `test_rate_limit_after_five_attempts_returns_429_with_backoff` — 5×401, 6-й → 429 + `Retry-After` ≥ 2; «время» инжектируется (конструктор лимитера принимает `now`).
  - `test_remember_cookie_survives_server_restart` — cookie, выданный с remember=True, верифицируется после пересоздания приложения (новый экземпляр `create_app`).
  - `test_loopback_requests_are_open_without_password` — `TestClient` c `client=("127.0.0.1", 123)` на `/auth/me` → `open_mode=True`; защищённый роут доступен без cookie.
  - `test_non_loopback_requires_session` — `client=("10.0.0.5", 1)` на защищённый роут без cookie → 401; с login-cookie → 200.
  - `test_bearer_token_still_works_for_machines` — api_token-конфиг + `Authorization: Bearer ...` → 200.
  - `test_require_secure_bind_accepts_password_config` — хост `0.0.0.0`, нет api_token, есть auth.json → без исключения; нет ни того ни другого → ValueError.
  - `test_set_password_cli_writes_auth_file` — CliRunner + monkeypatch getpass.
- [ ] **Step 2: Run tests to verify they fail** — `pytest tests/test_auth_login.py -v` → FAIL.
- [ ] **Step 3: Implement** — `loom/server/auth.py` + правки по интерфейсам выше. В `LoomConfig`: `auth_file: str = "~/.loom/auth.json"` (env `LOOM_AUTH_FILE`) + conftest isolation. Формат auth.json: `{"username", "salt": hex, "hash": hex, "updated_at"}` (никаких секретов в `to_dict()`).
- [ ] **Step 4: Run tests to verify they pass** — `pytest tests/test_auth_login.py tests/test_web_ui.py tests/test_server_api.py -v` → PASS (существующие auth-тесты не сломаны).
- [ ] **Step 5: Commit** — `feat(auth): scrypt password login with signed cookie and loopback open mode`.

### Task 4: Launcher — bare `loom`, `--open`, `loom doctor`, Windows

**Files:**
- Modify: `loom/cli/main.py` (`app` конфигурация, `main` callback, `serve`), `webapp` — ничего
- Test: `tests/test_cli_launcher.py`

**Interfaces:**
- Consumes: существующий `serve` (main.py:513-574, uvicorn импортируется в теле — тестовый шов).
- Produces: `app = typer.Typer(name="loom", ..., invoke_without_command=True, no_args_is_help=False)`; `main(ctx: typer.Context, version: bool = ...)` — без подкоманды вызывает ту же функцию, что `serve`, с `open_browser=True`; `serve(..., open_browser: bool = typer.Option(False, "--open/--no-open", ...))`. Резолюция открытия: `--no-open` / `LOOM_OPEN_BROWSER=0` → никогда; `--open` или bare `loom` или `LOOM_OPEN_BROWSER=1` → открыть (`webbrowser.open(url)` в `threading.Timer(0.8, ...)` после старта; URL `http://<host>:<port>/`, для 0.0.0.0 → 127.0.0.1). Нативный Windows (`sys.platform == "win32"`) → `serve`/`update` печатают инструкцию WSL2 и выходят 1 (fail-closed, §5).
- `loom doctor` — команды без сервера: собрана ли SPA (`webapp/dist/index.html`), доступность песочницы (`sandbox-exec` на macOS / `bwrap` на Linux), git-чекаут с origin, настроен ли auth.json/токен, версия Python; на Windows печатает инструкцию WSL2; exit 0/1.

- [ ] **Step 1: Write the failing tests** (`tests/test_cli_launcher.py`):
  - `test_bare_loom_starts_serve_and_opens_browser` — monkeypatch `uvicorn` в `sys.modules` + `webbrowser.open` → `runner.invoke(app, [])` → вызовы `serve`-логики и `webbrowser.open` с `http://127.0.0.1:8000/`; help НЕ печатается (exit 0, в stdout нет "Usage").
  - `test_no_open_flag_and_env_disable_browser` — `--no-open` и `LOOM_OPEN_BROWSER=0` → `webbrowser.open` не вызывался.
  - `test_serve_help_still_lists_subcommands` — `loom --help` работает, подкоманды на месте.
  - `test_doctor_reports_missing_spa_build` — без `webapp/dist` → сообщение с командой сборки (`npm ci && npm run build`), exit 1.
  - `test_doctor_on_windows_prints_wsl2_instruction` — monkeypatch `sys.platform` → инструкция WSL2, без traceback.
- [ ] **Step 2: Run tests to verify they fail** — `pytest tests/test_cli_launcher.py -v` → FAIL.
- [ ] **Step 3: Implement** — по интерфейсам выше; не ломать `test_version` и `test_serve_exits_1_on_insecure_bind` (текущие тесты CLI).
- [ ] **Step 4: Run tests to verify they pass** — `pytest tests/test_cli_launcher.py tests/test_cli*.py -v` → PASS.
- [ ] **Step 5: Commit** — `feat(cli): bare loom launcher with browser open and doctor command`.

### Task 5: SPA login — username/password form, «запомнить меня», AuthMe-контракт

**Files:**
- Modify: `webapp/src/views/LoginView.tsx`, `webapp/src/api/client.ts`, `webapp/src/api/types.ts`, `webapp/src/store/appStore.ts`, `webapp/src/App.tsx` (L551-559), `webapp/src/components/SettingsDialog.tsx` (L203-206 копирайт)
- Test: `webapp/src/**/*.test.ts`, `webapp/tests/visual/support/api.ts` (+ `interactions.spec.ts`)

**Interfaces:**
- Consumes: `GET /auth/me` → `{ok, authenticated, open_mode, auth_required, username}` (Task 3); `POST /auth/login` `{username, password, remember}` (Task 3).
- Produces: `api.login(input: {username: string; password: string; remember: boolean})` (вместо `login(token)`); `AuthMe`-тип обновлён; `LoginView` — поля «Имя пользователя», «Пароль», чекбокс «Запомнить меня», кнопка «Войти»; подсказка про токен удалена полностью (включая `#token=`-копирайт); open-mode ветка сохранена («доступ открыт, вход не требуется»).
- Тестовый стаб: `stubApi` знает `/auth/me`, `/auth/login`, `/auth/logout`; `API_PATH`-регекс покрывает `/auth`.

- [ ] **Step 1: Write the failing tests** — vitest: `loginView.test.ts` (валидация пустых полей, отправка `{username,password,remember}`, ошибка 401 → инлайн «Неверные имя пользователя или пароль» без уточнения); `appStore.test.ts` (новый кейс `actions.login` через новый контракт). Visual: `interactions.spec.ts` — сцена login с новой формой; стаб отдаёт `auth_required: true`.
- [ ] **Step 2: Run tests to verify they fail** — `cd webapp && npx vitest run src/views/LoginView.test.ts` (и обновлённый `appStore.test.ts`) → FAIL.
- [ ] **Step 3: Implement** — по интерфейсам выше. Копирайт: без упоминания токена. SameSite/cookie-семантика на сервере уже сделана (Task 3).
- [ ] **Step 4: Run tests to verify they pass** — `cd webapp && npm run typecheck && npm test` → PASS; `npm run test:visual:update` (обновить/добавить базы login-сцены, коммит PNG).
- [ ] **Step 5: Commit** — `feat(webapp): password login form with remember me`.

### Task 6: SPA update banner + кнопка «Обновить и перезапустить»

**Files:**
- Modify: `webapp/src/api/client.ts`, `webapp/src/api/types.ts`, `webapp/src/store/appStore.ts`, `webapp/src/App.tsx` (баннер над контентом), `webapp/src/components/UpdateDialog.tsx` (новый)
- Test: `webapp/src/store/appStore.test.ts`, `webapp/tests/visual/support/api.ts`, `webapp/tests/visual/interactions.spec.ts`

**Interfaces:**
- Consumes: `GET /system/update-check` (Task 1: `{update_available, behind_count, remote_date, ui_update_supported}`), `POST /system/update` → `{ok, steps, error}` (Task 2), `GET /health` (poll после рестарта).
- Produces: `api.updateCheck()`, `api.runUpdate()`; состояние `update: {available, behindCount, remoteDate, running, steps, error}` в appStore; баннер «Доступно обновление: N коммитов от <дата>» + кнопка «Обновить и перезапустить»; диалог показывает лог шагов (`steps[].log`), после успеха poll `/health` до восстановления и `location.reload()`; при `ui_update_supported=false` (docker) — вместо кнопки подсказка «Обновите на хосте: docker compose build --pull && up -d»; ошибки (dirty tree и т.п.) показываются текстом из `error` с инструкцией.
- Проверка обновлений: при открытии UI и раз в 6 ч (`setInterval` в appStore/bootstrap).

- [ ] **Step 1: Write the failing tests** — vitest: `updateBanner.test.ts` (показ/скрытие баннера по `update_available`, docker-подсказка, шаги диалога, ошибка); стаб `support/api.ts` ветки `/system/update-check`, `/system/update`, `/health`.
- [ ] **Step 2: Run tests to verify they fail** — `npx vitest run src/store/appStore.test.ts` (новые кейсы) → FAIL.
- [ ] **Step 3: Implement** — по интерфейсам выше; стили — существующие токены (новые цвета не нужны); контраст проверить `npm run check:contrast`.
- [ ] **Step 4: Run tests to verify they pass** — `npm run typecheck && npm test && npm run check:contrast && npm run build` → PASS; visual-сцена баннера: `npm run test:visual:update` + коммит.
- [ ] **Step 5: Commit** — `feat(webapp): update banner with one-button managed update`.

### Task 7: Docs + acceptance walkthrough

**Files:**
- Modify: `README.md` (deploy: launcher, `loom update`/кнопка, login, systemd/loom-serve.sh, WSL2/Docker), `docs/api.md` (`/system/*` таблица, §Authentication: login/logout/cookie, Bearer для машин, депреция токен-вставки), `.env.example`
- Test: `tests/test_acceptance_updates_login.py`

**Interfaces:**
- Consumes: всё из Tasks 1-6.
- Produces: acceptance-тесты по критериям спеки §6 (1-6), построенные на фикстурах предыдущих задач (tmp git-репо + TestClient + CliRunner): критерий 1 (bare `loom` не показывает help), 2 (кнопка: бэкап→ff-only→рестарт), 3 (грязное дерево → отказ), 4 (loopback без входа; login+remember; Bearer работает), 5 (6 попыток → задержка/отказ, ответ не раскрывает пользователя), 6 (Windows → инструкция).

- [ ] **Step 1: Write the failing tests** — `tests/test_acceptance_updates_login.py`, по критериям выше (там, где критерий уже покрыт юнитом — один интеграционный сценарий на связку).
- [ ] **Step 2: Run tests to verify they fail** — `pytest tests/test_acceptance_updates_login.py -v` → FAIL (частично — что-то уже падает как несвязанное).
- [ ] **Step 3: Implement docs** — README/docs/api.md/.env.example по Files; при необходимости доделать код под критерии.
- [ ] **Step 4: Run full project checks** — `uv run --frozen ruff check … && ruff format --check … && mypy loom && pytest tests/ -q --cov=loom --cov-fail-under=82` и webapp-набор из AGENTS.md → всё PASS.
- [ ] **Step 5: Commit** — `docs: update and login deployment guide and api reference`.
