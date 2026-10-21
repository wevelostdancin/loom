# План редизайна UI: «Loom Studio» — VS Code-подобное рабочее пространство

> Версия 1.0. Статус: **реализовано и проверено** (2026-10-16).
> Детализация WP8 из [stage1-plan.md](stage1-plan.md) и tech-spec §9.3:
> Gradio-демо превращается из набора вкладок в единое рабочее пространство
> с боковой навигацией и живым графом анализа. UI остаётся тонкой оболочкой
> над HTTP API ([tech-spec-mvp.md](tech-spec-mvp.md) §9.3) и не импортирует
> ядро `loom`.

---

## 1. Цель

Переработать Gradio-веб-интерфейс Loom в рабочее пространство, стилизованное
под VS Code:

- **левая боковая панель** — команды и управление сессией (activity bar +
  контекстная панель под каждую активность);
- **большая правая главная панель** — процесс анализа, отображаемый **в
  реальном времени как граф узлов**: по мере поступления SSE-событий узлы
  меняют статус и цвет.

Прежняя раскладка (три вкладки Session · Batch · History) заменяется на
пятирегиональный макет с главной вкладкой **Граф** по умолчанию. Цель —
дать оператору наглядную картину прохождения анализа (этапы графа, HITL-гейты,
под-процессы Nextflow) без переключения контекста.

---

## 2. Утверждённые технические решения (как реализовано)

| Решение | Как реализовано |
|---|---|
| Живой граф узлов | Рендерится **Plotly через `gr.Plot`**; раскладка полностью на Python — без кастомного JS, без Svelte |
| Обновления в реальном времени | Движимы **существующим SSE-генератором `_pump`** в [web/gradio_demo.py](../web/gradio_demo.py:442); новый backend-эндпоинт не добавлялся |
| Логика отображения | Чистые тестируемые функции в [web/ui_logic.py](../web/ui_logic.py:1) — **без импортов gradio/plotly/IO**; сборка Plotly-фигуры вынесена в **новый модуль** [web/graph_view.py](../web/graph_view.py:1) |
| Язык интерфейса | Русский |
| Версия Gradio | Зафиксирована `gradio>=5,<6`; используются `gr.Sidebar`, `gr.Radio`, `gr.Group`, `gr.Tabs`, `gr.Row`/`gr.Column(scale=...)`, `gr.Plot`, `gr.Accordion`, `gr.HTML` |
| Связь с ядром | UI — тонкая оболочка над HTTP API через [web/api_client.py](../web/api_client.py:1); **не импортирует** ядро `loom` |

Ключевой принцип неизменен (tech-spec §9.3): всё состояние приходит из
`loom/server/api.py` по HTTP/SSE; пакет `web/` не тянет зависимости ядра.

---

## 3. Раскладка интерфейса (пять регионов)

Макет строится в [build_demo()](../web/gradio_demo.py:362) внутри
`gr.Row(elem_classes="loom-workspace")` и оформляется тёмной темой VS Code
(класс `loom-*` в CSS, встроенном в модуль).

| # | Регион | Реализация | Содержимое |
|---|---|---|---|
| 1 | **Activity bar** | `gr.Column(scale=0, min_width=56)` + `gr.Radio` | Иконочная полоса ~48 px: **Сессия · Batch · История · Пайплайны**; переключает контекстную панель сайдбара |
| 2 | **Sidebar** | `gr.Sidebar(open=True, width=360)` + `gr.Group(visible=...)` | Одна группа на активность (контекстная панель) |
| 3 | **Main panel** | `gr.Column(scale=4)` + `gr.Tabs` | **Граф** (живой `gr.Plot`, по умолчанию) · Отчёт · Вердикт · Стоимость · Лог |
| 4 | **Bottom panel** | `gr.Accordion` | Живой журнал событий + чипы-фильтры (`stage`/`agent`/`hitl`/`error`) |
| 5 | **Status bar** | `gr.HTML` | session id · статус-пилюля · провайдер · токены · compute time · индикатор SSE-соединения |

### 3.1 Activity bar

`gr.Radio` с иконками `🗂 session` · `📦 batch` · `🕘 history` · `🧬 pipelines`
(`show_label=False`, `container=False`). Событие `change` вызывает
`_toggle_panels(...)`, который показывает соответствующую `gr.Group` и прячет
остальные.

### 3.2 Sidebar — контекстные панели

| Активность | Панель | Состав |
|---|---|---|
| **Сессия** | Session composer | Поле задачи (текст или `analysis.yaml`) · dropdown провайдера · поле API-ключа · кнопки **▶ Запустить** / **⟳ Обновить** · `Session ID` · чеклист этапов · блок HITL (утвердить/отклонить) · список сессий со статус-точками |
| **Batch** | Batch | Мультиввод `analysis.yaml` (разделитель `---`) · кнопки создать/обновить/отменить · `Batch ID` · сводка · `Dataframe` элементов · drill-down сессии |
| **История** | History | Поиск по `session_id` · список сессий · ручной ввод `Session ID` + «Открыть сессию» |
| **Пайплайны** | Pipelines | «⟳ Обновить реестр» + дерево реестра (`render_pipelines`) |

> Поля провайдера и API-ключа в панели **Сессия** остаются **только для
> отображения** — они не передаются в API (ограничение MVP, Phase B на
> дорожной карте).

### 3.3 Main panel

`gr.Column(scale=4, elem_classes="loom-main")` вместе с `gr.Tabs`:

| Вкладка | Виджет | Назначение |
|---|---|---|
| **Граф** (по умолчанию) | `gr.Plot` | Живой граф агента (`graph_figure(graph_model(...))`) |
| Отчёт | `gr.Markdown` | Markdown-отчёт провенанса |
| Вердикт | `gr.Markdown` | Вердикт + RO-Crate + метрики |
| Стоимость | `gr.Markdown` | Разбивка токенов/USD и compute time |
| Лог | `gr.Chatbot(type="messages")` | Чат / журнал сессии |

### 3.4 Bottom panel

`gr.Accordion("События (живой журнал)", open=True)` c
`gr.CheckboxGroup`-фильтром (этапы · агент · HITL · ошибки) и
`gr.Markdown`-журналом (`render_event_log`).

### 3.5 Status bar

`gr.HTML(render_status_bar(state))` (см. [render_status_bar()](../web/gradio_demo.py:244)):
session id · статус-пилюля · провайдер · токены · compute time · точка
SSE-соединения.

---

## 4. Модель узлов и статусы

Модель графа — чистая функция [graph_model()](../web/ui_logic.py:753),
возвращающая неизменяемый снимок `GraphModel` (узлы + рёбра). Все типы —
датаклассы `GraphNode` / `GraphEdge` / `GraphModel`; идентификатор узла —
`NewType("NodeId", str)`.

### 4.1 Топология

Статическая топология повторяет граф ядра
[loom/core/graph.py](../loom/core/graph.py:7) (`select_pipeline → plan →
prepare_params → run_pipeline → generate ⇄ execute → interpret`) и явные
HITL-гейты:

```text
select_pipeline
  → [approve_pipeline_choice]      # gate
  → plan
  → [approve_plan]                 # gate
  → prepare_params
  → [approve_params]               # gate
  → run_pipeline ──► Nextflow sub-processes (pipeline_progress)
  → [manual_review]                # gate
  → generate ⇄ execute
  → interpret
  → [approve_conclusion]           # gate
```

Узел `run_pipeline` **разворачивается в под-узлы** Nextflow-процессов: для
каждого уникального `process` из событий `pipeline_progress` создаётся узел
`kind="subprocess"` в слое сразу после `run_pipeline`. Поля события:
`process`, `tag`, `status`, `percent_cpu`, `peak_rss`, `elapsed`.

### 4.2 Вывод статусов из SSE-событий

Статусы выводятся из потока событий ([loom/server/events.py](../loom/server/events.py:31),
`EVENT_KINDS`: `stage`, `agent_step`, `pipeline_progress`, `intervention`,
`hitl_pending`, `verdict`, `error`, `done`):

| Событие | Эффект на модель |
|---|---|
| `stage` / `agent_step` | Узел с этим `node` → `done`; последний встреченный узел → `running` (если не терминальный) |
| `hitl_pending` (или `pending`) | Соответствующий гейт → `waiting_hitl` |
| `pipeline_progress` | Создаёт/обновляет под-узел процесса (`running`/`done`/`error`) |
| `error` | Текущий узел → `error` |
| `verdict` / `done` | Все узлы → `done` |

Каждый узел стартует в состоянии `NODE_IDLE` (`idle`). Терминальные статусы
(`NODE_DONE`, `NODE_ERROR`, `NODE_SKIPPED`) определяет
[is_terminal_status()](../web/ui_logic.py:720); человекочитаемые метки —
[node_status_label()](../web/ui_logic.py:700).

### 4.3 Состояния узлов, цвета и рёбра

Цвета заданы в [STATUS_COLORS](../web/graph_view.py:31) и используются
[graph_figure()](../web/graph_view.py:97):

| Состояние | Константа | Цвет |
|---|---|---|
| Ожидание | `NODE_IDLE` | серый `#bdbdbd` |
| Выполняется | `NODE_RUNNING` | синий `#1e88e5` |
| Готово | `NODE_DONE` | зелёный `#43a047` |
| Ожидает подтверждения | `NODE_WAITING_HITL` | янтарный `#fb8c00` |
| Ошибка | `NODE_ERROR` | красный `#e53935` |
| Пропущено | `NODE_SKIPPED` | тусклый `#e0e0e0` |

Рёбра: **прямой поток** — сплошная серая линия (`forward`, `#9e9e9e`);
**reject / обратные рёбра** — пунктирная красная (`reject`, `#e53935`).

Раскладка — слоистая слева-направо: `x = layer`, `y` распределяется внутри
слоя; фигура отрисовывается без осей и на прозрачном фоне.

---

## 5. Затронутые файлы

| Файл | Изменение |
|---|---|
| [web/ui_logic.py](../web/ui_logic.py:1) | Добавлены `NodeId` (`NewType`), константы статусов `NODE_*`, датаклассы `GraphNode` / `GraphEdge` / `GraphModel`, функция [graph_model(events, pending=None)](../web/ui_logic.py:753), [is_terminal_status()](../web/ui_logic.py:720), [node_status_label()](../web/ui_logic.py:700) |
| [web/graph_view.py](../web/graph_view.py:1) | **Новый модуль**: `STATUS_COLORS` и [graph_figure(model) -> plotly Figure](../web/graph_view.py:97); единственный импортёр `plotly` |
| [web/gradio_demo.py](../web/gradio_demo.py:1) | Пересобранная раскладка (пять регионов) + тёмный CSS VS Code; `_pump` расширен обновлением графа и статус-бара на каждом событии; `gradio` и `graph_view` импортируются лениво внутри [build_demo()](../web/gradio_demo.py:362) для CI-безопасности |
| [tests/test_ui.py](../tests/test_ui.py:1) | Юнит-тесты `graph_model`, smoke-тест `graph_figure`, обновлённые проверки выходного кортежа вкладки сессии |
| [pyproject.toml](../pyproject.toml:28) | Extra `web = ["gradio>=5,<6", "plotly>=5,<6"]` |

Обратная совместимость: `web/ui_logic.py` остаётся свободным от gradio/plotly,
поэтому модульная логика тестируется без установки extra `web`.

---

## 6. Проверка (как измерено)

| Проверка | Результат |
|---|---|
| `tests/test_ui.py` | **33 passed** |
| Полный прогон `pytest` | **486 passed**, 5 skipped, 0 failed |
| `build_demo("http://127.0.0.1:8000")` | Возвращает объект `gr.Blocks` |
| Импорт `web.ui_logic` + `web.graph_view` | Импортируются чисто |

> Единственная зафиксированная находка линтера — `ISC004` в
> `cost_markdown` (вне scope редизайна, файл не трогался).

---

## 7. Что осознанно вне scope

- Кастомный JS/Svelte-рендер графа — не потребовался, хватило `gr.Plot`.
- Новые backend-эндпоинты — не добавлялись; обновления идут по существующему
  SSE-потоку.
- Проброс провайдера/ключа из UI в API — остаётся display-only (Phase B).
