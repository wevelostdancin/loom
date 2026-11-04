# S1: профилирование, отчёт и журнал — план реализации

> **Для исполнителя:** обязательный сабскилл — superpower-test-driven-development.
> Шаги помечены чекбоксами.

**Goal:** агент при старте сессии детерминированно профилирует данные, пишет отчёт
(что понял / что подозрительно / что могу), ведёт журнал решений и отдаёт
агрегаты — без Nextflow и без LLM в измерительной части.

**Architecture:** новый слой `loom/intake` расширяется до полного профиля
(форматы уже есть, добавляются метрики качества и отчёт), журнал — таблица в
существующем `SessionStore`, агрегаты — SQL над ней. Проводка в сессию идёт
последней, за флагом, чтобы не ломать существующий execution path.

**Spec:** `docs/agent-auto.md` (§3.1–3.3, §8, §13 S1).

## Global constraints

- Python 3.11+, только stdlib в измерительном слое (numpy разрешён, FastAPI — нет).
- Профилирование не запускает Nextflow и не ходит в сеть.
- Никаких изменений в `loom/decision`, `loom/registry`, `loom/runner` в этом срезе.
- Существующие тесты не меняются; новые — только добавление.
- Проверки: `uv run --frozen ruff check`, `ruff format --check`, `mypy`, `pytest`.

## Review focus

- Субсэмпл: метрики не должны зависеть от полного файла (10 ГБ за минуту).
- Битые/пустые/обрезанные FASTQ: обязаны давать риск, а не исключение.
- Границы: `q30_fraction` в [0,1], `gc_fraction` в [0,1], `read_length >= 0`.
- Журнал append-only: порядок seq монотонный, запись не перезаписывается.
- Агрегаты не сканируют журнал дважды на одну метрику.

## Задачи

### T1. Метрики чтений — `loom/intake/quality.py`

Файлы: `loom/intake/quality.py` (new), `tests/test_intake_quality.py` (new).

- [x] Тест: идеальное качество `IIII` -> `q30_fraction == 1.0`; `!!!!` -> 0.0.
- [x] Тест: GC считается по основаниям подвыборки; пустой файл -> `None`.
- [x] Тест: адаптер `AGATCGGAAGAGC` в чтении -> `adapter_hit is True`.
- [x] Тест: дубликаты — одинаковые чтения дают `duplication_estimate > 0.5`.
- [x] Тест: битый/отсутствующий файл -> риск `unreadable`, без исключения.
- [x] Реализовать `measure_reads(path, sample_reads=1000) -> ReadQuality`.
- [x] `uv run --frozen pytest tests/test_intake_quality.py -q` зелёный.
- [x] Коммит: `feat(intake): measure read quality for the profile report`.

### T2. Отчёт `loom/intake/report.py`

Файлы: `loom/intake/report.py` (new), `tests/test_intake_report.py` (new).

- [x] Тест: здоровый парный датасет -> `risks` без blocking, `options` содержит auto и manual.
- [x] Тест: `< 1000` чтений -> риск `too_few_reads` (blocking).
- [x] Тест: одиночные риды при ожидании пар -> `orphan_mates`.
- [x] Тест: неизвестный тип -> `unknown_kind`; несколько образцов -> `mixed_samples`.
- [x] Тест: низкий Q30 (`< 0.8`) -> `low_quality`; адаптер -> `adapters_present`.
- [x] Тест: отчёт детерминирован (два вызова -> равные модели).
- [x] Реализовать `ProfileReport`, `Risk`, `Option`, `build_report(...)`.
- [x] Коммит: `feat(intake): build a human-readable profile report`.

### T3. Журнал решений — `loom/server/store.py`

- [x] Тест: `record_decision` возвращает монотонный seq; повторные записи не перетирают.
- [x] Тест: `decisions(session_id)` возвращает записи в порядке seq с JSON-полями.
- [x] Тест: неизвестная сессия -> пустой список, не исключение.
- [x] Таблица `decisions` + миграция (CREATE IF NOT EXISTS, старые БД не падают).
- [x] Методы `record_decision`, `decisions`, `decision_aggregates`.
- [x] Коммит: `feat(store): append-only decision journal`.

### T4. Агрегаты

- [x] Тест: 5 шагов, 2 кэш-хита, 1 ошибка -> агрегаты `steps=5, cache_hits=2, errors=1`.
- [x] Тест: агрегаты по скиллу и по инструменту.
- [x] Реализовать `decision_aggregates(session_id) -> dict` одним SQL.
- [x] Коммит: `feat(store): aggregate decision journal per session`.

### T5. Артефакты профиля

- [x] Тест: профиль сессии пишет `profile.json` и `evidence.json` в каталог артефактов.
- [x] Тест: JSON валиден, evidence перечисляет измерения, пути относительны.
- [x] Реализовать запись через существующий artifact store.
- [x] Коммит: `feat(intake): persist the profile and its evidence`.

### T6. Проводка в старт сессии (следующий инкремент)

- [ ] Флаг `LOOM_AGENT_PROFILING` (default off) — старый путь не меняется.
- [ ] Профиль считается до графа, факты + журнал + SSE `profile_report`.
- [ ] `manual` -> `waiting_hitl` с типом `profile_report`; `auto` продолжает.
- [ ] UI: карточка отчёта и вкладка «Наблюдения» (отдельный инкремент).

## Приёмка S1 (backend)

- Профиль папки с FASTQ строится < 60 s на 10 ГБ (субсэмпл 1000 чтений/файл).
- Отчёт содержит риски с evidence и два режима.
- Журнал пишет каждый шаг; агрегаты отдаются функцией и не сканируют дважды.
- `pytest`, `ruff`, `mypy` зелёные; старые тесты не тронуты.
