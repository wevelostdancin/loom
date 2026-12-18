# Аудит: фронтенд (webapp/ + web/design)

Дата: 2026-11-12. Аудитор: webapp (task-3). Режим: только чтение; изменён единственный файл — этот отчёт.

## Вердикт (2-4 предложения)

Фронтенд в лучшем состоянии, чем можно ожидать: `typecheck`, 407 unit-тестов, `format:check`, `check:contrast`, `build` и 67 Playwright-тестов (включая 14 пиксель-в-пиксель скриншотов и 14 пустых axe-базлайнов) проходят локально — я запускал всё сам. Главная проблема не в коде экранов, а в **воротах качества**: CI гоняет `npx playwright test --ignore-snapshots`, а этот флаг отключает и `toMatchSnapshot`, поэтому axe-сканы `ui.spec.ts` в CI не проверяются вообще — без axe-гейта остаются 4 экрана (login, explore×2, settings) и тёмная тема всех 14 сцен, хотя комментарий в workflow утверждает, что именно axe там и есть гейт. Второй значимый дефект — неполный список прокси в `vite.config.ts`: `npm run dev` (документированный путь разработки) не проксирует 7 префиксов API, включая `/skills`, `/inbox`, `/uploads`, `/data`, `/pilot`, `/events`. Остальное — P2: дыры в контракте «каждый вызов API застаблен», необработанный серверный `replay_gap`, игнорируемый `epoch`, модалка без focus-trap.

## Баги (severity P0/P1/P2)

### P1-1 (по влиянию — P2, см. «Атака на P1-1»). CI-гейт по axe не является гейтом: `--ignore-snapshots` отключает и `toMatchSnapshot`

**Что:** в CI визуальная джоба запускается с `--ignore-snapshots`, и это отключает не только скриншоты, но и все snapshot-ассерты, включая axe-базлайны в `ui.spec.ts`.

**Где:**
- `.github/workflows/regression.yml` (джоба `webapp-visual`): комментарий «Image baselines are platform-specific (committed for darwin): run the suite with snapshots ignored **so the axe/WCAG assertions are the gate**» и команда `run: npx playwright test --ignore-snapshots`.
- `webapp/tests/visual/ui.spec.ts:128` — единственная проверка axe на 14 основных экранах: `expect(await audit(page, item.name)).toMatchSnapshot(\`a11y-${item.name}.txt\`)`.
- `webapp/node_modules/playwright/lib/matchers/expect.js:12537-12538`:
  ```js
  if (expectConfig().ignoreSnapshots)
    return { pass: !this.isNot, message: () => "", name: "toMatchSnapshot", ... };
  ```
  То есть при `--ignore-snapshots` матчер возвращает `pass: true` **до** чтения базлайна. То же для `toHaveScreenshot` (`expect.js:12592`) и `toMatchAriaSnapshot` (`expect.js:13044`).

**Доказательство (запуски):**
- `cd webapp && npx playwright test --ignore-snapshots` → `67 passed (59.0s)` (именно это делает CI).
- `cd webapp && npx playwright test tests/visual/ui.spec.ts tests/visual/light.spec.ts` (без флага) → `22 passed (35.0s)`: скриншоты совпадают пиксель-в-пиксель, axe-базлайны (все 15 файлов — 0 байт) совпадают.
- `wc -c webapp/tests/visual/ui.spec.ts-snapshots/a11y-*.txt` → все 0 байт (то есть axe действительно не находил нарушений, когда базлайны писались).

**Влияние (уточнено после самопроверки — см. «Атака на P1-1»):** в CI остаются настоящими только 10 axe-проверок: 8 светлых экранов из `light.spec.ts` (`expect(results.violations).toEqual([])`, стр. 40) плюс 2 встроенных скана в `interactions.spec.ts:153` (диалог остановки) и `:710` (панели Explore). **Без axe-гейта в CI остаются 4 экрана целиком — `login`, `explore-corpus`, `explore-report`, `settings`** — и **тёмная тема всех 14 сцен** (в `ui.spec.ts` она сканируется только через базлайн). То есть дыра уже, чем «вся тёмная тема», но заявление комментария в workflow («the axe/WCAG assertions are the gate») всё равно ложно. README `webapp/README.md` («The axe results are stored as baselines too: … any *new* rule, node or target fails the run») и `AGENTS.md` («Контраст проверяется дважды: `check:contrast` и axe в visual-тестах») в части CI — неверны. Заявленный «двойной» контроль контраста в CI фактически однослойный.

**Как воспроизвести:** добавить любое нарушение WCAG на экран из `SCENES` (например, `<img>` без alt в шапке) и прогнать `npx playwright test --ignore-snapshots` — зелено; тот же прогон без флага — красно на `a11y-*.txt`.

**Severity:** P1 (дыра в заявленных воротах, не в рантайме).

### Атака на P1-1 (самопроверка после замечания Lead)

Проверял три компенсирующих контроля:

**(а) Другой прогон `ui.spec.ts` без флага — не найден.** `grep -rn 'playwright test|test:visual'` по `.github/`, `Makefile`, `package.json`, `*.md`, `*.toml`, `*.sh` (без node_modules) даёт: CI — `npx playwright test --ignore-snapshots` (`regression.yml:154`); `AGENTS.md:22` предписывает локально ровно то же; `package.json:12` `"test:visual": "playwright test"` (без флага) никем автоматически не вызывается. `pre-commit` гоняет только Biome. Компенсации нет.

**(б) `light.spec.ts` покрывает 8 из 14 сцен, не 15** (`webapp/tests/visual/light.spec.ts:7-16`: welcome, transcript, hitl, report, cost, batch, pipelines, skills). Не покрыты: `login`, `explore-corpus`, `explore-report`, `settings`, а также тёмная тема всех 14. Значит моя первая формулировка («14 из 22 экранов не проверяются вообще») была слишком широкой — корректная: 4 экрана без axe-гейта в CI + тёмная тема 14 сцен. Плюс два встроенных `toEqual([])` в `interactions.spec.ts:153,710` — реальные гейты.

**(в) Пустой базлайн = «ноль нарушений», и он действительно падает на нарушении.** Проверил на синтетике в `/tmp/snapprobe` (не в репозитории), с симлинком на `webapp/node_modules`:
```
$ : > probe.spec.ts-snapshots/probe-chromium-darwin.txt   # 0 байт
$ ./node_modules/.bin/playwright test
  1 failed   # Expected: "" (0-byte baseline) vs Received: "color-contrast (serious, 1) ..."
$ ./node_modules/.bin/playwright test --ignore-snapshots
  1 passed   # то же самое нарушение, флаг его проглатывает
```
То есть 15 пустых `a11y-*.txt` — это честные «ноль нарушений» (проверяются при прогоне без флага), но ровно в том режиме, который CI не запускает.

**Вердикт: подтверждено, но severity P1 → P2 по фактическому влиянию.** Дефект реальный (заявленный гейт не гейтит, 4 экрана и тёмная тема без axe в CI, комментарий в workflow ложен), однако 8 светлых экранов + 2 инлайн-скана действительно проверяются, поэтому «доступность вообще не проверяется в CI» — неверно. Отдельно важно: `docs/research/2026-11-12-uncommitted-review-and-chat-smoothness.md:30` уже фиксировал, что «CI маскирует `--ignore-snapshots`» для картинок — команда знала про маскировку PNG, но считала, что axe при этом остаётся гейтом (комментарий в workflow). Это подтверждает, что дыра не была намеренной.

### Атака на гипотезу Lead об инверсии порядка событий

Гипотеза: `_next_events` сначала опрашивает стор, потом live-очередь (`loom/events.py:531-548`), эфемерные дельты живут только в очереди, значит durable-событие может обогнать свою же дельту-хвост.

**Инверсия на проводе подтверждается:** `_flush_deltas` публикует хвост «как ответ персистится, чтобы хвост шёл перед settled-шагом» (`loom/server/agent_driver.py:2089-2099`), а `_next_events` при непустом сторе возвращает страницу стора, **не вычитывая очередь** — так дельта с `seq = N` уезжает после `assistant` с `seq = N+1`.

**Что видит пользователь (по коду клиента):**
1. `assistant`/`done`/`error`/final `agent_step` — «settling» (`webapp/src/lib/events.ts:331-334`).
2. При settling-событии стор делает `if (getDraft()) settledSeq = event.seq; resetDraft();` (`webapp/src/store/appStore.ts:1007-1010`).
3. Дельта принимается только при `event.seq > settledSeq` (`appStore.ts:997`), значит запоздавший хвост (`seq = N < N+1`) **молча отбрасывается**.
4. Текст при этом не теряется: durable-`assistant` несёт полный текст (`loom/agent/session.py:193`), и именно он рисуется в транскрипте.

**Вывод:** обрезки/потери текста в доминирующем случае нет — settled-сообщение заменяет draft, хвост гасится, пользователь видит полный ответ один раз. НО есть узкое окно, где инверсия **видима**: если в момент прихода settle draft пуст, `settledSeq` не взводится (условие `if (getDraft())` намеренное — иначе `done` сразу после `assistant` глушил бы следующую дельту, см. комментарий `appStore.ts:1003-1006`), и запоздавшие дельты проходят фильтр `event.seq > settledSeq`, открывая **фантомный draft** — дубль уже отрисованного ответа, который висит ниже и не очищается до следующего settle/перезагрузки. Триггер: подключение к сессии посреди ответа (`openSession` обнуляет draft и `settledSeq = 0`, `appStore.ts:858-859`) точно в окне между flush дельт и записью `assistant`. Второй, косметический: если очередь обгоняет несеттлящее событие (`tool_started`, не-final `agent_step`), дельта проходит фильтр и текст дорисовывается *после* строки инструмента — самоизлечивается к моменту settle.

**Severity: P2** (не потеря данных, но визуальный дубль ответа в audit-UI); рунтайм-гонку я не воспроизводил — вывод из кода, помечаю как «подтверждено по коду, окно узкое».

### P1-2. `npm run dev` не проксирует половину API: 7 префиксов отсутствуют в прокси

**Что:** `vite.config.ts` перечисляет проксируемые префиксы вручную и пропускает те, что клиент реально вызывает.

**Где:** `webapp/vite.config.ts:16-30` — проксируются `/sessions /corpus /batch /batches /pipelines /settings /auth /health /ready /metrics /system`. Клиент (`webapp/src/api/client.ts`) ходит ещё на `/pilot` (стр. 257), `/inbox` (259), `/data/roots` (274), `/data/browse` (277), `/uploads…` (466-483, 522-565), `/skills` (349-374), `/export/all` (139), `/events/global` (sse.ts:362).

**Доказательство (живой прогон):** поднял `npm run dev -- --port 4399` и прошёлся curl'ом с `Accept: application/json`:
```
root:200
/skills -> 404          /inbox -> 404        /data/roots -> 404
/pilot -> 404           /uploads?session_id=x -> 404
/export/all -> 404      /events/global -> 404
/sessions -> 500 text/plain     <- прокси есть, бэкенд не поднят
/ready -> 500 text/plain        <- прокси есть
```
(404 — от самого Vite, т.е. запрос даже не ушёл на бэкенд; 500 — прокси-ошибка, доказывающая, что для перечисленных префиксов прокси работает.)

**Влияние:** в режиме разработки (единственный способ работать над SPA без сборки) не работают: каталог скиллов, инбокс/HITL-бейдж, загрузки и просмотр файлов, выбор каталога данных, статус пилота (и, как следствие, индикатор готовности на welcome), «скачать всё», глобальный SSE (уходит в бесконечный backoff-цикл: `!response.ok` → `schedule()` → реконнект каждые 1–16 с). Прод (FastAPI раздаёт всё с одного origin) это не ломает — но заявление `webapp/README.md` «Vite dev server :5173, proxies the API to :8000» неверно для 7 из ~18 префиксов, а комментарий в конфиге «Keeping the proxy list explicit documents the API boundary» вводит в заблуждение: список не соответствует границе.

**Как воспроизвести:** см. команды выше.

### P2-1. Контракт «каждый вызов API застаблен» покрывает только `/sessions`-поддерево; часть стабов мертва

**Что:** `API_PATH` в `webapp/tests/visual/support/api.ts:205` не включает `uploads`, `data`, `pilot`, `events`, поэтому такие запросы уходят в `route.continue()` (строка 334) на dev-сервер, и в массив `unhandled` не попадают.

**Доказательство:**
```
$ node -e '...'  # тот же регексп, что в api.ts:205
/uploads false   /uploads/status false   /data/roots false
/data/browse false   /pilot false   /events/global false
/export/all true  /skills true  /inbox true  /sessions/x/state true
```
Следствие: обработчики `/uploads` и `/uploads/{sid}/{name}/preview` (`api.ts:417-451`, ~35 строк с фикстурами `UPLOADS`/`PREVIEWS`) **недостижимы** — до них не доходит управление. Живой прогон `--ignore-snapshots` (67 passed) это подтверждает: если бы сцены их дёргали, запрос ушёл бы в сеть.

**Влияние:** заявление `AGENTS.md` («Новый эндпоинт → stub в `webapp/tests/visual/support/api.ts` (иначе сцена падает с "every API call must be stubbed")») выполняется только для сессионных роутов. Экраны загрузки/просмотра файлов (FileViewer, UploadZone), DataPicker и статус пилота не имеют визуального покрытия вообще, при этом фикстуры для них написаны — это скрытая, а не намеренная дыра. Тест `interactions.spec.ts:387` («an unstubbed session leaf is recorded…») проверяет только `/sessions/.../nonleaf`.

### P2-2. Тест «the welcome status dot follows the data-roots warning» проходит по причине, которой не тестирует

**Что:** тест (`webapp/tests/visual/interactions.spec.ts:372-377`) ждёт текст «каталоги данных не заданы» и `data-tone="wait"`. Этот текст в коде — ветка «`ready.ok` true, но `dataRoots === 0`» (`webapp/src/App.tsx:145-152`). `dataRoots` приходит **не** из `/data/roots`, а из `state.pilot?.data_roots.length` (`App.tsx:689`), т.е. из `GET /pilot` (`appStore.ts:1467`), который в визуальном стенде не застаблен (см. P2-1) и всегда отвечает 404; ошибка глотается (`refreshPilot` ловит и молчит).

**Доказательство:** трасса «тест → App.tsx:689 → api.pilot() → /pilot не в API_PATH → 404 → pilot=null → dataRoots=0 → ветка "каталоги данных не заданы"». Плюс curl выше: `/pilot -> 404` на dev-сервере.

**Влияние:** тест не может упасть при регрессии `/data/roots` (он его не вызывает), не может проверить успешную ветку («Система готова: можно начинать») и закрепляет в базлайне деградировавшее состояние welcome-экрана. Это тест «на текст», а не «на поведение data-roots».

### P2-3. Серверный `replay_gap` не обрабатывается клиентом — дыра в журнале показывается сырым именем события

**Что:** когда курсор клиента отстал от стора, бэкенд синтетически отдаёт событие `kind: "replay_gap"` с явным контрактом «клиент перезапрашивает снапшот».

**Где:** `loom/events.py:474-487` (эмиссия), `loom/server/api.py:2059-2061` («a cursor whose next seq is gone opens the stream with a synthetic `replay_gap` event **so the client refetches a snapshot**»). В SPA: `grep -rn replay_gap webapp/src webapp/tests` → **ничего**. В `webapp/src/lib/events.ts` фолд имеет `default: break` (строка ~574), а затем `state.log.push({... text: logText(event)})`, где `logText` default возвращает сам `event.kind`.

**Доказательство:** фолд-свитч `events.ts` содержит 20 кейсов, все `EVENT_KINDS` бэкенда кроме синтетического `replay_gap`; `logText` default — `return event.kind` (`events.ts`, последняя ветка функции). Плюс `nextStatus` (`appStore.ts:308-318`) для незнакомого вида вернёт `"running"`.

**Влияние:** пользователь увидит в журнале строку `replay_gap` без объяснения, а пропущенные события не будут догружены — в UI, который продаётся как audit trail, это тихая потеря данных представления. Сегодня путь латентный: прунинга событий в сторе нет (`grep 'DELETE FROM events\|prune' loom/store/store.py` → только `prune_memories`), поэтому `truncated` практически недостижим; но контракт заявлен и не реализован.

### P2-4. Поле `epoch` в SSE клиент игнорирует

**Что:** каждый кадр несёт `epoch:` (`loom/events.py:153-169`), назначение — «a reconnecting client can tell a restart (new epoch → refetch the snapshot) from a quiet stream» (`loom/events.py:195-197`).

**Где:** `webapp/src/lib/sse.ts:33-58` (`parseSse`) читает только `id/event/ts/data`; `grep -rn 'epoch' webapp/src` находит только несвязанный `inboxEpoch` в сторе.

**Влияние:** после рестарта сервера посреди стрима клиент молча продолжает с курсора и не перезапрашивает снапшот: `current` (артефакты, стоимость, pending-гейт из detail) остаётся от довосстановительного состояния; 8-секундный поллинг обновляет только `status`/гейт (`appStore.ts:1096-1122`). Данные не теряются (журнал в SQLite переживает рестарт), но представление может остаться неполным до перезагрузки страницы.

### P2-5. DataPicker объявляет `aria-modal`, но не управляет фокусом (a11y)

**Что:** модалка выбора каталога данных имеет `role="dialog" aria-modal="true"`, но: нет начального фокуса, нет ловушки Tab, нет возврата фокуса после закрытия.

**Где:** `webapp/src/components/DataPicker.tsx:44-48` (единственный обработчик — Escape), `73` (`aria-modal="true"`). Для сравнения — остальные модалки это делают: `SettingsDialog.tsx:163,184-193`, `ShortcutsDialog.tsx:38,53-62`, `PipelineRequestDialog.tsx:64,84-93`, `FileViewer.tsx:355,364`.

**Влияние:** клавиатурный пользователь, открыв «Данные на сервере», остаётся с фокусом на кнопке под модалкой и уходит Tab'ом в фон, который для скринридера объявлен инертным. axe такое не ловит (правила нет), визуальные тесты тоже — экран вообще не покрыт (см. P2-1).

### P2-6. `onClose` в `streamSession` может сработать дважды (документация утверждает «exactly once»)

**Что:** `finish()` защищает от повторного вызова только для reason ≠ "stopped":
```ts
const finish = (reason) => {
  if (stopped && reason !== "stopped") return;   // sse.ts:208
  stopped = true; controller?.abort(); ...
  handlers.onClose?.(reason);                    // sse.ts:213
};
```
Второй вызов `stop()` (или `finish("stopped")` по уже завершённому стриму) снова вызывает `onClose("stopped")`, хотя JSDoc (`sse.ts:186`) обещает «`onClose` fires exactly once».

**Где:** `webapp/src/lib/sse.ts:207-214, 310`; подписка — `appStore.ts:1064-1087`.

**Влияние (реальный путь):** после терминального закрытия ссылка на мёртвый стрим остаётся в `stopStream`; оживление сессии (goal-раунд) идёт через `scheduleReconnect → actions.connect` (`appStore.ts:347-356, 1085`), а `connect` первым делом делает `stopStream?.()` (`appStore.ts:970`). В этот момент `isCurrent()` ещё истинно → обработчик `onClose("stopped")` выполняет `refreshDetail + refreshSessions + refreshInbox + refreshGoal` (4 лишних запроса) и мигает `connected: false` перед `onOpen`. Не ломает данные, но это шум на каждом оживлении и противоречие документированному инварианту.

### P2-7. Глобальный Y/N: одно нажатие буквы утверждает необратимый гейт

**Что:** пока карточка HITL смонтирована, `window`-keydown на `y`/`н` немедленно вызывает `approve()` без модификаторов и без требования фокуса (исключения — поля ввода, открытый диалог, IME).

**Где:** `webapp/src/components/HitlCard.tsx:437-460` (подсказка «Y — …» на стр. 757, т.е. фича документирована).

**Влияние:** гейт `effect_approval` (разрешение инструменту с побочным эффектом) или `verified_without_exit_code` («принять без кода выхода») можно утвердить случайной буквой, даже когда карточка прокручена далеко вверх/вниз в длинном транскрипте. Защита от двойного клика (`guard`, 5 с) есть, но от случайного нажатия — нет. Классифицирую как риск (осознанный дизайн), а не баг.

### P2-8. README/доки расходятся с фактом: числа тестов, список views, мёртвый axe-базлайн

- `webapp/README.md`: «`npm run test:visual` # Playwright: **12 screenshots** + axe, 7 responsive, **20 interaction**, **9 light-theme axe**». Факт (по прогону и по коду): `67 tests` = **14** сцен в `ui.spec.ts` (SCENES), **7** responsive, **38** interactions, **8** light. Устарело всё, кроме responsive.
- `webapp/README.md`, раздел Layout: «`views/` Graph, Report, Cost, Artifacts, Batch, History, Pipelines, Login». В `webapp/src/views/` нет ни `GraphView`, ни `HistoryView`; зато есть не упомянутые Export, Inbox, Skills, Setup, NotebookViewer, ExploreSessionPanel. (Граф как отдельный view удалён — `GraphModel` живёт только в фолде и в шапке.)
- `webapp/tests/visual/ui.spec.ts-snapshots/a11y-welcome-auto-chromium-darwin.txt` — **осиротевший** базлайн: `grep -rn 'welcome-auto' webapp/tests webapp/src` не находит ни одной сцены/теста, которая его пишет. Мёртвый артефакт, который никто не заметит при ревью.
- `docs/api.md` не описывает `/sessions/{id}/pause|steer|hitl|rewind|goal|todos|facts|skills`, но они есть в `docs/api-index.md` — рассинхроном не считаю, но `api.md` как «полное описание API» читать нельзя.

### P2-9. Линтера нет вообще: `linter.enabled: false` в обоих biome-конфигах, ESLint не установлен

**Где:** `biome.json:24-26` (`"linter": {"enabled": false}`), `webapp/biome.json` (то же), `ls webapp/node_modules/.bin` → только `biome`, `grep -n 'eslint' webapp/package.json` → пусто.

**Следствие:** правила react-hooks не проверяются нигде, и комментарий `// eslint-disable-next-line react-hooks/exhaustive-deps` в `webapp/src/components/DataPicker.tsx:40` ничего не подавляет — он инертен. Конкретно там пропуск зависимости безвреден (`openRoot` использует только сеттеры), но сам механизм создаёт ложное впечатление контроля.

## Архитектурные слабости

1. **Клиент дублирует серверную машину состояний.** `lib/events.ts` (718 строк) + `lib/transcript/group.ts` (1236 строк) заново реализуют семантику событий, статусов и гейтов: `nextStatus` (`appStore.ts:308-318`) выводит статус из вида события, `GATE_PRESERVING_KINDS` (`299`), `doneStatus` (`292-296`), захардкоженная `TOPOLOGY` из 9 узлов (`events.ts:131-141`) и `STEP_STATUS`/`PROCESS_STATUS` таблицы. Любое новое событие/статус на бэкенде требует правки в трёх местах клиента, и рассинхрон не проявится до визуальной регрессии. `replay_gap` — уже случившийся пример.
2. **Два независимых механизма реконнекта.** Внутри `streamSession` свой backoff (`sse.ts:216-225`), поверх него — `scheduleReconnect` в сторе (`appStore.ts:347-356`) для «оживления» терминально закрытого стрима. Работает, но ответственность размазана, и именно на стыке вылезает P2-6.
3. **Нет DOM-слоя в unit-тестах.** `vitest` с `environment: "node"`, в зависимостях нет ни jsdom, ни `@testing-library`; все компонентные тесты — `renderToStaticMarkup` (`Header.test.ts`, `HitlCard.gate.test.ts`, `AgentChain.test.tsx`, `UploadZone.test.tsx`, …). Клики, фокус, клавиатура, двойной сабмит юнит-тестами не проверяются в принципе — только Playwright'ом (38 сценариев) или никак (DataPicker, UploadZone).
4. **Виртуализация транскрипта выше 200 элементов** (`Transcript.tsx:54,221,232-243`): за пределами окна (+overscan 6) строк нет в DOM. Для audit-trail-продукта это означает, что длинный транскрипт нельзя выделить целиком, найти Ctrl+F и прочитать скринридером; печатных стилей в проекте нет вовсе (`grep -rn '@media print' webapp/src` → пусто), т.е. «распечатать отчёт» не оформлено.
5. **Избыточные опросы как страховка поверх стрима:** поллинг `/state` каждые 8 с на открытую сессию (`appStore.ts:338,365-378`) и инбокс каждые 60 с (`App.tsx:225`) при живом SSE. Обосновано комментариями (старый сервер, упавший стрим), но это плата за отсутствие обработки `epoch`/`replay_gap`.
6. **Ошибки «необязательных» данных глотаются молча** (`refreshGoal`, `refreshTodos`, `refreshPilot`, `refreshDetail`): для UI это правильно, но именно поэтому P2-2 (404 на `/pilot` в стенде) не был замечен.

## Заявленный функционал: что реально работает / что нет

Проверял по `README.md` (раздел Web UI), `webapp/README.md` и коду.

**Работает (подтверждено кодом и/или прогоном):**
- Прогресс прогона: `pipeline_progress`/`plan_compiled` → `ChainBar`, `StepGroup`, проценты; `FoldResult.plan/progress/chain` реально используются (`group.ts:603`, `App.tsx:312`).
- HITL-карточка: 8 типов гейтов с собственными формулировками и подсказками (`HitlCard.tsx:29-90`), approve/reject с `content`, мастер вопросов для `agent_question`, защита от двойного клика, фокус на заголовке, keyboard Y/N (см. P2-7).
- Транскрипт: свёртка журнала клиентом, «прилипание» к низу с пилюлей «к последним», `useStickToBottom` с порогом 48 px и reduced-motion.
- Стриминг ответа: `answer_delta` → отдельный стор черновика, коалесcing по 3 rAF (`lib/draft.ts`), не перерисовывает приложение на токен.
- Экспорт: `/sessions/{id}/export`, `/export/all` (`client.ts:134-139`, `ExportView`), `ExportView.test.tsx` (5 тестов).
- Explore/корпус: `ExploreSessionPanel`, темы, сущности темы/сессии, промоушены, research-report; визуальные сцены explore-corpus/explore-report проходят.
- Реестр пайплайнов: `PipelinesView` + `/pipelines`, `/pipelines/catalog`, request/approve/promote/estimate в клиенте.
- Отмена: двухшаговое подтверждение через `ConfirmDialog` («Остановить запуск?»), проверено `interactions.spec.ts:146-162`.
- Ошибки/пустые состояния: `EmptyState`, тосты, инлайн-ошибки у кнопок (stop, rewind), «Проверяю систему…» на welcome.
- Клавиатура/aria: `aria-live` на статусе и объявлениях этапа, skip-link, `inert` на фоне при открытом drawer (`App.tsx:236-260`), фокус-ловушки в 4 модалках из 5.

**Не работает / не соответствует заявленному:**
- «axe — ворота в CI» — нет (P1-1).
- «`npm run dev` проксирует API» — для 7 префиксов нет (P1-2).
- «любой незастабленный вызов API валит сцену» — только `/sessions` (P2-1).
- «клиент перезапрашивает снапшот по `replay_gap`» — нет (P2-3).
- «клиент различает рестарт по `epoch`» — нет (P2-4).
- Числа тестов и состав `views/` в `webapp/README.md` — устарели (P2-8).

## Что проверено и в порядке

Все команды — фактические прогоны в этом дереве, `webapp/node_modules` уже был установлен (`npm ci` не требовался):

| Команда | Результат |
|---|---|
| `npm run typecheck` (`tsc --noEmit`, strict + `noUncheckedIndexedAccess`) | exit 0 |
| `npm test` (`vitest run`) | **38 файлов / 407 тестов passed**, 3.54 s |
| `npm run format:check` (`biome format .`) | exit 0, «Checked 141 files» |
| `npm run check:contrast` | exit 0, «All token pairs meet WCAG AA» (обе темы) |
| `npm run build` | exit 0, 378 модулей, dist 1.16 kB html / 135 kB css / 585 kB js (gzip 182 kB) |
| `npm run sync-tokens:check` | «tokens.css is in sync» |
| `npx playwright test --ignore-snapshots` (= CI) | **67 passed**, 59.0 s |
| `npx playwright test ui.spec light.spec` (со снапшотами) | **22 passed**, 35.0 s — скриншоты пиксель-в-пиксель, все `a11y-*.txt` пустые |

Дополнительно проверено:
- `format:check` **действительно может упасть**: в `/tmp` с копией `webapp/biome.json` и файлом `const   x = {a:1,b:2}` → `Found 2 errors`, `EXIT=1`. То есть гейт не пустой (в отличие от axe-гейта в CI).
- `check-contrast.mjs` — не декорация: резолвит `var()`-цепочки, требует непрозрачный foreground, падает при `ratio < min` (`scripts/check-contrast.mjs:120-159`).
- Ни одного `any`/`@ts-ignore`/`@ts-expect-error` в `webapp/src` (единственный `as unknown as` — в тесте, `appStore.test.ts:580`); `TODO/FIXME/HACK` — 0.
- SSE-клиент: реальные unit-тесты с инъекцией таймеров (`sse.test.ts`, 17 тестов) — watchdog тишины (`:205-263`), резюм с `after=<cursor>` (`:189-203`), «done, но сессия жива» → реконнект, батч на одно чтение (`:265-287`), 401 в глобальном стриме → `onForbidden` (`:302-313`).
- Дедупликация/порядок: `deliver` двигает курсор только вперёд (`sse.ts:267`), стор отбрасывает `seq <= lastSeq` (`appStore.ts:1011`), а окно событий ограничено `MAX_LIVE_EVENTS = 5000` (`appStore.ts:47,1038`).
- Гонки при переключении сессии: `openGeneration` + `isCurrent()` в каждом колбэке и после каждого `await` (`appStore.ts:846-961, 967-968`); `loadMoreSessions`/`refreshSessions` — `listGeneration` (`:714-781`).
- Утечки таймеров/подписок: глобальный стрим корректно чистит `stop() + clearInterval + clearTimeout` (`App.tsx:222-233`); `stopStatePoll`/`stopReconnect` вызываются в `openSession`/`resetSession`/`logout`.
- Статусы: `SessionStatus` в `api/types.ts` = 8 значений, совпадает с переходами в сторе (`done/failed/refused/cancelled/paused/running/waiting_hitl/pending`); `isTerminalStatus` в `sse.ts:234` не считает терминальным `paused` — корректно.
- Эфемерные дельты и курсор: `publish_ephemeral` берёт `max_event_seq` (`loom/events.py:248-255`), т.е. инвариант «id не перескакивает непрочитанное» соблюдается — риск для клиента не реализуется (см. гипотезу 4).
- Прокси-контракт: `/export/all`, `/skills`, `/inbox`, `/sessions/*/state` попадают и в `API_PATH`, и в прокси (кроме перечисленных в P1-2).

**Чего я НЕ запускал:** полный `pytest` (запрещено правилами — это задача task-4), скриншотные прогоны других платформ (linux-базлайнов в репозитории нет — это известное ограничение, задокументировано).

## Открытые вопросы к другим аудиторам

1. **state/server:** существует ли реальный путь, на котором `replay()` возвращает `truncated=True`? Если события никогда не прунятся, `replay_gap` — мёртвый код на бэкенде и P2-3 превращается в «мёртвый контракт». Если прунинг планируется/есть в другом месте — P2-3 становится P1 (тихая дыра в журнале).
2. **state/server:** `/events/global` — какие коды он отдаёт, кроме 200/401/403? Клиент на любой не-200 уходит в вечный backoff (`sse.ts:374-376`), и, например, 404 у старого сервера означает не «нет стрима», а «долбим каждые 16 с». Есть ли там что-то вроде 501?
3. **claims-evidence:** в README заявлено «12 screenshots + axe» — это следствие удаления сцен или просто забыли обновить? И связан ли осиротевший `a11y-welcome-auto` с удалённой сценой (есть ли в истории коммитов `welcome-auto`)?
4. **core/runner:** кто владеет инвариантом «эфемерный кадр всегда несёт последний durable seq»? Клиент на него опирается (`sse.ts:267` двигает курсор по любому кадру, включая `answer_delta`). Если кто-то поменяет `publish_ephemeral` на «свежий seq», клиент начнёт пропускать durable-события при резюме. Это стоит зафиксировать тестом на бэкенде.

## Мои гипотезы для атаки

1. **Гипотеза:** axe-базлайны пустые не потому, что UI чист, а потому что `audit()` никогда не видел нарушений из-за слишком узкого набора правил. Проверка для атакующего: `withTags(["wcag2a","wcag2aa","wcag21a","wcag21aa","wcag22aa"])` не включает `wcag22a`-экспериментальные и не включает best-practice правила (landmark, heading-order, region). Внедрите `<div role="button">` без tabindex или нарушение порядка заголовков — axe с этими тегами может промолчать. Если так — «axe-clean» слабее, чем читается.
2. **Гипотеза:** в CI вообще нет ни одной проверки доступности основного (тёмного) транскрипта и HITL-экрана, кроме 8 светлых сцен. Опровержение: найти в `.github/workflows/regression.yml` шаг, который гоняет playwright без `--ignore-snapshots`.
3. **Гипотеза:** `npm run dev` не использовался для сквозной проверки давно — иначе пропажа `/skills` и `/inbox` из прокси была бы замечена сразу (это два главных экрана). Опровержение: любой скрипт/док, который поднимает dev-сервер и проверяет скиллы/инбокс.
4. **Гипотеза:** клиентский курсор SSE корректно резюмируется только благодаря неявному инварианту бэкенда (`publish_ephemeral.seq == max_event_seq`). Опровержение: тест на бэкенде, который падает, если эфемерный кадр получит свежий seq — такого теста, по моим данным, нет.
5. **Гипотеза:** «44×44 touch target» и «composer clears the inspector dock» проверяются только в `responsive.spec.ts` для 390 px и только для одного экрана; на 768/1024 тач-таргеты не измеряются. Опровержение: найти измерение размеров на других брейкпоинтах.
6. **Гипотеза:** визуализация транскрипта (>200 элементов) делает заявление «audit trail доступен в UI» частично ложным для длинных прогонов: скринридер видит только окно. Опровержение: тест, который проверяет наличие всех сообщений в DOM при 300+ элементах (или `aria`-механизм виртуализации).
## Круг 2: атака чужих находок

### 1. state-server P1-2 «/ready блокирует event loop» — **CONFIRMED** (severity P1 остаётся; часть «флап деплоя» — REFUTED)

**Механизм (код):** `@app.get("/ready")` — `async def ready()` (`loom/server/api.py:1302-1327`), внутри синхронный `check_nextflow(...)` → `subprocess.run([binary, "-version"], timeout=60)` (`loom/runner/nextflow.py:414-421`). Ни `run_in_executor`, ни `to_thread` — блокировка на потоке event loop. `dependencies=secure` у ручки нет → она без auth.

**Замер (живой сервер, не рассуждение).** Поднял СВОЙ инстанс на `:18493` (`LOOM_DB_PATH=/tmp/loom-ready-probe.db`, `LOOM_NEXTFLOW_PATH=/tmp/fakebin/nextflow` — скрипт `sleep 5` + JSON версии), потому что на сервере Lead'а nextflow не установлен и `/ready` отвечает за 13 мс — блокировку там не увидеть:
```
baseline /health x3                        : 0.014472 / 0.014113 / 0.013558 s
/health во время /ready                    : 4.957447 s   (следующие: 0.0137, 0.0147)
/events/global TTFB во время /ready        : 4.532757 s
/sessions/nope/events TTFB во время /ready : 4.525994 s
/ready всего                               : 5.04-5.36 s
```
Встают не только HTTP-ручки, но и **SSE-потоки** (соединение не принимается до освобождения loop) — живой транскрипт замирает, пока кто-то дёргает `/ready`.

**(б) Кэша нет:** `grep -rn 'lru_cache|functools.cache' loom/runner/nextflow.py loom/server/api.py` → пусто; каждый вызов = новый JVM-процесс.

**Усилитель, которого не было в находке:** SPA дёргает `/ready` **при каждой загрузке страницы** (`webapp/src/store/appStore.ts:1454-1474`, вызов из `loadShell`, `appStore.ts:472`). Каждое открытие UI = спавн `nextflow -version` + стоп-кадр всего сервера.

**(в) Флап деплоя — REFUTED:** compose-healthcheck смотрит `/health`, а не `/ready` (`docker-compose.yml:99-100`, `Dockerfile:192-194`), и это осознанно объяснено в комментарии. Но `/health` тоже `async def` и тоже встаёт, поэтому healthcheck начнёт флапать, если кто-то параллельно позовёт `/ready` — отсутствие `/ready` в healthcheck не защита, а совпадение.

**Вердикт: CONFIRMED, P1** (не P2): unauth-ручка, блокирует loop до 60 с, амплифицируется каждым открытием UI. Уточнение: «флап деплоя» из-за healthcheck не наступает.

### 2. state-server P2 «нет Origin/Host-проверок → cross-site POST + DNS-rebinding» — **PARTIAL** (по loopback — P1)

**(а) Проверка CSRF есть, но до неё не доходит.** В `verify_token` (`loom/server/api.py:1136-1181`) для unsafe-методов с cookie-аутентификацией действительно проверяются `Sec-Fetch-Site` и `Origin` (`api.py:1163-1180`). Но выше стоит ранний выход `if request_is_loopback(request): return` (`api.py:1159`), а `request_is_loopback` = loopback-IP клиента (`loom/server/auth.py:429-432`). При дефолтном `loom serve` на 127.0.0.1 браузер оператора — тоже loopback ⇒ **аутентификация обходится целиком, даже если пароль задан** (`record is not None`, но ветка loopback всё равно возвращает). Значит проверка Origin/Sec-Fetch-Site для дефолтного локального деплоя мертва.

**(б) Что реально может чужой сайт (браузер, без чтения ответа).** Простые методы — GET/HEAD/POST. По собственному `/openapi.json` сервера (86 путей) **22 мутирующие ручки без JSON-тела**, из них POST (без preflight) — 20: `/system/drain`, `/sessions/{id}/{pause,resume,cancel,rewind}`, `/sessions/{id}/goal/{close,pause,resume}`, `/sessions/{id}/runs/{run}/accept|cancel`, `/inbox/clear`, `/inbox/notifications/{id}/dismiss`, `/pipelines/{name}/{approve,promote}`, `/corpus/promote/{id}/approve`, `/uploads`, `/uploads/chunk`, `/uploads/complete`, `/batch/{id}/cancel`, `/auth/logout`. `DELETE /skills/{name}` и `DELETE /uploads` требуют preflight → cross-site недостижимы. То есть чужой сайт может вслепую: остановить любой прогон, откатить сессию (`rewind`), поставить сервер в drain, утвердить промоушен/пайплайн, залить чанки в uploads, вычистить инбокс.

**(в) DNS-rebinding — главное.** После ребейндинга страница `http://evil.example` говорит с 127.0.0.1 как со своим origin: клиентский IP loopback ⇒ auth обойдён, `Host: evil.example` не проверяется (Lead подтвердил 200), CORS не мешает — ответы **читаемы**. Достижимо: `/sessions`, `/sessions/{id}`, `/journal`, `/report`, `/data/browse`, `/uploads/{sid}/{name}`, `/settings/llm` (включая `api_key_set`/`base_url`) — полная эксфильтрация и управление локальным инстансом, в том числе при заданном пароле.

**Честная severity: P1 для loopback-деплоя** (дефолтный и документированный способ запуска), **P3 для удалённого деплоя с паролем** (там Origin/Sec-Fetch-проверка работает, а cookie `samesite=lax`/`strict` — `web_ui.py:589,729` — не поедет cross-site). «Cross-site POST без preflight» подтверждено; «DNS-rebinding даёт полный доступ» — тоже, но благодаря loopback-байпасу, а не отсутствию Host-проверки как таковой.

**Минимальная защита (10-15 строк):** (1) перенести `if request_is_loopback: return` **после** проверки `Sec-Fetch-Site`/`Origin` для unsafe-методов (или применять её безусловно) — убивает cross-site POST; (2) валидировать `Host` ∈ {localhost, 127.0.0.1, [::1], `--trusted-host`} — убивает rebinding; (3) не считать loopback-IP аутентификацией, когда пароль задан (сейчас пароль не защищает от локального браузера вообще).

### 3. core-runtime P1 «NO_PROGRESS считает вызовы, а не шаги» — **CONFIRMED**, в UI выглядит хуже, чем «пользователь видит стоп»

**Механизм:** `idle` инкрементируется **на каждый вызов инструмента**, а не на шаг модели: `loom/agent/loop.py:440` (`idle = 0 if fresh else idle + 1` в per-call цикле) плюс `:631`, `:664`, `:674` (ошибка/отказ политики). Один шаг с батчем из 3 не-свежих вызовов даёт `idle = 3` за один шаг → nudge (`loop.py:736-746`, `no_progress_window=3`), следующий вызов — терминальный `AgentStop.NO_PROGRESS`.

**Что видит пользователь (по коду SPA):**
- **Случай A (типичный, финального ответа нет):** `result.final is None` → `raise RuntimeError(f"agent stopped: {result.reason}")` (`loom/server/agent_driver.py:1118`) → сессия падает в `failed`. SPA рисует `fold.error` в карточке завершения (`webapp/src/components/transcript/CompletionCard.tsx:89`) и статус «Ошибка». Текст — сырой английский в русском UI: «agent stopped: 3 steps in a row produced no new artifacts». Ни «нет прогресса», ни подсказки, ни повтора, привязанного к причине.
- **Случай B (финальный ответ успел появиться):** `done` публикуется с `{status, analysis, final}` **без поля stop** (`agent_driver.py:1239`, `:1294`) → остановка по NO_PROGRESS **не видна вообще**: пользователь видит обычный успех, причина не попадает ни в журнал, ни в отчёт.
- `STOP_LABEL.no_progress = "нет прогресса"` (`webapp/src/components/transcript/AgentChain.tsx:105-112`) применяется **только к делегированным детям** (`DelegateCard`), к самой сессии — никогда.
- Recovery-nudge (`NO_PROGRESS_NUDGE`, `loop.py:55,743`) — чисто серверный: в SPA нет ни обработки stop=no_progress, ни события «nudge сделан»; `grep -rn 'no_progress' webapp/src` даёт единственное совпадение — метку для subagent-карточки.

**Вердикт: CONFIRMED (P1 по механизму), но видимый эффект — не «стоп с причиной», а либо английская техническая ошибка (A), либо молчаливый успех (B).** Для audit-UI хуже: причина остановки не сохраняется в журнале в случае B.


## Правки по аудиту (task-7): webapp/ + CI-гейты
Все правки — в моей зоне (`webapp/**`, `.github/workflows/regression.yml`, оба `biome.json`). Чужие файлы не трогал.

### P2-14. axe стал настоящим гейтом

- `webapp/tests/visual/ui.spec.ts`: `expect(await audit(page, item.name)).toMatchSnapshot(...)` → `expect(..., `axe violations on ${item.name}`).toEqual("")`. Снапшот-ассерт отключается флагом `--ignore-snapshots` (в CI), инлайн-ассерт — нет.
- 15 осиротевших `a11y-*.txt` удалены (базлайны больше не нужны; `axe-<scene>.json` по-прежнему аттачится как артефакт).
- **Доказательство, что гейт падает:** временно вставил в сцену `login` синтетический низкоконтрастный элемент (#777 на #888) и прогнал ровно то, что делает CI:
  ```
  $ npx playwright test tests/visual/ui.spec.ts --grep "screen: login" --ignore-snapshots
    Error: axe violations on login
    Received: "color-contrast (serious, 1) body > p: Elements must meet minimum color contrast ratio thresholds"
    1 failed
  ```
  Нарушение откатил (`diff` с бэкапом: identical), повторный прогон — `1 passed`.
- Добавлен анти-вакуумный тест: `the axe gate is not vacuous: an injected violation is reported`.

### P2-15. `npm run dev` проксирует весь API

`webapp/vite.config.ts`: добавлены `/skills`, `/inbox`, `/data`, `/uploads`, `/pilot`, `/export`, `/events` (сверено с `src/api/client.ts` и `src/lib/sse.ts`). До фикса проверено живьём: 404 на этих префиксах, 500 (прокси работает) на `/sessions`, `/ready`.

### P2-16. Контракт «каждый вызов API застаблен» теперь про весь API

- `API_PATH` расширен: `uploads|data|pilot|events`; мёртвые стабы uploads (35 строк) стали живыми.
- Добавлены стабы `/pilot` (с `data_roots`), `/data/roots`, `/data/browse`, `/events/global` (keep-alive SSE), опции `dataRoots` и `effectApproval`.
- Тест про data-roots больше не «проходит из-за 404»: он проверяет ветку «готово, но каталогов нет» через стаб, плюс парный тест «есть каталог → зелёный статус и „данные доступны“».
- **Следствие для базлайнов:** инспектор на transcript-экранах раньше рисовал ошибку чтения файлов (запрос уходил в dev-сервер и 404), теперь — фикстуры (`counts.csv`, `variants.vcf`). Обновлены 5 PNG: `transcript`, `transcript-dark`, `transcript-hitl`, `transcript-light`, `settings`; что именно изменилось — доказывает DOM-тест `the inspector lists the session uploads from the API`.

### P2-17. Пять мелочей, каждая с тестом

1. **replay_gap**: кадр несёт собственный курсор клиента, поэтому фильтр `seq <= lastSeq` его молча съедал. Теперь `appStore` ловит его до фильтра, перезапрашивает снапшот и говорит оператору. Тест: `refetches the snapshot when the server announces a journal gap` (detail-запрос +1, тост +1, статус не переписан).
2. **epoch**: `parseSse` читает `epoch`, `streamSession` сообщает о смене токена через `onEpochChange`, стор делает `refreshDetail + refreshState`. Тесты: `carries the bus epoch`, `reports a changed bus epoch once, never the first one`.
3. **DataPicker**: фокус внутрь при открытии, Tab-ловушка, возврат фокуса на триггер. Тест: `the data picker is a real modal: focus moves in, Tab stays, Escape restores`.
4. **onClose дважды**: `finish()` идемпотентен (`if (stopped) return`). Тест: `fires onClose exactly once when the caller stops twice`.
5. **Y/N**: для необратимых гейтов (`effect_approval`, `verified_without_exit_code`, `interrupted_run`) первое Y взводит решение (подсказка «Y ещё раз», окно 4 с), второе — отправляет; клик по кнопке мгновенный. Тесты: `an irreversible gate needs a second Y press`, `a reversible gate still approves with one Y press`, `needsArming` (unit).

### P2-18. Biome-линтер включён

- Оба конфига: `linter.enabled: true` + `recommended`. **Важно:** `biome.json` в 2.3.10 не принимает комментарии (parse error «End of file expected» — проверено на минимальном примере), поэтому обоснования живут здесь, а не в конфиге.
- Выключено точечно: `useSemanticElements` (диалоги — div+role с ручными focus-trap; переход на `<dialog>` — отдельный рефакторинг), `noStaticElementInteractions` (12 кликабельных строк/панелей с глобальным key-хендлером), `noAutofocus` (осознанный автофокус composer/goal), `noArrayIndexKey` (статические строки фикстур/таблиц). `useExhaustiveDependencies` понижен до warn: 19 находок, каждая требует ревью поведения.
- Исправлено: `aria-label` на generic-ролях → `role="group"` (4 места), `forEach`→`for..of` (useIterableCallbackReturn), `valueOf`→`readValue` (shadowing), backdrop-дизмисс переведён на `onMouseDown` + target-check (как в CommandPalette) вместо `onClick+stopPropagation` — `useKeyWithClickEvents` удовлетворён без мёртвого кода; `let`→`const` в `scripts/check-contrast.mjs`.
- Итог: `npm run lint` — **0 errors**, 36 warnings, 26 infos. Скрипт в `package.json`, шаг в CI (`webapp`).

### P2-22 (часть). Python 3.13 в матрице

`regression.yml`: `python-version: ["3.11", "3.12", "3.13"]`, шапка обновлена. Шагов, привязанных к 3.12, нет (единственный `if` — `matrix.python-version == '3.11'` для выгрузки coverage; `pyproject` заявляет `>=3.11`).

### Итоговые прогоны (фактические)

| команда | результат |
|---|---|
| `npm run typecheck` | 0 |
| `npm test` | **38 файлов / 414 тестов** passed (было 407; +7 unit) |
| `npm run format:check` | 0 (141 файл) |
| `npm run lint` | 0 errors, 36 warnings, 26 infos |
| `npm run check:contrast` | 0 |
| `npm run build` | 0 |
| `npx playwright test --ignore-snapshots` (= CI) | **73 passed** (было 67; +6 сцен) |
| `npx playwright test` (со снапшотами) | **73 passed** |

### Что осталось долгом (осознанно)

- 19 `useExhaustiveDependencies` (warn) — нужен поведенческий ревью каждой зависимости.
- `useSemanticElements` / `noStaticElementInteractions` — переход диалогов на `<dialog>` и кликабельных строк на кнопки.
- 5 PNG-базлайнов обновлены (darwin); linux-базлайнов в репозитории по-прежнему нет — CI их не сравнивает.
