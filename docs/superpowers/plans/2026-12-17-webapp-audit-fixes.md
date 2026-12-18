# Webapp audit fixes — implementation plan

**Goal:** закрыть выбранные P0/P1 и добавления из фронтенд-аудита 2026-11-20 в `webapp/`.

**Architecture:** точечные исправления существующих компонентов и стора; новых зависимостей нет. Общие состояния (маршрут, ошибки, SSE) живут в `appStore`; presentation-компоненты получают данные и колбэки пропсами. Новые примитивы — `AsyncState` и переиспользуемые элементы UI-кита.

**Tech Stack:** React 18, TypeScript, Vite, Vitest, Playwright.

**Spec:** `audit/frontend/00-MASTER.md` и отчёты `audit/frontend/01…10`.

## Global Constraints

- Токены темы: править только `web/design/tokens.css`; `webapp/src/styles/tokens.css` генерируется.
- Новых зависимостей не добавлять.
- `webapp/tests/visual/support/api.ts` — новый API-вызов в сценариях должен быть застаблен.
- Не менять backend/API-контракты; только `webapp/`.
- Каждая задача проверяется точечными Vitest/Playwright-тестами, затем общими `typecheck`, `test`, `format:check`, `build` и `playwright --ignore-snapshots`.
- Никаких `TODO: #plan-N` в готовом коде.

## Review Focus

- Ошибки API не должны превращаться в «пусто/готово»; retry должен повторять именно упавший запрос.
- `running`/`paused` не должны показывать completion-карточку или вердикт завершённой сессии.
- URL должен переживать reload/back-forward для сессии, вкладки и пунктов рельса, не ломая `#token=` и старые `#/s/...` ссылки.
- Клавиатурная и pointer-ветки HITL должны быть одинаково безопасны для необратимых действий.
- Мобильные таблицы/композер не должны давать горизонтальный overflow на 320–430px.

---

### Task #plan-7 — P0: focus trap и Escape в командной палитре

**Files:** `webapp/src/components/CommandPalette.tsx`, `webapp/tests/visual/interactions.spec.ts`.

**Acceptance:** пока палитра открыта, Tab/Shift+Tab не выходит из диалога; Escape закрывает палитру из любого элемента; фокус возвращается на триггер; фон (`rail`, `sidebar`, `main`, mobile-nav) недоступен (`inert`), после закрытия — восстановлен.

### Task #plan-8 — P0: кнопка инспектора над mobile-nav

**Files:** `webapp/src/components/inspectorPanel.css` (и при необходимости `webapp/src/styles/shell.css` только для mobile-nav переменной/безопасной зоны).

**Acceptance:** на 320–430px `#inspector-toggle` целиком выше `.mobile-nav`, не перекрыта, имеет touch-зону ≥44×44; axe `target-size` не ругается; drawer/backdrop не меняются.

### Task #plan-9 — P1: URL, back/forward и deep links пунктов рельса

**Files:** `webapp/src/store/appStore.ts`, `webapp/src/App.tsx`, `webapp/src/lib/route.ts` (если выделить), тесты.

**Acceptance:** `pushState` на смену сессии/вкладки/пункта рельса; `popstate`/`hashchange` восстанавливают состояние; `#/inbox`, `#/batch`, `#/export`, `#/pipelines`, `#/skills` переживают reload; старые `#/s/<id>/<tab>` работают; `#token=` не ломается; `resetSession` и logout не оставляют битый hash.

### Task #plan-10 — P1: честные error/empty состояния, `AsyncState` и SSE-баннер

**Files:** `webapp/src/store/appStore.ts`, `webapp/src/App.tsx`, `webapp/src/components/Sidebar.tsx`, `webapp/src/components/Header.tsx`, `webapp/src/views/ReportView.tsx`, `webapp/src/ui/AsyncState.tsx`, `webapp/src/ui/ui.css`, `webapp/src/styles/shell.css`, `webapp/tests/visual/support/api.ts`, `webapp/tests/visual/*.spec.ts`.

**Acceptance:**
- 500 на `/sessions` → «Не удалось загрузить анализы» + «Повторить», не ложное «Пока нет анализов».
- 500 на detail сессии → экран ошибки с повтором/назад, а не черновая сессия.
- 500 на `/report` → «Не удалось загрузить отчёт» + повтор; 404/`report === ""` различаются.
- 500 на `/ready` и `/pilot` → видны detail ошибки и повтор; не ложное «каталоги не заданы».
- SSE: баннер/строка «Связь потеряна · повтор N» с кнопкой «Повторить сейчас» и пометкой устаревания; `retryConnection` перезапускает поток; счётчик попыток сбрасывается при reconnect.
- `AsyncState` используется для новых состояний и не ломает существующие экраны.
- Есть Vitest/Playwright тесты на 500/abort/offline и SSE-обрыв.

### Task #plan-11 — P1: transcript/HITL

**Files:** `webapp/src/lib/transcript/group.ts`, `webapp/src/components/Transcript.tsx`, `webapp/src/components/HitlCard.tsx`, `webapp/src/lib/transcript/group.test.ts`, `webapp/src/components/HitlCard.test.ts`, `webapp/tests/visual/interactions.spec.ts`.

**Acceptance:**
- `finished = TERMINAL.has(status)`: running/paused не показывает completion-карточку и вердикт; done event не перебивает авторитетный running.
- Завершённые agent-цепочки и последний завершённый этап не раскрываются по умолчанию; active/error/последний активный — раскрываются.
- Для необратимых HITL (`effect_approval`, `verified_without_exit_code`, `interrupted_run`) pointer-клик по approve не отправляет решение с первого раза: требуется arm/подтверждение (как для клавиатуры); «На сессию» — отдельное подтверждение/диалог; клавиатурная ветка не ломается.
- Тесты покрывают оба состояния и pointer/keyboard.

### Task #plan-12 — P1: мобильные таблицы и композер

**Files:** `webapp/src/views/PipelinesView.css`, `webapp/src/views/CostView.css`, `webapp/src/views/ReportView.css`, `webapp/src/styles/app.css`, `webapp/src/components/UploadZone.css`, `webapp/src/components/Composer.tsx` (только если нужна разметка), `webapp/tests/visual/responsive.spec.ts`.

**Acceptance:** на 390px Pipelines/Cost/Report не дают горизонтального overflow без доступного контейнера; таблица пайплайнов/расхода читается (карточки или адаптивные колонки); composer-tools не распирает 320–430px, `flex-wrap`, hint сжимается/скрывается; на 390×844 и 844×390 кнопка отправки и композер видны, `main-body` не перекрыт; существующие responsive-тесты зелёные.

### Task #plan-13 — Add: примеры запросов на welcome

**Files:** `webapp/src/App.tsx` (секция Welcome), `webapp/src/lib/welcome.ts`, `webapp/src/styles/shell.css` (или отдельный CSS), тесты.

**Acceptance:** под композером 3 кликабельные строки-примера; клик подставляет текст в textarea и фокусирует поле (без автозапуска); примеры доступны с клавиатуры, не дублируют заголовок; на 390px не overflow.

### Task #plan-14 — Add: drawer артефактов

**Files:** `webapp/src/views/ArtifactsPanel.tsx`, `webapp/src/views/ArtifactsPanel.css`, `webapp/src/views/ReportView.tsx`, `webapp/src/views/ReportView.css`, `webapp/src/App.tsx`, `webapp/src/styles/shell.css` (если нужно), тесты.

**Acceptance:** артефакты больше не постоянная 300px-колонка; открываются drawer/overlay по кнопке в отчёте/токенах/инспекторе; drawer закрывается Escape/кликом по фону, возвращает фокус; список с поиском/сортировкой или хотя бы сворачиваемыми строками и не рендерит 240 кнопок; на 1440 отчёт получает ~68ch; на мобильном drawer не ломает layout; `ArtifactsPanel` остаётся доступен из инспектора.

### Task #plan-15 — Add: единый UI-кит

**Files:** `webapp/src/ui/ui.css`, `webapp/src/ui/Button.tsx`, `webapp/src/ui/IconButton.tsx`, `webapp/src/ui/*` и точечные замены legacy `.btn`/`.icon-btn`/`.tx-btn` в затронутых экранах, тесты.

**Acceptance:** один рецепт `Button`/`buttonClassName` (loading/disabled/focus/active/44px hit zone), один `IconButton` (44px hit zone, focus ring), единый focus-ring и `:active`; новые `ui-*` не ломают визуальные тесты; минимум дублирующих рецептов в затронутых компонентах. Полный аудит всех 13 CSS-файлов не обязателен, но новые/изменённые экраны не должны добавлять ещё один рецепт.

## Verification

```bash
cd webapp
npm run typecheck
npm test
npm run format:check
npm run check:contrast
npm run build
npx playwright test --ignore-snapshots
```

Перед завершением — `git diff --check`, обзор диффа, независимое ревью.
