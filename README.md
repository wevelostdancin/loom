# Loom

Reproducible agro/biotech analysis platform with audit.

> **Attribution:** the core is based on [Biomni](https://github.com/snap-stanford/biomni) (snap-stanford), Apache-2.0. This repository is Apache-2.0 as well; see [`LICENSE`](LICENSE) and [`NOTICE`](NOTICE).

---

## What is Loom?

Loom is an internal laboratory platform that turns a natural-language analysis request (or an explicit
`analysis.yaml`) into a **reproducible, audited pipeline run**:

1. it **selects** a matching pipeline from a registry (LLM classifier, with a keyword fallback and a
   human-in-the-loop escape hatch);
2. it **plans** the run and validates parameters against the pipeline's declared schema;
3. it **runs** the pipeline with Nextflow (shell-free `subprocess` + a YAML params-file);
4. it **self-heals** common failures (out-of-memory, missing index, version mismatch, then one agent
   retry, then a manual-review gate);
5. it produces a **provenance trail** — RO-Crate 1.1 metadata plus a Markdown report with verdicts,
   metrics-vs-thresholds, interventions and cost.

The stated design principle is *"one core, many pipelines, the agent is the selector"*: adding a new
pipeline means adding a registry entry, not rewriting the core.

**Status:** MVP, version **0.1.0**. The platform is functional end-to-end with a curated
five-pipeline core (QC, data retrieval, RNA-seq, variant calling, 16S) and a tiny synthetic RNA-seq
fixture used for real end-to-end tests. Real production runs of reference-based pipelines still
require reference-data pinning (see [MVP status & known limitations](#mvp-status--known-limitations)
and [Reference registry](#reference-registry)).

---

## Features

Implemented in the current MVP:

- **LangGraph agent core** with explicit human-in-the-loop (HITL) gates and a reject-and-retry flow.
- **LLM pipeline selector** — classifies a task against the registry, escalates to a 3-sample vote when
  the first answer is ambiguous, falls back to a keyword-ranked top-3 for HITL, and supports an
  **agent-only answer path** when no registry pipeline fits.
- **Curated pipeline registry** with five core entries: `qc-fastq` (reference-free FASTQ QC),
  `fetchngs` (SRA/ENA data retrieval), `rnaseq-de-rice` (RNA-seq differential expression),
  `sarek` (variant calling) and `ampliseq-16s-soil` (16S soil amplicon metagenomics), plus a
  separate `synthetic-rnaseq` fixture registry for real end-to-end tests. The selector never sees
  optional or draft pipelines; they can be requested on demand and approved explicitly.
- **Shell-free Nextflow runner** — the pipeline is invoked via `subprocess.Popen` with an argument
  list and a params-file (never a shell string), with pydantic parameter validation.
- **Durable SQLite store** (WAL) + a **queue worker** + a **batch API** for many analyses at once.
- **SSE streaming** of graph progress, with replay via `Last-Event-ID` and keep-alive.
- **Self-healing v0** — OOM (memory doubling up to 64 GB), missing index, and version-mismatch
  strategies, one agent retry, then a manual-review HITL gate.
- **Provenance** — reproducibility and QC verdict categories, RO-Crate 1.1 ETL, and a Markdown
  report per run.
- **Cost tracking** — per-provider token counts and compute time (no USD estimate), exposed via
  `GET /sessions/{id}/cost`.
- **Browser web UI** — React SPA served by `loom serve` at `/` (transcript, live graph, HITL cards,
  report, cost, batches, pipelines, history, HITL inbox, data picker); same API, same auth.
- **Explicit pilot trust modes** — reproduce (authoritative) vs explore (non-authoritative), with a
  human confirmation of the selector's pipeline in explore mode.
- **Pilot operations** — expiring read-only share links, portable export zip, retention dry-run with
  shared/legal-hold protection, attributed audit trail, mounted-root data picker, historical runtime
  estimates, and a one-click synthetic demo.
- **On-demand assistant** — structured experiment design (hypothesis, groups, contrasts, controls,
  sample-size assumptions, confounders) and biological interpretation of completed results, available
  as buttons and as an explicit question in the UI; both are stored, attributed and exported.
- **QC-first path** — `qc-fastq` in the registry (no reference required), `qc_pass/qc_warn/qc_fail/
  qc_unverifiable` quality verdicts, and an optional pre-flight QC gate (`LOOM_PREFLIGHT_QC`) before
  the main pipeline.
- **Process-level code sandbox** — isolated Python worker with resource limits, a private workspace,
  an audit hook denying network/process creation/out-of-root file access; shell/R disabled by default
  and fail-closed without a working platform sandbox.
- **Gradio web UI** — legacy, opt-in `legacy` compose profile (`loom ui`); not part of the pilot UI.
- **Typer CLI** (`loom run / validate / pipelines / references / serve / worker / ui`).
- **HTTP API** with optional bearer auth, JSON logging, request ids and a Prometheus `/metrics`.
- **Selector accuracy benchmark + CI guards**, and a **Docker/compose** bring-up with a headless JVM +
  Nextflow **baked into the image**.

---

## Repository structure

```text
loom/                       # core package
  app/                      # graph wiring, checkpointer, reference/runner adapters
  cli/                      # typer CLI entry point (loom/cli/main.py)
  core/                     # LangGraph agent graph, execution, context, observations, self-critic
    prompts/                # system prompt + templates
  healing/                  # self-healing strategies + orchestration
  llm/                      # LLM factory (provider detection) + cost accounting
  mcp/                      # MCP client — isolated module, NOT wired into the graph (v2.0)
  provenance/               # verdicts, RO-Crate ETL, Markdown report, artifact store
  queue/                    # durable queue worker + batch orchestration
  registry/                 # pipeline/analysis loaders, index, analysis-type enum, references
  runner/                   # shell-free Nextflow runner, params validation, trace streaming
  selector/                 # LLM pipeline selector + keyword fallback
  server/                   # FastAPI app, sqlite store, events, metrics, runner service
pipelines/                  # real pipeline registry entries (pipeline.yaml + per-pipeline README)
examples/synthetic-rnaseq/ # deterministic reads, expected DE results, pinned reference and its own
                           # isolated registry/synthetic-rnaseq (never shown in the production registry)
references/                 # reference registry (registry.yaml)
web/                        # Gradio demo (legacy UI; HTTP client shell, no core imports)
  design/                   # design tokens + static preview of the SPA's visual system
webapp/                     # browser SPA (React + Vite + TypeScript; HTTP client, no core imports)
benchmarks/                 # synthetic example + eval_selector accuracy benchmark
ci/                         # CI guards (check_mcp_isolation, check_forbidden_deps) + regression.yml
tests/                      # pytest suite
plans/                      # design & planning documents
Dockerfile                  # API/worker/UI image (headless JVM + Nextflow 24.10.0)
docker-compose.yml          # api + worker + ui services
pyproject.toml              # packaging, dependencies, extras, console script
```

---

## Prerequisites

| Requirement | Needed for | Notes |
|---|---|---|
| **Python >= 3.11** + `pip` (or `uv`) | every path | the Docker image uses Python 3.12, which CI also tests (plus 3.11) |
| **Docker + Docker Compose** | the container path | Compose v2 (`docker compose ...`) |
| **JVM + Nextflow** | native **non-Docker** real runs | only if you run outside the container; the image already includes a headless JVM + Nextflow 24.10.0 |
| **An LLM provider key** | planning/selection/interpretation | Anthropic, OpenAI, Azure OpenAI, Gemini, Groq, Bedrock, a local Ollama, or any OpenAI-compatible endpoint |

Supported providers and where their credentials come from:

| Provider | Credential env var(s) | Extra |
|---|---|---|
| Anthropic | `ANTHROPIC_API_KEY` | `loom[llm-anthropic]` |
| OpenAI | `OPENAI_API_KEY` | `loom[llm-openai]` |
| Azure OpenAI | `AZURE_OPENAI_API_KEY` + `AZURE_OPENAI_ENDPOINT` | `loom[llm-openai]` |
| Gemini | `GEMINI_API_KEY` | `loom[llm-openai]` |
| Groq | `GROQ_API_KEY` | `loom[llm-openai]` |
| Bedrock | `AWS_REGION` (+ AWS credentials) | `loom[llm-bedrock]` |
| Ollama | *(none — local)* | `loom[llm-ollama]` |
| Custom (OpenAI-compatible) | `LOOM_CUSTOM_API_KEY` + `LOOM_CUSTOM_BASE_URL` | `loom[llm-openai]` |

---

## Configuration

Configuration is read from environment variables (with `LoomConfig` defaults). The most important ones:

| Env var | Purpose | Default |
|---|---|---|
| `LOOM_LLM_MODEL` / `LOOM_LLM` | model name used for planning/selection/interpretation | `claude-sonnet-4-5` |
| `LOOM_SOURCE` | force the provider (`OpenAI`, `AzureOpenAI`, `Anthropic`, `Ollama`, `Gemini`, `Bedrock`, `Groq`, `Custom`) | auto-detected from the model name |
| `LOOM_CUSTOM_BASE_URL` | base URL for the `Custom` OpenAI-compatible provider | *(none — required for `Custom`)* |
| `LOOM_CUSTOM_API_KEY` | API key for the `Custom` provider | *(none)* |
| `OPENAI_API_KEY` / `ANTHROPIC_API_KEY` / `GEMINI_API_KEY` / `GROQ_API_KEY` / `AZURE_OPENAI_API_KEY` | provider credentials (see the table above) | *(none)* |
| `LOOM_DB_PATH` | SQLite database (queue, sessions, events, verdicts, artifacts, costs) | `./loom.db` |
| `LOOM_ARTIFACT_ROOT` | root for run artifacts (`report.md`, RO-Crate metadata) | `./runs` |
| `LOOM_API_TOKEN` | bearer token protecting the HTTP API. **Required** for any non-loopback bind (`loom serve --host 0.0.0.0` refuses to start without it); unset is only allowed on loopback | *(none)* |
| `LOOM_ALLOW_INSECURE_BIND` | opt out of the fail-closed bind check (`1/true/yes/on`) — token optional even off-loopback; a warning is logged | `false` |
| `LOOM_REGISTRY_PATH` | pipeline registry directory | `./pipelines` |
| `LOOM_REFERENCES_PATH` | reference registry file or directory | `./references` |
| `LOOM_AGENT_FALLBACK` | enable the agent-only answer path (`1/true/yes/on`) | `true` |
| `LOOM_TEMPERATURE` / `LOOM_TIMEOUT_SECONDS` | LLM temperature / code-execution timeout | `0.7` / `600` |
| `LOOM_RUN_TIMEOUT_SECONDS` | Optional wall-clock cap on one Nextflow run (unset = no limit) | — |
| `LOOM_ACTOR` | audit/session attribution (pilot single-user; not authentication) | OS user or `pilot` |
| `LOOM_DATA_ROOTS` | comma-separated directories the browser may browse (compose: `/data`) | *(empty — picker disabled)* |
| `LOOM_RETENTION_DAYS` | retention window for terminal runs | `30` |
| `LOOM_SHARE_TTL_DAYS` | default read-only share link lifetime | `7` |
| `LOOM_HITL_REMINDER_HOURS` / `LOOM_HITL_TIMEOUT_HOURS` | inbox escalation thresholds | `2` / `24` |
| `LOOM_HITL_AUTO_CANCEL_HOURS` | optional worker sweep cancelling overdue waits | *(off)* |
| `LOOM_EXPLORE_REQUIRE_APPROVAL` | explore mode always confirms the selector's pipeline | `true` |
| `LOOM_DEMO_PATH` | synthetic demo fixture | `./examples/synthetic-rnaseq` |
| `LOOM_SANDBOX` | run agent Python in an isolated worker (`0` is an unsafe local escape hatch) | `true` |
| `LOOM_SANDBOX_ALLOW_SHELL` | permit bash/R behind the platform sandbox (fail-closed if unavailable) | `false` |
| `LOOM_SANDBOX_MEMORY_MB` | address-space limit for the code worker | `4096` |
| `LOOM_PREFLIGHT_QC` | run `qc-fastq` before the main pipeline and gate non-passing data | `false` |

Other recognized variables (see [`loom/core/config.py`](loom/core/config.py) for the full list):
`LOOM_PATH`, `LOOM_DATA_PATH`.

> **First run:** `make init` creates the **project-root `.env`** (gitignored, not committed) with a
> random `LOOM_API_TOKEN`, and creates `./data`. Edit the LLM model/key, then `make up`. The compose
> `environment:` blocks (container paths such as `LOOM_ARTIFACT_ROOT=/data/runs`,
> `LOOM_DB_PATH=/data/loom.db`, `LOOM_DATA_ROOTS=/data`) take precedence over `.env`.

**Never commit real keys.** Create `.env` with placeholders and fill in your own values locally:

```dotenv
# .env — example (values shown are placeholders; use your own)
LOOM_LLM_MODEL=<your-model-name>
LOOM_SOURCE=Custom
LOOM_CUSTOM_BASE_URL=https://<your-openai-compatible-endpoint>
LOOM_CUSTOM_API_KEY=<your-key>

# Required by compose (the API binds 0.0.0.0 and executes generated code):
LOOM_API_TOKEN=<a-long-random-string>
# Pilot attribution and mounted data (compose already sets /data):
LOOM_ACTOR=pilot
LOOM_DATA_ROOTS=./data

# Alternatives:
# ANTHROPIC_API_KEY=<your-key>      # then set LOOM_LLM_MODEL=claude-sonnet-4-5
# OPENAI_API_KEY=<your-key>         # then set LOOM_LLM_MODEL=gpt-4o
```

---

## Quick start — pilot (Docker)

The image already ships a headless JVM and Nextflow 24.10.0, so there is no host-side
bioinformatics toolchain to install. The pilot has **one user and no RBAC**: the token is
authentication of that trusted operator, not an admin role.

```bash
git clone <your-repo-url> loom
cd loom
make init      # writes .env with a random LOOM_API_TOKEN, creates ./data
# edit .env: set LOOM_LLM_MODEL and the provider key (see Configuration)
make up        # builds and starts api + worker; the legacy Gradio UI is NOT started
make open      # prints http://localhost:8000/#token=<token>
```

The first ten minutes should look like this:

1. open the printed `#token=…` link once — it is exchanged for an HttpOnly cookie and
   disappears from the address bar;
2. on the Welcome screen press **Загрузить синтетический демо-запуск** — it creates a
   `reproduce` run from `examples/synthetic-rnaseq` (known reads, expected DE genes);
3. watch the transcript and the report: the demo ends with a verdict and an RO-Crate;
4. press **Экспорт** for a portable zip, or **Поделиться** for an expiring read-only link.

Verify the stack:

```bash
curl -s http://localhost:8000/health   # liveness
curl -s http://localhost:8000/ready    # Nextflow + LLM key + sqlite
make demo                              # create the same synthetic run from the CLI
```

> The legacy Gradio UI is opt-in: `docker compose --profile legacy up -d` (port 7860).
> It is not part of the pilot surface and is hidden from the quick start on purpose.

### Curated registry: core, optional, drafts

The selector is deliberately small. Every `pipeline.yaml` carries two lifecycle fields:

| Field | Values | Meaning |
|---|---|---|
| `tier` | `core`, `optional` | `core` is eligible for the selector; `optional` is explicit-run only |
| `status` | `approved`, `draft` | drafts are neither selectable nor runnable |

Only `tier: core` **and** `status: approved` pipelines enter the selector prompt. Adding all ~157
nf-core pipelines would degrade selection accuracy and promise resources Loom does not have; the
core is intentionally five pipelines and is guarded by a test.

**Core is the selector-visible curated set; "production-ready Core" is the bar, not a claim about
every current entry.** A production-ready entry needs an owner, a pinned reference where applicable,
calibrated thresholds where the analysis type has metrics, verified expected outputs and a
known-good run. The current five are the initial coverage set: reference-dependent entries remain
blocked until their references are pinned, and `fetchngs`/`sarek` are execution-only entries still
pending a known-good run. Optional is the normal home for specialized pipelines: same execution
path, but explicit-only. The `≤ 7` test is a review trigger, not a selector cliff. To add an eighth
entry, first audit the existing set; if it still meets the bar, raise the limit deliberately in the
same change with the owner and justification. Do not rotate pipelines silently: old runs must stay
reproducible.

Requesting a non-core pipeline never makes it selectable automatically:

1. In **Пайплайны → Запросить пайплайн** (or `POST /pipelines/requests`) enter
   `nf-core/chipseq`. Loom checks the curated discovery index, requires a pinned semver tag or
   commit SHA and writes `pipelines/chipseq/pipeline.yaml` with `tier: optional`,
   `status: draft`. If the same upstream pipeline already exists for another organism, pass a
   disjoint `organism_scope` to create a distinct explicit-run variant; overlapping or
   unspecified scopes are refused with an explanation.
2. A draft starts with an empty parameter schema (`passthrough_params: true`) and no calibrated
   thresholds. Until an expert fills `parameters`, `thresholds` and `expected_outputs`, it runs
   with Nextflow defaults and produces execution provenance, **not a reproducibility verdict**.
   The UI shows both capabilities explicitly. Data-retrieval pipelines such as `nf-core/fetchngs`
   are execution-only by design: they have no reproducibility metric.
3. A domain expert fills the schema and clicks **Утвердить**
   (`POST /pipelines/chipseq/approve`). The draft is re-validated first.
4. The approved pipeline is runnable from an explicit `analysis.yaml` (`pipeline: chipseq`), but
   the selector still does not see it.
5. **Добавить в Core** (`POST /pipelines/chipseq/promote`) is the separate decision that makes it
   selector-visible.

`GET /pipelines/catalog?q=...` is discovery only: it lists known nf-core pipelines, their known
release and whether one is installed, and never chooses a pipeline for the user. Container images
are inherited from the pinned nf-core project; the request warns that their digests still need
domain verification during approval. Compose keeps the writable registry on the shared
`loom-pipelines` volume so a draft/approval survives restarts and the separate worker sees it.

### Two modes, two contracts

The mode is chosen explicitly in the composer and fixed at session creation:

| Mode | Input | Guarantees |
|---|---|---|
| **Reproduce** | `analysis.yaml` with an explicit pipeline | authoritative verdict, RO-Crate, audit; the selector does not choose the pipeline |
| **Explore** | natural-language task (or a manifest) | no reproducibility verdict; the selector's pipeline is confirmed by a human before compute |

The report starts with a trust banner, the header shows the mode, and the verdict event carries
`authoritative: true|false`. A run created before modes existed is treated as `explore`.

### Data: big files by CLI, selection only inside mounted roots

FASTQ/BAM/reference data do **not** go through the browser. Put them on the mounted volume
(`loom-data` → `/data` in compose) with `rsync`/`scp`/`docker cp`; the UI lists only configured
roots and never accepts a free-form host path:

```bash
rsync -av ./fastq/ lab-server:/srv/loom/data/study-42/fastq/
# compose sets LOOM_DATA_ROOTS=/data; a native run can set LOOM_DATA_ROOTS=./data
```

The **Данные** button in the composer opens the mounted-root picker; the selected path is
validated for containment on the server (symlinks and `..` cannot escape). With
`LOOM_DATA_ROOTS` set, absolute paths in `analysis.yaml.inputs` are checked against the same
roots. Browser input is limited to small text: the task and `analysis.yaml`.

### HITL inbox

A paused run cannot be forgotten: the rail shows a badge, **Ждут меня** lists every
`waiting_hitl` run oldest-first with its age and escalation state. Defaults: reminder after
2 h, overdue after 24 h; `LOOM_HITL_AUTO_CANCEL_HOURS` (off by default) optionally cancels
overdue runs in the worker. Every approve/reject/cancel is attributed in the audit trail.

### Share, export, retention

- **Share** creates a read-only page for one report with an unguessable token and an expiry
  (1/7/30 days). Only the token hash is stored; the page grants no API access and is `noindex`.
- **Export** builds a zip with `report.md`, `verdict.json`, `session.json`, `analysis.yaml`,
  `audit.json`, RO-Crate, trace and a SHA-256 `manifest.json` — portable evidence, not a link.
- **Retention** always starts with a dry-run manifest: candidates, sizes and protected reasons.
  Runs with an active share link or `legal_hold` are never deleted. Apply only with
  `confirm=true` (`Settings → Хранение` or `POST /retention/sweep`). The sweep covers session
  artifacts and database rows; Nextflow work directories under `LOOM_NEXTFLOW_WORK_DIR` remain the
  operator's responsibility (`nextflow clean` or the cluster's cleanup policy).

### Pilot, not admin

`GET /auth/me` and `GET /pilot` report `mode: pilot_single_user` and the audit actor
(`LOOM_ACTOR`). There are no roles yet by design; the audit table already records who did what,
so RBAC can be added without rewriting the history.

### Assistant: design and interpretation

Two bounded LLM actions are available on demand:

- **Design experiment** (Welcome button, report action, or a question in the assistant dialog):
  returns a structured draft — hypothesis, groups/replicates, contrasts, controls, sample-size
  assumptions, sequencing depth, randomization, confounders, risks. It never runs a pipeline.
- **Biological interpretation** (report action after results exist): separates observations from
  hypotheses, cites metric evidence, and refuses to invent pathway enrichment that was not measured.

Both are stored in `assistant_outputs`, written as session artifacts when a session is involved,
attributed in the audit trail, and included in the export package. The UI labels them as drafts.

### Sandbox for agent-generated code

The generate/execute loop no longer runs code in the API process:

- Python executes in a separate interpreter with a private workspace, resource limits and a
  persistent namespace; a timeout kills the whole process group.
- An audit hook denies network access, process creation, ctypes/dlopen, and file access outside the
  mounted data roots/artifacts or the workspace. `.env`-like files are always read-denied.
- Bash/R are **disabled by default**. If explicitly enabled, they run under macOS `sandbox-exec` or
  Linux `bwrap`; without a working wrapper they fail closed. The real analysis work belongs in
  Nextflow pipelines, not in shell escape hatches.
- This is a process sandbox, not a hypervisor/container-per-run boundary; the worker still shares the
  kernel. It is the pilot safety contract until a container executor exists.

### QC first: `qc-fastq`

`pipelines/qc-fastq/` is a self-contained local Nextflow pipeline with no reference requirement. It
computes Q30 fraction, mean Phred quality, duplication and adapter contamination over a bounded read
sample, and writes `results/qc_summary.json` plus an HTML report.

- Verdicts: `qc_pass`, `qc_warn`, `qc_fail`, `qc_unverifiable` (category `quality`; never mixed
  with reproducibility verdicts).
- `LOOM_PREFLIGHT_QC=true` runs QC before the main pipeline and pauses with a `qc_gate` HITL if the
  data do not pass; an operator can still force the run. Off by default.
- Thresholds live in `pipeline.yaml` (platform-specific; an Illumina Q30 bar is not a Nanopore bar).

### About `/ready` returning 503

`GET /ready` fails (503) when any readiness dependency is missing. In the Docker image the JVM and
Nextflow are baked in, so a 503 in-container usually means:

- **no LLM key** — the provider credential for the selected model is absent from `.env`; or
- **sqlite not writable** — the `/data` volume is not mounted/writable.

When running **natively outside Docker**, a 503 also appears if **Nextflow/JVM is not on `PATH`**
(or not configured) — see [`loom/runner/nextflow.py`](loom/runner/nextflow.py).

> **Note:** the [`Dockerfile`](Dockerfile) is built (not pushed) by the `docker` job of
> [`.github/workflows/regression.yml`](.github/workflows/regression.yml); the build is reproducible
> because it installs strictly from the committed `uv.lock` (`uv sync --frozen`).

---

## Quick start — local (no Docker)

```bash
# 1. Virtual environment
python -m venv .venv
source .venv/bin/activate

# 2. Editable install (add extras as needed)
pip install -e ".[dev,llm-anthropic]"     # dev + Anthropic provider
# add "web" for the Gradio UI:            pip install -e ".[dev,llm-anthropic,web]"
# add "provenance" for RO-Crate validation: pip install -e ".[dev,llm-anthropic,provenance]"

# 3. Run the test suite (offline; no API keys needed)
pytest
# or: .venv/bin/python -m pytest tests/ -q
```

Then use the CLI, server or UI:

```bash
loom --version                 # loom 0.1.0
loom pipelines                 # list registry entries
loom references                # reference pin status (exit 1 while unpinned)
loom serve                     # FastAPI on 127.0.0.1:8000 + queue worker thread
loom ui                        # Gradio UI on 127.0.0.1:7860 (needs loom[web])
```

> `uv.lock` **is** committed: `uv sync --frozen --extra dev --extra web` reproduces the exact CI
> environment, and `uv lock --check` fails when `pyproject.toml` and the lock drift apart. Plain
> `pip install -e ...` works too if you prefer it.

---

## Using Loom (MVP)

### End-to-end workflow

```text
START
  → select_pipeline            # explicit pipeline forwarded, or LLM classifies the task
      → [approve_pipeline_choice?]   # HITL, only on a low-confidence selector fallback
  → plan                       # LLM produces a JSON plan (Markdown rendered outside the LLM)
      → [approve_plan?]              # HITL gate
  → prepare_params             # validate against pipeline parameters
      → [approve_params?]            # HITL gate
  → prepare_run                # build the Nextflow invocation
  → run_pipeline               # shell-free runner
      → [manual_review]              # HITL after self-healing is exhausted
  → generate ⇄ execute         # agent produces + runs code in the sandboxed worker
  → interpret                  # metrics vs thresholds → verdicts
      → [approve_conclusion?]        # HITL gate
  → END
```

_When `analysis.yaml` has no `ground_truth`, no verdict is computed (and the report omits it)._

Self-healing runs **up to two interventions** (memory doubling for OOM up to 64 GB, missing-index,
version-mismatch), then **one agent retry**, then the **manual-review** HITL gate.

### CLI

| Command | Description |
|---|---|
| `loom --version` | print the version |
| `loom validate <path>` | validate a `pipeline.yaml` or `analysis.yaml` (`schema_version: 1`) |
| `loom pipelines` | list the registry (name, tier, status, version, analysis_type, description) |
| `loom references [--registry PATH]` | list reference entries, flag unpinned `sha256` |
| `loom run <analysis.yaml> [--db PATH] [--task TEXT]` | run an analysis via the server's execution path |
| `loom serve [--host] [--port] [--registry-path PATH] [--no-worker]` | FastAPI + queue worker |
| `loom worker [--interval-s 1.0]` | queue worker loop without the HTTP API |
| `loom ui [--api-url URL] [--host] [--port] [--share]` | legacy Gradio demo (needs `loom[web]`) |

Examples:

```bash
loom validate benchmarks/synthetic/example_analysis.yaml
loom pipelines
loom references

# Explicit-pipeline path (analysis.yaml has `pipeline: rnaseq-de-rice`)
loom run benchmarks/synthetic/example_analysis.yaml

# Selector path (analysis.yaml has `pipeline: null`; supply the task on the CLI)
loom run my_selector_run.yaml --task "Run differential expression on my rice RNA-seq counts"
```

`loom run` streams `[step]` lines, resolves HITL gates interactively (approve / reject-with-comment),
and prints the Markdown report at the end. It exits **0** on success and **1** on validation or
pipeline failure.

### `analysis.yaml` examples

The schema is defined by `AnalysisSpec` in [`loom/registry/loader.py`](loom/registry/loader.py).
Required top-level keys are `schema_version`, `session`, and `inputs`; `pipeline`, `reference`,
`parameters`, `ground_truth`, `hitl` and `follow_up` are optional (unknown keys are rejected). The
selector path is driven by `pipeline: null` **plus** a task string supplied via `--task` (CLI) or
`task_text` (API) — the task is **not** a YAML field.

Explicit pipeline:

```yaml
# analysis-explicit.yaml
schema_version: 1
pipeline: rnaseq-de-rice          # explicit → forwarded to the pipeline
session: sess_rice_001            # human-readable label (a unique id is derived per run)
inputs:
  fastq_dir: /data/lab/rice_stress/raw/
  samplesheet: /data/lab/rice_stress/samples.csv
reference:                        # required because rnaseq-de-rice sets reference_required: true
  organism: Oryza_sativa
  assembly: IRGSP-1.0
  source: Ensembl Plants
  source_release: "release 59"
parameters:
  contrast: stress_vs_control
  min_quality: 20
  paired_end: true
hitl:
  approve_plan: true
  approve_params: true
  approve_conclusion: false
follow_up: null                   # pipeline chaining is v1.0; must be null in the MVP
```

Selector path:

```yaml
# analysis-selector.yaml
schema_version: 1
pipeline: null                    # → the LLM selector chooses the pipeline
session: sess_selector_001
inputs:
  fastq_dir: /data/lab/rice_stress/raw/
parameters: {}
follow_up: null
```

```bash
loom run analysis-selector.yaml --task "Differential expression for rice stress RNA-seq"
```

### HTTP API

Auth header when `LOOM_API_TOKEN` is set:

```bash
-H "Authorization: Bearer <token>"
```

Walkthrough (open dev mode — no token set):

```bash
BASE=http://localhost:8000

# 1. Create a session
SID=$(curl -s -X POST $BASE/sessions -H 'Content-Type: application/json' -d '{}' \
      | python -c 'import sys,json; print(json.load(sys.stdin)["session_id"])')

# 2. Submit a selector task (or pass an analysis_yaml payload instead)
curl -s -X POST $BASE/sessions/$SID/task \
  -H 'Content-Type: application/json' \
  -d '{"task_text":"Differential expression for rice stress RNA-seq"}'

# 3. Stream events (SSE; reconnect with Last-Event-ID to replay)
curl -N $BASE/sessions/$SID/events

# 4. Inspect the current HITL point (null if none)
curl -s $BASE/sessions/$SID/pending

# 5a. Approve it
curl -s -X POST $BASE/sessions/$SID/approve \
  -H 'Content-Type: application/json' \
  -d '{"type":"approve_plan","content":null}'

# 5b. …or reject it with a comment (the flow returns to the previous stage)
curl -s -X POST $BASE/sessions/$SID/reject \
  -H 'Content-Type: application/json' \
  -d '{"type":"approve_plan","comment":"try paired_end=false"}'

# 6. Fetch the report and cost summary
curl -s $BASE/sessions/$SID/report     # Markdown (404 until generated)
curl -s $BASE/sessions/$SID/cost
```

Endpoints:

| Method | Path | Description |
|---|---|---|
| GET | `/health` | liveness, always 200 (open) |
| GET | `/ready` | readiness: Nextflow version + LLM key + sqlite writable; 503 on failure (open) |
| GET | `/metrics` | Prometheus text exposition |
| GET | `/pipelines` | full registry listing, including optional/drafts (entries + errors) |
| GET | `/pipelines/catalog` | curated nf-core discovery (`q`), installed flag; no auto-selection |
| POST | `/pipelines/requests` | request an nf-core pipeline → optional draft (201) |
| POST | `/pipelines/{name}/approve` | approve a reviewed draft (stays optional) |
| POST | `/pipelines/{name}/promote` | promote an approved optional pipeline to the core |
| POST | `/sessions` | create a session → `{session_id}` (201) |
| POST | `/sessions/{id}/task` | submit `task_text` or `analysis_yaml`; enqueues the session |
| GET | `/sessions/{id}/events` | SSE stream (replay + live + keep-alive) |
| GET | `/sessions/{id}/pending` | current HITL point, or `null` |
| POST | `/sessions/{id}/approve` | approve the pending HITL gate (`type`, `content`) |
| POST | `/sessions/{id}/reject` | reject with a comment (`type`, `comment`) |
| GET | `/sessions/{id}/report` | Markdown provenance report (404 if not generated) |
| GET | `/sessions/{id}/cost` | cost aggregate (tokens/provider, `compute_seconds`) |
| GET | `/sessions` | session browser page: `status`, `q`, `limit`, `offset` → items + `total` |
| GET | `/sessions/{id}` | session header in one call: pending, verdict, cost, artifacts, `last_seq` |
| GET | `/sessions/{id}/state` | cheap status + `last_seq` poll (resume cursor) |
| GET | `/sessions/{id}/journal` | bounded event replay (`after`, `limit`) — the SPA's replay path |
| GET | `/sessions/{id}/verdict` | structured verdict (404 until computed) |
| GET | `/sessions/{id}/artifacts` | artifact references with size and on-disk presence |
| GET | `/sessions/{id}/artifacts/{key}` | download one artifact (`runs/{id}/…` only) |
| GET | `/batches` | recent batches with per-status counts |
| GET | `/auth/me` | browser auth state (`authenticated`, `open_mode`) |
| POST | `/auth/session` | exchange the API token for an HttpOnly cookie (`loom_session`) |
| POST | `/auth/logout` | drop the cookie |
| POST | `/batch` | create a batch from a list of `analysis.yaml` payloads (201) |
| GET | `/batch/{id}` | batch status counts |
| GET | `/batch/{id}/items` | batch elements (`session_id` + status) |
| POST | `/batch/{id}/cancel` | cancel unfinished batch elements |

The SSE stream sends `retry: 3000`, `Cache-Control: no-store` and `X-Accel-Buffering: no`,
accepts an explicit `?after=<seq>` cursor in addition to `Last-Event-ID`, and ends after the
session reaches a terminal status.

Error policy: `404` unknown id, `422` invalid body, `409` HITL mismatch / nothing pending,
`403` cross-site request on the cookie auth path.
SSE event kinds: `stage`, `agent_step`, `pipeline_progress`, `intervention`, `hitl_pending`,
`verdict`, `error`, `done`.

### Web UI

`loom serve` hosts the browser SPA at **`http://localhost:8000/`** (same origin as the API). The client
is a React + Vite + TypeScript app in [`webapp/`](webapp/README.md) that talks to the HTTP API only; the
visual system (tokens, hairlines, elevation, composer) is documented in
[`web/design/tokens.css`](web/design/tokens.css) and previewed in [`web/design/preview.html`](web/design/preview.html).

Auth: with `LOOM_API_TOKEN` set, open `/#token=<token>` once — the SPA reads the token from the URL
fragment (which never reaches the server or its logs), clears it from the address bar, and exchanges it
via `POST /auth/session` for an HttpOnly, `SameSite=Strict` cookie (browsers cannot send an
`Authorization` header on SSE, so the cookie is what makes live streaming work). Without a token the UI opens directly
(`/auth/me` reports `open_mode: true`); use that only on a trusted network.

Building the SPA:

```bash
npm --prefix webapp ci
npm --prefix webapp run build      # tsc --noEmit + vite build → webapp/dist
# dev server with API proxy (:5173 → :8000):
npm --prefix webapp run dev
```

If `webapp/dist` is missing, `/` answers **503** with the build command — the JSON API keeps working. The
Docker image builds the SPA in a separate `node:22` stage and ships only the static files, so the runtime
image stays Python-only. `LOOM_WEBAPP_DIST` overrides the served directory.

Screens: **Сессии** (list + transcript with live SSE, HITL cards, process card, composer with explicit
reproduce/explore modes and the mounted-root data picker), **Ждут меня** (HITL inbox with badge and
escalation), **Граф** (live node statuses derived from the event journal), **Отчёт** (Markdown, verdict,
share link, export zip), **Токены** (token/compute spend), **Партии** (create/list batches, cancel, drill
down), **Пайплайны** (registry with loader errors and historical runtime ranges) and **История**. The
Welcome screen carries the one-click synthetic demo and the first-run checklist.

The Gradio UI (`loom ui`, port 7860) is kept as a **legacy** view of the same API for one release; it is
not part of the pilot surface and compose starts it only with `docker compose --profile legacy up -d`.
It needs `loom[web]`, reads `LOOM_API_TOKEN` and `LOOM_UI_USER`/`LOOM_UI_PASSWORD` (basic auth for a
non-loopback bind, see [HTTP API authentication](#http-api-authentication)), and never imports the core.

Legacy Gradio screens: an **activity bar** (Сессия · Batch · История · Пайплайны) switches a contextual
sidebar; the **Граф** tab renders a live node graph with [Plotly](https://plotly.com/python/) (nodes are
coloured by status; `run_pipeline` expands into Nextflow sub-processes), a bottom panel holds the event log
with filter chips, and the status bar shows session id, status, provider, tokens, compute time and the SSE
connection dot.

### Where results land

With the default `LOOM_ARTIFACT_ROOT=./runs`, each session writes to
`runs/runs/{session_id}/`:

- [`report.md`](runs/runs/sess-b/report.md) — verdict, metrics vs thresholds, interventions, cost, artifacts;
- `ro-crate-metadata.json` — RO-Crate 1.1 provenance (plus `interventions.jsonld`, `verdict.jsonld`).

Nextflow work directories live under `./loom_work/` (`trace.txt`, `params.yaml`, `nextflow.pid`,
`runner.log`). Artifacts are also registered in the sqlite `artifacts` table with kinds
`report | ro_crate | trace | outputs`. **MinIO / object storage is not implemented** — artifacts use
the local store only.

### MVP caveat — references must be pinned

Real pipeline runs are **blocked by reference pinning**: every entry in
[`references/registry.yaml`](references/registry.yaml) still has `sha256: PLACEHOLDER`, and
`check_reference` refuses to run any pipeline with `reference_required: true` until the hash is a real
64-hex value. Until references are pinned:

- use `loom references` to check pin status (exit 1 while anything is unpinned);
- prefer the **agent-only / selector demo path** (a `pipeline: null` task with no reference
  requirement) to exercise the platform end-to-end without a real Nextflow run.

---

## Reference registry

Reference genomes/annotations live in [`references/registry.yaml`](references/registry.yaml) and are
identified by **four keys** — `(organism, assembly, source, source_release)` — the same keys an
`analysis.yaml` uses in its `reference:` block. **Filling in the real `sha256` checksums is a
domain-expert data task:** until the expert pins a reference, its `sha256` is the literal
`PLACEHOLDER` stub (loading the registry emits an explicit `UserWarning`), and pipelines that
require a reference will not run.

To pin a reference:

1. Upload the reference file to the artifact store and compute its checksum: `sha256sum <file>`.
2. Fill the entry's `sha256` (64 hex characters) in `references/registry.yaml`; also complete
   `source_release`, `source_date` and `annotation_quality` if still stubbed.
3. Verify with `loom references` — it lists every entry, marks `PLACEHOLDER` ones as `UNPINNED`, and
   exits non-zero while any entry is unpinned, so CI can gate on it:

```bash
loom references                                   # exit 0 = all pinned, exit 1 = unpinned entries exist
loom references --registry path/to/registry.yaml
```

Current entries: `Oryza_sativa/IRGSP-1.0` (Ensembl Plants, release 59),
`Solanum_lycopersicum/SL4.0` (Ensembl Plants, release 59) and `SILVA/SSU` (16S taxonomy) — **all
unpinned**.

---

## Reproducing a published paper

A paper manifest (`paper.yaml`) describes one published analysis: citation, the
pinned pipeline, inputs, reference, and the article's own expected results. The
verdict is computed from those numbers — not from whether the pipeline merely ran.

```bash
loom reproduce papers/_template/paper.yaml --dry-run   # pre-flight, no compute
loom reproduce papers/<slug>/paper.yaml                # run + verdict + RO-Crate
```

Exit codes: `0` reproduced, `1` run failed or not reproduced, `2` manifest not
ready (a `FAIL` row names the fix).

Adding the pipeline a paper uses (the scaffold inherits a reviewed nf-core pin,
parameters, thresholds and outputs, so it validates immediately):

```bash
loom pipeline new nfcore-rnaseq-rice --analysis-type rnaseq_de --organism Oryza_sativa
loom doctor        # is this machine actually able to run it? (exit 1 = blocker)
```

What the platform checks before spending compute: pipeline exists and is pinned,
parameters valid, inputs exist (including samplesheet columns and FASTQ pairing),
reference pinned with a real `sha256`, expected-result files present **and
parseable**. Without expected results the pre-flight refuses a non-smoke run
(exit 2) — there would be nothing to judge. A smoke run against nf-core's tiny
test dataset proves the execution path on its own and skips the verdict:

```bash
LOOM_NEXTFLOW_PROFILE=test,docker loom reproduce papers/nfcore-rnaseq-smoke/paper.yaml
```

Outputs land in `papers/<slug>/runs/<session>/<timestamp>-<random>/`: `report.md`
(with effective thresholds and their source), `reproduction.json`,
`ro-crate-metadata.json`, and the Nextflow work dir. Every invocation gets its
own directory, so a retry can never be confused with the previous outcome. Full guide, expected-result
formats and troubleshooting: [docs/paper-reproducibility.md](docs/paper-reproducibility.md).

Docker deployment runs papers through an opt-in overlay that mounts the Docker
socket and keeps host/container paths identical:

```bash
docker compose -f docker-compose.yml -f docker-compose.reproduce.yml up -d worker
```

## HTTP API authentication

`loom serve` starts the FastAPI server. Set `LOOM_API_TOKEN=<token>` to require
`Authorization: Bearer <token>` on **every endpoint except `GET /health` and `GET /ready`** (missing or
wrong token → `401`).

Binds are **fail-closed**: `loom serve` refuses to start when the host is not loopback (anything other
than `127.0.0.1`/`::1`/`localhost`) and no token is configured, because an unauthenticated API exposes
`exec()` and Nextflow launches. The check is in
[`loom/server/api.py`](loom/server/api.py) (`require_secure_bind`); `docker-compose.yml` passes
`LOOM_API_TOKEN` through with a `:?` guard so `docker compose up` fails fast without it. For a
throwaway local experiment the check can be disabled with `LOOM_ALLOW_INSECURE_BIND=1` (a warning is
logged).

The Gradio demo authenticates too: [`web/api_client.py`](web/api_client.py) sends the same
`LOOM_API_TOKEN` as a bearer header, so the UI works against a protected API without extra flags. The
UI itself does **not** have an auth layer, so `loom ui` is fail-closed as well: a non-loopback bind
(`loom ui --host 0.0.0.0`, what compose runs) is refused unless both `LOOM_UI_USER` and
`LOOM_UI_PASSWORD` are set — they become Gradio HTTP basic auth — or `LOOM_ALLOW_INSECURE_BIND=1`
opts out with a warning. `docker-compose.yml` requires all three variables (`:?` guards), so a
documented deploy is authenticated end to end.

```bash
export LOOM_API_TOKEN=<token>
loom serve
curl -s -H "Authorization: Bearer <token>" http://127.0.0.1:8000/pipelines
```

---

## Observability

- **Request ids** — every HTTP request gets an `X-Request-ID` (an incoming header is echoed, otherwise
  a fresh uuid4 hex is generated). The id is returned in the response header and attached to every log
  record emitted while the request is in flight.
- **JSON logging** — `loom serve` and `loom worker` emit one JSON object per line (`timestamp`,
  `level`, `logger`, `message`, `request_id`, plus `exc_info` on errors) — ready for `jq` or a log
  shipper.
- **Metrics** — `GET /metrics` (bearer-protected like the other endpoints) exposes the Prometheus text
  format, computed at scrape time from the durable store (no `prometheus_client` dependency):
  - `loom_sessions_total{status="pending|running|waiting_hitl|done|failed|cancelled"}` — sessions per
    lifecycle status;
  - `loom_run_duration_seconds_sum` / `loom_run_duration_seconds_count` — wall-clock run durations
    (summary, from `costs.compute_seconds`);
  - `loom_session_errors_total` — session error events (LLM and graph failures surface as
    `kind='error'` events).
- **Container runtime** — the Docker image installs a **headless JVM and Nextflow 24.10.0** (pinned by
  version and sha256), so `/ready` can report a Nextflow version inside the container without any
  host-side install.

---

## Testing & CI

```bash
uv sync --frozen --extra dev --extra web --extra llm-openai --extra llm-anthropic --extra provenance
uv run ruff check loom web tests ci benchmarks examples
uv run ruff format --check loom web tests ci benchmarks examples
uv run mypy loom
uv run pytest                          # coverage is on by default via pyproject
```

Everything is configured in [`pyproject.toml`](pyproject.toml) (`[tool.pytest.ini_options]`,
`[tool.ruff]`, `[tool.mypy]`, `[tool.coverage.*]`): pytest defaults + `pytest-asyncio` (`asyncio_mode =
auto`), a per-test timeout, and branch coverage with an 85% gate. Tests that need optional
dependencies skip themselves via `importorskip`, and [`tests/conftest.py`](tests/conftest.py) injects a
scripted `FakeLLM` and strips ambient environment variables so runs are hermetic and offline.

CI is [`.github/workflows/regression.yml`](.github/workflows/regression.yml) (GitHub Actions,
`ubuntu-latest`, `uv`/`npm`-based). It runs these jobs:

1. `quality` (matrix: Python 3.11 **and** 3.12) — `uv lock --check`, `uv sync --frozen`, `ruff check`,
   `ruff format --check`, `mypy loom`, `pytest --cov=loom --cov-fail-under=85`.
2. `webapp` — token sync, biome format, `tsc --noEmit`, `vitest`, the WCAG-AA token contrast check
   and the production build.
3. `webapp-visual` — Playwright smoke run with the axe WCAG A/AA assertions (`--ignore-snapshots`:
   image baselines are per-platform).
4. `guards` — [`ci/check_forbidden_deps.py`](ci/check_forbidden_deps.py) (forbidden packages in
   `pyproject.toml` **and** forbidden imports in `loom/`, `tests/`, `ci/`) and
   [`ci/check_mcp_isolation.py`](ci/check_mcp_isolation.py) (no `loom.mcp` imports from `loom/core`,
   `loom/server`, `loom/app`).
5. `eval-selector` — offline selector accuracy gate (`--threshold 0.8`).
6. `docker` — builds the image from the frozen lock, smoke-tests `loom --version`, and runs the
   synthetic pipeline through real Nextflow inside the image (no Docker socket needed; local executor).

**Real pipeline smoke:** [`examples/synthetic-rnaseq/README.md`](examples/synthetic-rnaseq/README.md)
contains the deterministic fixture (12 genes, six samples, ~10k reads) and its generator. Run it
locally after Docker is up:

```bash
docker run --rm -v "$PWD:/workspace" -w /workspace \
  -e PYTHONPATH=/workspace \
  -e LOOM_REGISTRY_PATH=/workspace/examples/synthetic-rnaseq/registry \
  -e LOOM_REFERENCES_PATH=/workspace/examples/synthetic-rnaseq/references.yaml \
  --entrypoint bash loom:ci -lc \
  'PYTHONPATH=/workspace /app/.venv/bin/loom reproduce examples/synthetic-rnaseq/paper.yaml --profile local'
```

Real nf-core runs and their laptop resource envelope are documented in
[`docs/nf-core-runbook.md`](docs/nf-core-runbook.md) (official test profile plus a
2-sample local GSE110004 subset).

**Selector benchmark:** [`benchmarks/eval_selector/run_eval.py`](benchmarks/eval_selector/run_eval.py)
scores 24 cases (12 RNA-seq DE, 12 16S soil) against the offline keyword fallback with an accuracy gate
of `0.8`.

---

## MVP status & known limitations

### Implemented in the MVP

- LangGraph agent core with HITL gates and a reject-and-retry flow.
- LLM pipeline selector with escalation, keyword fallback and an agent-only path.
- Registry with **two** pipeline types (`rnaseq-de-rice`, `ampliseq-16s-soil`).
- Shell-free Nextflow runner + parameter validation.
- Durable SQLite store + queue worker + batch API.
- SSE streaming; self-healing v0.
- Provenance: verdicts, RO-Crate 1.1, Markdown report.
- Cost tracking + `GET /sessions/{id}/cost`.
- React SPA (modes, data picker, HITL inbox, share/export, retention panel), legacy Gradio under a
  compose profile, CLI, HTTP API (bearer auth, fail-closed non-loopback bind, JSON logging, request ids,
  Prometheus `/metrics`).
- Pilot operations: reproduce/explore contracts, expiring read-only links, portable export zip, retention
  dry-run with shared/legal-hold protection, audit attribution, one-click synthetic demo.
- Selector eval + CI guards + Docker/compose with a JVM **and** Nextflow baked into the image.

### Not yet implemented (and honest limitations)

- **References are unpinned** — all `sha256` values are `PLACEHOLDER`, so real runs of pipelines with
  `reference_required: true` are blocked.
- **No object storage** — only a `LocalStore`; MinIO/S3 is not implemented.
- **SQLite only, single shared connection** — [`loom/server/store.py`](loom/server/store.py)
  holds one `sqlite3.connect` handle guarded by a process-local lock. WAL mode lets a couple of
  processes (e.g. the compose `api` + `worker` pair) share the file, but this does **not** scale to
  many processes or a client/server database; a production deployment needs a real DBMS.
- **Process sandbox, not a hypervisor** — [`loom/core/execution.py`](loom/core/execution.py)
  runs generated Python in a separate worker with resource limits, a private workspace and an audit
  hook (network/process/file escape denial). It shares the kernel; a container-per-run executor is
  still future work. Keep the API behind a token and a trusted network.
- **Pilot is explicitly single-user** — no roles or RBAC; `LOOM_ACTOR` is attribution, not
  authentication. Colleagues get expiring read-only links or export packages, not accounts.
- **No outbound notifications** — the in-app HITL inbox/badge is the contract; email/Slack/webhooks are
  not implemented. Auto-cancel on timeout is opt-in and off by default.
- **No browser upload for run data** — the browser only takes small text (task, `analysis.yaml`) and
  selects a folder inside a configured mounted root; FASTQ/BAM/reference files go in via `rsync`/`scp`.
- **The code sandbox is process-level, not container-per-run** — it blocks network/process/file
  escapes and enforces limits, but shares the kernel; a dedicated container executor is still future work.
- **Shell/R are off by default** — intentionally: the real work belongs in Nextflow pipelines. A
  trusted host can opt in, but the platform sandbox must be available or execution fails closed.
- **Not implemented:** Postgres durable workflows and multi-process scale-out; a container-per-run
  sandbox; an R SDK; DOI minting; diagnostic reports; threshold calibration; reproducing third-party
  papers and a tool-defaults registry; pipeline chaining (`follow_up` must be `null`); an
  embedding-retrieval selector; OAuth/RBAC on top of the bearer token; MinIO backup; MCP wired into the
  graph (currently stdio-only, planned for v2.0 and guarded against core imports); notifications/webhooks;
  polyploids/lab equipment/local-LLM planning. The Gradio provider/model and API-key fields are
  display-only.

---

## Roadmap / Future features & improvements

### Near-term — Phase A-1 (declared blocking correctness fixes)

- **Fix the pruning digest** for JSON stage observations (it currently assumes a pre-Phase-2
  observation format).
- **Add a hard total context budget** (`LoomConfig.max_total_context_chars`) with a real O(1) cap
  instead of a per-observation heuristic.

### Near-term — Phase B (MVP on a real provider)

- **First real end-to-end run.** The JVM and Nextflow 24.10.0 are already in the image.
- **Wire the Gradio provider/model + API-key inputs** through the API per session (currently
  display-only).
- **Pin real `sha256` values + `source_release`** in [`references/registry.yaml`](references/registry.yaml).
- **Produce evidence:** cost accounting and verdict output from a real provider run.

### Near-term — Phase A-2 (measurement)

- **`LOOM_PRUNING` on/off toggle** to compare pruned vs unpruned behaviour.
- **`json_parse_success_rate`** reported in the cost summary.
- **Selector eval exercising the real `select_pipeline`** (not just the keyword fallback) with a
  calibration matrix.
- **Quality-after-pruning eval**, a CLI-vs-serve race test, and a runtime budget check.

### Later — Phase C (hardening)

- **Validate `ampliseq-16s-soil`** against its pinned nf-core revision.
- **Verdict for runs without `ground_truth`** (e.g. unverified/inconclusive) instead of no verdict.
- **Wire `loom references` into CI** as a pin gate.
- **Extend the MCP isolation guard** to dynamic imports.

### v1.0

- **Postgres checkpoints** for durable workflows.
- **MinIO / S3-compatible artifact store** (replacing the local-only store).
- **Process-based sandbox** for LLM-generated code.
- **Custom web client**.
- **R SDK** (via `reticulate`).
- **Reproduce third-party papers** and a **tool-defaults registry**.
- **Report export / DOI** and a **diagnostic report**.
- **Threshold calibration** (hypergeometric test, bootstrap CI, genomic inflation λ + QQ-plot,
  UniFrac/Bray-Curtis).
- **Embedding-retrieval selector** once the registry grows beyond ~20 pipelines.
- **Pipeline chaining** with artifact passing.
- **API token-auth hardening**, **MinIO backup/versioning**.
- **Migrate Snakemake/Bash/Jupyter scripts** into the platform.

### v2.0

- **Polyploids** (GAPIT, rrBLUP).
- **More pipelines** (metagenomics, imaging phenotyping).
- **MCP HTTP/SSE transport** for lab equipment.
- **Local LLMs (Ollama)** for planning.
- **Possible commercialization groundwork.**

### Deferred deliberately

- **Notifications / webhooks** — `loom/notifications/` was deleted; it only returns when a real
  delivery channel exists (no speculative scaffolding). Batch sessions parked in `waiting_hitl` simply
  stay there until a human resumes them.

---

## Documentation

- [plans/tech-spec-mvp.md](plans/tech-spec-mvp.md) — MVP technical specification (schemas, runner, HITL,
  streaming, store, error handling).
- [plans/product-plan.md](plans/product-plan.md) — product plan and architectural principles
  ("one core, many pipelines, the agent is the selector").
- [plans/stage1-plan.md](plans/stage1-plan.md) — Stage 1 (MVP) work-package breakdown with interfaces
  and acceptance criteria.
- [plans/roadmap.md](plans/roadmap.md) — roadmap notes, including why notifications were removed.
- [plans/audit-fix-plan.md](plans/audit-fix-plan.md) — audit-driven fix plan (token auth, HITL, store,
  observability tasks).
- [plans/token-economy-plan.md](plans/token-economy-plan.md) — token-economy & single-path
  implementation plan.
- [plans/token-economy-fixes-plan.md](plans/token-economy-fixes-plan.md) — follow-up fixes plan that
  supersedes the "implemented & verified" claim of the token-economy plan.
- [plans/baseline-survey.md](plans/baseline-survey.md) — laboratory baseline-capability survey template.
- [pipelines/rnaseq-de-rice/README.md](pipelines/rnaseq-de-rice/README.md) — first pipeline entry
  (skeleton, to be completed by the domain expert).
- [benchmarks/eval_selector/README.md](benchmarks/eval_selector/README.md) — offline selector accuracy
  benchmark (case format, gate, run instructions).
- [loom/mcp/README.md](loom/mcp/README.md) — MCP module note: isolated, not wired into the graph,
  planned for v2.0 lab equipment.