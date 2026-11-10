# Loom pilot: one-time init, then up. No manual Nextflow/JVM setup.
SHELL := /bin/bash

.PHONY: init up down logs check open demo test lint eval hooks

init:
	@if [ ! -f .env ]; then \
		token=$$(python3 -c 'import secrets; print(secrets.token_hex(32))'); \
		sed "s|^LOOM_API_TOKEN=.*|LOOM_API_TOKEN=$$token|" .env.example > .env; \
		printf '\n# Pilot defaults (make init)\nLOOM_ACTOR=pilot\nLOOM_DATA_ROOTS=./data\n' >> .env; \
		echo "created .env with a random LOOM_API_TOKEN"; \
	else \
		echo ".env already exists (left untouched)"; \
	fi
	@mkdir -p data
	@echo "next: edit .env (LLM model/key), then run make up"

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
	@token=$$(grep '^LOOM_API_TOKEN=' .env | cut -d= -f2-); \
	echo "http://localhost:8000/#token=$$token"

# Create the synthetic reproduce demo through the authenticated API.
demo:
	@token=$$(grep '^LOOM_API_TOKEN=' .env | cut -d= -f2-); \
	curl -fsS -X POST -H "Authorization: Bearer $$token" http://localhost:8000/demo; \
	echo ""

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
