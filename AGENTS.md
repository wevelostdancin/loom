# AGENTS.md — loom

Reproducible agro/biotech analysis platform (Nextflow pipelines, RO-Crate, audit trail).
Python 3.11/3.12/3.13 + uv, FastAPI backend, React SPA in `webapp/`.

## Окружение

- Python-зависимости: `uv sync --frozen --extra dev --extra llm-openai --extra llm-anthropic --extra provenance`.
- Глобальный `pip install` запрещён; venv не коммитится (в `.gitignore`).
- Webapp: `cd webapp && npm ci` (lockfile-exact).

## Проверки перед «готово»

```bash
uv lock --check
uv run --frozen ruff check loom tests ci benchmarks examples
uv run --frozen ruff format --check loom tests ci benchmarks examples
uv run --frozen mypy loom
uv run --frozen pytest tests/ -q -m "not slow"   # fast PR subset
uv run --frozen pytest tests/ -q --cov=loom       # full suite + coverage gate (make test)
uv run --frozen pytest evals -q
./scripts/diff-cover.sh origin/main   # diff coverage 80% на изменённые строки (после make test)

cd webapp
npm run sync-tokens:check
npm run typecheck && npm test && npm run format:check && npm run check:contrast && npm run build
npx playwright test --ignore-snapshots
```

CI: `.github/workflows/regression.yml` — джобы `quality` (fast-подмножество на Python 3.11, 3.12 и
3.13), `full` (полный pytest + coverage gate на 3.11), `nightly-full` (полный прогон на всех
версиях по расписанию), `guards`, `webapp`, `webapp-visual`, `eval-agent`, `docker`. Локальные
проверки выше должны совпадать с CI.

## Правила

- **Токены темы**: источник — `web/design/tokens.css`; `webapp/src/styles/tokens.css` генерируется
  командой `npm run sync-tokens`. Правка только в источнике, иначе падает `sync-tokens:check`.
- **Biome (два конфига, не удалять)**: корневой `biome.json` — форматтер проекта и скоуп
  `webapp/**` (pre-commit запускает Biome из корня); `webapp/biome.json` — скоуп подпроекта и
  `"root": false` (без него хук падает с «nested root configuration»). Настройки форматтера в
  дочернем конфиге дублируются осознанно: Biome применяет ближайший конфиг и не наследует
  настройки родителя.
- **Visual-тесты**: скриншоты платформозависимы, в CI `--ignore-snapshots`. Обновление баз — только
  осознанно (`npm run test:visual:update`), с ревью.
- **API в тестах**: приложение не должно ходить в реальный бэкенд. Новый эндпоинт → stub в
  `webapp/tests/visual/support/api.ts` (иначе сцена падает с «every API call must be stubbed»).
- Контраст проверяется дважды: `npm run check:contrast` (токены) и axe в visual-тестах (рендер).
- Коммиты — conventional commits, английский: `fix(webapp): …`, `feat(tools): …`.
- Основная ветка `main`; `phase1/*` — короткоживущие.
