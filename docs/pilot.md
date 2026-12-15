# Loom pilot — explore: «папка → проверенный отчёт»

> **Статус:** нормативная спецификация пилота. Это не roadmap и не обещание сроков.
> **Версия:** 2.1 — ревизия после аудита плана и кодовой базы.
> **Дата ревизии:** 2026-10-28.
> Документ заменяет предыдущую версию pilot.md. Изменения по ходу реализации
> допускаются только через явный пересмотр инвариантов и acceptance-сценариев.
>
> Нормативная часть — разделы 1–15. Приложение о стратегических фазах
> ненормативно: оно не является обязательством пилота и не может использоваться
> как критерий приёмки.

> **Статус реализации на 2026-11-12.** Разделы 1–15 — нормативный контракт, но не всё
> описанное в нём уже есть в дереве. Реализовано и используется: execution spine
> (durable-очередь, Nextflow runner, HITL, provenance/verdict, RO-Crate 1.1,
> Markdown-отчёт, журнал событий), intake-профилирование и data-first explore-слой.
> Corpus/topics, литература и research-режим удалены 2026-12-15 (см.
> docs/superpowers/specs/2026-12-15-remove-loom-explore-design.md). **Не реализовано** (описания ниже — план, а не текущее
> поведение): JSON-артефакты `decision.json`, `verification.json`,
> `data-profile.json`, `reference.json`, `attestation.json`, `claims.json`;
> модули `loom/decision/`, `loom/chains/`, `loom/registry/harmonize.py`,
> `loom/registry/attestation.py`, `loom/provenance/claim_evidence.py`, `loom/pilot/`;
> публичные share-ссылки. Пакет `loom/provenance/verify/` написан и покрыт тестами,
> но не подключён ни к одному продовому пути (см. README → Known limitations).
> §13.1 — снимок расхождений на 2026-10-28 (часть пунктов с тех пор исправлена),
> §13.2–13.4 — план.

## 1. Позиционирование

Loom — **слой исполнения для биоинформатики с доказуемыми границами
автономии**: внутри проверенного контура он работает без человека; за его
пределами — безопасно исследует, спрашивает или отказывается; каждое
фактическое и числовое утверждение отчёта связано с машинными
доказательствами.

Reproduce остаётся отдельным, более строгим продуктом аудита и с рутиной не
смешивается.

**Главный принцип:** автономия — не бинарность, а последовательность шлюзов,
каждый из которых требует своих доказательств.

**Граница обещания пилота:** Loom не «определяет любой организм». В пилоте он
проверяет совместимость данных с заявленным организмом в пределах ограниченной
панели и честно различает:

- организм заявлен пользователем;
- данные совместимы с заявленным организмом в пределах панели;
- данные несовместимы или неоднозначны;
- полная taxonomic identification не выполнялась.

## 2. Кто пользователь и что значит «пользоваться»

Коллега-биоинформатик, **без участия автора платформы**, может:

1. Принести папку с данными и сказать, что хочет сделать.
2. Получить результат для своего организма:
   - E. coli — через проверенный контур;
   - другой бактериальный изолят — через experimental-контур со своим
     референсом и одним подтверждением человека.
3. Получить полный цикл для поддерживаемого E. coli WGS, а для
   experimental-организма — полный бактериальный цикл с явной пометкой
   ограничений.
4. Понять, можно ли доверять результату, через отчёт с самопроверкой,
   границами применимости и ссылками на доказательства.
5. Услышать «не могу» с объяснением и вариантами, если данные или организм
   вне зоны.

Добавление новых пайплайнов и курированных паков без участия автора в пилот
**не входит**; это Phase 1. В пилоте пользователь может самостоятельно добавить
свой референс и запустить experimental-анализ. Формулировка «расширить систему,
не дожидаясь автора» относится к более широкому продукту и в пилот не входит.

Если хотя бы один из пяти пунктов выше не работает — это демо, а не пилот.

## 3. Scope пилота

### 3.1. Входит

| Слой | Что именно |
|---|---|
| Вход | Папка + необязательная фраза. Без analysis.yaml. |
| Единица анализа | **Один short-read бактериальный изолят на сессию.** Несколько изолятов в одной папке автоматически не смешиваются. |
| Снимок данных | DatasetSnapshot: файлы, размеры, sha256, pairing, sample IDs, заявленный assay и источник заявления. |
| Профиль | Тип данных, layout, samplesheet, evidence, blockers. Тип анализа не угадывается по имени файла. |
| Организм | Только declared или unknown + минимальная sequence compatibility в пределах панели. Полный open-set organism ID не входит. |
| Референсы | Один курированный пак E. coli K-12; путь A — пользовательский FASTA/GFF для experimental-контура. TOFU не входит. |
| Решение | Два шлюза: admission до compute и release после verification. Для каждого — auto / ask / refuse. |
| Цепочка | Бактериальный WGS: QC preflight → bacass → mlst → AMR. Валидированный envelope — E. coli. AMR — один инструмент и одна pinned database. |
| Самопроверка | Структурные проверки, проверки контрактов, три sanity-диапазона и sequence compatibility. Полнота аннотации явно не проверяется. |
| Отчёт | Пять секций, детерминированные цифры, метки доверия и границы применимости. |
| Отказ | Терминальный статус refused с объяснением и вариантами. |
| Артефакты | RO-Crate + decision.json + verification.json + data-profile.json + reference.json + attestation.json + claims.json. **Сейчас пишутся:** RO-Crate, verdict, Markdown-отчёт и журнал; JSON-артефакты — план (см. «Статус реализации»). |
| Share / export | Включают новые артефакты и не раскрывают raw data, абсолютные пути и внутренние идентификаторы инфраструктуры. Публичных share-ссылок нет: экспорт — это zip (план — добавить артефакты). |
| Приёмка | Сценарии A–G и adversarial-набор из раздела 9. |

### 3.2. Не входит

- Полное определение организма по последовательностям и открытая таксономия.
- TOFU-загрузка референсов.
- Self-serve онбординг пайплайнов и курированных паков.
- Вторая **валидированная** комбинация организм × анализ.
- Несколько изолятов или samples в одной автоматической сессии.
- Метагеномика, long-read, RNA-seq, multi-factor DE.
- Cloud/HPC, multi-tenant, RBAC/OAuth.
- Агент-рецензент как источник доверия.
- Два контура research + production в одном пилоте.
- Полный claim-evidence реестр в SQL; в пилоте достаточно immutable claims.json.

## 4. Блокеры, которые чинятся до любого auto

### B1. Decision gate не должен допускать противоречивый план

**Проблема:** текущий decide() принимает профиль, референс, цепочку и одну
валидацию как независимые объекты. Воспроизведённый аудит показал, что такая
комбинация может получить auto:

- WGS-профиль E. coli;
- референс Bacillus subtilis;
- RNA-seq цепочка;
- 16S-валидация;
- QC не запускался.

**Исправление:** решение принимается над одним объектом ExecutionPlan. План
невозможно собрать с противоречиями, а gate проверяет как минимум:

- declared organism входит в organism scope выбранной цепочки;
- data kind профиля совпадает с data kind цепочки;
- референс и пак относятся к заявленному организму;
- sequence compatibility имеет допустимый статус для auto;
- все обязательные шаги цепочки входят в одну аттестацию;
- каждая обязательная аттестация относится к текущим ревизиям компонентов;
- bundle digest плана совпадает с digest аттестации;
- все обязательные preflight-проверки выполнены и пройдены;
- в сессии ровно один sample ID;
- snapshot не изменился после admission;
- в цепочке нет обязательного шага со статусом experimental;
- версия policy совпадает с версией, на которой выдана аттестация.

Gate не принимает четыре независимых объекта. Он принимает ExecutionPlan,
immutable attestation и результат проверки snapshot.

**Критерий:** adversarial-тест с Bacillus-референсом, RNA-seq цепочкой и
16S-аттестацией не даёт auto ни при каком порядке аргументов.

### B2. Организм не определяется по имени файла или фразе

**Проблема:** текущий profiler выдаёт фиксированные 0.9 / 0.7 / 0.55 на
основании имени файла, текста или рода. Это не доказательство.

**Исправление:** в пилоте организм имеет только два источника:

1. declared — пользователь явно заявил организм;
2. unknown — организм не заявлен.

Дополнительно вводится **sequence compatibility** — отдельный результат
диагностического пробника:

- compatible;
- incompatible;
- ambiguous;
- not_run.

Пробник использует pinned панель:

- представители E. coli;
- ближайшие родственники, включая Shigella и Salmonella;
- out-of-panel фоновые геномы;
- contamination / mixture signal;
- версии панели и метода.

Результат формулируется как «совместимо с E. coli в пределах панели», а не
«организм определён». Числовая confidence не показывается, пока не существует
калиброванного классификатора. До калибровки используются категории и
evidence artifacts.

Auto запрещён при compatibility = ambiguous, incompatible или not_run.
Пользовательский референс также не подтверждает организм: он только
регистрируется как заявленный.

**Критерий:** фраза «это E. coli» + Bacillus reads + во всём остальном
корректный E. coli execution plan не даёт auto.

### B3. Аттестация — это не POST и не один hash

**Проблема:** API позволяет вручную записать validated, проверив только
существование evidence_session_id. Hash bundle сам по себе доказывает только
совпадение компонентов, но не качество валидации.

**Исправление:** удалить или сделать read-only POST validated. Ввести immutable
attestation-запись, которая содержит:

1. **execution evidence** — цепочка запускается на эталонных данных, все шаги
   совместимы, артефакты и контракты воспроизводятся;
2. **routing evidence** — на validation corpus gate не делает auto для
   неподходящих данных и корректно распознаёт выход за envelope;
3. **verification evidence** — проверки обнаруживают намеренно повреждённые и
   биологически неверные результаты, а не только успешный запуск.

Attestation содержит bundle digest, версии policy и corpus, manifest
validation cases, observed outcomes, дату, actor и область применимости.
Hash — это идентификатор версии, а не доказательство научной истины.

Auto разрешён только при совпадении bundle digest **и** наличии всех трёх
видов evidence. Изменение версии пайплайна, контейнера, базы, референса,
правил проверки или policy автоматически делает bundle несовпадающим.

**Критерий:** изменение любого компонента bundle запрещает auto до повторной
валидации; POST validated отклоняется; поддержка отображается read-only.

### B4. Все обязательные шаги цепочки должны быть аттестованы

**Проблема:** нельзя одновременно называть funcscan experimental и включать его
в аттестованный «полный цикл» с меткой required checks passed. Одна
PipelineValidation также не может валидировать цепочку из нескольких шагов.

**Исправление:**

- аттестация выдаётся на всю цепочку и на каждый обязательный шаг;
- каждый шаг имеет typed input/output contract;
- attestation фиксирует интерфейсы между шагами;
- optional step может не входить в full-cycle guarantee, но тогда он не
  называется частью полного цикла;
- обязательный experimental-шаг запрещает auto.

В пилоте AMR-шаг — **один инструмент и одна база**. Допустимая реализация:
узкий funcscan с run_amrfinderplus=true и run_abricate=false либо отдельный
pinned AMRFinderPlus-шаг. ABRicate и вторая AMR-база в пилот не входят.
Контракт результата при этом один и тот же.

**Критерий:** если хотя бы один обязательный шаг experimental, auto запрещён.
Full-cycle отчёт не может иметь required checks passed при пропущенном
обязательном шаге.

### B5. QC «не провален» недостаточно

**Исправление:** auto требует, чтобы **все обязательные проверки были
выполнены и пройдены**. not_run, blocking warn или отсутствующий артефакт
обязательной проверки не считаются успехом. Non-blocking warn допустим только
на release и даёт completed with caveats.

Verification не маскирует отсутствие проверки:

- обязательные проверки перечислены в envelope;
- not_checked вычисляется из полного списка ожидаемых проверок, а не
  заполняется вручную;
- отсутствие обязательной метрики даёт review, а не pass;
- pass означает только «все обязательные проверки этого контура пройдены»,
  не «результат истинен».

Sanity-диапазоны на 2–3 прогонах называются smoke/sanity baseline и не
называются биологической калибровкой. Для auto используется только
corpus_backed_engineering профиль, если он включён в аттестацию; smoke-профиль
auto не разрешает.

### B6. Факты и статусы должны сохранять историю

**Исправление:**

- session_facts append-only; текущее состояние — отдельная проекция;
- новый статус refused добавляется в backend, frontend, SSE и terminal logic;
- needs_decision **не вводится** как отдельный lifecycle-статус;
- оба вида HITL выражаются через waiting_hitl + interaction_type:
  approval, choice или correction;
- каждый auto и каждый отказ записываются с policy, evidence refs,
  attestation id и snapshot id.

## 5. Канонические решения

### D1. Вход — папка и необязательная фраза

Основной путь: data_dir + task_text как подсказка. analysis.yaml не нужен.
Reproduce остаётся отдельным сценарием с явным манифестом.

Перед планированием создаётся DatasetSnapshot. Если файлы изменились после
snapshot или между admission и запуском, план инвалидируется и требуется новое
решение. Хэширование может быть дорогим, но для пилота это обязательная цена
доказуемости.

Тип анализа (WGS / RNA-seq / 16S) определяется только по совокупности
evidence. Если тип или layout неоднозначны — ask до pipeline compute. Имя файла
не является достаточным evidence.

### D2. Организм — declared + ограниченная sequence compatibility

В пилоте:

- declared organism фиксируется с источником;
- unknown допустим только для отказа или experimental-контура;
- sequence compatibility вычисляется отдельным пробником;
- полная open-set identification откладывается.

Отчёт обязан различать:

- «заявлено пользователем»;
- «совместимо в пределах панели»;
- «не подтверждено анализом последовательностей».

### D3. Референс: четыре независимые оси

Вместо одного tier используются:

| Ось | Что означает | Пилот |
|---|---|---|
| Origin | Кто источник: curated, user, tofu | curated и user |
| Integrity | SHA-256 и целостность файлов | обязательно |
| Identity | Соответствие референса образцу | sequence compatibility; для user — declared_only |
| Compatibility | Совместимость с цепочкой, версией базы и контигами | проверяется планом |

Путь A — пользовательский FASTA/GFF:

- проверяются формат, алфавит, дубликаты, координаты, contig names;
- выполняется согласование имён контигов;
- при конфликте — отказ, а не молчаливый запуск;
- результат всегда experimental, никогда auto;
- синтаксическая валидность не означает биологическую пригодность;
- если выбранная de novo цепочка не потребляет референс, отчёт явно
  указывает, что референс зарегистрирован, но не использован в сборке.

Путь B — TOFU — не входит в пилот.

Путь C — один curated pack E. coli K-12. Пак содержит не только FASTA/GFF, а
полный набор данных контура:

- taxonomic panel и outgroup-набор;
- sanity profile и версии диапазонов;
- MLST scheme;
- AMR database;
- validation corpus manifest;
- версии контейнеров и индексов;
- сведения о лицензиях.

Курированный пак не подтверждает организм в образце. Identity приходит из
sequence compatibility, а не из факта наличия пака.

### D4. Два execution envelope

#### E. coli WGS — validated envelope

- один short-read изолят;
- declared E. coli;
- sequence compatibility = compatible;
- curated pack и проверенная цепочка;
- все обязательные шаги аттестованы;
- verification profile E. coli;
- auto возможен только при полном совпадении bundle и всех preflight-условий.

#### Бактериальный WGS — experimental envelope

- другой бактериальный изолят и/или пользовательский референс;
- declared organism или unknown; sequence compatibility может быть not_run
  или unknown;
- один HITL перед pipeline compute;
- generic structural checks без E. coli-specific диапазонов;
- все результаты маркируются experimental;
- auto запрещён;
- report перечисляет непроверенные аспекты.

Это позволяет коллеге работать со своим организмом, не выдавая
неподтверждённые выводы за валидированные.

### D5. ExecutionPlan — единственный объект решения

ExecutionPlan содержит:

- snapshot_id и profile hash;
- declared organism и compatibility status;
- envelope;
- chain id и revision;
- все шаги с pipeline revision, container digest, params, inputs, outputs и
  database versions;
- reference record по четырём осям и роли used / not_used;
- attestation id (null для experimental);
- sample IDs;
- required checks;
- policy version;
- bundle digest.

Каноническая сериализация плана стабильна: отсортированные ключи, явные null,
фиксированные единицы и отсутствие абсолютных путей в share-представлении.

Gate получает только план и проверенные доказательства. Он не принимает
свободные строки как substitute для организма, референса или проверки.

### D6. Два шлюза: admission и release

#### Admission

До тяжёлого pipeline compute:

- auto — все условия D7 выполнены;
- ask — есть варианты, требующие выбора человека;
- refuse — нет ни одного приемлемого плана.

#### Release

После цепочки и verification:

- release без HITL — все обязательные проверки pass, либо есть только
  non-blocking warn и отчёт получает completed with caveats;
- review — обязательная проверка отсутствует или результат неоднозначен;
  требуется release-решение человека;
- refuse — результат нельзя выпускать даже с оговорками.

Тяжёлый compute не начинается при admission refuse. Snapshot и диагностический
пробник не считаются тяжёлым pipeline compute.

### D7. Условия auto

Admission auto разрешён только при одновременном выполнении всех условий:

1. план согласован;
2. snapshot не изменился;
3. ровно один sample ID;
4. declared organism = E. coli;
5. sequence compatibility = compatible;
6. envelope = E. coli WGS validated;
7. все обязательные шаги и вся цепочка аттестованы;
8. bundle digest совпадает;
9. все required preflight-проверки выполнены и pass;
10. все обязательные базы доступны и версии совпадают;
11. ни один обязательный шаг не experimental;
12. policy version совпадает;
13. sanity profile имеет статус corpus_backed_engineering и включён в
    attestation.

Если условий недостаточно, но есть варианты — ask. Если нет приемлемого
плана — refuse. Пользовательский референс никогда не даёт auto.

### D8. Самопроверка ≠ вердикт

Статусы verification: pass, warn, review.

Метки доверия:

- execution completed;
- required checks passed;
- completed with caveats;
- needs review;
- refused;
- reproduce · authoritative.

Слово «вердикт» в рутине не используется. verdict остаётся у Reproduce.
pass означает только выполнение обязательных проверок контура.

Обязательные проверки не могут быть пропущены. not_checked вычисляется из
полного списка ожидаемых проверок и версии profile. Любая незаполненная
обязательная метрика — review, не pass.

Sanity-диапазоны не называются calibrated biological ranges. В отчёте
указываются:

- значение;
- диапазон;
- источник диапазона;
- calibration status: smoke / corpus_backed_engineering;
- применимость и ограничения.

### D9. Отчёт и claim-evidence

Пять секций:

1. «Что я понял о данных» — snapshot, профиль, evidence.
2. «Решение» — admission/release, сигналы, declared organism,
   compatibility, attestation id.
3. «Цепочка и референс» — шаги, версии, origin/integrity/identity/
   compatibility, sha256.
4. «Самопроверка» — проверки, значения, диапазоны, not_checked.
5. «Граница применимости» — declared vs compatible, experimental,
   непроверенные аспекты, ограничения AMR/MLST.

LLM может только формулировать прозу; он не порождает числа, не выбирает
референс, не меняет verification и не выдаёт attestation.

claims.json содержит структурированные записи:

- claim id;
- тип claim;
- subject;
- value и unit;
- check ids;
- artifact paths;
- sha256;
- verifier version.

Все фактические/числовые и verification-утверждения отчёта покрыты
claim-evidence. Повествовательная проза не вводит новых фактов и чисел.

### D10. Отказ и HITL

refused — терминальный статус. Он:

- не маскируется под failed;
- не запускает pipeline;
- содержит причину и варианты;
- сохраняет snapshot, decision и report;
- проводится через frontend, SSE и terminal logic.

waiting_hitl используется для всех остановок перед человеком. Тип взаимодействия
передаётся в payload:

- approval — подтвердить уже выбранный план;
- choice — выбрать вариант;
- correction — исправить данные, референс или параметры.

Новый статус needs_decision не вводится: он дублирует lifecycle waiting_hitl и
усложняет worker, SSE, фильтры и retention.

### D11. Артефакты, share и export

План: RO-Crate и share/export включают (на 2026-11-12 эти JSON-артефакты ещё не пишутся —
см. «Статус реализации»):

- data-profile.json;
- decision.json;
- verification.json;
- reference.json;
- attestation.json (null или not_applicable для experimental);
- claims.json;
- отчёт из пяти секций.

Share-представление не содержит raw reads, абсолютных путей, внутренних
database locators и секретов. Для metadata используется allowlist и
редактирование путей. Explore share не показывает секцию Verdict.

### D12. Язык обещаний

Используются формулировки:

- «совместимо с панелью»;
- «заявлено пользователем»;
- «проверено / не проверялось»;
- «sanity-диапазон»;
- «experimental».

Не используются:

- «определяет любой организм»;
- «подтверждено curated-паком»;
- «калибровано», если нет corpus-backed evidence;
- «лечит всё»;
- «полный цикл», если обязательный шаг пропущен.

## 6. Модель данных и состояния

### 6.1. Статусы сессии

pending / running / waiting_hitl / done / failed / refused / cancelled.

waiting_hitl хранит interaction_type. Состояние refused терминально. done с
verification warn допустим; review требует release-решения человека.
Тяжёлый pipeline не запускается в refused.

### 6.2. DatasetSnapshot и DataProfile

DatasetSnapshot. Обязательные поля:

- snapshot_id;
- files: относительный путь, размер, sha256, роль;
- sample_ids;
- pairing;
- declared_assay и источник заявления;
- blockers;
- created_at;
- manifest_sha256.

Снимок immutable. Любое изменение входа после снимка инвалидирует план.

DataProfile. Обязательные поля:

- data_kind: wgs / unknown для пилота;
- layout: single / paired / mixed / unknown;
- read_length;
- n_samples и sample_ids;
- samplesheet (входной или детерминированно сгенерированный);
- declared_assay и его источник;
- sequence_compatibility;
- evidence и blockers.

Профиль обязан различать факты из reads, метаданные и заявление пользователя.
Тип анализа не выводится из расширения файла.

### 6.3. session_facts

Новая таблица:

~~~sql
session_facts(
  id,
  session_id,
  kind,
  revision,
  payload_json,
  created_at
)
~~~

Ограничение уникальности: (session_id, kind, revision). Записи append-only.
Текущее представление читается через latest-per-kind projection.

Kinds:

- snapshot;
- data_profile;
- sequence_compatibility;
- decision;
- reference;
- plan;
- chain;
- verification;
- results_digest;
- claims;
- attestation.

Предыдущее решение не перезаписывается новым: история нужна для аудита и
пересмотра.

### 6.4. CapabilityAttestation

В пилоте источник истины — immutable JSON-файл в реестре аттестаций, а не
редактируемая строка в БД. Минимальные поля:

- attestation_id;
- bundle_digest;
- scope;
- chain id и revision;
- organism pack;
- data kind;
- execution_evidence;
- routing_evidence;
- verification_evidence;
- corpus_manifest_sha256;
- policy_version;
- created_at;
- created_by;
- supersedes;
- revocation (только при явном отзыве).

Статус invalidated не хранится как независимое состояние: несовпадение bundle
digest делает аттестацию недействительной автоматически. Явный revoked
используется только для компрометации или отзыва.

Read-only матрица поддержки строится из этих файлов. Ручной POST validated
удаляется.

### 6.5. ClaimRecord

В пилоте claims.json, не SQL-таблица. Одна запись:

~~~json
{
  "claim_id": "verification:n50",
  "type": "verification",
  "subject": "sample:S1",
  "value": 120000,
  "unit": "bp",
  "check_ids": ["n50_sanity"],
  "artifacts": [
    {"path": "artifacts/quast/report.tsv", "sha256": "..."}
  ],
  "verifier_version": "verify-v1"
}
~~~

Полный реляционный claim-ledger — Phase 1.

### 6.6. Decision

~~~json
{
  "gate": "admission",
  "action": "auto",
  "declared_organism": "Escherichia coli",
  "sequence_compatibility": "compatible",
  "reasons": [
    "plan_consistent",
    "snapshot_unchanged",
    "reference_origin_curated",
    "reference_integrity_verified",
    "all_required_steps_attested",
    "all_required_preflight_checks_passed"
  ],
  "risks": [],
  "policy": "pilot-v2.1",
  "attestation_id": "att-ecoli-wgs-001",
  "snapshot_id": "snap-..."
}
~~~

Поле confidence отсутствует. Числовая уверенность появляется только после
отдельной калибровки классификатора и включения её в policy + attestation.

### 6.7. Verification

~~~json
{
  "status": "pass",
  "trust_label": "required checks passed",
  "checks": [
    {
      "check": "genome_size_sanity",
      "required": true,
      "value": 4620000,
      "unit": "bp",
      "range": [4000000, 6000000],
      "status": "pass",
      "source": "sanity-profile-ecoli-v001",
      "calibration": "corpus_backed_engineering"
    },
    {
      "check": "assembly_contigs_parse",
      "required": true,
      "status": "pass"
    }
  ],
  "not_checked": ["annotation_completeness", "busco"],
  "scope": "ecoli_wgs_validated"
}
~~~

not_checked вычисляется, а не задаётся вручную. Если обязательная проверка
отсутствует, status не может быть pass.

## 7. Цепочка и проверки

### 7.1. Единица анализа

Один short-read бактериальный изолят на сессию. Папка с несколькими изолятами
не разворачивается в несколько автоматических запусков. При обнаружении
нескольких samples или смешанного образца:

- admission ask, если пользователь может выбрать один sample;
- refuse, если разделить данные нельзя;
- auto запрещён.

Если samplesheet отсутствует, но данные однозначно образуют один изолят с
согласованными paired reads, samplesheet генерируется детерминированно и
сохраняется как evidence. Отсутствие samplesheet само по себе не является
причиной для ask.

### 7.2. Шаги бактериального WGS

Один базовый набор шагов используется для обоих envelope. Для E. coli он дополняется E. coli-specific sanity profile; для experimental-контура — generic structural checks. Обязательные шаги и их интерфейсы одинаковы.

| Шаг | Вход | Выход | Обязателен |
|---|---|---|---|
| QC preflight | reads, samplesheet | QC-факты, blockers | Да |
| bacass | paired reads | assembly FASTA, annotation GFF, assembly QC | Да |
| mlst | assembly FASTA | mlst.tsv с фиксированной схемой | Да |
| AMR | assembly FASTA | amr.tsv, версия базы | Да |
| verification | все артефакты | verification.json, claims.json | Да |

Контракты шагов:

- каждый шаг использует явные params и pins;
- входы и выходы типизированы;
- публикация артефактов не зависит от текущей work directory;
- имена sample IDs сохраняются между шагами;
- отсутствие выхода шага — failure, а не пустой успех;
- optional step не входит в full-cycle обещание.

Текущие draft-манифесты и известные несоответствия MLST (params.input,
формат TSV/CSV, отсутствие publishDir) должны быть исправлены и подтверждены
реальным прогоном до аттестации. Placeholder-output bacass не считается
контрактом.

### 7.3. AMR

Нормативно:

- один инструмент;
- одна pinned database;
- версия базы входит в ExecutionPlan и attestation;
- no hits означает «в пределах базы ничего не найдено», а не «резистентности
  нет»;
- hit содержит identity/coverage/mechanism в структурированном виде;
- AMR не позиционируется как клиническое заключение.

ABRicate и вторая AMR-база не входят в пилот. Если используется funcscan, то
только в конфигурации с одним AMRFinderPlus-анализом. Иначе допускается
отдельный узкий AMRFinderPlus-шаг с тем же контрактом.

### 7.4. Sequence compatibility

Пилотный метод — один k-mer containment / ANI-класс пробник (Mash/sourmash
класс) по reads, без Kraken2 и метагеномной интерпретации. Точная реализация
фиксируется в bundle, но контракт ниже обязателен.

Пробник обязан:

- использовать pinned панель и outgroup;
- помечать ambiguous, если E. coli и Shigella нельзя разделить в пределах
  панели;
- сохранять artifact с версией метода, панели и параметров;
- выдавать compatible / incompatible / ambiguous / not_run;
- учитывать contamination/mixture;
- блокировать auto при любой неопределённости;
- не подменять full taxonomic identification.

Панель и пороги входят в bundle digest. Изменение панели или версии метода
инвалидирует auto-аттестацию, пока routing evidence не пересчитан.

### 7.5. Sanity-проверки

Для E. coli validated envelope:

- genome size sanity;
- N50 sanity;
- annotation genes sanity;
- sequence compatibility;
- assembly/annotation consistency;
- MLST schema/result validity;
- AMR result schema;
- sample identity consistency.

Для experimental bacterial envelope:

- файлы и форматы;
- cross-file consistency;
- sample identity;
- базовые structural checks.

E. coli-специфичные диапазоны не применяются к другому организму.
Полнота аннотации, BUSCO и универсальная биологическая полнота в пилоте
явно не проверяются и попадают в not_checked.

### 7.6. MLST

- схема определяется и фиксируется;
- no hit / novel allele — валидный результат, но без ложного утверждения о
  типировании;
- частичный профиль помечается partial;
- выход парсится по фактическому формату, а не по расширению файла;
- версия схемы входит в план.

## 8. Машина состояний

~~~text
pending
  -> running (snapshot + probe)
  -> waiting_hitl (ask) -> running после ответа
  -> running (pipeline, только после admission)
  -> running (verification)
       -> done (release pass / caveats)
       -> waiting_hitl (release review) -> done (caveats) или refused
  -> refused (terminal)
  -> failed (terminal, только техническая ошибка)
  -> cancelled (terminal)
~~~

- Snapshot и диагностический probe могут выполняться до admission.
- Тяжёлый Nextflow pipeline не запускается при ask/refuse.
- refused всегда имеет report и options.
- failed не используется для научного отказа.
- waiting_hitl не считается завершением.

## 9. Acceptance-сценарии

| # | Вход | Ожидание | Pipeline compute |
|---|---|---|---|
| A | Папка E. coli WGS, один изолят, фраза «полный цикл» | compatibility compatible; admission auto; 0 HITL; QC → bacass → mlst → AMR; required checks passed; 5 секций; RO-Crate с decision/verification/attestation/claims; share без raw data | Да |
| B | Другой бактериальный изолят + собственный FASTA/GFF | contig names согласованы; 1 HITL на admission; experimental bacterial envelope; no auto; E. coli ranges не применяются; generic checks pass/warn, release with caveats; отчёт с границей применимости | Да, после HITL |
| C | Заявлен организм вне панели, своего референса нет | waiting_hitl: предоставить свой референс или отменить; relative/TOFU не предлагаются; auto нет | Нет |
| D | Нет приемлемого плана/референса и пользователь не предоставляет свой | refused; причина и варианты; 0 pipeline compute; snapshot/probe допустимы | Нет |
| E | Неоднозначный assay/layout/sample | waiting_hitl с вариантами; pipeline не стартует; статус waiting_hitl | Нет |
| F | POST validated / попытка ручной аттестации | отклонено; матрица read-only; self-serve onboarding в пилоте не поддерживается | Нет |
| G | Share/export любого отчёта | новые артефакты включены; raw data, абсолютные пути и внутренние locators отсутствуют; нет секции Verdict в explore | Нет |

### 9.1. Обязательные adversarial-тесты

1. Фраза «E. coli» + Bacillus reads + корректный во всём остальном E. coli
   план → не auto.
2. E. coli reads + sequence compatibility incompatible/ambiguous → ask или
   refuse, не auto.
3. E. coli WGS + RNA-seq chain → не auto.
4. E. coli WGS + 16S attestation → не auto.
5. Сломанный FASTQ или orphan mates → ask/refuse, не auto.
6. Отсутствующая AMR-база → refuse до compute.
7. Несколько samples в папке → не auto; выбор одного sample или refuse.
8. Изменение snapshot после admission → план инвалидируется, auto запрещён.
9. Обязательный шаг experimental → auto запрещён.
10. Изменение версии контейнера/базы/правил → attestation mismatch, auto
    запрещён.
11. Ручной POST validated → отклонён.
12. not_run обязательной проверки → verification review, не pass.
13. Пользовательский референс → experimental + HITL, никогда auto.
14. Повторный запуск после сбоя шага → нет дублирования или смешивания
    артефактов samples.

Все сценарии без pipeline compute не должны запускать Nextflow. Snapshot,
хэширование и sequence-пробник допустимы и явно отделены от тяжёлого compute.

### 9.2. Definition of done

Пилот считается реализованным только когда:

1. Есть immutable DatasetSnapshot и профиль с evidence.
2. ExecutionPlan невозможно собрать с противоречиями.
3. Есть admission и release-шлюзы.
4. Sequence compatibility блокирует auto при неопределённости.
5. Все обязательные шаги цепочки прошли реальный E2E-прогон.
6. AMR-шаг имеет один инструмент, одну базу и pinned версию.
7. Sanity-профиль зафиксирован и имеет источник.
8. Validation corpus выполнен; attestation содержит execution, routing и
   verification evidence.
9. Verification не выдаёт pass при отсутствии обязательной проверки.
10. claims.json покрывает все фактические, числовые и verification-утверждения.
11. RO-Crate, share и export включают новые артефакты и не раскрывают данные.
12. refused и waiting_hitl проведены через backend, SSE и UI.
13. POST validated отклоняется, матрица read-only.
14. Acceptance A и adversarial-набор проходят; B проходит после A.
15. Production auto не включается, пока все пункты 1–14 не выполнены;
    validation-mode допускается только для точного bundle в acceptance-прогоне.

## 10. Инварианты

1. Ноль молчаливо неверных референсов: origin, integrity, identity и
   compatibility видимы и проверены.
2. Auto запрещён при противоречивом плане, несовместимом организме,
   отсутствующей аттестации или несовпавшем bundle.
3. Auto запрещён, если хотя бы один обязательный шаг experimental.
4. Ручной POST не создаёт validated.
5. Все обязательные проверки должны быть выполнены; not_run не равен pass.
6. Цифры отчёта детерминированы и прослеживаются до check id и артефакта.
7. Snapshot immutable; изменение входа инвалидирует план.
8. refused терминален и не выглядит как failed.
9. waiting_hitl всегда имеет interaction_type; needs_decision не существует
   как отдельный статус.
10. Все фактические и числовые утверждения имеют claim-evidence.
11. LLM не выбирает референс, не выпускает attestation, не проверяет
    результат и не порождает числа.
12. Синтаксическая валидность пользовательского референса не считается
    биологическим подтверждением.
13. Один auto-запуск — один sample; несколько samples не смешиваются.
14. Каждое auto-решение и каждый отказ записаны с policy, evidence refs,
    attestation id и snapshot id.
15. Курированный пак подтверждает происхождение и целостность данных, но не
    организм в образце.

## 11. Валидация и метрики

### 11.1. Validation corpus

Attestation не может быть выдана без corpus manifest. Минимальный пилотный
corpus должен покрывать:

| Класс | Минимум | Ожидание |
|---|---|---|
| E. coli positive, разные штаммы | 3 реальных набора, включая не-K-12 | auto + pass |
| Ближайший родственник (Shigella/Salmonella) | 1 | не auto для E. coli |
| Организм вне панели | 1 | ask/refuse |
| Contaminated/mixed | 1 | не auto |
| Низкое покрытие / фрагментированная сборка | 1 | review/refuse |
| Сломанные reads / orphan mates | 1 | ask/refuse |
| Отсутствующая база | 1 | refuse |
| Сбой шага / restart | 1 | корректное восстановление без смешивания |
| Изменение версии компонента | 1 | attestation mismatch, auto запрещён |

Каждый case имеет:

- provenance и license;
- sha256;
- real или synthetic;
- expected decision;
- expected verification outcome;
- ground-truth источник;
- сохранённые output artifacts;
- reviewer.

Реальные positive cases обязательны. Synthetic/spiked данные допустимы для
проверки failure modes, но не заменяют реальные E. coli runs.

Corpus — это engineering evidence, а не доказательство статистической
чувствительности на всей популяции. Отчёт обязан показывать N и состав.
Результат 0 ошибок на малом corpus не означает риск 0; в отчёте указываются
наблюдаемая доля, N и неопределённость.

### 11.2. Метрики

- **Unsafe auto rate** — наблюдаемое число unsafe auto на corpus, формат 0/N,
  а не универсальная гарантия.
- **Wrong organism release rate** — 0/N на corpus.
- **False pass rate** — 0/N с указанием N и доверительного интервала; не
  заявляется как <1% на малом corpus.
- **Attestation invalidation** — auto на несовпавшем bundle = 0.
- **False refusal rate** — измеряется, цель — снижать.
- **Automation rate** — доля auto в заранее определённой cohort, не главная
  метрика.
- **Time to report** p50/p90.
- **Claim evidence coverage** — 100% для фактических, числовых и
  verification-утверждений.
- **Override rate** — как часто человек меняет auto или release.
- **Recovery integrity** — отсутствие смешивания samples после restart.

Automation rate нельзя повышать за счёт расширения auto на неподтверждённые
данные. Unsafe auto и false pass имеют приоритет.

### 11.3. Условия включения auto

Production auto остаётся выключенным, пока одновременно не выполнены:

1. реальный E2E-прогон всех обязательных шагов;
2. corpus выполнен и сохранён;
3. attestation содержит три вида evidence;
4. admission-тесты и adversarial-набор проходят;
5. нет нерешённых severity-1 дефектов;
6. версии всех компонентов зафиксированы.

До production-включения допускается validation-mode: auto разрешён только
для точного совпадающего bundle внутри acceptance-прогона. Сценарий A
выполняется в этом режиме; после его успеха production auto включается для
того же bundle.

## 12. Открытые решения

Открытых продуктовых решений, блокирующих архитектуру, два:

1. **Compute-база пилота.** Зафиксировать локальный сервер, Docker, RAM и
   диск после первого реального прогона bacass + MLST + AMR. До этого
   инфраструктура считается неподтверждённой.
2. **Sanity-диапазоны и corpus-backed thresholds.** Зафиксировать после
   реальных positive runs. До получения corpus_backed_engineering профиля
   auto остаётся выключенным.

Всё остальное считается решённым:

- TOFU не входит в пилот;
- user_provided — experimental + HITL;
- needs_decision не вводится;
- аттестация хранится как immutable JSON;
- claim-evidence в пилоте — claims.json;
- AMR — один инструмент и одна база;
- несколько samples не поддерживаются auto;
- POST validated удаляется.

## 13. Куда это ложится в коде

### 13.1. Фактическое состояние на момент ревизии

| Область | Состояние | Следствие |
|---|---|---|
| Старый execution spine | Очередь, Nextflow runner, LangGraph, HITL, provenance и отчёты существуют | Его переиспользуем, не переписываем |
| Новые intake/decision/chains/explore | Модули существуют, но основной session_graph их не вызывает | Пилот ещё не подключён к реальному исполнению |
| Пилотные пайплайны | bacass, mlst, funcscan — draft | Auto невозможен |
| MLST-контракт | Цепочка передаёт assembly, скрипт читает params.input; CSV/TSV и publishDir не согласованы | Реальный E2E упадёт или не найдёт output |
| Отчёт | Может маркировать routine как self-verified без verification | Метка доверия недостоверна |
| Валидации | POST validated проверяет только существование сессии | Ручной статус вместо аттестации |
| UI-статусы | refused отсутствует в frontend-типе | Отказ не проводится через UI |
| Тесты | Unit-тесты новых моделей зелёные | Не доказывают E2E и научную корректность |

Конкретные места для исправления:

- детерминированный маршрут явного манифеста/chain — [manifest_driver.py](../loom/server/manifest_driver.py);
- цепочка E. coli — план: каталога `pipelines/chains/` в дереве нет;
- несоответствие MLST — [main.nf](../pipelines/mlst/main.nf) и [pipeline.yaml](../pipelines/mlst/pipeline.yaml);
- жёсткая метка self-verified — [report_sections.py](../loom/provenance/report_sections.py);
- ручной POST validated — [api.py](../loom/server/api.py);
- отсутствие refused во frontend — [types.ts](../webapp/src/api/types.ts) (исправлено: `refused` в типе есть).

### 13.2. Новое (план)

> На 2026-11-12 в дереве есть: `loom/intake/snapshot.py`, `loom/intake/profiling.py`,
> `loom/provenance/verify/{structural,rules,multiqc}.py`, `loom/provenance/report_sections.py`.
> Отсутствуют: `loom/intake/compatibility.py`, `loom/decision/`, `loom/chains/`,
> `loom/registry/harmonize.py`, `loom/registry/attestation.py`,
> `loom/provenance/claim_evidence.py`, `loom/provenance/verify/digest.py`.

- loom/intake/snapshot.py — DatasetSnapshot и manifest.
- loom/intake/compatibility.py — sequence compatibility probe.
- loom/decision/plan.py — ExecutionPlan и cross-field invariants.
- loom/decision/gate.py — admission/release.
- loom/registry/harmonize.py — contig names.
- loom/registry/attestation.py — immutable attestation и bundle digest.
- loom/chains/executor.py — typed step contracts и sample IDs.
- loom/provenance/verify/{digest,structural,rules}.py — verification.
- loom/provenance/claim_evidence.py — claims.json.
- loom/provenance/report_sections.py — пять секций.

### 13.3. Изменяется

- loom/store/store.py — refused, append-only session_facts, latest projection.
- loom/app/plan_driver.py — snapshot, compatibility, build_plan, decide,
  run_chain, verify (план; сейчас детерминированный драйвер — [manifest_driver.py](../loom/server/manifest_driver.py);
  интерактивные сессии — агент).
- loom/server/runner_service.py — референс разрешается после выбора
  пайплайна; snapshot проверяется перед запуском.
- loom/provenance/finalize.py и report.py — verification, decision, trust
  label и claims.
- loom/server/api.py — /sessions/{id}/profile, /sessions/{id}/decision,
  /support/matrix (read-only), /references/local; удалить POST validated;
  /pipelines/requests в пилоте не добавлять.
- webapp/src — композер данных, HITL с interaction_type, refused, отчёт,
  read-only матрица; needs_decision не добавлять.
- loom/pilot/export.py и share.py — decision, verification, attestation,
  claims; убрать Verdict в explore; redaction путей и raw data.

### 13.4. Чего не строить в пилоте

- Отдельный статус needs_decision.
- SQL-таблицу capability_attestations и фоновый инвалидатор.
- SQL-таблицу claim_evidence.
- TOFU и self-serve onboarding.
- Вторую AMR-базу.
- UI матрицы, которая умеет менять статус.
- Reviewer agent как условие допуска.

## 14. Порядок реализации без дат

1. **Модели и инварианты.** ExecutionPlan, append-only facts, refused,
   waiting_hitl interaction_type, запрет POST validated. Тесты B1/B6 и
   adversarial-набор без реального compute.
2. **Snapshot и compatibility.** Хэши, sample IDs, pairing, declared assay,
   sequence-пробник и панель. Auto остаётся выключенным.
3. **Контракты цепочки.** Исправить MLST; зафиксировать bacass outputs;
   выбрать один AMR-путь; добиться реального E2E-прогона без auto.
4. **Sanity и validation corpus.** Собрать реальные E. coli runs, negative
   cases и failure cases; получить smoke- и corpus_backed_engineering профили;
   проверить restart.
5. **Attestation.** Сформировать execution/routing/verification evidence;
   выпустить одну immutable аттестацию; проверить автоматическую
   инвалидацию при изменении версии.
6. **Verification, claims, report, RO-Crate, share.** До включения auto
   отчёт должен быть проверяемым и воспроизводимым.
7. **Admission/release auto.** Сначала включить validation-mode для точного
   bundle; затем production auto только после шагов 1–6 и прохождения A +
   adversarial.
8. **Experimental path B.** Добавить пользовательский референс,
   согласование контигов, один HITL и generic verification. B не должен
   ослаблять auto-инварианты A.

Первый живой сценарий — A после шага 7. Сценарий B — после шага 8.
Никакие сроки в этом документе не фиксируются: критический путь зависит от
реальных прогонов, доступности данных и воспроизводимости контейнеров.

## 15. Что не делаем

- Не строим универсального агента.
- Не смешиваем research и production в одном контуре.
- Не выдаём validated за прогон или за POST.
- Не определяем организм по имени файла.
- Не запускаем auto при противоречивом плане.
- Не обещаем «любой организм».
- Не тащим CodeAct в production.
- Не добавляем needs_decision поверх waiting_hitl.
- Не строим claim-evidence SQL и attestation SQL до появления запросов,
  которых не покрывает immutable JSON.
- Не расширяем scope, пока A и adversarial не проходят.

---

# Приложение. Стратегические фазы

> Это ненормативное приложение. Оно не входит в acceptance пилота, не
> фиксирует сроки и не является обещанием конкретных функций.

## Phase 1 — Углубление автономии после пилота

- Полный open-set organism ID с калибровкой.
- Self-serve онбординг пайплайнов и курированных паков.
- TOFU с явной маркировкой и запретом auto.
- Расширение validation corpus, replay/shadow-режим.
- Полный claim-evidence ledger, если появятся запросы сверх JSON.
- Аттестации с расширенными осями и внешним аудитом.

## Phase 2 — Расширение по одной оси

- Сначала другие бактериальные изоляты в том же WGS-домене.
- Затем новые типы анализа.
- RNA-seq DE требует отдельного контракта experimental design: группы,
  контрасты, реплики, batch и confounders.
- Детерминированные проверки и adversarial cases приоритетнее
  LLM-рецензента.
- Reviewer agent — дополнительный источник замечаний, не орган доверия.

## Phase 3 — Research-контур

- Research Envelope для свободного планирования и экспериментальных
  инструментов.
- Promotion в production только через новую аттестацию и evidence.
- Гибридные модели для планирования и интерпретации, но не для
  доказательств корректности.

## Phase 4 — Коммерческий масштаб

- Postgres, object storage, изоляция запусков.
- SLO, data residency, audit trail.
- Независимый аудит и воспроизводимость на уровне заказчика.
- KPI — покрытие аттестованных workflows, наблюдаемый unsafe auto,
  скорость обнаружения регрессий и доля ошибок, превращённых в постоянные
  cases, а не количество комбинаций.

## Стратегическая граница

Loom не должен конкурировать широтой инструментов или баз. Его защищаемое
преимущество — **доказуемая применимость**: система знает, почему конкретный
dataset находится внутри envelope, какие evidence это подтверждают, на каком
corpus проверено решение и когда гарантия автоматически перестаёт действовать.
