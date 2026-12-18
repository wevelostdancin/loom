# Repo refresh — 2026-12-18

Цель: закрыть накопившийся хвост Dependabot и привести `main` к актуальному
состоянию без смены архитектуры.

## Задачи

### #plan-34 — SHA-пины GitHub Actions

- Поднять `actions/checkout`, `actions/setup-node`, `actions/setup-python`,
  `actions/upload-artifact`, `astral-sh/setup-uv`, `docker/setup-buildx-action`,
  `docker/build-push-action`, `docker/setup-qemu-action` до актуальных мажоров.
- Проверка: CI-джобы `guards`, `quality`, `webapp`, `docker` на новом workflow.

### #plan-35 — Python-зависимости

- Включить Dependabot-обновления Python (`#25`, `#17`, `#18`, `#16`) в один PR:
  minor/patch, `mypy 2.5`, `duckdb 2.0.1`, `types-pyyaml`.
- Адаптировать `loom/llm/factory.py` к `openai>=3` / `httpx2`: таймаут должен
  строиться из той же HTTP-библиотеки, что использует установленный SDK.
- Проверка: `uv lock --check`, ruff, mypy, `pytest tests/ -q --cov=loom`,
  `pytest evals -q`.

### #plan-36 — Webapp toolchain

- React 19, React DOM 19, Vite 8, `@vitejs/plugin-react` 6, Vitest 5,
  `react-markdown` 10, актуальные `@types/react*`, Playwright, axe, Biome 2.6.
- Мигрировать конфиг Biome и pre-commit hook на 2.6, поправить типы React 19
  (`inert`, `RefObject`) и `manualChunks` для Rolldown.
- Проверка: `npm ci`, typecheck, unit, format, lint, contrast, build,
  Playwright `--ignore-snapshots`.

### #plan-37 — Стабилизация visual-тестов

- `palette-a11y`: ждать монтирования оболочки до снятия baseline `inert`.
- `responsive`: прокрутить `.tx-brief` в зону видимости перед проверкой
  перекрытия (транскрипт стартует прокрученным к концу).

### #plan-38 — Стабилизация durable-jobs теста

- `test_on_finished_fires_after_on_done_even_when_on_done_raises`: ждать оба
  hook-события, а не только смену статуса записи.

## Вне рамок

- Мажорный TypeScript 7 — отдельная миграция компилятора.
- Пользовательские черновики и аудит-артефакты в корне репозитория не
  коммитятся и не удаляются без решения владельца.
