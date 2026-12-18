# Loom pilot: one-time init, then up. No manual Nextflow/JVM setup.
SHELL := /bin/bash

.PHONY: init up down logs check open test test-fast test-slow lint eval hooks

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

# The image build arg: compose passes LOOM_GIT_SHA to the Dockerfile, so
# /system/version reports the commit this local image was built from instead
# of "unknown" (CI passes the same arg when it publishes the image).
up: export LOOM_GIT_SHA := $(shell git rev-parse HEAD)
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

test:
	uv run --frozen pytest tests/ -q --cov=loom --cov-report=term-missing --cov-report=xml

test-fast:
	uv run --frozen pytest tests/ -q -m "not slow" --no-cov

test-slow:
	uv run --frozen pytest tests/ -q -m "slow" --no-cov

eval:
	uv run --frozen pytest evals -q

lint:
	uv run --frozen ruff check loom tests ci benchmarks examples
	uv run --frozen ruff format --check loom tests ci benchmarks examples
	uv run --frozen mypy loom
	npm --prefix webapp run typecheck

# Install the hooks once per clone: they run the same checks as CI (ruff,
# biome, EOF/whitespace, large files, no commit on main).
hooks:
	uv run --frozen pre-commit install --install-hooks
	uv run --frozen pre-commit install --hook-type pre-push
