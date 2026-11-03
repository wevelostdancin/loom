# AGENTS.md — loom

Reproducible agro/biotech analysis platform (Nextflow pipelines, RO-Crate, audit trail).
Python 3.11/3.12 + uv, FastAPI backend, React SPA in `webapp/`.

## Окружение

- Python-зависимости: `uv sync --frozen --extra dev --extra web --extra llm-openai --extra llm-anthropic --extra provenance`.
- Глобальный `pip install` запрещён; venv не коммитится (в `.gitignore`).
- Webapp: `cd webapp && npm ci` (lockfile-exact).

## Проверки перед «готово»

```bash
uv run --frozen ruff check loom web tests ci benchmarks examples
uv run --frozen ruff format --check loom web tests ci benchmarks examples
uv run --frozen mypy loom
uv run --frozen pytest tests/ -q --cov=loom --cov-fail-under=82

cd webapp
npm run typecheck && npm test && npm run format:check && npm run check:contrast && npm run build
npx playwright test --ignore-snapshots
```

CI: `.github/workflows/regression.yml` — джобы `quality`, `guards`, `webapp`, `webapp-visual`,
`eval-selector`, `docker`. Локальные проверки выше должны совпадать с CI.

## Правила

- **Токены темы**: источник — `web/design/tokens.css`; `webapp/src/styles/tokens.css` генерируется
  командой `npm run sync-tokens`. Правка только в источнике, иначе падает `sync-tokens:check`.
- **Visual-тесты**: скриншоты платформозависимы, в CI `--ignore-snapshots`. Обновление баз — только
  осознанно (`npm run test:visual:update`), с ревью.
- **API в тестах**: приложение не должно ходить в реальный бэкенд. Новый эндпоинт → stub в
  `webapp/tests/visual/support/api.ts` (иначе сцена падает с «every API call must be stubbed»).
- Контраст проверяется дважды: `npm run check:contrast` (токены) и axe в visual-тестах (рендер).
- Коммиты — conventional commits, английский: `fix(webapp): …`, `feat(tools): …`.
- Основная ветка `main`; `phase1/*` — короткоживущие.
