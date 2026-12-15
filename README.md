# Loom

**Reproducible agro/biotech analysis platform with a built-in audit trail.**

[![License: Apache-2.0](https://img.shields.io/badge/license-Apache--2.0-blue.svg)](LICENSE)
[![Python 3.11+](https://img.shields.io/badge/python-3.11%20%7C%203.12%20%7C%203.13-blue.svg)](pyproject.toml)

Loom turns a natural-language analysis request — or an explicit `analysis.yaml` — into a
**reproducible, audited pipeline run**: it selects a curated Nextflow pipeline, validates the
parameters, runs the compute, heals common failures, and emits evidence (a verdict, an RO-Crate and a
Markdown report) that can be handed to a reviewer or attached to a paper.

The design principle is *"one core, many pipelines, the agent is the selector"*: adding a pipeline
means adding a registry entry, not rewriting the core.

![Loom web UI: a run in progress with pipeline progress, a human approval card and the session transcript](web/design/preview.png)

*The browser client: live run progress, a human-in-the-loop gate, and the session transcript.*

> **Project status:** MVP `0.1.0`. The platform is functional end-to-end with a curated five-pipeline
> core (QC, data retrieval, RNA-seq, variant calling, 16S) plus a deterministic synthetic fixture used
> for real end-to-end tests. Real reference-based runs still require pinned reference data — see
> [Pipelines and references](#pipelines-and-references) and [Known limitations](#known-limitations).

> **Attribution:** the agent core is based on [Biomni](https://github.com/snap-stanford/biomni)
> (snap-stanford), Apache-2.0. This repository is Apache-2.0 as well; see [`LICENSE`](LICENSE) and
> [`NOTICE`](NOTICE).

---

## Table of contents

- [What is Loom?](#what-is-loom)
- [How it works](#how-it-works)
- [Features](#features)
- [Requirements](#requirements)
- [Quick start (Docker Desktop)](#quick-start-docker-desktop)
  - [1. Prerequisites](#1-prerequisites)
  - [2. Get the code](#2-get-the-code)
  - [3. Start the stack](#3-start-the-stack)
  - [4. Create your account (first visit only)](#4-create-your-account-first-visit-only)
  - [5. Verify the stack](#5-verify-the-stack)
  - [6. First run on your data](#6-first-run-on-your-data)
  - [7. Everyday use](#7-everyday-use)
  - [8. Updating after a GitHub push](#8-updating-after-a-github-push)
- [Native deployment](#native-deployment)
  - [Install and start](#install-and-start)
  - [Password login](#password-login)
  - [Updates: CLI](#updates-cli)
  - [Windows](#windows)
- [Day-2 container operations](#day-2-container-operations)
- [Compose reference](#compose-reference)
- [Data and storage](#data-and-storage)
- [Troubleshooting](#troubleshooting)
- [Configuration](#configuration)
- [Using the platform](#using-the-platform)
  - [Web UI](#web-ui)
  - [Run modes](#run-modes)
  - [Loom Explore](#loom-explore)
  - [Pipeline registry](#pipeline-registry)
  - [CLI](#cli)
  - [HTTP API](#http-api)
  - [analysis.yaml](#analysisyaml)
  - [Data input](#data-input)
  - [Human-in-the-loop](#human-in-the-loop)
  - [Results and provenance](#results-and-provenance)
  - [Export](#export)
  - [Code sandbox and QC](#code-sandbox-and-qc)
- [Pipelines and references](#pipelines-and-references)
- [Reproducing a published paper](#reproducing-a-published-paper)
- [Operations](#operations)
  - [Health and readiness](#health-and-readiness)
  - [Observability](#observability)
  - [Backups](#backups)
  - [Security model](#security-model)
- [Development](#development)
  - [Local setup](#local-setup)
  - [Tests and lint](#tests-and-lint)
  - [Web client](#web-client)
  - [Continuous integration](#continuous-integration)
  - [Repository layout](#repository-layout)
- [Known limitations](#known-limitations)
- [Roadmap](#roadmap)
- [Documentation](#documentation)
- [License and attribution](#license-and-attribution)

---

## What is Loom?

Loom is an internal laboratory platform for running bioinformatics analyses with the same rigour every
time. One request produces one recorded run:

1. **Select** — an explicit pipeline comes from the manifest; a `pipeline: null` request becomes an
   agent conversation that picks from the curated registry.
2. **Plan** — the run is planned and its parameters are validated against the pipeline's declared
   schema.
3. **Run** — the pipeline executes through Nextflow (shell-free `subprocess` with an argument list and
   a YAML params file), either locally or through the container profile.
4. **Heal** — an out-of-memory kill is retried automatically with doubled memory (up to 64 GB);
   every other failure is classified and handed to the agent, followed by one agent retry and, if
   needed, a manual-review gate.
5. **Prove** — the run ends with a verdict, an RO-Crate 1.1 provenance record and a Markdown report
   with metrics vs thresholds, interventions and cost.

Two contracts keep the evidence honest:

| Mode | Input | Guarantee |
|---|---|---|
| **Reproduce** | `analysis.yaml` with an explicit pipeline | authoritative verdict, RO-Crate and audit trail |
| **Explore** | natural-language task (or a manifest) | no reproducibility verdict; the agent's plan is confirmed by a human before compute |

Colleagues who do not need an account receive a portable export zip.

---

## How it works

```text
                     ┌──────────────────────────────┐
 Browser (React SPA) │  loom serve  — FastAPI + SSE │
 ──────────────────► │  /  (SPA)  /api              │
                     └──────────────┬───────────────┘
                                    │ enqueue
                                    ▼
                     ┌──────────────────────────────┐
                     │  durable SQLite queue (WAL)  │
                     └──────────────┬───────────────┘
                                    │ claim
                                    ▼
                     ┌──────────────────────────────┐     ┌────────────────────┐
                     │  loom worker                 │────►│ Nextflow pipeline  │
                     │  SessionRunnerService        │     │ (local / docker)   │
                     └──────────────┬───────────────┘     └────────────────────┘
                                    │
                                    ▼
                reports · verdicts · RO-Crate · artifacts (runs/)
```

The same core is reachable three ways — the web SPA, the Typer CLI (`loom run`) and the HTTP API — and
all three go through the same `SessionRunnerService`, so a run behaves identically regardless of how it
was started.

| Component | Responsibility |
|---|---|
| **Agent core** (`loom/agent`, `loom/core`) | Tool-calling loop, deterministic plan driver, context and observations, sandboxed code execution |
| **Explore** (`loom/explore`, `loom/intake`) | data profile, research state, corpus contracts, data roots and input validation |
| **Plan** (`loom/execution`) | immutable ExecutionPlan, the one compiler (agent proposal or explicit pipeline), plan store, ledger, host capability detection |
| **Registry** (`loom/registry`) | pipeline and paper manifests, lifecycle tiers, reference registry, reference packs, discovery catalog |
| **Runner** (`loom/runner`) | shell-free Nextflow invocation, parameter validation, trace streaming |
| **Healing** (`loom/healing`) | the one deterministic repair (OOM memory doubling) and failure classification |
| **Provenance** (`loom/provenance`) | verdicts, RO-Crate ETL, Markdown report, portable export, local artifact store |
| **Store** (`loom/store`, `loom/events.py`) | the durable SQLite store, its schema/migrations and the event bus behind SSE; the kernel layer, importing nothing from `loom.server` |
| **Server** (`loom/server`) | FastAPI app, the SessionRunnerService mixins (orchestration / agent driver / manifest driver), system routes |
| **Queue** (`loom/queue`) | durable worker loop and batch orchestration |

---

## Features

**Analysis and orchestration**

- One runtime per session: the agent loop for conversations, a deterministic PlanService driver
  for explicit manifests and chains — with HITL gates and a reject-and-retry flow.
- One durable execution core: the agent plan, explicit chains, single pipelines, QC preflight,
  healing and reproduce all compile to a typed plan and run through one write-ahead executor
  (`run_plan` / `read_run`), with restart recovery, a durable transcript and a facts-first report.
- Curated registry of five core pipelines (see [Pipeline registry](#pipeline-registry)).
- Shell-free Nextflow runner with pydantic parameter validation.
- Durable SQLite store (WAL), queue worker and batch API.
- SSE progress streaming with replay (`Last-Event-ID` / `?after=`) and keep-alive.
- Self-healing v0: one deterministic strategy — OOM memory doubling capped at 64 GB; every other
  failure is classified, remembered as a failure pattern and handed to the agent.
- Paged file tools (`read_file` offset/limit, `edit_file`) and a read-only research subagent
  (`delegate(mode="research")`) that keeps raw literature and database traffic out of the main context.
- A text-only session can run a reference-required pipeline: a plan step names the reference by
  identity (`reference {organism, assembly}`), resolved against the live registry, so
  `pin_reference` followed by `run_plan` works without an `analysis.yaml`. A manifest session
  keeps its pinned reference: a pipeline choice cannot silently replace the human's choice.
- The research loop closes in the corpus: `corpus_update_hypothesis` moves a hypothesis to
  `supported`/`refuted` only with evidence (an experiment note, a claim, an algorithm or a run id of the
  session), and `corpus_list` shows the inventory the agent plans from. Pending promotions are listed in
  the session panel (`GET /corpus/promotions`) and approved there with one click.
- Experiment design on the agent's own surface: `profile_data` measures a folder before compute, and
  the agent drafts groups, depth, confounders and risks itself from that profile and the literature it
  read — there is no one-shot design or interpretation tool to call.
- `literature action=fulltext` reads the Europe PMC JATS and returns METHODS/RESULTS, so a design
  can cite sequencing depth and library preparation instead of an abstract.
- Cross-session memory with FTS5 search; `domain_insight` / `dataset_lesson` memories keep the
  session and run that produced them.
- `pin_reference` pins a PLACEHOLDER reference from a local file or the registry locator as one
  approved step.
- Structured programmatic tool calling: `tools.<name>()` returns `.data` / `.ok`, and
  `tools.parallel()` runs up to four calls with per-call error isolation.

**Trust and evidence**

- Reproduce/explore modes with explicit trust contracts.
- Verdict categories for reproducibility and data quality, plus RO-Crate 1.1 provenance.
- Markdown report with metrics vs thresholds, interventions and cost.
- Attributed audit trail for every approve/reject/cancel/export action, hash-chained with a
  per-install HMAC key and verifiable with `loom audit verify` (`GET /audit/verify`).
- Portable export zip and `loom gc` to reclaim the Nextflow work directories of finished runs
  (and, with `--envs`, the environments no session references).

**User interface and operations**

- React SPA served by `loom serve` at `/`, with a three-panel workbench (transcript, session
  inspector, composer), HITL cards, report, cost, batches, pipelines, history, inbox and data picker.
- Skills catalog: search, category chips and per-skill switches; pin (default-on) and require
  (cannot be turned off) policies at the deployment level, plus per-session toggles in the inspector —
  the agent sees the effective set of that session.
- Browser uploads: drag-and-drop into the composer sends a file in resumable chunks to
  `<upload_root>/<session>/` with progress and a size cap (`LOOM_UPLOAD_MAX_MB`); a cancelled or
  dropped transfer resumes from the offset the server already holds instead of restarting from zero.
  The inspector's Файлы tab previews a file — table, VCF, FASTA, text and a PDB/mmCIF structure
  projection — or downloads it.
- **Uploads become the session input**: "Сделать папкой данных" moves them into
  `<upload_root>/<session>/data` and records that as the session's `data_dir`, so the agent profiles and
  runs on what was just dropped without an `rsync` to a `LOOM_DATA_ROOTS` mount.
- The report opens with a provenance passport (mode, pipeline, RO-Crate, trace) and the session has
  an overview timeline.
- Projection of historical runtime ranges per pipeline.
- JSON logging, request ids and a Prometheus `/metrics` endpoint.

**Safety**

- Process-level sandbox for agent-generated Python: private workspace, resource limits and an audit
  hook that denies network, process creation and out-of-root file access.
- Shell/R execution off by default and fail-closed without a platform sandbox.
- Password login with a first-run setup in the browser (no tokens to copy), a fail-closed
  non-loopback bind check, and an optional bearer token for scripts.
- Optional pre-flight `qc-fastq` gate before the main pipeline.

**Packaging**

- Multi-stage Docker image with a headless JVM, Nextflow 24.10.0 and the built SPA baked in.
- Compose stack (API + worker) and a paper-reproduction overlay.
- Reproducible dependency install from the committed `uv.lock`.

---

## Requirements

| Requirement | Needed for | Notes |
|---|---|---|
| **Docker Engine + Compose v2** | the recommended path | `docker compose ...`; no host JVM, Nextflow or Node required |
| **Python ≥ 3.11** + `pip` or [`uv`](https://docs.astral.sh/uv/) | native development | the image uses Python 3.12; CI tests 3.11, 3.12 and 3.13 |
| **JVM + Nextflow** | native non-Docker runs | the container image already includes both |
| **An LLM provider key** | planning, selection, interpretation | Anthropic, OpenAI, Azure OpenAI, Gemini, Groq, Bedrock, Ollama or any OpenAI-compatible endpoint |
| **≈ 4 GB RAM** | a real pipeline run | reference-based nf-core runs are heavier; see the [runbook](docs/nf-core-runbook.md) |
| **macOS, Linux or WSL2** | native deployment | native Windows is refused with an instruction; use WSL2 or Docker Desktop ([Windows](#windows)) |

Supported providers and their credentials:

| Provider | Credential env var(s) | Extra |
|---|---|---|
| Anthropic | `ANTHROPIC_API_KEY` | `loom[llm-anthropic]` |
| OpenAI | `OPENAI_API_KEY` | `loom[llm-openai]` |
| Azure OpenAI | `AZURE_OPENAI_API_KEY` + `AZURE_OPENAI_ENDPOINT` | `loom[llm-openai]` |
| Gemini | `GEMINI_API_KEY` | `loom[llm-openai]` |
| Groq | `GROQ_API_KEY` | `loom[llm-openai]` |
| Bedrock | `AWS_REGION` (+ AWS credential chain) | `loom[llm-bedrock]` |
| Ollama | *(none — local)* | `loom[llm-ollama]` |
| Custom (OpenAI-compatible) | `LOOM_CUSTOM_API_KEY` + `LOOM_CUSTOM_BASE_URL` | `loom[llm-openai]` |

---

## Quick start (Docker Desktop)

The image ships a headless JVM, Nextflow 24.10.0 and the built SPA, so the host needs nothing but
Docker. One person uses one install: you create a username and password on the first visit — there is
no token to copy and no generated password to dig out of the logs.

The steps are the same on Windows (Docker Desktop with the WSL2 backend, the default), macOS and Linux.

### 1. Prerequisites

```bash
docker --version            # Docker Desktop, Engine 24+ recommended
docker compose version      # Compose v2, bundled with Docker Desktop
```

### 2. Get the code

```powershell
git clone <your-repo-url> loom
cd loom
```

No git on the machine? Download **Code → Download ZIP** from the repository page and unpack it — the
image build ignores `.git`, so a ZIP folder builds exactly like a clone. Updates then mean downloading
the new ZIP over the old folder (see [§8](#8-updating-after-a-github-push)).

`.env` is optional: create one only to set the model and its provider key.

```bash
cp .env.example .env        # then edit:
```

```dotenv
LOOM_LLM_MODEL=claude-sonnet-4-6
ANTHROPIC_API_KEY=<your-key>          # or OPENAI_API_KEY / GEMINI_API_KEY / ...
```

`.env` is gitignored — never commit real keys. The full variable reference is in
[Configuration](#configuration) and [`.env.example`](.env.example). `LOOM_API_TOKEN` is **not** needed
for this flow; it stays an optional machine path for scripts.

What compose injects on its own (and therefore does **not** need to be in `.env`):

| Setting | Value | Why |
|---|---|---|
| `LOOM_ARTIFACT_ROOT` | `/data/runs` | reports and RO-Crates live on the shared volume |
| `LOOM_DB_PATH` | `/data/loom.db` | one SQLite database for API **and** worker |
| `LOOM_NEXTFLOW_WORK_DIR` | `/data/loom_work` | a restart can resume instead of starting over |
| `LOOM_DATA_ROOTS` | `/data` | the browser may select data only inside the volume |
| `LOOM_UPLOAD_ROOT` | `/data/uploads` | browser uploads live here, one directory per session |
| `LOOM_UPLOAD_MAX_MB` | `2048` | a larger upload is refused with 413 |
| `LOOM_RESUME_ON_START` | `0` | recovery belongs to the worker, not the API |
| `LOOM_AUTH_FILE` | `/data/auth.json` | the account lives on the volume, so a rebuilt container keeps it |
| `LOOM_SETUP` | `1` | the first visit may create the account without a credential |

The port is published on the host loopback (`127.0.0.1:8000`): the setup page is reachable without a
credential, so it must not be exposed to the network before the account exists.

### 3. Start the stack

```bash
docker compose up -d --build        # or: make up
```

The first build takes a few minutes (node stage + Python dependencies + Nextflow). It starts two
services:

| Service | What it runs | Port |
|---|---|---|
| `api` | `loom serve --host 0.0.0.0 --port 8000 --no-worker` — SPA + JSON API + SSE | `8000` (host loopback) |
| `worker` | `loom worker` — drains the durable queue and executes runs | none (health via `pgrep`) |

`worker` waits for the API healthcheck, so a `docker compose ps` showing `worker` as *starting* for a
few seconds is normal.

### 4. Create your account (first visit only)

Open <http://localhost:8000>. The page asks for a username and a password (at least 8 characters) —
that is the whole setup. The account is written to `/data/auth.json` on the `loom-data` volume (scrypt
hash, mode `0600`), so it survives restarts and rebuilds.

Later:

- **Change the password** — Settings (шестерёнка) → **Пароль**. The current password is required, and
  every other browser session is signed out.
- **Forgot it** — reset it from the host, then reload the page:

  ```bash
  docker compose exec api loom set-password
  ```

  Or delete the account and go through setup again:
  `docker compose exec api rm /data/auth.json`.
- **Machine access** — the optional bearer token still works for scripts
  (`Authorization: Bearer $LOOM_API_TOKEN`); the browser never needs it.

### 5. Verify the stack

```bash
make check                  # GET /health and GET /ready
```

Expected output: two JSON objects. `/health` is liveness (always `200`). `/ready` returns `200` only
when **Nextflow is runnable, the LLM credential for the configured model is present, and SQLite is
writable**; otherwise it returns `503` with the failing dependency. See
[Troubleshooting](#troubleshooting).

Useful one-off checks:

```bash
docker compose ps                              # health of both services
docker compose logs -f api worker              # structured JSON logs
docker compose exec api loom pipelines         # registry inside the container
```

### 6. First run on your data

Put your reads under a directory mounted into the API container (`LOOM_DATA_ROOTS`,
`/data` inside the compose stack) and open the UI. In the composer, attach the folder
(or pick it in the data picker), describe the goal and send. The agent profiles the
inputs, proposes a pipeline and stops at the approval gate before compute.

`make check` confirms that the API and the worker are healthy; a real run then writes
its report, RO-Crate and export zip under the deployment's artifact root.

### 7. Everyday use

- **Start.** Docker Desktop starts the containers on its own (`restart: unless-stopped`); just open the
  bookmark. If they were stopped: `docker compose start` (or `docker compose up -d`).
- **Stay signed in.** The session cookie lives for 7 days, or 30 with **Запомнить меня**.
- **Leave the UI.** Close the tab — the server keeps running. **Выйти** in the account menu drops the
  cookie on this browser.
- **Stop the platform.** `docker compose stop` (containers and data stay), or quit Docker Desktop
  (everything stops, the volume survives).
- **Remove it.** `docker compose down`; add `-v` to delete the `loom-data` volume (database, artifacts,
  account) — that cannot be undone.

### 8. Updating after a GitHub push

The deployment updates itself from the browser: **Settings → Обновление → Проверить обновления**
compares the running image with the `main` image CI publishes to GHCR, and **Обновить** drains the
queue, pulls it and recreates `api`/`worker`. The previous image is parked as `loom-rollback:previous`
and restored automatically if the new one does not answer `/health`; the `loom-data` volume (database,
artifacts, pipeline drafts, account) is untouched, and the durable queue resumes a running session
after the restart.

Every merge to `main` publishes `ghcr.io/wevelostdancin/loom:main` (linux/amd64 + linux/arm64) after
the quality, webapp and image jobs pass. A private GHCR package needs its own token for the updater
container, because the host `docker login` is not visible inside it. Add both lines to the
project-root `.env` (gitignored) once:

```bash
LOOM_GHCR_USER=<github-user>
LOOM_GHCR_TOKEN=<fine-grained PAT with read:packages>
```

The manual fallback still works from the host, and it is the only option when the updater cannot
reach the registry. A stack created before the `updater` service existed needs one manual update
first (`docker compose up -d` after pulling this version); from then on the button takes over:

```bash
git pull                         # or: unpack the new ZIP over this folder
docker compose build
docker compose up -d
```

`docker compose build --pull` also refreshes the base image; check the result with
`curl http://localhost:8000/system/version`. Take a backup first if the update matters: stop the
writers, copy the volume ([Backups](#backups)), start them again.

The updater sidecar itself keeps running the build it was started from until the next full
`docker compose up -d`; the check/apply protocol is stable across releases, so that never blocks a
later update. If a release ever changes it, recreate the stack once from the host.

---

## Native deployment

The pilot also runs as a Python tool on the operator's own machine, without a container. This is the
path where `loom update` works end to end: the process owns a git checkout, so the update script can
snapshot its database, fast-forward the checkout and rebuild the web UI.

### Install and start

```bash
git clone <your-repo-url> loom && cd loom
uv tool install .                       # puts `loom` on PATH
loom                                    # start the server and open http://127.0.0.1:8000/
```

`uv tool install .` installs the base package; add your provider extra to the same command, e.g.
`uv tool install ".[llm-anthropic]"` (the provider table in [Requirements](#requirements) names each
extra). `loom` without a subcommand is `loom serve` plus the browser: the server binds
`127.0.0.1:8000` and the web UI opens shortly after the bind. `loom --help` still lists the
subcommands. For a server deployment keep the browser closed:

```bash
loom serve --host 0.0.0.0 --port 8000 --no-open    # or LOOM_OPEN_BROWSER=0
```

**The update needs a restart wrapper.** `loom update` replaces the code on disk but never restarts
the process: the running server keeps the old code until it is restarted. Started as a bare `loom` or
`loom serve`, that restart is yours to make. Run it under `scripts/loom-serve.sh` or a systemd unit
with `Restart=always` (both recipes are in [Updates: CLI](#updates-cli)) so the restart is one command.

`loom serve` serves a built SPA from `webapp/dist`; build it once with
`npm --prefix webapp ci && npm --prefix webapp run build`. Without it the API still works and `/`
returns a `503` that names the build command. `loom doctor` reports whether the SPA is built, whether
the platform sandbox is available, whether the checkout has an `origin` to update from, and whether a
login is configured.

**Updatable server.** The update pipeline pulls the checkout, runs `uv sync --frozen` in it and
rebuilds the SPA; the restart wrapper then starts the new code. Run the server from the checkout's own
virtualenv so the restarted process is the new code, and put that virtualenv first on `PATH` for the
wrapper:

```bash
uv sync --frozen --extra dev --extra llm-openai --extra llm-anthropic --extra provenance
PATH="$PWD/.venv/bin:$PATH" scripts/loom-serve.sh --host 0.0.0.0 --no-open
```

A `uv tool install` copy is not touched by `uv sync`; refresh it with `uv tool install --reinstall .`
after pulling if `loom` on `PATH` is the copy.

### Password login

The laptop itself needs no login: a loopback request is authenticated without a password. From another
machine the SPA asks for a username and password; the same account works for a Docker deployment,
where the first visit creates it (see [Quick start](#quick-start-docker-desktop)).

Two ways to create or reset the account:

```bash
loom set-password        # prompts twice without echo, writes ~/.loom/auth.json (mode 0600)
```

or, from the browser, Settings → **Пароль** (change) — and on a fresh install the SPA shows a
"Создать аккаунт" card instead of the login form. The endpoint behind it refuses once an account
exists, so it cannot be used to take over a running install.

```bash
loom set-password        # prompts twice without echo, writes ~/.loom/auth.json (mode 0600)
```

Set the account **before** the first non-loopback start on a native install: the bind check runs
before anything is created, so `loom serve --host 0.0.0.0` on a machine with no credential exits with
an instruction instead of opening a password-less server. (Compose is the exception: it sets
`LOOM_SETUP=1`, serves the setup page on host loopback and lets the browser create the account.) The
login form has a "Запомнить меня" checkbox:
the cookie lives 30 days and survives a browser restart (and a server restart — it is signed with a key
derived from the stored hash). Five failed attempts per source address in a minute are throttled: the
endpoint answers `429` with a growing `Retry-After`, and a wrong password and an unknown user get the
same answer, so the response never reveals which accounts exist.

Machines keep the token: `curl -H "Authorization: Bearer $LOOM_API_TOKEN" …` works as before. Pasting a
token into the login form is gone; a `/#token=…` launch link still authenticates a browser in a
token-only deployment. Full contract: [`docs/api.md`](docs/api.md#authentication).

### Updates: CLI

In a native install updates are a host-side operation: `loom update` is a thin wrapper over
`scripts/update.sh`, which runs from the checkout the CLI belongs to and prints every step. A Docker
deployment has no `loom update` (there is no checkout to pull into); it updates through the compose
`updater` sidecar from **Settings → Обновление**, or manually from the host — see
[Quick start §8](#8-updating-after-a-github-push). The pipeline below is the native one:

1. **preflight** — the checkout has an `origin`, `HEAD` is on a branch, the working tree is clean and
   the branch can fast-forward;
2. **backup** — a consistent SQLite snapshot (SQLite backup API) plus its `schema_version` in
   `<artifact_root>/backups`, keeping the last five;
3. **drain** — `POST /system/drain` on the running server: new sessions are refused, active runs are
   waited for and cancelled through the normal path at the timeout (`LOOM_DRAIN_TIMEOUT_S`, default
   300 s; durable recovery re-drives them). `--skip-drain` skips this step when the server is already
   drained or stopped;
4. **pull** — `git pull --ff-only`, never a merge;
5. **sync** — `uv sync --frozen` for the new code. This installs the base dependency set, so a
   deployment that needs a provider extra re-adds it after the update:
   `uv sync --frozen --extra llm-anthropic`;
6. **webapp** — `npm ci` and `npm run build` in `webapp/`, so the served SPA matches the new backend.
   The script reports these as `::step webapp` and `::step webapp-dist` (the last one verifies that
   `webapp/dist/index.html` exists).

**The restart is a separate step.** The update replaces the code on disk; the running process keeps
serving the old code until it is restarted, and `/system/version` reports the new `commit` only after
that. `loom update [--skip-drain]` and `bash scripts/update.sh` are the same script — the first passes
the paths this deployment actually uses (`LOOM_DB_PATH`, `LOOM_BACKUPS_DIR`, `LOOM_ARTIFACT_ROOT`,
`LOOM_PYTHON`) and refuses to run on native Windows or in a container deployment.

Restart under the wrapper:

```bash
PATH="$PWD/.venv/bin:$PATH" scripts/loom-serve.sh --host 0.0.0.0 --no-open
# scripts/loom-serve.sh is: while true; do loom serve "$@" || true; done
```

or systemd:

```ini
[Unit]
Description=Loom
After=network-online.target

[Service]
WorkingDirectory=/home/<user>/loom
Environment=LOOM_DB_PATH=/home/<user>/loom/loom.db
Environment=LOOM_AUTH_FILE=/home/<user>/.loom/auth.json
ExecStart=/home/<user>/loom/.venv/bin/loom serve --host 0.0.0.0 --no-open
Restart=always

[Install]
WantedBy=default.target
```

A dirty working tree or a branch that has diverged from `origin/main` is refused with an instruction
to update manually: nothing is merged, pulled or backed up in that case, and the server keeps serving.
Updates never run on their own: a native install starts one with `loom update` (or `scripts/update.sh`), a Docker deployment with the confirmed Settings button.

Container deployments take a different path: the shipped image sets `LOOM_DEPLOY=docker` (so does
`docker-compose.yml`, for every service) and ships no `scripts/update.sh`, so `loom update` refuses
with the host command instead. The SPA's update button talks to the `updater` sidecar, which pulls
the published image and recreates `api`/`worker` (see [Quick start §8](#8-updating-after-a-github-push));
`docker compose build --pull && docker compose up -d` remains the manual fallback.

### Windows

Native Windows is not supported and refuses instead of crashing: `loom`, `loom serve`, `loom update`
and `loom doctor` print the instruction and exit `1`. Use one of:

- **WSL2** — in an elevated PowerShell run `wsl --install`, open the Ubuntu shell, clone the repository
  there and run `loom` (or `uv tool install .`);
- **Docker Desktop** — the compose stack from [Quick start (Docker Desktop)](#quick-start-docker-desktop).

The refusal exists because the platform sandbox (`sandbox-exec`/`bwrap`), the agent's bash tools and
process groups with timeouts have no native Windows equivalent.

---

## Day-2 container operations

All commands run from the repository root.

| Task | Command |
|---|---|
| Show services and health | `docker compose ps` |
| Follow logs | `make logs` / `docker compose logs -f api worker` |
| Restart without rebuilding | `docker compose restart api worker` |
| Stop, keep data | `make down` / `docker compose down` |
| Update from the UI | Settings → Обновление → Проверить обновления → Обновить: pulls the GHCR image, recreates api/worker, rolls back on a failed health check |
| Rebuild locally (development) | `git pull && docker compose build --pull && docker compose up -d` (bypasses the updater) |
| Open a shell in the API container | `docker compose exec api bash` |
| Run any CLI command in the container | `docker compose exec api loom <command>` |
| Reset the web account | `docker compose exec api loom set-password`, or `docker compose exec api rm /data/auth.json` and reload the page (setup again) |
| Destroy all local state | `docker compose down -v` ⚠️ deletes the database, run artifacts and registry drafts |

**Upgrades.** The SQLite schema and artifact layout are local to the deployment; back up the
`loom-data` volume before a version jump (see [Backups](#backups)). Use the UI update (or rebuild the
image) rather than patching a container in place; the updater keeps the previous image under
`loom-rollback:previous` and restores it when the new api fails its health check.

**Resetting a broken deployment.** `docker compose down -v && make up` recreates the database and the
writable pipeline registry. Data on bind mounts is never touched by this command; named volumes are.
That includes any pipeline you approved or promoted — it returns to the checked-in registry.

**Running more than one worker.** Two workers are safe only for different sessions; the SQLite store is
a single shared file (WAL), not a client/server database. Keep `nextflow.max_concurrent_runs` (default
`2`) in mind, and see [Known limitations](#known-limitations) before scaling out.

**Paper reproduction overlay.** Reproducing an nf-core paper needs a container engine and identical
host/container paths, so it is a separate, opt-in overlay:

```bash
docker compose -f docker-compose.yml -f docker-compose.reproduce.yml up -d worker
```

Requirements on the host:

- Docker daemon reachable at `/var/run/docker.sock` (Docker Desktop: *Allow the default Docker socket
  to be used*);
- Docker Desktop must be allowed to read this checkout (*Settings → Resources → File sharing*);
- a Nextflow profile that matches the engine, e.g. `LOOM_NEXTFLOW_PROFILE=test,docker`.

The overlay mounts the checkout at the **same absolute path** inside the container and sets
`NXF_HOME` inside it, because Nextflow asks the host daemon for paths that must resolve identically on
both sides.

---

## Compose reference

```yaml
services:
  api:      # loom serve --host 0.0.0.0 --port 8000 --no-worker, published on 127.0.0.1:8000
  worker:   # loom worker, waits for api to become healthy, no published port
  updater:  # loom update-agent on :8099 (internal only): pulls the tracked image and recreates api/worker
volumes:
  loom-data:       # /data: sqlite db, artifacts (runs/), Nextflow work dir, the account (auth.json)
  loom-pipelines:  # /app/pipelines: writable registry (drafts, approvals, promotions)
```

| Detail | Behaviour |
|---|---|
| API healthcheck | `curl /health` every 15 s; start period 20 s |
| Worker healthcheck | `pgrep -f '[l]oom worker'` every 30 s |
| Restart policy | `unless-stopped` for all services |
| Registry volume | shared by API and worker so an approval survives a restart and the worker sees it |
| Artifacts | `loom-data` volume, mounted at `/data` |
| Account | `/data/auth.json` on the `loom-data` volume; created on the first visit, survives restarts and rebuilds |
| Docker socket | mounted in the default stack, because nf-core pipelines pull their tools as containers and Nextflow needs the host daemon for that. It hands the containers the daemon's root access, so run this stack only on a machine you trust; remove the mount if your pipelines run from pre-pulled images |
| Updater | same image as api/worker, `loom update-agent` on the internal port 8099 (never published); state in `/data/update-state.json`; the only service that recreates api/worker |

The runtime image runs as UID `10001` (`loom`), not root. When you bind-mount host directories instead
of using named volumes, make sure that user can read them.

---

## Data and storage

Nothing large goes through the browser. Put inputs on the mounted volume with `docker compose cp`,
`docker cp` or `rsync`:

```bash
# copy a study into the shared volume through the running API container
docker compose exec api mkdir -p /data/study-42
docker compose cp ./fastq api:/data/study-42/fastq/

# or browse from the UI: composer → Данные → pick a directory under /data
```

The browser lists only configured roots (`LOOM_DATA_ROOTS`) and validates containment on the server —
symlinks and `..` cannot escape a root. Absolute paths in `analysis.yaml.inputs` are checked against the
same roots.

Where things live:

| Path | Contents |
|---|---|
| `/data/loom.db` | sessions, events, verdicts, artifacts, costs, audit, queue |
| `/data/loom.db.audit-key` | HMAC key of the audit journal (mode `0600`, never in the database) — copy it together with the database |
| `/data/runs/runs/<session_id>/` | `report.md`, `ro-crate-metadata.json`, exported artifacts |
| `/data/loom_work/` | Nextflow work directories (`trace.txt`, `params.yaml`, logs) |
| `/app/pipelines/` | pipeline registry, including drafts created from the UI |

Native runs use the same layout with `LOOM_DB_PATH=./loom.db`, `LOOM_ARTIFACT_ROOT=./runs` and
`LOOM_NEXTFLOW_WORK_DIR=./loom_work`. **MinIO/S3 is not implemented** — the artifact store is local.

---

## Troubleshooting

**`/ready` returns 503.**

| Detail in the response | Fix |
|---|---|
| `nextflow not ready` | native run without Nextflow/JVM on `PATH`; install it or use the container |
| `LLM config not ready` | set the provider key for the configured model (`ANTHROPIC_API_KEY`, …) and restart the API |
| `sqlite not ready` | the volume is not mounted or not writable; check `docker compose logs api` |

**The setup page does not appear.** It is shown only while no account exists. If `/auth/me` reports
`"setup_required": false` and the login form asks for a password, an account already exists — reset it
with `docker compose exec api loom set-password`. A deployment that was started before the account
existed keeps the old behaviour until it restarts.

**`/` returns 503 but the API works.** The SPA bundle is missing (`webapp/dist`). In the image it is
built in; for a native deployment run `npm --prefix webapp ci && npm --prefix webapp run build`.

**Address already in use.** Change the published port in `docker-compose.yml` (e.g. `"8080:8000"`).

**A pipeline run stops with `reference is not pinned`.** Fill in a real `sha256` in
`references/registry.yaml`; see [Pipelines and references](#pipelines-and-references).

**The worker is healthy but nothing runs.** Check `docker compose logs api worker`; sessions can be
waiting for a human (`waiting_hitl`) — open **Ждут меня** in the UI.

**A run is stuck after a restart.** Nextflow resume markers live in `/data/loom_work`; do not delete
that directory while diagnosing. `docker compose restart worker` re-claims queued sessions.

**Permission denied on a bind mount.** The container user is UID `10001`. Use named volumes (the
default) or adjust ownership on the host directory.

**`loom update` refuses: "uncommitted changes" / "diverged".** That is the fail-closed preflight.
Commit or stash local edits (or reconcile the branch against `origin/main` by hand) and run the
command again; nothing was pulled and nothing was backed up in the refusal.

**Login returns `429` with `Retry-After`.** Five failed attempts from one address in a minute are
throttled; wait for the number of seconds in `Retry-After` (it doubles per extra attempt, up to 300 s).

**`loom` prints the WSL2 instruction on Windows.** Native Windows is unsupported by design; run the
stack in WSL2 or Docker Desktop, see [Windows](#windows).

**`loom update` refuses with a `docker compose build --pull` hint.** The deployment reports
`LOOM_DEPLOY=docker` — the shipped image sets it and compose passes it to every service — so the CLI
will not pull into a container. Use Settings → Обновление or the host fallback; a container started
from a differently built image has to set `LOOM_DEPLOY=docker` itself.

**The update check says «updater unavailable» or «not configured».** The API could not reach the
`updater` service (`docker compose ps updater`, then `docker compose logs updater`). `not configured`
means `LOOM_UPDATER_URL` is empty — the stack predates the updater or runs outside compose.

**The check fails with `401`/`unauthorized` on a private GHCR package.** The updater container cannot
see the host `docker login`; set `LOOM_GHCR_USER` and `LOOM_GHCR_TOKEN` (a fine-grained PAT with
`read:packages`) in `.env` and `docker compose up -d updater`.

**The update says `rolled_back`.** The new image started but did not answer `/health` in time (or
compose refused to recreate the services); the previous image is running again. Read
`docker compose logs api` and the detail in the status line, then retry or fix the image. The state
file is `/data/update-state.json` on the `loom-data` volume.

---

## Configuration

Configuration is read from environment variables (with `LoomConfig` defaults) and, in compose, from the
project-root `.env`. The tables below cover the variables an operator normally touches; the complete
list is in [`loom/core/config.py`](loom/core/config.py).

### LLM provider

| Variable | Purpose | Default |
|---|---|---|
| `LOOM_LLM_MODEL` / `LOOM_LLM` | model used for planning, selection and interpretation | `claude-sonnet-4-6` |
| `LOOM_SOURCE` | force the provider (`OpenAI`, `AzureOpenAI`, `Anthropic`, `Ollama`, `Gemini`, `Bedrock`, `Groq`, `Custom`) | detected from the model name |
| `LOOM_CUSTOM_BASE_URL` | base URL for the `Custom` OpenAI-compatible provider | — |
| `LOOM_CUSTOM_API_KEY` | API key for the `Custom` provider | — |
| `LOOM_TEMPERATURE` | sampling temperature | `0.7` |
| `ANTHROPIC_API_KEY`, `OPENAI_API_KEY`, `GEMINI_API_KEY`, `GROQ_API_KEY`, `AZURE_OPENAI_API_KEY`, `AWS_REGION` | provider credentials (see [Requirements](#requirements)) | — |

### API and authentication

| Variable | Purpose | Default |
|---|---|---|
| `LOOM_AUTH_FILE` | single-user password file (scrypt hash, written by the first-run setup, `loom set-password` or Settings → Пароль) | `~/.loom/auth.json` |
| `LOOM_SETUP` | allow the first visit to create the account without a credential; compose sets it. The endpoint refuses once an account exists | `false` |
| `LOOM_API_TOKEN` | optional bearer token for machines (CLI, scripts); not needed for the browser flow | — |
| `LOOM_OPEN_BROWSER` | open the web UI on start (`1/true/yes/on`); `0` is the server-deployment opt-out | unset (only the bare `loom` launcher opens) |
| `LOOM_ALLOW_INSECURE_BIND` | opt out of the fail-closed bind check (`1/true/yes/on`); a warning is logged | `false` |

### Updates

| Variable | Purpose | Default |
|---|---|---|
| `LOOM_DEPLOY` | deployment shape reported by `/system/version`: `native` (a git checkout `loom update` can update) or `docker` (the updater sidecar applies image updates); the image and compose set `docker` | `native` |
| `LOOM_DRAIN_TIMEOUT_S` | how long `POST /system/drain` (and the update button) waits for active runs before cancelling them through the normal path | `300` |
| `LOOM_BACKUPS_DIR` | where `scripts/update.sh` keeps SQLite snapshots before a pull | `<artifact_root>/backups` |
| `LOOM_PYTHON` | interpreter the update script uses for its inline preflight/backup helpers (read by the script, not by `LoomConfig`) | the checkout's `.venv`, else `python3` |
| `LOOM_IMAGE` | compose image tag for api/worker/updater; the updater pulls this tag on request | `ghcr.io/wevelostdancin/loom:main` |
| `LOOM_UPDATE_IMAGE` | image the API reports and the updater tracks (compose sets it from `LOOM_IMAGE`) | empty (native) |
| `LOOM_UPDATER_URL` | internal URL of the updater sidecar; empty hides the UI update button | empty |
| `LOOM_UPDATER_TOKEN` | optional shared bearer secret between the API and the updater | empty |
| `LOOM_UPDATE_STATE` | updater phase file on the shared data volume | `<artifact_root>/update-state.json` |
| `LOOM_UPDATE_TIMEOUT_S` | how long the API waits for the updater before it lifts maintenance again | `900` |
| `LOOM_GHCR_USER`, `LOOM_GHCR_TOKEN` | registry credentials the updater writes into its own docker config (a private GHCR package; `read:packages`) | empty (public image) |

### Paths and runtime

| Variable | Purpose | Default |
|---|---|---|
| `LOOM_DB_PATH` | SQLite database (queue, sessions, events, verdicts, artifacts, costs) | `./loom.db` |
| `LOOM_ARTIFACT_ROOT` | root for run artifacts (`report.md`, RO-Crate) | `./runs` |
| `LOOM_NEXTFLOW_WORK_DIR` | Nextflow work directory | `./loom_work` |
| `LOOM_REGISTRY_PATH` | pipeline registry directory | `./pipelines` |
| `LOOM_REFERENCES_PATH` | reference registry file or directory | `./references` |
| `LOOM_REFERENCE_CACHE` | extracted reference cache | `./.loom-references` |
| `LOOM_NEXTFLOW_PATH` | explicit Nextflow binary (otherwise `PATH`) | autodetect |
| `LOOM_NEXTFLOW_PROFILE` | Nextflow profile (`docker`, `singularity`, `test,docker`, …) | `docker` |
| `LOOM_NEXTFLOW_CONFIG` | extra `nextflow.config` with remote executor profiles (Slurm/cloud), see [nf-core runbook](docs/nf-core-runbook.md) | — |
| `LOOM_SANDBOX_BACKEND` | code sandbox backend: `process` or `container` (Docker, `--network none`, fail-closed) | `process` |
| `LOOM_SANDBOX_IMAGE` | image for the `container` sandbox backend | `python:3.12-slim` |
| `LOOM_AGENT_SHELL` | the agent's `bash` tool gate: `off`, `ask` (HITL approval), `on` | `ask` |
| `LOOM_AGENT_MODEL_FALLBACK` | comma-separated fallback models when the primary is unavailable | — |
| `LOOM_WEBAPP_DIST` | override the served SPA directory | `webapp/dist` |
| `LOOM_TIMEOUT_SECONDS` | code-execution timeout | `600` |
| `LOOM_RUN_TIMEOUT_SECONDS` | wall-clock cap for one Nextflow run | no limit |
| `LOOM_PRE_COMMAND_TIMEOUT_S` | wall-clock cap for one preparation command (index build etc.) | `3600` |
| `LOOM_MAX_CONCURRENT_RUNS` | pipeline runs in flight per worker (see below) | `2` |

Parallel runs per worker are controlled by `nextflow.max_concurrent_runs` in `LoomConfig` (default `2`)
or by `LOOM_MAX_CONCURRENT_RUNS`. Nextflow runs are wall-clock bound, so this is the throughput lever
that matters: size it to the host's RAM and cores (the OOM healing grows a run that asked for too
little memory, it cannot make a host run more at once than it has resources for).

### Pilot policy

| Variable | Purpose | Default |
|---|---|---|
| `LOOM_ACTOR` | audit/session attribution (not authentication) | OS user or `pilot` |
| `LOOM_DATA_ROOTS` | comma-separated roots the browser may browse | empty (picker disabled) |
| `LOOM_UPLOAD_ROOT` | where browser uploads land, one directory per session | first data root + `/uploads`, else `~/.loom/uploads` |
| `LOOM_UPLOAD_MAX_MB` | cap of one uploaded file (413 above it) | `2048` |
| `LOOM_EXPLORE_REQUIRE_APPROVAL` | explore mode always confirms the plan before compute | `true` |
| `LOOM_AGENT_APPROVAL_TIMEOUT_MIN` | minutes before an unanswered effect approval or agent question is declined and the drive resumes; `0` disables the sweep | `30` |

### Sandbox and QC

| Variable | Purpose | Default |
|---|---|---|
| `LOOM_SANDBOX` | run agent Python in an isolated worker (`0` is an unsafe local escape hatch) | `true` |
| `LOOM_SANDBOX_ALLOW_SHELL` | permit bash/R behind the platform sandbox (fail-closed if unavailable) | `false` |
| `LOOM_SANDBOX_MEMORY_MB` | address-space limit for the code worker | `4096` |
| `LOOM_PREFLIGHT_QC` | run `qc-fastq` before the main pipeline and gate poor-quality data | `false` |

Example `.env` (all values are placeholders):

```dotenv
# --- LLM ---
LOOM_LLM_MODEL=claude-sonnet-4-6
ANTHROPIC_API_KEY=<your-key>

# --- pilot ---
LOOM_ACTOR=pilot
# LOOM_DATA_ROOTS=./data        # compose sets /data itself

# --- optional OpenAI-compatible gateway instead of a hosted provider ---
# LOOM_SOURCE=Custom
# LOOM_CUSTOM_BASE_URL=https://llm.example.org/v1
# LOOM_CUSTOM_API_KEY=<your-key>
```

`make init` copies this file to `.env`; fill in the provider section and start. The browser account is
created on the first visit — there is no token to put here.

---

## Using the platform

### Web UI

`loom serve` hosts the SPA at `http://localhost:8000/` on the same origin as the API. Screens:

| Screen | Purpose |
|---|---|
| **Сессии** | session list and transcript with live SSE, HITL cards, composer with reproduce/explore modes and the mounted-root data picker |
| **Ждут меня** | HITL inbox: every waiting run, oldest first, with its age; finished-job notices are facts and can be dismissed |
| **Граф** | live node statuses derived from the event journal |
| **Отчёт** | Markdown report, verdict, export zip |
| **Экспорт** | one zip per session, or one zip with every session: report, artifacts, workspace files (plots, logs, notebooks) and the journal |
| **Токены** | token and compute spend |
| **Партии** | create/list batches, cancel, drill down into items |
| **Пайплайны** | registry with loader errors, tiers, statuses and historical runtime ranges |
| **История** | finished runs |

The Welcome screen carries the first-run checklist and the composer. In a Docker deployment the SPA
updates it from **Settings → Обновление** (check, then a confirmed install; see
[Quick start §8](#8-updating-after-a-github-push)); a native checkout still updates from the host
(`loom update`, see [Updates: CLI](#updates-cli)).

Auth: the laptop (loopback) needs no login. From another machine the SPA shows the username/password
form ("Запомнить меня" keeps the session for 30 days). On a fresh install it shows **Создать аккаунт**
instead — that is the first-run setup, and it works the same in Docker and natively; the password can be
changed later in Settings → **Пароль**. A token-only deployment can still open `/#token=<token>` once —
the fragment is exchanged for an `HttpOnly` cookie and removed from the address bar. `/auth/me`
reports `open_mode` (loopback), `auth_required` (network client without a session), `setup_required`
(no account yet) and `password_login` (an account exists).

### Run modes

The run contract is fixed at session creation:

- **Reproduce** — the request carries an `analysis.yaml` with an explicit pipeline. Loom does not
  choose anything; the verdict is authoritative.
- **Explore** — the request is a natural-language task (optionally with a manifest). The agent picks
  a pipeline, a human confirms the plan before compute, and no reproducibility verdict is issued.

A report always starts with a trust banner; the verdict event carries `authoritative: true|false`.
The UI names the two contracts by what they guarantee — «Авторитетно» and «Без вердикта» — and the
word «Explore» is reserved for the research ecosystem below.
Runs created before modes existed are treated as `explore`.

### Loom Explore

The welcome screen offers two entry points: **Auto** (a chat session where the agent carries the task
out on its own) and **Loom Explore** (the research ecosystem). Both use the same execution core,
workspace and budgets; data stays read-only.

Explore is built around a **topic** — a durable thread over a series of sessions:

- **Corpus** — typed knowledge with provenance: papers, claims (each with the paper and the locator it
  was read at), datasets, methods, algorithms (each with its artifact and `sha256`), hypotheses and
  experiment notes. Nothing enters the corpus without the evidence it came from; a number in a note
  always points at the run or artifact that produced it.
- **Deep reading** — `literature read` returns one citable chunk of a full text with a stable locator
  (`section:Methods#p3`); fetched text is fenced as source data, never as instructions.
- **Notebooks as the lab journal** — `notebook_create/edit/run/read` executes cells in the same sandbox
  as `run_python` (no network, no subprocesses, magics disabled) and writes code, stdout and figures
  back into a standard `.ipynb` that opens in JupyterLab.
- **Research tools** — `run_tool` starts an allowlisted bioinformatics binary (blast+, samtools,
  bcftools, seqkit, minimap2, fastqc, …) with bounded timeout/memory/disk; `env_info` reports the real
  versions, the available environment managers and the environments already built. `ensure_environment`
  builds an isolated pixi/conda environment (the runtime image ships `micromamba`) and `env_lock`
  records its lock file with a `sha256` in provenance; `run_tool` and `bash` then take `env=<name>` to
  run inside that environment instead of the base one. The same manager and tool registry serve Auto
  and Explore, so a Bioconda tool is not a mode-specific privilege.
- **Autonomy profile `free`** — no per-action approvals inside the session: containment comes from the
  sandbox, the budgets and the hardline floors (`rm -rf /`, deny-globs and read-only data stay
  impossible in every profile). The no-question shell needs that sandbox: on a host without
  `sandbox-exec`/`bwrap` (and without the container backend) `bash` and `run_tool` fall back to the
  operator's approval instead of running unwrapped — fail-closed, never a silent host process. Set
  `LOOM_EXPLORE_REQUIRE_APPROVAL=true` to put the `run_plan` gate back. The session gets a doubled
  step budget and a disk counter over the corpus plus downloads.
- **Report with citations** — the research report renders Вопрос → Что прочитано → Синтез → Гипотезы →
  Эксперименты → Алгоритмы → Источники; synthesis statements carry `[C12]` markers that resolve to a
  paper, a locator and the quote. `bibtex_export` turns the topic's papers into a `.bib`.
- **Promote** — turning an algorithm into a skill, pipeline or chain step is the one human decision of
  the loop: the proposal waits for approval, and an unapproved algorithm simply stays in the corpus.

In Auto, the HITL toggle under the composer chooses how the agent works: **Сам** (`smart`, the
default — it asks only when genuinely blocked) or **По шагам** (`manual` — it stops after every step).
The toggle can be switched mid-session and is stored as a session fact.

### Pipeline registry

Every shipped `pipeline.yaml` declares two lifecycle fields explicitly:

| Field | Values | Meaning |
|---|---|---|
| `tier` | `core`, `optional` | `core` is eligible for the agent's pipeline choice; `optional` is explicit-run only |
| `status` | `approved`, `draft` | a draft is neither selectable nor runnable |

The loader still defaults `tier` to `core` and `status` to `approved`, so a third-party manifest written
before these fields existed keeps loading; that fallback is not a licence to omit them in this repository —
`tests/test_pipeline_manifests.py` fails when a shipped manifest leaves either field implicit.

Only `tier: core` **and** `status: approved` pipelines are offered to the agent as candidates. The current core is
deliberately small:

| Pipeline | Analysis type | Notes |
|---|---|---|
| `qc-fastq` | reference-free FASTQ QC | Q30, mean quality, duplication, adapters; QC verdicts |
| `fetchngs` | data retrieval (SRA/ENA) | execution-only entry |
| `rnaseq-de-rice` | RNA-seq differential expression | requires a pinned reference |
| `sarek` | variant calling | execution-only entry |
| `ampliseq-16s-soil` | 16S soil amplicon metagenomics | requires a pinned reference |

`synthetic-rnaseq` is a separate test registry used by the CI smoke test and the test suite; it is
never shown in the production registry.

**Adding a pipeline.** Request it in **Пайплайны → Запросить пайплайн** or via
`POST /pipelines/requests` with a pinned semver tag or commit SHA. Loom writes
`pipelines/<name>/pipeline.yaml` with `tier: optional` and `status: draft`, plus warnings about
container digests that still need domain verification. A draft runs with Nextflow defaults and
produces execution provenance, **not** a reproducibility verdict. A domain expert fills
`parameters`, `thresholds` and `expected_outputs`, approves it (`POST /pipelines/{name}/approve`) and,
separately, promotes it into the core tier (`POST /pipelines/{name}/promote`).

`GET /pipelines/catalog?q=...` is a discovery index: it lists known nf-core pipelines, their known
release and whether one is installed, and never selects one automatically.

### CLI

| Command | Description |
|---|---|
| `loom` | start the server and open the web UI (same as `loom serve --open`) |
| `loom --version` | print the version |
| `loom validate <path>` | validate a `pipeline.yaml` or `analysis.yaml` (`schema_version: 1`) |
| `loom pipelines` | list the registry (name, tier, status, version, analysis type, description) |
| `loom references [--registry PATH] [--hash DIR] [--verify]` | list pin status, hash a reference directory, verify the registry |
| `loom run <analysis.yaml> [--db PATH] [--task TEXT]` | run an analysis through the server's execution path |
| `loom reproduce <paper.yaml> [--dry-run] [--profile P] [--work-dir D] [--out-dir D] [--timeout S]` | reproduce a published paper |
| `loom pipeline new <slug> --analysis-type T [--organism O] [--dir D] [--force]` | scaffold a validated pipeline manifest |
| `loom doctor [--json] [--papers DIR]` | check that this machine can run a real paper test, and the launcher probes (SPA build, sandbox, updatable checkout, login) |
| `loom provenance verify <path> [--json]` | check an exported RO-Crate: descriptor, root dataset, every declared part |
| `loom audit verify` | verify the HMAC chain of the audit journal; non-zero exit on a break or a missing key |
| `loom audit seal` | accept a journal written before the chain existed (one-time upgrade); refuses when a sealed prefix does not verify |
| `loom gc [--days N] [--apply] [--json]` | reclaim disk: deletes only the Nextflow work directories of finished runs older than `--days` (default 7); dry run unless `--apply`; the session, report, RO-Crate, corpus, notebooks and transcript are never touched |
| `loom serve [--host] [--port] [--registry-path P] [--no-worker] [--open/--no-open]` | FastAPI + queue worker |
| `loom update [--skip-drain]` | back up, drain, pull, sync and rebuild the web UI of this checkout via `scripts/update.sh`; the restart is separate (see [Updates: CLI](#updates-cli)) |
| `loom update-agent [--port]` | internal updater service of a Docker deployment: `/check`, `/apply`, `/status` on :8099; started by the compose `updater` service, not by hand |
| `loom set-password [--username]` | set the single-user web password (`~/.loom/auth.json`) |
| `loom worker [--interval-s 1.0]` | queue worker loop without the HTTP API |

Examples:

```bash
loom validate benchmarks/synthetic/example_analysis.yaml
loom pipelines
loom references

# explicit pipeline
loom run benchmarks/synthetic/example_analysis.yaml

# no explicit pipeline: `pipeline: null`, the agent picks the pipeline
loom run my_agent_run.yaml --task "Differential expression for rice stress RNA-seq"

# scaffold a pipeline from a reviewed nf-core pin
loom pipeline new nfcore-rnaseq-rice --analysis-type rnaseq_de --organism Oryza_sativa
```

`loom run` streams `[step]` lines, resolves HITL gates interactively (approve, or reject with a
comment) and prints the Markdown report at the end. Exit code `0` means success, `1` means validation
or pipeline failure.

### HTTP API

`loom serve` exposes a JSON API on the same origin as the SPA. When a credential is configured it is
required for every API route except the liveness/readiness probes (`GET /health`, `GET /ready`), the
login surface itself (`GET /`, the SPA fallback, `/auth/*`) and — when `LOOM_API_TOKEN` is unset — the
interactive docs (`/docs`, `/redoc`, `/openapi.json`). The route inventory with its open/secure column
is in [`docs/api-index.md`](docs/api-index.md). A loopback request counts as authenticated, so the
operator's own machine needs none. Network clients send the bearer header:

```bash
-H "Authorization: Bearer <token>"
```

or use the browser password session (`POST /auth/login` sets the cookie). Short walkthrough (open
mode; add the header when a token is configured):

```bash
BASE=http://localhost:8000

SID=$(curl -s -X POST $BASE/sessions -H 'Content-Type: application/json' -d '{}' \
      | python -c 'import sys,json; print(json.load(sys.stdin)["session_id"])')

curl -s -X POST $BASE/sessions/$SID/task -H 'Content-Type: application/json' \
  -d '{"task_text":"Differential expression for rice stress RNA-seq"}'

curl -N $BASE/sessions/$SID/events          # SSE: stage, agent_step, pipeline_progress, ...
curl -s $BASE/sessions/$SID/pending         # current HITL point, or null
curl -s $BASE/sessions/$SID/report          # Markdown (404 until generated)
curl -s $BASE/sessions/$SID/cost
```

The curated endpoint reference, auth/cookie flow, SSE semantics and error codes are in
[`docs/api.md`](docs/api.md); the exhaustive inventory of every route (method, path, handler, auth) is
[`docs/api-index.md`](docs/api-index.md), generated by `ci/check_api_docs.py` and checked in CI.

### analysis.yaml

The schema is `AnalysisSpec` in [`loom/registry/loader.py`](loom/registry/loader.py). Required keys are
`schema_version`, `session` and `inputs`; `pipeline`, `reference`, `parameters`, `ground_truth`, `hitl`
and `follow_up` are optional (unknown keys are rejected by validation). The agent path is driven by
`pipeline: null` **plus** a task string (`--task` on the CLI, `task_text` in the API) — the task is not
a YAML field.

Explicit pipeline:

```yaml
# analysis-explicit.yaml
schema_version: 1
pipeline: rnaseq-de-rice          # explicit → forwarded to the pipeline
session: sess_rice_001            # human-readable label (a unique id is derived per run)
inputs:
  fastq_dir: /data/lab/rice_stress/raw/
  samplesheet: /data/lab/rice_stress/samples.csv
reference:                        # required because rnaseq-de-rice declares reference_required: true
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
follow_up: null                   # pipeline chaining is future work; must be null in the MVP
```

Agent path (no explicit pipeline):

```yaml
# analysis-agent.yaml
schema_version: 1
pipeline: null                    # → the agent picks the pipeline from the registry
session: sess_agent_001
inputs:
  fastq_dir: /data/lab/rice_stress/raw/
parameters: {}
follow_up: null
```

```bash
loom run analysis-agent.yaml --task "Differential expression for rice stress RNA-seq"
```

A ground-truth block (`ground_truth`) is optional; without it no verdict is computed and the report
omits it.

### Data input

- Large files never pass through the browser: mount them on the shared volume (`docker compose cp`,
  `rsync`, `scp`) and select a directory inside a configured root.
- `LOOM_DATA_ROOTS` is the allow-list. With compose it is `/data`; a native run can point it at
  `./data`.
- The **Данные** picker validates containment server-side (symlinks and `..` cannot escape).
- Browser input is limited to small text: the task and `analysis.yaml`.

### Human-in-the-loop

The graph can stop at four gates (all off by default, or as configured in `hitl`):

| Gate | When |
|---|---|
| `approve_pipeline_choice` | the human picks a pipeline from the top-3 keyword shortlist |
| `approve_plan` | after the plan is produced |
| `approve_params` | after parameter validation |
| `approve_conclusion` | after metrics are compared with thresholds |

A rejected gate returns the flow to the previous stage with the reviewer's comment. A paused run cannot
be forgotten: **Ждут меня** lists every `waiting_hitl` run oldest-first with its age; `GET /inbox`
answers the same waiting list plus finished-job notices, and only decisions count toward `waiting`
(`notices` are reported separately and can be dismissed). The four graph gates have no timer-driven
escalation and no auto-cancel: they stay waiting until a human decides. Two agent-loop pauses are
different — an effect approval and the agent's own question are **declined automatically** after
`LOOM_AGENT_APPROVAL_TIMEOUT_MIN` (default 30 minutes; `0` disables the sweep), with a `warning`
event (`approval_timeout`) and an audit row, so the drive resumes instead of parking forever. Every
approve/reject/cancel is attributed in the audit trail.

An open run has its own two pauses (not graph gates). The same decisions are also explicit
operator routes — `POST /sessions/{id}/runs/{run_id}/cancel` and `.../accept`, both audited:

| Pause | What the operator decides |
|---|---|
| `interrupted_run` | cancel (a live process is stopped and the launch lock is cleared only after a confirmed death; a run whose process cannot be confirmed dead keeps its record and the cancel is refused) or, only once the process is confirmed dead, continue — the attempt is recorded failed either way, never as a success |
| `verified_without_exit_code` | accept the verified outputs without an exit code (`{"accept_unverified_exit": true}`; terminal, with an actor and the `exit_code_unknown` warning) or cancel |

### Results and provenance

With the default `LOOM_ARTIFACT_ROOT=./runs`, a session writes to `runs/runs/<session_id>/`:

- `report.md` — verdict, metrics vs thresholds, interventions, cost, artifact list;
- `ro-crate-metadata.json` — RO-Crate 1.1 provenance (plus `interventions.jsonld` and
  `verdict.jsonld` when applicable).

Nextflow work directories live under `./loom_work/` (`trace.txt`, `params.yaml`, `nextflow.pid`,
`runner.log`). Artifacts are also registered in the SQLite `artifacts` table with kinds
`report | ro_crate | trace | outputs`. Object storage (MinIO/S3) is not implemented.

### Export

- **Export** builds a zip with `report.md`, `verdict.json`, `session.json`, `analysis.yaml`,
  `audit.json`, the RO-Crate, the trace, `README.txt` and a SHA-256 `manifest.json` — portable
  evidence, not a link. There are no public share links: the export zip is the only way to hand a run
  to someone who has no account.
- **Disk** is reclaimed by `loom gc [--days N] [--apply]` — a dry run unless `--apply`
  (`--days` defaults to 7). It deletes only the Nextflow work directories of finished runs and records
  the fact as `workdir_pruned`; the session, its report, the RO-Crate, the corpus, the notebooks and
  the transcript are never touched.
- **Environment package cache** is not reclaimed by `loom gc`: micromamba keeps every downloaded
  package under `MAMBA_ROOT_PREFIX` (`/data/mamba` in the image), which grows to gigabytes. Clean it
  with `docker compose exec api micromamba clean --all --yes`; the built environments under
  `<artifact_root>/envs` are separate and `loom gc --envs` removes the ones no session references.

### Code sandbox and QC

The generate/execute loop does not run generated code in the API process:

- Python executes in a separate interpreter with a private workspace, resource limits and a persistent
  namespace; a timeout kills the whole process group.
- An audit hook denies network access, process creation, `ctypes`/`dlopen`, and file access outside the
  mounted data roots, artifacts and workspace. `.env`-like files are always read-denied.
- Bash/R are **disabled by default**. If enabled explicitly, `bash` runs under macOS
  `sandbox-exec` or Linux `bwrap` when the host supports it (`LOOM_SHELL_SANDBOX=auto`, the
  default); `require` fails closed without a wrapper, and `off` is the explicit escape hatch.
  A sandboxed command gets a private `HOME` and `TMPDIR` inside the session workspace. R code
  follows the same gate and the same wrapper: a `#!R` block runs `Rscript` under the sandbox
  policy, so it is off by default and fails closed without a wrapper.
- This is a process sandbox, not a hypervisor or a container per run; the worker still shares the
  kernel.

`qc-fastq` is a self-contained local Nextflow pipeline that needs no reference. It computes Q30
fraction, mean Phred quality, duplication and adapter contamination over a bounded read sample and
writes `results/qc_summary.json` plus an HTML report. Verdicts are `qc_pass`, `qc_warn`, `qc_fail` and
`qc_unverifiable` (category `quality`, never mixed with reproducibility verdicts).
`LOOM_PREFLIGHT_QC=true` runs QC before the main pipeline and pauses with a `qc_gate` HITL if the data
do not pass; an operator can still force the run.

---

## Pipelines and references

### Adding a pipeline

```bash
loom pipeline new nfcore-rnaseq-rice --analysis-type rnaseq_de --organism Oryza_sativa
loom validate pipelines/nfcore-rnaseq-rice/pipeline.yaml
loom doctor
```

The scaffold inherits the reviewed Nextflow pin, inputs, thresholds and expected outputs of an existing
manifest with the same analysis type, so it starts valid. A pipeline is production-ready only when it
has an owner, a pinned reference (where applicable), calibrated thresholds, verified expected outputs
and a known-good run.

### Pinning references

Reference genomes and annotations live in [`references/registry.yaml`](references/registry.yaml) and
are identified by four keys: `(organism, assembly, source, source_release)`. The same keys are used in
an `analysis.yaml` `reference:` block.

Every entry currently carries the literal `sha256: PLACEHOLDER`; the registry loader warns, and
pipelines with `reference_required: true` refuse to run until a real 64-hex hash is present.

To pin a reference:

1. Put the archive or directory on the mounted volume.
2. Compute the hash — `sha256sum <file>` for an archive, or `loom references --hash <dir>` for a
   directory.
3. Fill `sha256`, `locator` and (if still stubbed) `source_release`, `source_date` and
   `annotation_quality`.
4. Verify:

```bash
loom references              # exit 0 = all pinned, exit 1 = unpinned entries exist
loom references --verify     # pin, locator, params containment, duplicate identities
```

Current entries — `Oryza_sativa/IRGSP-1.0`, `Solanum_lycopersicum/SL4.0` and `SILVA/SSU` — are all
unpinned. An archive `locator` is downloaded, hash-checked and extracted into `LOOM_REFERENCE_CACHE`;
the cache is fingerprinted and a modified tree is refused.

---

## Reproducing a published paper

A paper manifest (`paper.yaml`) describes one published analysis: citation, pinned pipeline, inputs,
reference and the article's own expected results. The verdict is computed from those numbers — not from
whether the pipeline merely ran.

```bash
loom reproduce papers/_template/paper.yaml --dry-run   # pre-flight, no compute
loom reproduce papers/<slug>/paper.yaml                # run + verdict + RO-Crate
```

Exit codes: `0` reproduced, `1` run failed or not reproduced, `2` manifest not ready (the `FAIL` row
names the fix).

Before spending compute, the pre-flight checks that the pipeline exists and is pinned, parameters are
valid, inputs exist (including samplesheet columns and FASTQ pairing), the reference is pinned with a
real `sha256`, and expected-result files are present **and parseable**. Without expected results a
non-smoke run is refused (exit 2). A smoke run against nf-core's tiny test dataset proves the execution
path and skips the verdict:

```bash
LOOM_NEXTFLOW_PROFILE=test,docker loom reproduce papers/nfcore-rnaseq-smoke/paper.yaml
```

Outputs land in `papers/<slug>/runs/<session>/<timestamp>-<random>/`: `report.md` (with effective
thresholds and their source), `reproduction.json`, `ro-crate-metadata.json` and the Nextflow work
directory. Every invocation gets its own directory, so a retry cannot be confused with the previous
outcome. The full guide — expected-result formats, manifest fields and troubleshooting — is in
[`docs/paper-reproducibility.md`](docs/paper-reproducibility.md).

In Docker, papers go through the overlay described in
[Day-2 container operations](#day-2-container-operations).

---

## Operations

### Health and readiness

| Endpoint | Meaning |
|---|---|
| `GET /health` | liveness: process and event loop are up; always `200`, open |
| `GET /ready` | readiness: Nextflow version, LLM credential and SQLite writability; `503` on failure, open |
| `GET /metrics` | Prometheus text exposition; protected by the browser session or the API token |

Compose probes `/health` only, so a missing LLM key cannot flap the container. Verify readiness
explicitly with `make check`.

### Observability

- **Request ids** — every HTTP request gets an `X-Request-ID` (an incoming header is echoed, otherwise
  a uuid4 hex is generated). It is returned in the response header and attached to every log record
  emitted while the request is in flight.
- **JSON logging** — `loom serve` and `loom worker` emit one JSON object per line (`timestamp`,
  `level`, `logger`, `message`, `request_id`, plus `exc_info` on errors), ready for `jq` or a log
  shipper.
- **Metrics** — `GET /metrics` exposes at scrape time (no `prometheus_client` dependency):
  - `loom_sessions_total{status="pending|running|waiting_hitl|done|failed|cancelled"}`;
  - `loom_run_duration_seconds_sum` / `loom_run_duration_seconds_count`;
  - `loom_session_errors_total`.

### Backups

The evidence is the SQLite database plus the artifact tree, both on the `loom-data` volume. Stop the
writers for a consistent copy:

```bash
docker compose stop api worker
docker run --rm -v loom_loom-data:/data -v "$PWD/backup":/backup alpine \
  tar czf /backup/loom-data-$(date +%F).tgz -C /data .
docker compose start api worker
```

The volume name is `<compose-project>_loom-data`; with the default project name from a checkout
directory called `loom` it is `loom_loom-data`. Restore into the same volume, then start the stack.
Nextflow work directories are large and reproducible — back them up only if a resumed run matters.
They are also the part that grows without bound: `loom gc` reclaims the work dirs of finished runs
(dry run by default, `--apply` to delete, `--days` to change the 7-day floor) without touching the
session, its report, the RO-Crate, the corpus, the notebooks or the transcript.
The tarball also contains the environment manager's package cache (`/data/mamba`), which can be
several gigabytes: run `micromamba clean --all --yes` before the backup, or exclude it with
`--exclude='./mamba'` when only the evidence matters.

**Native updates snapshot automatically.** Before every pull `scripts/update.sh` writes a consistent
SQLite copy (SQLite backup API, safe while the server is writing) plus a `.meta` file carrying its
`schema_version` to `<artifact_root>/backups/` (or `LOOM_BACKUPS_DIR`), keeping the last five. To
restore, stop the server and copy the snapshot back over `LOOM_DB_PATH`. An update never touches the
artifact tree.

**The audit key travels with the database.** The journal is verifiable only with
`<LOOM_DB_PATH>.audit-key` (mode `0600`), so each automatic snapshot also copies that key next to
itself (`loom-<stamp>.audit-key`) and names it in the `.meta` file; the volume tarball above already
contains it. Copy the two together when moving evidence elsewhere — a database restored without its
key verifies as `key missing`, not as clean.

### Security model

- **Two credentials** — the single-user password (`~/.loom/auth.json`, or `/data/auth.json` in
  Docker) is the browser path, and an optional `LOOM_API_TOKEN` stays the machine path (CLI, scripts,
  integrations). A missing or wrong credential returns `401`.
- **Loopback is open** — a request from `127.0.0.1`/`::1` needs no credential, so the operator's laptop
  works with no login at all. Only network clients authenticate. The check uses the client address
  uvicorn reports, and uvicorn trusts `X-Forwarded-For` from a loopback peer: a same-host reverse proxy
  that forwards the header keeps the real address (and the login), while one that does not — a bare
  TLS/TCP forwarder, or nginx without `proxy_set_header X-Forwarded-For` — makes every external client
  look local and hands it open mode. Do not put Loom behind such a proxy unless it forwards the client
  address or authenticates the caller itself.
- **Fail-closed binds** — `loom serve` refuses a non-loopback bind unless a bearer token or a password
  file exists, because an unauthenticated API exposes code execution and Nextflow launches.
  `LOOM_ALLOW_INSECURE_BIND=1` is a throwaway-local escape hatch that logs a warning. The one
  deliberate exception is `LOOM_SETUP=1` (compose): the bind is allowed so the first visit can create
  the account, the port is published on host loopback only, and every data route answers `401` to a
  network caller until the account exists.
- **Browser auth** — the SPA creates the account on the first visit (username + password, at least
  8 characters) and signs in with it afterwards; the server sets an `HttpOnly`, `SameSite=Lax` cookie
  (30 days with "Запомнить меня", otherwise session-only), signed with a key derived from the stored
  hash, so changing the password invalidates every outstanding cookie. The setup endpoint refuses once
  an account exists, so it cannot be used to take over an install. A token-only deployment keeps the
  launch link (`/#token=…` → `POST /auth/session`, `SameSite=Strict`);
  cross-site state-changing requests on a cookie path receive `403`. Login attempts are throttled per
  source address (5/min, then an exponentially growing `Retry-After`), and a wrong password and an
  unknown user are indistinguishable.
- **Single trusted operator** — no roles or RBAC. `LOOM_ACTOR` is attribution, not authentication;
  colleagues get an export package, not a login.
- **Tamper-evident audit journal** — every audit row carries an HMAC-SHA256 of its own fields and
  the previous row's hash, keyed by a 32-byte secret created on the first audit write at
  `<LOOM_DB_PATH>.audit-key` (mode `0600`, never in the database). `loom audit verify` and
  `GET /audit/verify` name the first row that no longer matches, and a missing key is reported as
  such instead of as a clean journal. The verifier never invents trust: opening a database does not
  seal rows, so a journal whose hashes were stripped cannot be laundered back to "clean" by rolling
  `schema_version` back. A database written before the chain existed is accepted once, explicitly,
  with `loom audit seal`; until then an audited action answers `503` instead of recording something
  it cannot attest. This is tamper-evidence, not tamper-proofness: whoever holds both the database
  and the key file (or can delete the key file) can recompute the chain, and deleting the newest
  rows is undetectable without an external anchor — protect the key file like the database.
- **Sandbox** — generated code runs in a separate process with resource and filesystem limits, but it
  shares the kernel. Keep the API behind a credential and on a trusted network until a
  container-per-run executor exists.
- **Updates are explicit** — nothing updates on its own. A native checkout runs `loom update` (a
  host-side wrapper over `scripts/update.sh`) with its fail-closed preflight; a Docker deployment
  offers the update in Settings and applies it only after a confirmed click. The updater drains first,
  pulls the published image, keeps the previous one for rollback and restores it when the new api
  fails `/health`. The compose updater port is never published and sits behind the same authenticated
  API route as every other browser action.
- **Never commit secrets** — `.env` is gitignored; `.env.example` contains placeholders only.

---

## Development

### Local setup

```bash
python -m venv .venv
source .venv/bin/activate

pip install -e ".[dev,llm-anthropic]"       # dev + Anthropic provider
# add "provenance" for RO-Crate validation: pip install -e ".[dev,provenance]"
```

Or with `uv` (the lockfile is committed and is what the image and CI use):

```bash
uv sync --frozen --extra dev --extra llm-openai --extra llm-anthropic --extra provenance
uv run loom --version
```

Real pipelines need Nextflow and a JVM on `PATH`; the test suite is offline (it uses a fake Nextflow
and skips anything that needs a real toolchain). `uv.lock` **is** committed: `uv sync --frozen`
reproduces the exact CI environment and `uv lock --check` fails when it drifts from
`pyproject.toml`.

### Tests and lint

```bash
uv lock --check
uv run pytest                       # offline; no API keys needed
uv run pytest evals -q              # the eval-agent CI job
uv run ruff check loom tests ci benchmarks examples
uv run ruff format --check loom tests ci benchmarks examples
uv run mypy loom

# also covered by the pre-commit hooks
pre-commit install          # installs the pre-commit and pre-push hooks
pre-commit run --all-files
```

Everything is configured in [`pyproject.toml`](pyproject.toml): pytest paths and a per-test timeout,
branch coverage with an 82% CI gate, ruff and mypy. The mypy hook runs at `pre-push` (the whole
package is too slow for every commit) with the same command as CI: `uv run --frozen mypy loom`. Tests
that need optional dependencies skip themselves via `importorskip`; [`tests/conftest.py`](tests/conftest.py)
injects a scripted `FakeLLM` and strips ambient environment variables, so runs are hermetic and offline.

The synthetic fixture is the fastest real Nextflow test:

```bash
docker build -t loom:ci .
docker run --rm -v "$PWD:/workspace" -w /workspace \
  -e PYTHONPATH=/workspace \
  -e LOOM_REGISTRY_PATH=/workspace/examples/synthetic-rnaseq/registry \
  -e LOOM_REFERENCES_PATH=/workspace/examples/synthetic-rnaseq/references.yaml \
  --entrypoint bash loom:ci -lc \
  'PYTHONPATH=/workspace /app/.venv/bin/loom reproduce examples/synthetic-rnaseq/paper.yaml --profile local'
```

### Web client

The SPA lives in [`webapp/`](webapp/README.md) (React 18 + TypeScript + Vite) and talks only to the
HTTP API.

```bash
npm --prefix webapp ci
npm --prefix webapp run dev        # Vite dev server :5173, proxies the API to :8000
npm --prefix webapp run build      # tsc --noEmit + vite build → webapp/dist
npm --prefix webapp test           # vitest
npm --prefix webapp run check:contrast
```

The visual system (tokens, hairlines, elevation, composer) is documented in
[`web/design/tokens.css`](web/design/tokens.css) and previewed in
[`web/design/preview.html`](web/design/preview.html). The SPA imports a generated copy of the tokens;
the sync check fails on drift.

### Continuous integration

[`.github/workflows/regression.yml`](.github/workflows/regression.yml) runs on `ubuntu-latest` with
`uv` and `npm`:

| Job | Checks |
|---|---|
| `quality` | Python 3.11, 3.12 and 3.13: `uv lock --check`, frozen sync, ruff check + format, mypy, pytest with an 82% coverage gate |
| `webapp` | token sync, biome format, `tsc --noEmit`, vitest, WCAG-AA token contrast, production build |
| `webapp-visual` | Playwright smoke with axe WCAG A/AA assertions (snapshots ignored on Linux) |
| `guards` | forbidden dependencies/imports (`biomni`, `nest_asyncio`), `pip-audit` over the locked dependency set, and the generated API index (`docs/api-index.md`) is in sync with the routes |
| `eval-agent` | agent hardening scenarios from `evals/`: compaction stays provider-valid, the policy floor holds, a crash reports from the ledger, the cost reservation refuses before the call |
| `docker` | image build from the frozen lock, `loom --version`, and the synthetic pipeline through real Nextflow inside the image |

Every `uses:` is pinned to a full commit SHA (the release tag sits in the trailing comment), so a
retargeted tag cannot run code in CI; [`.github/dependabot.yml`](.github/dependabot.yml) moves the
pins, `uv.lock` and `webapp/package-lock.json` forward weekly. The guard script is also runnable
locally: `python ci/check_forbidden_deps.py`; the API index is regenerated with
`python ci/check_api_docs.py`.

### Repository layout

```text
loom/                       # Python package
  agent/                    # auto-mode agent: loop, tools, memory, policy, skills
  app/                      # application layer shared by CLI, HTTP and worker
  cli/                      # Typer entry point (loom/cli/main.py)
  core/                     # execution core, context, prompts, sandbox, config
  corpus/                   # typed research corpus: entities, links, topics, promotion
  execution/                # immutable ExecutionPlan, compilers, ledger, plan store, recovery
  explore/                  # data-first explore layer (docs/pilot.md)
  healing/                  # self-healing strategies and failure classification
  intake/                   # data roots, discovery, snapshots, profiling, QC
  llm/                      # provider factory, detection, cost accounting
  provenance/               # verdicts, RO-Crate, report, artifact store, export
  queue/                    # durable worker and batch orchestration
  references/               # reference checksum pinning
  registry/                 # pipeline/paper/reference loaders, catalog, scaffold
  reproduce/                # paper reproduction: validate, run, judge, keep evidence
  runner/                   # shell-free Nextflow runner and parameter validation
  server/                   # FastAPI app, SSE routes, metrics, runner-service mixins
  store/                    # durable SQLite session store, schema/migrations, audit chain
  events.py                 # the event bus behind SSE (durable store + live fan-out)
  gc.py                     # disk reclamation for finished runs (loom gc)
webapp/                     # React SPA served by loom serve
web/design/                 # design-token source (tokens.css, preview.html)
pipelines/                  # curated pipeline registry entries
references/                 # reference registry (registry.yaml)
examples/                   # synthetic RNA-seq fixture + minimal nf-core dataset
papers/                     # paper manifests for reproducibility runs
docs/                       # API reference and generated route index, paper reproducibility, runbook
benchmarks/                 # synthetic example fixtures
ci/                         # standalone guard scripts used by CI (forbidden deps, API index)
.github/                    # regression workflow (SHA-pinned actions) and Dependabot config
tests/                      # pytest suite
Dockerfile                  # multi-stage image: SPA build, JVM + Nextflow, Python runtime
docker-compose.yml          # api + worker
docker-compose.reproduce.yml# overlay for paper reproduction (Docker socket, path parity)
Makefile                    # init / up / down / logs / check / open / test / lint
```

---

## Known limitations

- **References need pinning** — `loom references pin/verify` records real `sha256` checksums
  ([docs/references-pinning.md](docs/references-pinning.md)); until an operator pins them, runs that
  require a reference are blocked. The agent can pin one from a session with `pin_reference`.
- **No object storage** — only the local artifact store; MinIO/S3 is not implemented.
- **SQLite, one writer plus a reader pool** — [`loom/store/`](loom/store/) keeps one write
  connection guarded by a process-local re-entrant lock, plus a bounded pool of per-thread
  read-only connections (WAL lets readers run without waiting on the writer). WAL lets the compose
  `api` + `worker` pair share the file, but this does not scale to many processes; a production
  deployment needs a real DBMS.
- **WAL with `synchronous=NORMAL`** — the store commits once per event/append, so it runs WAL with
  `synchronous=NORMAL` instead of SQLite's `FULL`: a power loss or hard reboot can lose the last
  committed transactions while the database itself stays consistent. Artifact files on disk are
  unaffected — the pragma only changes how the database journal is fsynced.
- **Process sandbox by default** — generated code runs in an isolated process with resource limits
  and an audit hook. `LOOM_SANDBOX_BACKEND=container` runs it in a Docker container (`--network none`,
  fail-closed when Docker is absent); images without the data stack need `LOOM_SANDBOX_IMAGE`.
- **Pilot is single-user** — no roles or RBAC; `LOOM_ACTOR` is attribution, not authentication.
- **The audit seal is a second file** — `<LOOM_DB_PATH>.audit-key` holds the HMAC key, so back up the
  database and the key together: a database restored without it verifies as "key missing", and a
  rotated key makes the existing rows unverifiable. The chain cannot see the newest rows being
  deleted, and an attacker holding both files can recompute it.
- **No outbound notifications** — the in-app inbox and badge are the contract; email/Slack/webhooks are
  not implemented. Auto-cancel of a *run* on its wall-clock timeout is opt-in and off by default
  (`LOOM_RUN_TIMEOUT_SECONDS`, unset means no limit).
- **Two agent pauses expire** — an unanswered effect approval or agent question is declined after
  `LOOM_AGENT_APPROVAL_TIMEOUT_MIN` (default 30 minutes, `0` disables the sweep) and the drive
  resumes with the denial. The four graph gates and the recovery pauses (interrupted run, unknown exit
  code, QC verdict, admission) never expire.
- **Uploads are pipeline inputs only through promotion** — `POST /uploads/promote` moves the session's
  uploads into `<upload_root>/<session>/data` and sets it as `data_dir`; that works without a
  `LOOM_DATA_ROOTS` mount because the path is app-owned and containment-checked. A directory picked
  from the data picker still needs a configured mount, and promotion is refused once the session
  started (point a new session at the data instead).
- **Shell off by default** — the agent's `bash` tool is gated by `LOOM_AGENT_SHELL` (`ask` requires an
  operator approval per command, `on` allows non-hardline commands); provably read-only commands
  (`ls`, `grep`, `samtools flagstat`, `seqkit stats`, `bcftools stats`, ...) run without asking, and
  "allow for the session" grants a scope (a database, the workspace) rather than one exact call.
  Every executed command is journaled into the run record and the RO-Crate. R code follows the same
  gate: a `#!R` block runs `Rscript` under the sandbox policy, off by default and fail-closed without
  a wrapper.
- **One execution path** — there is no runtime switch: interactive sessions run the agent loop and
  an explicit manifest or chain runs the deterministic PlanService driver.
- **Explore self-checks are not wired** — `loom/provenance/verify/` (structural checks, MultiQC
  metric extraction, range rules) is written and tested but imported by no production module, so no
  run publishes its `pass|warn|review` bundle yet. The pilot spec
  ([`docs/pilot.md`](docs/pilot.md)) marks the related artifacts as plan.
- **Not implemented** — pipeline chaining (`follow_up` must be `null`), a real-paper tool-defaults
  registry, an embedding-retrieval selector, OAuth, DOI minting, diagnostic reports, threshold
  calibration, an R SDK, Postgres-backed workflows, and cloud executors
  with a cloud work dir (AWS Batch/S3 — Slurm on a shared FS works, see the
  [nf-core runbook](docs/nf-core-runbook.md)).

---

## Roadmap

**Near term**

- Pin real `sha256` values and `source_release` entries in the reference registry.
- Validate the remaining core pipelines against their pinned nf-core revisions.
- Finish the first real-provider end-to-end run and publish its evidence.
- Fix the pruning digest for JSON observations and add a hard total context budget.
- Add a `LOOM_PRUNING` toggle and report `json_parse_success_rate`.

**Later**

- Verdict for runs without `ground_truth` (unverified/inconclusive instead of no verdict).
- Postgres-backed durable workflows and multi-process scale-out.
- MinIO/S3-compatible artifact store.
- Container-per-run sandbox for generated code.
- Custom web client polish, an R SDK, report export with DOI, threshold calibration.
- Pipeline chaining with artifact passing.
- Embedding-retrieval selector once the registry grows beyond ~20 pipelines.
- MCP HTTP/SSE transport for lab equipment and local LLM planning (Ollama).
- Reproduce third-party papers and maintain a tool-defaults registry.

---

## Documentation

- [`docs/pilot.md`](docs/pilot.md) — the pilot contract: data-first explore, reference tiers,
  decision/refusal, verification, and the acceptance scenarios.
- [`docs/api.md`](docs/api.md) — curated HTTP API reference: request/response shapes, auth flow,
  SSE and errors for the routes clients actually use.
- [`docs/api-index.md`](docs/api-index.md) — generated inventory of every route (method, path,
  handler, auth). Regenerated by `ci/check_api_docs.py`; CI fails when it is stale.
- [`docs/paper-reproducibility.md`](docs/paper-reproducibility.md) — reproducing a published paper end
  to end.
- [`docs/nf-core-runbook.md`](docs/nf-core-runbook.md) — real nf-core runs and their resource envelope.
- [`webapp/README.md`](webapp/README.md) — SPA commands, layout and visual/a11y checks.
- [`examples/synthetic-rnaseq/README.md`](examples/synthetic-rnaseq/README.md) — the deterministic
  fixture and how to regenerate it.
- [`examples/nfcore-rnaseq-mini/README.md`](examples/nfcore-rnaseq-mini/README.md) — a tiny real
  nf-core dataset.
- [`pipelines/qc-fastq/README.md`](pipelines/qc-fastq/README.md) and
  [`pipelines/rnaseq-de-rice/README.md`](pipelines/rnaseq-de-rice/README.md) — pipeline entries.

---

## License and attribution

Apache License 2.0 — see [`LICENSE`](LICENSE). The agent core is derived from
[Biomni](https://github.com/snap-stanford/biomni); see [`NOTICE`](NOTICE) for the attribution details.

Copyright 2026 Loom contributors.
