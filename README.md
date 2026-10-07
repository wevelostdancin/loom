# loom

Reproducible agro/biotech analysis platform with audit.

> Attribution: core based on [Biomni](https://github.com/snap-stanford/biomni) (snap-stanford), Apache-2.0.

## Repository structure

```
loom/            # core package
  core/          # agent graph, execution, self-critic
  llm/           # LLM factory (OpenAI / Anthropic / Ollama / Bedrock)
  mcp/           # MCP client
  selector/      # model selection
  registry/      # tool registry
  runner/        # pipeline runner
  queue/         # job queue
  healing/       # self-healing / recovery
  provenance/    # audit & provenance
  server/        # FastAPI server
pipelines/       # reproducible analysis pipelines
references/      # reference data
web/             # web UI (gradio)
cli/             # CLI (typer) — enabled in T0.10
benchmarks/      # synthetic & eval_selector benchmarks
ci/              # CI helpers
tests/           # test suite
plans/           # tech-spec-mvp.md, product-plan.md
```

## Quick start

```bash
pip install -e ".[dev,llm-anthropic]"
pytest
```

## HTTP API authentication

`loom serve` starts the FastAPI server. By default it runs in open local dev mode; set `LOOM_API_TOKEN=<token>` to require `Authorization: Bearer <token>` on every endpoint except `GET /health` and `GET /ready` (missing/wrong token → 401).

## Observability (T15)

- **Request ids**: every HTTP request gets an `X-Request-ID` (an incoming `X-Request-ID` header is echoed, otherwise a fresh uuid4 hex is generated). The id is returned in the response header and attached to every log record emitted while the request is in flight.
- **JSON logging**: `loom serve` and `loom worker` emit one JSON object per line (`timestamp`, `level`, `logger`, `message`, `request_id`, plus `exc_info` on errors) — ready for `jq` or a log shipper.
- **Metrics**: `GET /metrics` (bearer-token protected like the other endpoints) exposes the Prometheus text format, computed at scrape time from the durable store:
  - `loom_sessions_total{status="pending|running|waiting_hitl|done|failed|cancelled"}` — sessions per lifecycle status;
  - `loom_run_duration_seconds_sum` / `loom_run_duration_seconds_count` — wall-clock run durations (summary, from `costs.compute_seconds`);
  - `loom_session_errors_total` — session error events (LLM and graph failures surface as `kind='error'` events).
- **Docker**: `Dockerfile` + `docker-compose.yml` run the API (`loom serve --no-worker`) and a queue worker (`loom worker`) sharing a sqlite volume. Note: `uv.lock` is currently `.gitignore`d, so the image installs from `pyproject.toml` via pip; un-ignore `uv.lock` and switch to `uv sync --frozen` for reproducible builds.

## Reference registry (domain-expert data task)

Reference genomes/annotations live in [references/registry.yaml](references/registry.yaml) and are identified by 4 keys — `(organism, assembly, source, source_release)` — the same keys an `analysis.yaml` uses in its `reference:` block. **Filling in the real `sha256` checksums is a domain-expert data task**: until the expert pins a reference, its `sha256` is the literal `PLACEHOLDER` stub (loading the registry emits an explicit `UserWarning`).

To pin a reference:

1. Upload the reference file to MinIO and compute its checksum: `sha256sum <file>`.
2. Fill the entry's `sha256` (64 hex characters) in `references/registry.yaml`; also complete `source_release`, `source_date` and `annotation_quality` if still stubbed.
3. Verify with `loom references` — it lists every entry, marks `PLACEHOLDER` ones as `UNPINNED`, and exits non-zero while any entry is unpinned, so CI can gate on it:

```bash
loom references          # exit 0 = all pinned, exit 1 = unpinned entries exist
loom references --registry path/to/registry.yaml
```

## Known limitations

- **Single sqlite connection per process** ([loom/server/store.py](loom/server/store.py), `SessionStore.__init__`): the durable store holds one `sqlite3.connect` handle guarded by a process-local lock. WAL mode lets a couple of processes (e.g. the compose `api` + `worker` pair) share the database file, but the store does not support scaling to many processes or a client/server database — a production deployment needs a real DBMS (MinIO/Postgres are on the roadmap, §16).
- **Unsandboxed `exec()` of LLM code** ([loom/core/execution.py](loom/core/execution.py), `execute`): the agent's generated Python runs via a plain `exec()` in-process (REPL by design, no sandbox). Only run Loom against trusted models/tasks; containerize and isolate the worker before exposing the API to untrusted input.
- **Docker images are not built in CI**: the Dockerfile/compose files were not executed locally (no Docker daemon); Nextflow is not installed inside the image, so `/ready` reports 503 until a JVM + nextflow are provided.

## Documentation

- [plans/tech-spec-mvp.md](plans/tech-spec-mvp.md) — technical specification (MVP)
- [plans/product-plan.md](plans/product-plan.md) — product plan
