# Auto-mode agent: итоги ревью и бэклог

Три независимых ревьюера прошли по `git diff b814d58..HEAD` (рантайм агента,
инструменты, профилирование, проводка в сессию, тесты). Ниже — что закрыто и что
сознательно отложено.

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

## Отложено (известные ограничения)

1. **История сообщений при manual-resume.** Адаптер пересобирается и повторяет
   наблюдения как ToolMessage без соответствующего assistant tool_call; нужен
   сохранённый транскрипт в `agent_state`.
2. **Рестарт посреди agent-прогона** уходит в legacy-граф и падает без события.
3. **Плановая сессия ещё не исполняется.** Выбор цепочки по профилю
   (`loom/chains/registry.py`) и колбэк прогресса в `run_dag` готовы, но
   сессия по-прежнему запускает один пайплайн: нужны ветка
   `run_pipeline_node` для цепочки, агрегация трасс в provenance и события
   процента. Дизайн: `docs/superpowers/specs/2026-11-04-planned-execution-design.md`.
4. **Лаунчер в продакшене не создаётся**: `ThreadedLauncher` есть только в
   тестах, реального воркера Nextflow для него нет.
5. **Валидация аргументов по схеме** в `run_loop` не enforced (схемы уже
   отдаются модели); `params` пайплайна не проверяются манифестом.
6. **Бюджет по времени** перезапускается на каждом manual-resume; нет
   per-step USD cap; блокирующий вызов модели/инструмента не прерывается.
7. **Остановки** (`budget`/`loop`/`no_progress`) пишут outcome вне докумен-
   тированного enum и не попадают в агрегаты.
8. **Артефакты профиля** не регистрируются в таблице artifacts (браузер SPA их
   не видит).
9. **Конфиг-переменные агента** не валидируются по диапазону и не покрыты
   тестами.
10. **Реальный процент прогресса.** `trace.txt` сообщает только о завершённых
    задачах, а Nextflow не публикует план задач до конца запуска: процент
    пайплайна посчитать не из чего. Нужен плановый исполнитель (DAG), тогда
    процент = завершённые шаги плана. Разбор: `docs/superpowers/plans/
    2026-11-04-agent-s5-progress.md`.
