# S2: рантайм агента — инструменты, скиллы, цикл, бюджет

> **Для исполнителя:** superpower-test-driven-development. Шаги — чекбоксы.

**Goal:** агент умеет вызывать инструменты по JSON-схемам, подгружать скиллы по
релевантности, вести журнал, укладываться в бюджет и останавливаться, когда
перестаёт двигаться.

**Architecture:** новый пакет `loom/agent/`. Реестр инструментов с классами
эффектов; файловые инструменты ограничены workspace сессии; скиллы — markdown с
frontmatter и валидацией имён пайплайнов; цикл `plan → act → observe`
принимает модель через инъекцию (в S3 её заменит LangChain-адаптер), поэтому
тесты детерминированы и не ходят в сеть.

**Spec:** `docs/agent-auto.md` §5, §6, §7, §9, §13 S2.

## Global constraints

- Никакой сети в тестах; модель — фейковая функция.
- Файловые операции — только внутри workspace (обход путей отклоняется).
- Каждое действие пишется в журнал `decisions`; бюджет проверяется до вызова.
- `bash` в S2 не реализуется: shell требует явного аппрува и появится позже.
- Проверки: ruff, format, mypy, pytest.

## Задачи

### T1. Реестр инструментов и файловые операции

Файлы: `loom/agent/tools/base.py`, `loom/agent/tools/files.py`, `tests/test_agent_tools.py`.

- [x] Тест: пути вне workspace отклоняются (`../x`, абсолютный).
- [x] Тест: write → read → glob → grep по workspace.
- [x] Тест: неизвестный инструмент → ошибка, а не None.
- [x] Тест: реестр отдаёт описания без тел (для промпта).
- [x] Коммит: `feat(agent): tool registry with workspace-scoped file tools`.

### T2. Скиллы

Файлы: `loom/agent/skills.py`, `tests/test_agent_skills.py`.

- [x] Тест: frontmatter парсится (name/description/when/pipelines/parameters).
- [x] Тест: неизвестный пайплайн в `pipelines` → ошибка загрузки.
- [x] Тест: каталог отдаёт только имя и описание (без тела).
- [x] Тест: скилл без `pipelines` допустим.
- [x] Коммит: `feat(agent): load skills with validated pipeline bindings`.

### T3. Цикл и бюджет

Файлы: `loom/agent/budget.py`, `loom/agent/loop.py`, `tests/test_agent_loop.py`.

- [x] Тест: цикл выполняет tool-call модели, пишет журнал, возвращает итог.
- [x] Тест: превышен `max_steps` → остановка с причиной `budget`.
- [x] Тест: повтор того же действия (`tool` + `inputs_hash`) N раз → стоп `loop`.
- [x] Тест: нет новых артефактов K шагов → стоп `no_progress`.
- [x] Тест: стоимость вызова суммируется и проверяется до вызова.
- [x] Коммит: `feat(agent): bounded tool-calling loop with loop detection`.

## Не входит в S2

- Реальный LLM-адаптер и запуск пайплайнов (S3).
- `bash` (требует аппрува), сеть, explore-песочница.
