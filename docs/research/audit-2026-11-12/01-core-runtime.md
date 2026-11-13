# Аудит: ядро исполнения (loom/core, loom/agent, loom/execution, loom/runner, loom/healing)

Дата: 2026-11-12. Аудитор: core-runtime (task-1). Только чтение; исходники не менялись.
Все проверки запускались на `.venv/bin/python` (uv run в песочнице падал на кэше).

## Вердикт (2-4 предложения)

Ядро в целом заметно крепче, чем обещает бэклог: write-ahead ledger, immutable-план с двойным
дайджестом, «нет успеха без exit 0 + проверенных outputs + pid», контейнмент файловых
инструментов через `resolve()` — всё это реально работает, а не только в тестах. Но два
инварианта держатся на имени, а не на поведении: «единственная точка запуска Nextflow» и
«единственная точка вызова инструментов» проверяются AST-гардами, которые ловят только
литеральные `spec.run`/`dispatcher.run` и импорт `loom.runner.nextflow` — прямой
`subprocess.run(["nextflow", ...])` и алиасированный `d.run(...)` проходят молча.
Нашёл один воспроизводимый P1: детектор NO_PROGRESS считает вызовы инструментов, а не шаги,
поэтому один ход с четырьмя неудачными параллельными вызовами убивает сессию после первого же
шага. Плюс три P2: утечка conda-окружения между параллельными запусками, падение `grep` на
read-root и самосертифицирующиеся output-контракты скриптовых шагов.

## Баги

### P1. NO_PROGRESS считает вызовы, а не шаги: один батч из 4 неудачных вызовов завершает сессию

**Где:** `loom/agent/loop.py:432-442` (idle инкрементируется на каждый вызов в `turn_handle`),
`loom/agent/loop.py:730-735` (лестница `guard.observe_idle(idle)`), `loom/agent/guardrails.py:189-191`
и `142-170` (`halt_at = max(3, no_progress_window + 1)`).

**Что:** `idle` — счётчик «шагов без нового артефакта», но в батче он растёт на каждый вызов.
При дефолтном `no_progress_window=3` порог halt = 4, поэтому **один** ход модели с четырьмя
неудачными параллельными вызовами немедленно даёт `AgentStop.NO_PROGRESS` с причиной
«4 steps in a row produced no new artifacts» — хотя шаг был один. Модель не получает даже
recovery-nudge, который по контракту (docs/agent-auto.md §9, комментарий loop.py:727-743) должен
прийти первым.

**Доказательство (воспроизведено):**

```python
# 4 parallel_safe инструмента, все возвращают ToolResult(ok=False, error="file not found")
# одна ModelDecision с tool_calls из 4 вызовов, затем final
run = run_loop(decide=..., registry=reg, budget=Budget(max_steps=10))
print(run.stop, run.reason, run.steps)
# -> no_progress 4 steps in a row produced no new artifacts 1
```

Вывод: `stop: no_progress | reason: 4 steps in a row produced no new artifacts | steps: 1`.

Смешанный батч тоже врёт: `[успешный вызов, 3 падения]` даёт в observations
`[[prompt]] the last 3 steps produced no new artifact; change the approach` и
`[[prompt]] Нет новых данных уже несколько шагов...` — при том что шаг дал свежий артефакт
(первый вызов `fresh-data`), а «шагов» было 1. Тот же счётчик тратит и recovery-nudge.

**Влияние:** сессия обрывается на нормальном сценарии (модель шлёт батч из 4 чтений, 3 файла
отсутствуют — типичный кейс). Бюджет `no_progress_window` фактически означает «N вызовов»,
а не «N шагов», т.е. параллелизм сокращает бюджет в 4 раза.

**Как воспроизвести:** скрипт выше (полный текст — в истории сессии);
дефолтные пороги: `DEFAULT_GUARDRAILS.no_progress = (warn_at=2, halt_at=3)`,
`for_run` поднимает halt до `max(3, window+1)=4`.

**Тестовый пробел:** все тесты no-progress используют одиночные решения
(`tests/test_agent_loop.py:103-123`, `126-147`, `670-685`), батч не покрыт.

### P2. Conda-окружение шага протекает в параллельный шаг, объявивший `env=None`

**Где:** `loom/execution/nextflow_runner.py:466-493` (`_launched_environment`), `947-955`
(вызов `run_pipeline` внутри `with _launched_environment(environment)`),
`loom/runner/nextflow.py:222-231` (`Popen` наследует `os.environ`).

**Что:** `_launched_environment` патчит глобальный `os.environ` (PATH, CONDA_PREFIX) под
`_LAUNCH_ENV_LOCK`, но **только когда `env_dir is not None`**. Ветка `env_dir is None`
(`yield` без лока) может в этот момент запустить свой процесс и унаследовать чужой префикс.
Докстринг утверждает обратное: «the lock keeps two concurrent launches from seeing each other's
prefix».

**Доказательство (воспроизведено):** два потока, шаг A с `env="myenv"`, шаг B с `env=None`,
фейковый `run_pipeline` фиксирует первый элемент PATH:

```
expected env bin: /tmp/.../envs/myenv/bin
A first PATH entry: /tmp/.../envs/myenv/bin
B first PATH entry: /tmp/.../envs/myenv/bin   <-- B declared no env
```

**Влияние:** шаг, объявивший «окружение деплоймента», может выполниться бинарями чужого
окружения; provenance при этом утверждает обратное. Окно — длительность `run_pipeline` до
`Popen` (валидация + запись params.yaml), поэтому в проде вероятность ниже, чем в пробе с
5-секундным удержанием, но она не нулевая; параллелизм включён по умолчанию
(`loom/core/config.py:52` `max_concurrent_runs = 2` → `loom/server/manifest_driver.py:559-573`
`PlanLimits.max_parallel=2` → `loom/execution/executor.py:286`).

**Как воспроизвести:** см. скрипт в истории; ключ — `env=None` не берёт лок.

### P2. `grep` падает на любом совпадении внутри объявленного read-root

**Где:** `loom/agent/tools/files.py:285-333`, строка `327`:
`hits.append(f"{self._relative(path)}:...")`, а `_relative` (files.py:105-106) делает
`path.relative_to(self.root)`; для пути из read-root это `ValueError`, а `append` стоит вне
`try` (try закрывает только 309-319), поэтому исключение уходит из инструмента.

**Доказательство (воспроизведено):**

```
read_file ok: True
list_dir ok: True
GREP RAISED: ValueError '/private/tmp/loom_grep_probe/data/x.txt' is not in the subpath of '/private/tmp/loom_grep_probe/ws'
```

**Влияние:** документированная возможность «declared read roots are readable»
(`tests/test_agent_tools.py:151`) работает для `read_file`/`list_dir`, но `grep` по
read-root всегда возвращает ошибку, если совпадение есть (и `ok`-пусто, если нет). В проде
read_roots передаются: `loom/server/agent_driver.py:371-381, 436` (data_dir, work_dir,
env_root). В цикле это превращается в `TOOL_ERROR`-наблюдение (loop.py:372-379), данные не
теряются, но ход тратится. P2.

**Как воспроизвести:** `WorkspaceFiles(ws, read_roots=(data,)).grep({"pattern": "needle", "path": str(data)})`.

### P2. Output-контракты скриптовых шагов самосертифицируются: `runner.log` засчитывается как «обязательный output»

**Где:** `loom/execution/models.py:205-269` (`OutputContract` — запрещены только абсолютные
пути, `..` и NUL; списка запрещённых файлов нет), `loom/execution/compiler.py:128-138`
(`_script_contracts` кладёт glob модели как есть) и `:551`; `loom/execution/executor.py:816`
(`verify_outputs(step, work_dir)`); `loom/runner/nextflow.py:177, 219-220` — `trace.txt` и
`runner.log` пишутся в тот же work_dir.

**Доказательство (воспроизведено):** work_dir содержит только `runner.log` (и `params.yaml`),
`results/` не существует; шаг с `outputs=(OutputContract(name="ok", glob="runner.log"),)`:

```
ok: True artifacts: ('runner.log',) hashes: {'runner.log': 'a8e89d...'}
note: results/ does not exist: True
```

**Влияние:** для шага с локальным `.nf`-скриптом (нет манифеста, outputs объявляет модель —
`models.py:427-452`, `ProposalStep.outputs`) контракт может назвать служебный файл раннера,
и шаг станет `succeeded` с нулевым аналитическим результатом. Дальше на этом строятся
freeze/provenance/verdict. Формально «exit 0 + проверенные outputs + pid» соблюдены, фактически
доказательство пустое. Для реестровых пайплайнов (outputs из манифеста) дыры нет.
P2 (риск целостности evidence; нужен denylist служебных файлов).

### P2/косметика. Мёртвый дубликат кода в `grep`

`loom/agent/tools/files.py:310-314`: после `skipped += 1; continue` идут ещё раз
`skipped += 1; continue` — недостижимо (ruff это не ловит). Без влияния.

## Архитектурные слабости

1. **AST-гарды проверяют имена, а не поведение.** `tests/test_agent_tool_contract.py:257-278`
   ищет только литеральные атрибуты `spec.run`/`dispatcher.run` и только в `loom/agent`.
   `tests/test_single_execution_path.py:185-251` запрещает импорт `loom.runner.nextflow` и
   вызовы `run_pipeline`/`default_runner_fn`. Проверено: модуль с
   `subprocess.run(['nextflow','run','main.nf'])` даёт `import_violations=[] call_violations=[]`;
   алиасированный `d.run(spec, args)` не виден гарду (`dispatcher_run=[]`). Т.е. «единственная
   точка запуска Nextflow» — конвенция о символах, а не инвариант: любой новый модуль может
   запустить Nextflow напрямую и пройти все гейты.
2. **Две неохваченные точки вызова диспетчера.** `loom/execution/ptc_bridge.py:329`
   (`self._dispatcher.run`) и `loom/server/agent_driver.py:1671` (`ToolDispatcher().run`) —
   семантически корректны (обе ловят исключения, `ptc_bridge:330`, `agent_driver:1690`), но
   гард «единственная точка» их не видит и не сможет поймать регрессию рядом с ними.
3. **Отмена — только на границах.** `should_stop` проверяется в начале итерации
   (`loop.py:477`) и перед каждым вызовом батча (`loop.py:567`), но не внутри `decide()` и не
   внутри инструмента: 120-секундный bash (`shell.py:62`) или вызов модели не прерываются.
   В таблице «Закрыто» бэклога (строка 21) это звучит как закрытый баг; в «Отложено» п.6 —
   как открытый P1. Формулировку «закрыто» надо читать как «проверяется на границах».
4. **Лечение по подстроке.** `OOMStrategy.matches` (`loom/healing/strategies.py:284-288`)
   срабатывает на `"Killed"`/`"OOM"`/… в хвосте лога — «Task was killed» по таймауту тоже
   подходит; repair тогда удваивает память. Repair с `kind="repair"`, но без фактического
   изменения ресурсов всё равно исполняется (`service.py:502-535` + `_healed_resources`,
   `953-970`: при `M >= memory_budget_gb` возвращается исходный ресурс) — до 2 лишних полных
   прогонов упавшего пайплайна. Бесконечного retry нет: `MAX_REPAIRS_PER_RUN=2`.
5. **Бюджет вызовов инструментов проверяется только между шагами** (`loop.py:496` `budget.check()`),
   а `charge_tool_call` — в `turn_handle` (`loop.py:389`): батч может перелететь
   `max_tool_calls`. Policy-denied/unknown-tool вызовы вообще не списываются.

## Заявленный функционал: что реально работает / что нет

| Заявление | Статус | Доказательство |
|---|---|---|
| Immutable `ExecutionPlan`, план нельзя подменить | **Работает** | `_Strict(frozen=True)`; `ExecutionPlan._check_identity` пересчитывает `plan_id`/`plan_hash` (`models.py:598-616`); `PlanStore.load` сверяет `plan_hash` и `session_id` (`plan_store.py:152-162`); `PlanStore.save` отвергает другой body для той же ревизии |
| «Единственная точка запуска Nextflow» (guard-тест) | **Частично** | только импорт `loom.runner.nextflow` и символы `run_pipeline`/`default_runner_fn`; прямой `subprocess.run(["nextflow",...])` проходит (проверено) |
| «Нет успеха без exit 0 + outputs + pid» | **Работает на уровне ledger/executor** | `executor._finish` `799-869`: non-zero → FAILED без верификации; `verify_outputs` fail → FAILED; pid None → `missing_pid`; `ledger.finish(SUCCEEDED)` требует VERIFIED + frozen + exit 0 (`ledger.py:1096-1106`) |
| Свежий work-dir на каждую попытку, один side effect на ключ | **Работает** | `executor._work_dir` `871-893`; `prepare_for_launch` возвращает `created` только вставившему (`ledger.py:706-768`); `_IN_FLIGHT`+`_claim_attempt` |
| «Параллельные tool-calls ломали историю» — закрыто | **Работает** | `model.py:338` `validate(history)`; цикл отвечает на каждый объявленный вызов на всех путях выхода (`turn_unexecuted`, loop.py:363-370) |
| «Исключение инструмента вылетало из цикла» — закрыто | **Работает** | `turn_execute` ловит `Exception` → `TOOL_ERROR` (`loop.py:372-379`); обе не-loop точки тоже ловят |
| «Неизвестный инструмент завершал сессию» — закрыто | **Работает** | `loop.py:614-632`: запись + ответ + `continue` |
| «NO_PROGRESS после трёх успешных чтений» — закрыто | **Работает для одиночных вызовов; сломано для батчей** | см. P1 выше |
| Отмена сессии | **Работает на границах, не внутри вызова** | `loop.py:477,567`; бэклог п.6 сам это признаёт |
| OOM-doubling без бесконечного retry | **Ограничено** | `MAX_REPAIRS_PER_RUN=2`, потолок `min(64GB, plan budget)`; ложные срабатывания по подстроке |
| `wait_run`/`read_logs` больше не врут | **Закрыто удалением** | гард `tests/test_single_execution_path.py:336-341`; `read_run` на неизвестный id → `UNKNOWN_RUN` (`pipeline.py:452-455`) |

## Что проверено и в порядке (охват)

- **Файловые инструменты, symlink escape:** проба с `ws/link -> /outside`: `glob` не показывает,
  `grep` скипает, `read_file`/`write_file`/`edit_file` отказывают, внешний файл не изменён.
- **Строгая валидация аргументов:** `ToolArgs(strict=True, extra="forbid")`, `ToolSpec.__post_init__`
  не даёт зарегистрировать нестрогую модель; dispatcher валидирует до хендлера (`base.py:161-181`).
- **Бюджет:** reservation-before-call + settle при исключении (`loop.py:506-519`), durable deadline
  (`budget.py:59-69`), перенос счётчиков из `LoopState` (`loop.py:259-262`).
- **Ledger:** терминальные состояния финальны (`_assert_not_terminal`), ownership-проверки,
  adoption отказывает при свежем heartbeat (`ledger.py:885-896`), `mark_verification(invalid)`
  требует actor и пишет audit+event.
- **OutputVerifier:** при провале не отдаёт artifacts/hashes; symlink-цикл и неразрешимый литерал —
  fail-closed (`outputs.py:105-171, 221-269`); `verify_frozen` не «воскрешает» изменённые outputs.
- **Целевые тесты:**
  ```
  pytest -q tests/test_agent_loop.py tests/test_agent_tool_contract.py \
    tests/test_agent_guardrails.py tests/test_single_execution_path.py \
    tests/test_healing.py tests/test_healing_strategies.py \
    tests/test_runner_params.py tests/test_agent_tools.py
  # -> 188 passed in 24.15s
  ```
- Прочитано без построчной проверки поведения: `loom/execution/recovery.py` (832 стр.),
  `loom/core/sandbox*.py`, `loom/agent/{compaction,policy,jobs,subagent}.py`.

## Открытые вопросы к другим аудиторам

1. **claims-evidence:** где именно README/security-model утверждает «no shell anywhere»?
   Раннер действительно без shell (`nextflow.py:188-231`), но инструмент `bash` — это
   `bash -c` по контракту (`shell.py:1-24`) и по умолчанию `LOOM_SHELL_SANDBOX=auto`
   (без платформенного sandbox остаётся только effect policy). Если доки читаются как
   «агент не может запускать shell», это ложное заявление.
2. **state-server:** `orchestration.py:1136-1147` — если `_maybe_drive_goal` бросит исключение,
   `_release_execution` не выполнится (вызов не в `finally` внутри `finally`) → lease висит
   до TTL 300 с. Проверьте, есть ли защита выше.
3. **webapp:** при остановке батча по repeat-guard (`loop.py:583-588`) неисполненные вызовы
   получают ответ в транскрипте, но события `agent_step` для них не публикуются — остаётся ли
   в SPA вечный спиннер у `tool_started` (публикуется в `loop.py:692-701` до барьера)?
4. **claims-evidence:** `MAX_REPAIRS_PER_RUN=2` и «макс. 2 вмешательства» — совпадает ли с
   документацией и с тем, что видно в UI/отчёте?

## Мои гипотезы для атаки

1. **«Один батч из 4 неудачных вызовов убивает сессию» — это баг, а не задумка.** Попробуйте
   опровергнуть: возможно, профили ограничивают число параллельных вызовов на ход (<3) или
   драйвер выставляет `no_progress_window` ≥ 4 для всех боевых профилей. Проверьте
   `agent_driver.py`/`orchestration.py`: какие `GuardrailConfig` реально передаются, и есть ли
   лимит на размер `tool_calls` в адаптере.
2. **«Утечка окружения между параллельными запусками реальна».** Опровержение: если компилятор
   всегда проставляет `env` всем шагам плана одинаково (или `env` вообще не доезжает из
   proposal в PlanStep), смешанный план невозможен. Я вижу `env=proposed.env` (`compiler.py:560`)
   и `_environment(step)` — но проверьте, что `run_plan` действительно принимает `env` от модели.
3. **«Скриптовой шаг можно засчитать успешным на `runner.log`».** Опровержение: найдите гейт,
   который отсекает служебные имена (denylist в `validate_plan`, review-gate, проверка в
   provenance). Я такого не нашёл (`grep runner\.log` по `loom/` даёт только чтения).
4. **«AST-гарды ловят только имена».** Опровержение: найдите третий, семантический гейт
   (pre-commit, CI-скрипт в `ci/`, ruff-правило), который ловит `subprocess.run(["nextflow"...])`
   или алиасированный `dispatcher.run`.
5. **«idle — это вызовы, а не шаги» подтверждается и для `guard.observe_result`:** батч из
   одинаковых вызовов даёт одну observation на шаг, но `step_observation` берётся последняя —
   попробуйте показать, что mixed-батч может дать ложный REPEATED_RESULT halt.

## Круг 2: атака чужих находок

### 1. state-server P1-1 «recovery не срабатывает, если рестарт внутри lease TTL 300 с» — **CONFIRMED** (и хуже, чем заявлено), severity P1

Атаковал по (а)/(б)/(в): периодического sweeper-а нет, а `recover_session` — не он.
- `resume_running_sessions` вызывается ровно в двух местах и оба — **однократно при старте**:
  `api.py:992-993` (lifespan, `if app.state.resume_on_start`) и `queue/worker.py:163-193, 247`
  (`_recover_running_sessions` **до** цикла `while`). Ни `asyncio.create_task`, ни таймера, ни
  повторного тика: `grep "create_task|Timer(|while True"` по `loom/server`+worker даёт только
  `api.py:1026` (это `_drain` при shutdown).
- `claim_execution` (`store.py:1903-1936`) действительно позволяет забрать lease после истечения
  (`WHERE execution_leases.expires_at <= excluded.heartbeat_at`), но **претендента после TTL нет**:
  единственный стартовый заход уже вернулся с `lease_held`.
- Застрявшая сессия остаётся `running` → занимает слот: `worker.py:76-86` считает
  `list_sessions(status="running")`, `run_once` при `analysis_running >= limit` не диспатчит
  ничего (`worker.py:111-114`). При `max_concurrent_runs=2` один жёсткий краш навсегда режет
  ёмкость вдвое до вмешательства человека.
- Что видит оператор: `POST /sessions/{id}/resume` внутри окна отдаёт 409
  («expected 'paused'», `orchestration.py:499-501`, `api.py:1836-1838`) — не молчание, это плюс;
  а `POST /sessions/{id}/steer` **принимается** (`STEERABLE_STATUSES` включает `running`,
  `runner_common.py:100`, `orchestration.py:523-533`) и сообщение висит в очереди навсегда —
  drain'а нет, драйва нет.
- Единственные способы расклинить: новый рестарт процесса, `_on_job_done` wake
  (`orchestration.py:1230-1232`), или новый submit после истечения TTL. Автоматики нет.
- Уточнение формулировки: это не «задержка 300 с», а **одноразовая попытка, которая не
  повторяется вообще**; TTL лишь определяет, сработает ли она при *следующем* старте.

### 2. state-server P2 «refused терминален, но cancel перезаписывает его в cancelled» — **PARTIAL**, severity P3

Механизм подтверждён, но достижимость и ущерб уже, чем в заявлении.
- `refused` реально ставится в проде: отказ оператора на pre-drive гейте
  (`orchestration.py:369-379`) и `SnapshotChanged` — вход изменился между admission и запуском
  (`orchestration.py:1364-1368`). Терминальность признаётся везде, кроме cancel-путей:
  `recovery.py:87`, `gc.py:53`, `api.py:2058,2089` включают `refused`; `store.py:686`,
  `orchestration.py:864`, `batch.py:38` — нет.
- Достижимость: per-session `POST /sessions/{id}/cancel` **не существует** (есть только
  `/sessions/{id}/runs/{run_id}/cancel` и `/batch/{id}/cancel`); `_drain` при shutdown
  отменяет только активные. Значит перезапись идёт через `cancel_batch` (`batch.py:158-161`) →
  `cancel_session` → `store.cancel_if_active` (`orchestration.py:906`).
- Ущерб: (1) `cancel_if_active` только пишет строку — второго терминального события нет
  (`_stop_session` не вызывается, `orchestration.py:906` возвращает результат напрямую), так что
  «двойного done» я не подтверждаю; (2) статус в RO-Crate врёт — `provenance/export.py:491`
  пишет `session["status"]` = `cancelled`, хотя `decision`-факт говорит `refused`;
  (3) счётчик `cancel_batch` считает отказ отменой; (4) после перезаписи `_is_cancelled` =
  True (`orchestration.py:685-690`) и follow-up на refused (`orchestration.py:1230-1231`) больше
  невозможен.
- Итог: это не P2 (нет потери данных, вердикт/отчёт опираются на `decision`-факт), а **P3** —
  рассинхрон трёх констант «терминальных статусов», видимый в ярлыке и в crate.

### 3. Добиваю свою гипотезу №1 (P1 про батч) — **CONFIRMED для боевого профиля**, severity P1 остаётся

Проверил проводку и лимиты:
- Дефолтный `agent_mode="auto"` (`core/config.py:208`) → `_hitl_profile_of` → `"smart"`
  (`runner_common.py:459`) → `DEFAULT_GUARDRAILS` (`policy.py:595-601`); `manual` — тоже
  DEFAULT (`policy.py:604-611`); `explore` → `FREE_GUARDRAILS` (`policy.py:614-621`).
- `agent_driver.py:741, 1026` передаёт `guardrails=hitl.guardrails`, а `no_progress_window`
  **нигде в `loom/server` не переопределяется** → `run_loop` берёт дефолт 3
  (`loop.py:210`), `for_run` ставит `halt_at = max(3, 4) = 4` для DEFAULT и
  `max(8, 4) = 8` для FREE (`guardrails.py:142-170`).
- Лимита на число tool_calls в одном ходе нет: `model.py:351` берёт **все** `response.tool_calls`;
  `MAX_PARALLEL_TOOL_CALLS=4` — только размер пула (`loop.py:46, 453`); в `loom/llm` нет ни
  `parallel_tool_calls`, ни иного капа.
- Замер (проводка как в проде: `guardrails=<профиль>`, window=3):
  ```
  smart/manual (DEFAULT): n=4 -> stop=no_progress steps=1 | 4 steps in a row produced no new artifacts
  smart/manual (DEFAULT): n=3 -> stop=final steps=2
  explore (FREE):         n=4 -> stop=final steps=2
  explore (FREE):         n=8 -> stop=no_progress steps=1 | 8 steps in a row produced no new artifacts
  ```
- Вывод: **в проде достижимо при 4 неудачных/непустых-повторных вызовах в одном ходе** для
  дефолтного smart и manual (это ровно документированный размер гибридного батча = 4), и при 8
  для explore. Батч из 3 не убивает, но съедает nudge и пишет ложное «last 3 steps» — то есть
  мягкий эффект ловит любой батч ≥3. P1 подтверждён; формулировку уточняю с «один ход с 4
  неудачными» на «один ход с 4 не-fresh вызовами (smart/manual) / 8 (explore), либо 3+1 добор
  на следующем ходе».
