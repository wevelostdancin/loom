# Auto-mode agent: итоги ревью и бэклог

Три независимых ревьюера прошли по `git diff b814d58..HEAD` (рантайм агента,
инструменты, профилирование, проводка в сессию, тесты). Ниже — что закрыто и что
сознательно отложено. Второй проход — durable execution foundation
(Tasks 1-9, план `docs/superpowers/plans/2026-11-05-agent-foundation.md`):
его итоги в отдельной таблице ниже, а пункты «Отложено», которые он закрыл,
помечены в списке.

## Закрыто в этом проходе

| Находка | Где |
|---|---|
| Побег из workspace через symlink в `glob`/`grep` | `loom/agent/tools/files.py` |
| `zlib.error` на битом gzip валил сессию вместо риска | `loom/intake/quality.py` |
| FASTA под именем .fastq считался хорошими данными | `loom/intake/quality.py` |
| `NO_PROGRESS` после трёх успешных чтений | `loom/agent/loop.py` |
| Пинг-понг A/B/A/B обходил детектор лупов | `loom/agent/loop.py` |
| Исключение инструмента вылетало из цикла | `loom/agent/loop.py` |
| Неизвестный инструмент завершал сессию | `loom/agent/loop.py` |
| Отмена сессии игнорировалась циклом | `loop.py`, `session.py`, `runner_service.py` |
| `wait_run` считал проваленный запуск успехом | `loom/agent/tools/pipeline.py` |
| `read_logs` на неизвестный run id отдавал пустоту | `loom/agent/tools/pipeline.py` |
| Параллельные tool-calls ломали историю диалога | `loom/agent/model.py` |
| Схемы аргументов не доезжали до модели | `loom/agent/tools/base.py` |
| `agent_max_usd` не мог сработать (цена 0) | `core/config.py`, `runner_service.py` |
| Агент не видел данные и не мог отдать их в пайплайн | `files.py`, `pipeline.py`, `runner_service.py` |
| Профилирование отключалось при включённой admission | `runner_service.py` |
| Отказ на `profile_report`/`agent_step` уходил в legacy-граф | `runner_service.py` |
| Абсолютный путь samplesheet попадал в profile.json | `loom/intake/persist.py` |
| `agent_step` без `node` ломал транскрипт | `loom/agent/session.py` |
| Журнал не удалялся вместе с сессией | `loom/server/store.py` |
| Неограниченный рост состояния лаунчера, 32-битные id | `loom/agent/launcher.py` |
| Тесты, которые не могли упасть (бюджет, лонч, идемпотентность, auto) | `tests/test_runner_*.py` |
| Агентская сессия закрывалась `done` без отчёта (404) | `loom/provenance/finalize.py`, `runner_service.py` |

## Закрыто в durable execution foundation (Tasks 1-9)

Спека: `docs/superpowers/specs/2026-11-05-agent-foundation-design.md`.

| Находка (P0) | Чем закрыта |
|---|---|
| Свободный tool-loop, chain, single pipeline, preflight, healing и reproduce имели собственные вызовы Nextflow | всё компилируется в `ExecutionPlan` и исполняется `PlanService` → `PlanExecutor`; `NextflowStepRunner` — единственная точка запуска процесса, guard-тест запрещает direct runner calls вне execution layer |
| План, transcript и RunRecord не переживали restart | `PlanStore` (immutable ревизии), write-ahead `RunLedger`, durable transcript, execution lease и `recover_session` по матрице §4.6 спеки |
| Manual-resume отправлял провайдеру невалидную историю | transcript — единственная provider history; незавершённый tool-call отвечается из ledger; неясный исход write-tool — fail-closed `transcript_invalid` |
| Provenance собирался из текста LLM | crate из плана, запусков, входов, параметров, замороженных выходов, traces и окружения; оба text-based пути удалены, ответ модели — только секция Interpretation |
| Exit code 0 без обязательных outputs давал успех | `OutputVerifier`, explicit-exit-code gate, `done` требует crate и report; `verified_without_exit_code` — HITL, а не success |
| Cancel/shutdown не находили процесс, переживший restart | `launch.json` как источник liveness, cancel по durable work_dir/pid, shutdown только своих ledger-строк, adopt прогонов мёртвого boot |
| Аргументы инструментов не валидировались по схеме | `ToolDispatcher.run` — единственная точка вызова: pydantic-валидация аргументов и structured `ToolResult` |
| Не было честного процента | `pipeline_progress` от шага PlanRun: `{step, status, completed_steps, total_steps, percent}`, skipped/failed считаются завершёнными |

## Отложено (известные ограничения)

Статус после durable execution foundation: пункты 1, 2, 3, 4, 5 и 10 закрыты —
они оставлены как история и помечены; остальные открыты.

1. ~~**История сообщений при manual-resume.**~~ **Закрыто:** транскрипт
   провайдера durable (`agent_messages`), manual-resume восстанавливает его, а
   незавершённый tool-call отвечается из ledger.
2. ~~**Рестарт посреди agent-прогона** уходит в legacy-граф.~~ **Закрыто:**
   runtime-маркер + `recover_session` продолжают сессию из сохранённого плана и
   ledger; NULL-маркер — fail-closed HITL `runtime_unknown`.
3. ~~**Плановая сессия ещё не исполняется.**~~ **Закрыто:** `PlanService` —
   единственный execution path (план агента, chain, single pipeline, preflight,
   healing, reproduce); `run_dag`/`run_chain` больше не существуют.
4. ~~**Лаунчер в продакшене не создаётся**: `ThreadedLauncher` есть только в
   тестах, реального воркера Nextflow для него нет.~~ **Закрыто:** лаунчер,
   его воркер и их тесты удалены (Task 6, commit d31ca95); их роль выполняют
   `PlanExecutor` и execution lease, а процесс запускает `NextflowStepRunner`.
5. ~~**Валидация аргументов по схеме** в `run_loop` не enforced.~~ **Закрыто:**
   `ToolDispatcher.run` — единственная точка вызова с pydantic-валидацией,
   `params` пайплайна проверяются манифестом при компиляции плана.
6. **Бюджет по времени и прерывание.** Абсолютный deadline теперь durable:
   он пишется до первого вызова модели и переживает manual-resume и рестарт.
   Открыто: нет per-step USD cap, блокирующий вызов модели/инструмента не
   прерывается (P1).
7. **Остановки** (`budget`/`loop`/`no_progress`) пишут outcome вне докумен-
   тированного enum и не попадают в агрегаты.
8. **Артефакты профиля** не регистрируются в таблице artifacts (браузер SPA их
   не видит).
9. **Конфиг-переменные агента** не валидируются по диапазону и не покрыты
   тестами.
10. ~~**Реальный процент прогресса.**~~ **Закрыто для плановых прогонов:**
    `pipeline_progress` от шага PlanRun несёт `completed_steps`/`total_steps`/
    `percent`, skipped и failed считаются завершёнными шагами. Остаток пункта:
    процент *внутри* одного Nextflow-пайплайна по-прежнему не считается —
    Nextflow не публикует план задач до конца запуска. Разбор:
    `docs/superpowers/plans/2026-11-04-agent-s5-progress.md`.

## Отложено: P1 после P0 gate

Из спеки §3 (P1) — не заявляется как сделанное:

- hard USD budget и reservations до вызова модели;
- deterministic context compaction;
- effect-policy/approvals и network egress;
- per-node HITL для manual-планов;
- profiling P1: coverage, Phred detection, per-sample метрики;
- task-level scientific evaluation;
- новые пайплайны, скиллы, bio-tools и форматы.
