# Loom: автономный агент и продакшен-готовность — план реализации

> **Статус:** составлен 2026-11-08 по итогам трёх ревизий в чате (аудит ветки
> `feat/agent-foundation`, требования к автономности, архитектурный разбор).
> Каждая заметка чата прослеживается до задачи в разделе «Трассировка».

**Цель:** довести Loom до автономного универсального агента, который работает по
естественному языку без `analysis.yaml`, свободно и безопасно использует bash и
Nextflow в песочнице, обращается к человеку только при настоящей необходимости,
сам проектирует эксперименты и работает с полнотекстовой литературой — и при
этом закрывает архитектурные дефекты, блокирующие продакшен.

## Статус на 2026-11-08

- **Сделано:** 0.1–0.3, 1.1–1.3 (после ревью: B1/M1/M2 закрыты коммитом
  `fix(execution): execute a selector plan and protect the manifest pin`),
  2.1–2.2, 2.4, 3.1–3.3, 4.1–4.2, 5.1–5.4.
- **Частично:** 4.3 (промпт субагента требует методы и числа; отдельного
  eval-probe пока нет), 2.3 (background в container backend остаётся
  ограничением, задокументирован).
- **Фаза 6 сделана в безопасной форме:** `EnvelopeProfile` (`loom/decision/profiles.py`)
  загружается из YAML, а `GatePolicy.profiles` допускает валидированный
  организм/assay мимо экспериментального конверта. `ExecutionPlan` не менялся,
  поэтому `plan_hash` и сохранённые ревизии целы. Профиль обязан совпасть по
  assay с `plan.data_kind` (WGS-профиль не пускает RNA-seq), валидированный
  профиль требует owner, known-good run и reference, дубликаты отклоняются.
  Калибровка порогов для конкретных организмов (рис, томат, бактериальные
  панели) — доменная работа на реальных прогонах, а не код.
- **Фаза 7.2 сделана:** пул драйвов теперь = `max_concurrent_runs + 2` (при
  явном `max_workers` поведение прежнее), поэтому разговор не ждёт в очереди за
  двумя многочасовыми пайплайнами.
- **Осталось только ops/опциональное:** Фаза 7.3 (пиннинг реальных референсов —
  нужны архивы на томе) и Фаза 8.3 (eval-пробы).
- **Ревью:** независимый субагент с чистым контекстом проверил коммит
  `38394ad` и нашёл блокер (план с селектором компилировался, но не мог
  исполниться); исправление — `59bc08d`. Второй проход нашёл N1–N8: раннер
  держал снимок реестра (пин посреди сессии не доезжал до запуска), dedupe по
  sha256 схлопывал два PLACEHOLDER-релиза, `pin_reference` и подсказка
  пайплайнов смотрели в глобальный реестр вместо bundle-локального, раннер
  предпочитал реестр манифестному пину, digest без identity принимался,
  `_session_entry` не падал при пропаже identity, а `load_reference_entries`
  глотал ошибку парсинга. Все закрыты: раннер перечитывает реестр на каждом
  запуске (`references_path`), проверка релиза идёт до dedupe, pin/guide
  используют путь сессии, digest с несколькими identity отклоняется,
  `_session_entry` падает при читаемом реестре без identity, а битый YAML
  всплывает как `invalid_plan`. Третий проход нашёл M1–M4: компилятор принимал
  digest, общий для двух identity (план компилировался и всегда падал), пустой
  файл реестра считался отсутствующим, `_session_entry` резолвился для планов
  без референса, а битый реестр ронял весь drive на этапе промпта. Закрыты:
  общий digest отклоняется уже на компиляции, пустой файл — fail-closed,
  сессионный entry резолвится только когда шаг его требует (и на компиляции,
  и на execute/recovery — четвёртый проход нашёл, что execute резолвил его
  безусловно), guide рендерит ошибку реестра вместо падения, неизвестный
  пайплайн сохраняет свою ошибку, а запись `pin` стала атомарной с
  уникальным временным именем.
- **Фаза 7.1 сделана:** стриминговые дельты коалесцируются в одно событие
  за окно (50 мс / 512 символов), хвост сбрасывается в finally драйва; контракт
  события не изменился (реальный seq, строка в store), а число записей через
  единственный writer-lock падает на порядки.
- **Фаза 7.3 — ops:** пиннинг реальных референсов требует самих архивов на томе;
  процедура описана в README и не является кодом.
- **Итог ревью:** пять проходов независимого субагента с чистым контекстом.
  Последний нашёл fail-open: WGS-профиль допускал RNA-seq план к AUTO; закрыто
  сверкой assay с `plan.data_kind`, обязательными доказательствами профиля
  (owner, known-good run, reference) и сверкой reference с планом. Финальный
  вердикт — **SHIP**; полный прогон 2252 passed, 8 skipped, ruff/mypy чистые.
- **Статус:** цель закрыта 2026-11-08; рабочее дерево чистое, все изменения
  закоммичены.

**Ограничения (не нарушать):**
- `uv run --frozen`; новых зависимостей нет без нужды (stdlib/native-first).
- Проверки перед «готово»: ruff check + format, mypy, pytest --cov-fail-under=82,
  webapp typecheck/test/format/contrast/build, playwright --ignore-snapshots.
- Контракты доказательности не ослабляются: write-ahead RunLedger, неизменяемые
  планы, RO-Crate, вердикты. Автономность не покупается ценой audit trail.
- Токены темы — только `web/design/tokens.css` + `npm run sync-tokens`.
- Коммиты conventional, английский; хирургические диффы.

---

## Фаза 0 — гигиена и baseline

### Task 0.1: Закоммитить правку loom-index
**Файлы:** `tools/loom-index/loom-search`, `tools/loom-index/loomrag.py`
- [ ] `chore(tools): refresh stale index in-process and exclude work dirs`
- [ ] `--refresh` инкрементально пересобирает устаревшие файлы до поиска;
      `EXCLUDE_DIRS` + `loom_work*` не индексируются.

### Task 0.2: Убрать временную папку из рабочего дерева
**Файлы:** `.scratch-analysis/` (untracked), `.gitignore`
- [ ] Проверить, что внутри только выгрузки DSH-доков и скрипты извлечения.
- [ ] Удалить (или добавить в `.gitignore`, если нужна локально) — до мержа в main.

### Task 0.3: Зафиксировать baseline проверок
- [ ] `ruff check`, `ruff format --check`, `mypy loom`, `pytest -q` — записать
      результат до правок, чтобы отличать свои регрессии от существующих.

---

## Фаза 1 — автономность без analysis.yaml (блокер №1)

Сейчас `_session_reference` (`loom/server/runner_service.py:1827`) берёт референс
только из сохранённого `analysis_yaml`, а `PlanProposal` не имеет поля reference.
Сессия, созданная текстом, не может запустить пайплайн с `reference_required`.

### Task 1.1: ReferenceSelector в предложении плана
**Файлы:** `loom/execution/models.py`, `loom/execution/compiler.py`
- [ ] `ReferenceSelector {organism, assembly, source_release?}` (extra=forbid).
- [ ] `ProposedStep.reference: ReferenceSelector | None`; шаг без него наследует
      сессионный референс (обратная совместимость).
- [ ] `compile_agent_proposal` резолвит селектор через реестр и пинит digest в шаг.
- [ ] Тест: proposal с reference компилируется с `reference_sha256`, без него — None.

### Task 1.2: Динамический резолв референса на момент run_plan
**Файлы:** `loom/server/runner_service.py`, `loom/execution/service.py`,
`loom/agent/tools/pipeline.py`
- [ ] `_session_reference` → fallback: реестр `references/registry.yaml` по селектору
      шага, а не только manifest.
- [ ] `pin_reference` пишет в реестр; следующий `run_plan` той же сессии видит пин
      (сейчас PlanService создан один раз с `reference=None`).
- [ ] Тест: текстовая сессия → `pin_reference` → `run_plan` на reference_required
      пайплайне проходит компиляцию и доходит до лаунча (fake runner).

### Task 1.3: Честная ошибка вместо молчаливого None
- [ ] Если пайплайн требует референс, а он не разрешён — `run_plan` возвращает
      actionable `invalid_plan` («pin_reference или укажи reference в шаге»), а не
      падение в Nextflow.
- [ ] Тест на текст ошибки.

---

## Фаза 2 — безопасный автономный bash (блокер №2)

Документация обещает `sandbox-exec`/`bwrap`, но `ShellTools.run`
(`loom/agent/tools/shell.py:119`) при backend=process запускает голый `bash -c`,
а `ShellTools` в `runner_service.py:2336` создаётся без `SandboxPolicy`.

### Task 2.1: Передать политику в ShellTools
**Файлы:** `loom/server/runner_service.py`
- [ ] `ShellTools(..., policy=sandbox_policy_for(workspace, read_roots))`.

### Task 2.2: Обернуть bash в платформенную песочницу
**Файлы:** `loom/agent/tools/shell.py`, `loom/core/sandbox.py`
- [ ] `argv = sandboxed_command(["bash","-c",command], policy)`; `None` → fail closed
      (как для shell/R сейчас), никогда не silent host fallback.
- [ ] Тест: запись вне workspace и сеть из bash заблокированы; `LOOM_AGENT_SHELL=on`
      не расширяет ФС-периметр.

### Task 2.3: Background jobs в container backend
**Файлы:** `loom/agent/tools/shell.py`
- [ ] Сейчас `background=true` при container возвращает ошибку — реализовать
      отслеживание handle (или явно задокументировать как ограничение в README).

### Task 2.4: Проверить, что Python-песочница не регрессировала
- [ ] Тесты `test_sandbox_wrapper.py` + новые на bash.

---

## Фаза 3 — аппрувы, которые не превращают работу в конвейер (блокер №3)

`_grant_signature` (`runner_service.py:322`) хэширует ВСЕ аргументы: «разрешить на
сессию» для одного файла не действует на второй. `READ_ONLY_SHELL_COMMANDS`
(`policy.py:61`) не знает `samtools/seqkit/bcftools`.

### Task 3.1: Scope-гранты вместо полного хеша аргументов
**Файлы:** `loom/agent/policy.py`, `loom/server/runner_service.py`, `loom/server/store.py`
- [ ] Грант = `(tool, scope)`, где scope выводится детерминированно: для `download` —
      `source:<db>`, для `bash` — `workspace`, для `write` — `workspace`.
- [ ] Грант по-прежнему не может расширить hardline floor и deny-globs.
- [ ] UI: «Разрешить на сессию» показывает, какой класс операций открывается.
- [ ] Тест: два разных download из NCBI после одного гранта не спрашивают.

### Task 3.2: Read-only классификатор для био-утилит
**Файлы:** `loom/agent/policy.py`
- [ ] `seqkit stats/head/fx2tab`, `samtools flagstat/idxstats/stats/head`,
      `bcftools stats/head`, `fastqc -v`, `bedtools --version` — read-only.
- [ ] Всё, что пишет (`-o`, `-@` с output, `-r`) — остаётся ASK.
- [ ] Табличные тесты на каждую команду.

### Task 3.3: Дефолт политики под автономность
**Файлы:** `loom/core/config.py`, `.env.example`, README
- [ ] `agent_ask_effects`: read-only сеть/шелл не спрашивают, мутирующие — да.
- [ ] Задокументировать `LOOM_AGENT_MODE=auto` как рекомендуемый (explore принудительно
      гейтит `run_plan` — `runner_service.py:2533`).

---

## Фаза 4 — сеть и полнотекстовая литература (блокер №4)

`_NoRedirectHandler` (`network.py:47`) рубит любые 301/302: ломаются DOI, Ensembl,
NCBI Datasets, полный текст EuropePMC. `literature` отдаёт только абстракты.

### Task 4.1: Проверяемые редиректы
**Файлы:** `loom/agent/tools/network.py`
- [ ] Свой handler: до 5 хопов, каждый `_validate_public_url(newurl)`; приватные,
      loopback, link-local и `.local` — отказ (SSRF floor сохранён).
- [ ] Тест: редирект на 127.0.0.1/169.254/10.x запрещён; на публичный CDN — разрешён.

### Task 4.2: `literature` action=fulltext
**Файлы:** `loom/agent/tools/network.py`, `loom/agent/tools/sources/`
- [ ] EuropePMC `/{id}/fullTextXml`, парсинг секций Methods/Results (stdlib XML).
- [ ] Бюджет символов и кэш как у остальных запросов.
- [ ] Тест на фикстуре XML.

### Task 4.3: Извлечение параметров из статей
- [ ] `delegate_research` получает задачу «найди методы и численные параметры» и
      возвращает структурированную выжимку (метод, параметры, DOI).
- [ ] Eval-probe: синтетическая статья → параметры в ответе.

---

## Фаза 5 — дизайн эксперимента внутри агента (блокер №5)

`assistant/service.py` — изолированный JSON-вызов для кнопки UI, не в ToolRegistry.

### Task 5.1: `profile_data` tool
- [ ] Обёртка над `loom/intake/profiling.py` + `build_profile`: вид данных, число
      сэмплов, QC-риски, пригодные пайплайны. Effect READ.

### Task 5.2: `design_experiment` tool
- [ ] Обёртка над `assistant/service.py` + доступ к `literature`/`ncbi`.
- [ ] Возвращает draft (гипотеза, группы, контрасты, глубина, риски) и предложенные
      параметры `run_plan`; ничего не запускает.

### Task 5.3: `interpret_results` tool
- [ ] Обёртка над `interpret_biology`; отделяет наблюдения от гипотез, ссылается на
      метрики прогона.

### Task 5.4: Скиллы под сценарии
**Файлы:** `skills/experiment-design/SKILL.md`, `skills/rnaseq-design/SKILL.md`,
`skills/metagenomics-qc/SKILL.md`
- [ ] Когда применять, какой пайплайн, какие параметры, ловушки, какие статьи читать.

---

## Фаза 6 — домен: конверты верификации не только E. coli (блокер №6)

`gate.py:140` жёстко требует `Envelope.ECOLI_WGS_VALIDATED`; `rules.py:58` —
правила только для E. coli. Любой другой организм уходит в ASK до старта.

### Task 6.1: Профили организмов/анализов
**Файлы:** `loom/decision/plan.py`, `loom/registry/`, `references/`
- [ ] `EnvelopeProfile {organism, assay, rules, thresholds, source}` в реестре
      (YAML рядом с пайплайном), а не в коде.

### Task 6.2: Обобщённый admission gate
- [ ] `decide_plan` берёт профиль из плана/реестра; auto разрешён, когда профиль
      валидирован (owner, pinned reference, calibrated thresholds, known-good run).

### Task 6.3: Профили для целевых организмов
- [ ] Рис (`Oryza_sativa`), томат (`Solanum_lycopersicum`), бактериальные панели —
      после калибровки порогов на реальных прогонах.

---

## Фаза 7 — продакшен-масштабирование (блокер №7)

### Task 7.1: Эфемерный стриминг вне SQLite
**Файлы:** `loom/server/events.py`, `loom/server/store.py`
- [ ] `answer_delta`/частые trace-тики — в in-memory bus; в `events` только
      структурные вехи (батч или порог 5 с), чтобы один writer-lock не голодал.

### Task 7.2: Отдельный пул под долгие Nextflow-ожидания
**Файлы:** `loom/server/runner_service.py`
- [ ] `ThreadPoolExecutor(max_workers=max_concurrent_runs)` для лаунчей; диалоговые
      шаги, pause/steer/cancel не блокируются часами.

### Task 7.3: Пиннинг реальных референсов (ops)
- [ ] `loom references pin/verify` на целевых организмах; `registry.yaml` без
      `PLACEHOLDER`; документировать процедуру.

### Task 7.4: Границы масштабирования
- [ ] README: явно «1 API + 1 worker», Postgres/S3 — roadmap, не обещание.

---

## Фаза 8 — верификация, документация, evals

### Task 8.1: Полный прогон
- [ ] ruff/mypy/pytest(82%)/webapp/playwright зелёные; записать результат.

### Task 8.2: Документация контракта автономности
- [ ] README/docs: путь без `analysis.yaml`, когда агент спрашивает, что такое
      scope-грант, честное описание песочницы bash, fulltext-литература.

### Task 8.3: Evals
- [ ] Пробы: текстовая сессия без манифеста; OOM+repair; отказ admission;
      fulltext→параметры; design_experiment.

### Task 8.4: Коммиты
- [ ] По одной фазе — один conventional-коммит, тесты в том же коммите.

---

## Трассировка заметок чата → задачи

| Заметка из чата | Задача |
|---|---|
| Закоммитить `tools/loom-index` | 0.1 |
| Удалить `.scratch-analysis/` | 0.2 |
| Запинить референсы `loom references pin/verify` | 7.3, 1.2 |
| RuleSpec для риса/томата/бактерий вместо E. coli | 6.1–6.3 |
| Работа без `analysis.yaml`, только естественный язык | 1.1–1.3, 3.3 |
| Агент спрашивает только при необходимости | 3.1–3.3 |
| Безопасная песочница с bash | 2.1–2.4 |
| Экономно пользоваться всеми био-инструментами | 3.2, 4.2, 5.1 |
| Nextflow-пайплайны через run_plan, не bash | 1.3, 8.2 |
| Дизайн экспериментов | 5.1–5.4 |
| Внешние БД и научные статьи, чтение и корректировка | 4.1–4.3, 5.2 |
| `delegate_research` для литературы | 4.3 |
| Скиллы вместо повторных объяснений | 5.4 |
| `agent_mode`, `ask_effects`, `pilot_admission` | 3.3, 6.2 |
| Дефект: reference не в PlanProposal | 1.1 |
| Дефект: bash вне OS-песочницы | 2.1–2.2 |
| Дефект: аппрувы по полному хешу | 3.1 |
| Дефект: редиректы заблокированы | 4.1 |
| Дефект: assistant изолирован от агента | 5.1–5.3 |
| Дефект: SQLite writer-lock и пул потоков | 7.1–7.2 |
