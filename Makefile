# Loom pilot: one-time init, then up. No manual Nextflow/JVM setup.
SHELL := /bin/bash

.PHONY: init up down logs check open demo test lint eval hooks

init:
	@if [ ! -f .env ]; then \
		cp .env.example .env; \
		printf '\n# Native pilot defaults (make init)\nLOOM_DATA_ROOTS=./data\n' >> .env; \
		echo "created .env from .env.example"; \
	else \
		echo ".env already exists (left untouched)"; \
	fi
	@mkdir -p data
	@echo "next: set your LLM model/key in .env, then run make up"

up: init
	docker compose up -d --build
	@echo ""
	@echo "Open the UI:"
	@echo "  make open"

down:
	docker compose down

logs:
	docker compose logs -f

check:
	@curl -fsS http://localhost:8000/health && echo
	@curl -fsS http://localhost:8000/ready && echo

open:
	@echo "http://localhost:8000"
	@echo "(first visit: create your account on that page; later: Settings -> Пароль)"

# Create the synthetic reproduce demo. The request runs inside the api container,
# where 127.0.0.1 is the container's own loopback, so it needs no credential
# (the browser path is the password session).
demo:
	docker compose exec api curl -fsS -X POST http://127.0.0.1:8000/demo
	@echo ""

test:
	python3 -m pytest -q

eval:
	python3 -m pytest evals -q

lint:
	python3 -m ruff check loom tests ci benchmarks examples
	python3 -m ruff format --check loom tests ci benchmarks examples
	npm --prefix webapp run typecheck

# Install the hooks once per clone: they run the same checks as CI (ruff,
# biome, EOF/whitespace, large files, no commit on main).
hooks:
	uv run --frozen pre-commit install --install-hooks
	uv run --frozen pre-commit install --hook-type pre-push
