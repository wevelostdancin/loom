# Quality Rails Implementation Plan

**Goal:** добавить в loom hypothesis, mypy strict ratchet и diff coverage.

## Tasks

### Task 1 — #plan-4: hypothesis и property-тесты

- `pyproject.toml`: `hypothesis` в dev-зависимостях.
- `tests/test_agent_budget.py`: `Budget.reserve` не превышает cap и не меняет резерв при отказе;
  `Budget.settle` не уводит reserved в минус и начисляет только неотрицательный actual.

### Task 2 — #plan-5: mypy strict ratchet

- `pyproject.toml`: `strict = true`; для 33 легаси-модулей — overrides, отключающие только новые strict-флаги.
- Новые модули (вне списка) сразу проверяются strict.

### Task 3 — #plan-6: diff coverage

- `Makefile`: pytest пишет `coverage.xml`.
- `scripts/diff-cover.sh`: порог 80% на изменённые строки.
- `.github/workflows/regression.yml`: `fetch-depth: 0`, шаг diff coverage.
