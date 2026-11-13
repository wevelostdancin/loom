# Loom HTTP API

`loom serve` exposes a JSON API used by the browser SPA, the CLI runner and any external client. The
reference below is grouped by resource. All examples assume the default local deployment
(`http://localhost:8000`).

This is the **curated** reference: the routes clients actually use, with request/response shapes and
examples. The exhaustive inventory of every route (method, path, handler, auth) is generated into
[`docs/api-index.md`](api-index.md) by `ci/check_api_docs.py`; CI fails when that file is stale, so a
new route cannot silently go undocumented.

- [Authentication](#authentication)
- [Conventions](#conventions)
- [Typical flow](#typical-flow)
- [System endpoints](#system-endpoints)
- [Authentication endpoints](#authentication-endpoints)
- [Pipeline registry](#pipeline-registry)
- [Sessions](#sessions)
- [Research corpus and topics](#research-corpus-and-topics)
- [Session evidence](#session-evidence)
- [Batches](#batches)
- [Pilot operations](#pilot-operations)
- [Server-sent events](#server-sent-events)
- [Errors](#errors)

---

## Authentication

Three transports are accepted, with identical permissions:

| Transport | Header / cookie | Used by |
|---|---|---|
| Bearer token | `Authorization: Bearer <LOOM_API_TOKEN>` | CLI, scripts, API clients, curl |
| Password session | `loom_login=<expires>.<signature>` (HttpOnly, SameSite=Lax) | the browser SPA after a username/password login |
| Launch-link session | `loom_session=<opaque>` (HttpOnly, SameSite=Strict) | a `/#token=…` launch link, exchanged once via `POST /auth/session` |

`GET /health` and `GET /ready` are always open, and so are the authentication routes (`/auth/me`,
`/auth/login`, `/auth/setup`, `/auth/password`, `/auth/session`, `/auth/logout`) and — in a
password-only deployment, i.e. without `LOOM_API_TOKEN` — the interactive docs (`/docs`, `/redoc`,
`/openapi.json`). Every other API route
requires one of the transports when a credential is configured
(`LOOM_API_TOKEN` and/or `~/.loom/auth.json`); a missing or wrong credential returns `401` — unless the
caller is loopback, which never needs one (next paragraph). The static shell of the web UI is served
open as well, so a browser can load the login form; it carries no data.

**Loopback is open.** A request from `127.0.0.1` or `::1` needs no credential at all (spec §3.2), so
the operator's own machine works without a login. Only a network client has to authenticate.

**A same-host reverse proxy can defeat the loopback rule.** The check uses the client address uvicorn
reports, and uvicorn trusts `X-Forwarded-For` from a loopback peer (`FORWARDED_ALLOW_IPS` defaults to
`127.0.0.1,::1`). A proxy that forwards the header therefore keeps the real address and the login
requirement, but one that does not — a bare TLS/TCP forwarder, or nginx without
`proxy_set_header X-Forwarded-For` — makes every external client arrive from `127.0.0.1`: all of them
get open mode and skip the credential check. Do not deploy Loom behind such a proxy unless it forwards
the client address or authenticates the caller itself.

**Password login.** The account is created in the browser on the first visit when the deployment runs
with `LOOM_SETUP=1` (`POST /auth/setup`, next paragraphs), or from a terminal with `loom set-password`
(it writes `~/.loom/auth.json`, a scrypt hash, mode 0600). `loom serve` generates a one-time password
and prints it once only when that file is absent and setup mode is off. The file is authoritative at
runtime: the server compares its mtime/size on every request and reloads, so a
`docker compose exec api loom set-password` reset takes effect immediately, without a restart, and the
old password stops working at once.

```bash
curl -s -X POST http://localhost:8000/auth/login \
  -H 'Content-Type: application/json' \
  -d '{"username":"pilot","password":"<password>","remember":true}' -c cookies.txt

curl -s -b cookies.txt http://localhost:8000/auth/me
curl -s -b cookies.txt http://localhost:8000/pipelines
```

`remember: true` sets a 30-day `Max-Age`; without it the cookie is a session cookie that dies with the
browser. The cookie is signed with a key derived from the stored hash: it survives a server restart and
stops working when the password changes. An unknown user and a wrong password get the same
`401 {"detail":"invalid credentials"}` and the same scrypt time, so the answer does not reveal which
accounts exist. After five failed attempts from one source address within a minute the endpoint
answers `429 {"detail":"too many attempts"}` with a growing `Retry-After` (2 s, 4 s, … capped at 300 s).

`POST /auth/logout` drops both cookies (idempotent).

**Token paste is gone.** The login form accepts a username and a password only. Token deployments (the
compose stack, for example) still authenticate a browser with a launch link: `/#token=…` is read by the
SPA and exchanged through `POST /auth/session`; the fragment never reaches the server or its logs. On a
cookie-authenticated request that changes state (anything but `GET`/`HEAD`/`OPTIONS`), a cross-site
request (mismatched `Origin`/`Host`, or `Sec-Fetch-Site` other than `same-origin`/`none`) is rejected
with `403`.

**Open mode.** Without any credential, every endpoint is open. `loom serve` only allows that on a
loopback bind; a non-loopback bind fails at startup unless a bearer token or a password file exists, or
`LOOM_SETUP=1` (setup mode) or `LOOM_ALLOW_INSECURE_BIND=1` is set (both log a warning). Setup mode is
the one case where a credential-less network caller is reachable by design: there a data route answers
`401 {"detail":"authentication is not configured yet"}` and `/auth/me` reports `setup_required: true`,
while loopback stays open (next paragraph). The insecure-bind opt-out keeps its documented open
contract instead — it is the operator saying "no authentication here, I know".

---

## Conventions

- Request and response bodies are JSON (`Content-Type: application/json`), except reports, artifacts
  and export zips.
- Every response carries `X-Request-ID`; the id is attached to the JSON logs emitted while the request
  is processed.
- Timestamps are ISO-8601 UTC strings.
- Errors use `{"detail": "..."}` from FastAPI unless the endpoint documents a different shape.
- Endpoints that mutate state require the shared auth dependency even in open mode (the dependency is
  satisfied trivially there).

---

## Typical flow

```bash
BASE=http://localhost:8000
H='Content-Type: application/json'
A='Authorization: Bearer <token>'        # omit on loopback (or in open mode)

# 1. create a session
SID=$(curl -s -X POST $BASE/sessions -H "$H" -H "$A" -d '{}' \
      | python -c 'import sys,json; print(json.load(sys.stdin)["session_id"])')

# 2. submit a task, or an analysis.yaml payload
curl -s -X POST $BASE/sessions/$SID/task -H "$H" -H "$A" \
  -d '{"task_text":"Differential expression for rice stress RNA-seq"}'

# 3. stream events (reconnect with Last-Event-ID or ?after=<seq>)
curl -N $BASE/sessions/$SID/events -H "$A"

# 4. inspect and resolve a human gate
curl -s $BASE/sessions/$SID/pending -H "$A"
curl -s -X POST $BASE/sessions/$SID/approve -H "$H" -H "$A" \
  -d '{"type":"manual_review","content":null}'

# 5. collect evidence
curl -s $BASE/sessions/$SID/report -H "$A"
curl -s $BASE/sessions/$SID/verdict -H "$A"
curl -s $BASE/sessions/$SID/cost -H "$A"
curl -s $BASE/sessions/$SID/export -H "$A" -o loom-$SID.zip
```

---

## System endpoints

| Method | Path | Description |
|---|---|---|
| GET | `/health` | liveness; always `200`, open |
| GET | `/ready` | readiness: Nextflow version, LLM credential, writable SQLite; `503` on failure, open |
| GET | `/metrics` | Prometheus text exposition computed from the durable store |
| GET | `/system/version` | `{version, commit, started_at, deploy}`: what this process runs |
| POST | `/system/drain` | `{draining, active_sessions}`: maintenance on, wait for active runs |
| GET | `/system/update` | update check: `{supported, available, image, current_digest, latest_digest, checked_at, reason, detail}` |
| POST | `/system/update` | drain, then start a container update; `202` or `409`/`503`/`500` with the reason |
| GET | `/system/update/status` | updater phase: `{state, started_at, finished_at, detail, target_digest, previous_digest}` |

`/ready` returns `{"status":"ok","nextflow":"24.10.0","llm":"ok","sqlite":"ok"}` on success. A `503`
names the failing dependency in `detail`.

`/metrics` exports:

```
loom_sessions_total{status="pending|running|waiting_hitl|done|failed|cancelled"}
loom_run_duration_seconds_sum
loom_run_duration_seconds_count
loom_session_errors_total
```

### Version and updates

`GET /system/version` reports the running version, the commit (the checkout's HEAD, or the image's
`LOOM_GIT_SHA` build label in a container), the process start time and the deployment shape
(`native`, or `docker` when `LOOM_DEPLOY=docker`). No secrets are included.

**Native deployments** update on the host: `loom update` (a thin wrapper) or `bash scripts/update.sh`.
It drains through `POST /system/drain`, snapshots the SQLite database (rotation keeps five), runs
`git pull --ff-only` and `uv sync --frozen`, then `npm ci` + `npm run build` for the SPA (reported as
`::step webapp` and `::step webapp-dist`). The restart is a separate step — `scripts/loom-serve.sh` or
systemd — and the `commit` above changes only after it.

**Docker deployments** update through the compose `updater` sidecar (the same image, running
`loom update-agent`), which owns the Docker socket and is reachable only on the compose network:

- `GET /system/update?refresh=1` asks the sidecar to compare the running image id with the
  `linux/<arch>` manifest on the registry (`docker manifest inspect`). `supported` is false for a
  native checkout (`reason: "native"`) or when no updater is configured (`reason: "not-configured"`);
  `available` is `null` when the probe itself failed — unknown is never reported as "up to date".
- `POST /system/update` drains exactly like `/system/drain`, then asks the sidecar to pull the image
  and recreate `api`/`worker` with `docker compose -p loom ... up -d --no-deps`; it answers `202`
  before the containers restart. A failed drain or an unreachable sidecar lifts maintenance again
  (`500`/`503` with the reason). The updater parks the previous image as `loom-rollback:previous` and
  restores it when the new api does not answer `/health` in time.
- `GET /system/update/status` reads the sidecar's state file from the shared data volume: `idle`,
  `pulling`, `restarting`, `verifying`, `done`, `failed` or `rolled_back`, with `started_at`,
  `finished_at`, `updated_at`, `detail`, `target_digest` and `previous_digest`.

The SPA's Settings → «Обновление» section drives this flow and is the only update entry point;
applying is always a confirmed click, never automatic. A private GHCR package needs
`LOOM_GHCR_USER`/`LOOM_GHCR_TOKEN` (a token with `read:packages`) for the updater container: the
host's `docker login` is not visible inside it.

`POST /system/drain` turns maintenance on (new sessions get `503` until the process restarts) and waits
up to `LOOM_DRAIN_TIMEOUT_S` (default 300 s) for active runs; runs still going at the deadline are
stopped through the normal cancel path and `active_sessions` reports how many. Durable recovery
re-drives them after the restart. The flag stays on: the caller is expected to update and restart next.

---

## Authentication endpoints

| Method | Path | Description |
|---|---|---|
| GET | `/auth/me` | `{ok, authenticated, open_mode, auth_required, setup_required, password_login, username, cookie, mode, actor}` |
| POST | `/auth/setup` | first-run account: `{"username","password"}` → `201` + HttpOnly cookie (`409` once configured) |
| POST | `/auth/password` | change the password: `{"current_password","new_password"}` → `200` + fresh cookie (`401` wrong current) |
| POST | `/auth/login` | password login: `{"username","password","remember"}` → `200` + HttpOnly cookie |
| POST | `/auth/session` | exchange the launch token for the session cookie (`{"token": "..."}`) |
| POST | `/auth/logout` | drop both cookies (idempotent) |

`/auth/me` reports `open_mode: true` when the request comes from loopback, and for every caller while
no credential is configured at all — then `authenticated` is `true` and no login is needed. In setup
mode a network caller without a credential is the exception: `open_mode: false`, `setup_required: true`,
`authenticated: false`. `setup_required` is true only while no password account and no `LOOM_API_TOKEN`
exist and the caller is not in open mode, so the SPA shows the first-run screen exactly once.
`password_login` is true once a password account exists, which is what makes the settings dialog offer
"change password". `auth_required` is `true` for a network client without a valid session. `username` is
filled only for a valid password cookie. `mode: "pilot_single_user"` states the pilot has one trusted
operator and no RBAC roles.

`/auth/login` answers `401 {"detail":"invalid credentials"}` for both an unknown user and a wrong
password (identical status, body and headers), and `429 {"detail":"too many attempts"}` with a
`Retry-After` header once the per-source limit is exceeded. The password and its hash never appear in
any response. `/auth/session` remains the launch-link path for token-only deployments and is
unnecessary for password logins.

**First-run setup.** `POST /auth/setup` is the only unauthenticated write: it creates the one account
from the first-run screen and signs the caller in. It is impossible once configured — a password account
or `LOOM_API_TOKEN` answers `409 {"detail":"authentication is already configured"}`, and the file itself
is created exclusively, so a race cannot overwrite an account — and it validates before writing (`400`
for an empty username or a password shorter than 8 characters). It shares the per-source throttle
(`429`). The setup window is the operator's responsibility: until the first account exists the port is
unauthenticated, which is why the compose file publishes it on host loopback only and `loom serve` warns
about it.

**Changing the password.** `POST /auth/password` takes `{"current_password","new_password"}`, verifies
the current one (`401 {"detail":"invalid current password"}` when wrong), requires at least 8 characters
for the new one (`400`), and answers `409 {"detail":"password login is not configured"}` in a token-only
or open-mode deployment with no account. A success writes a freshly salted scrypt record and sets a new
login cookie; the previous cookies are signed with the stored hash, so they stop verifying immediately
while the caller stays signed in. Both routes use the same per-source throttle as `/auth/login`.

---

## Pipeline registry

| Method | Path | Description |
|---|---|---|
| GET | `/pipelines` | full registry listing, including optional and draft entries, plus loader errors |
| GET | `/pipelines/catalog?q=` | curated nf-core discovery: known release, analysis type, installed flag; never selects |
| POST | `/pipelines/requests` | request an nf-core pipeline → draft with `tier: optional`, `status: draft` (`201`) |
| POST | `/pipelines/{name}/approve` | approve a reviewed draft; it stays optional |
| POST | `/pipelines/{name}/promote` | add an approved optional pipeline to the core tier |
| GET | `/pipelines/{name}/estimate` | historical runtime estimate for an installed pipeline |

A pipeline is visible to the agent only when `tier: core` **and** `status: approved`. Requesting a pipeline
never makes it selectable automatically; approval and promotion are two separate human decisions.

---

## Sessions

| Method | Path | Description |
|---|---|---|
| POST | `/sessions` | create a session → `{"session_id"}` (`201`) |
| POST | `/sessions/{id}/task` | submit `task_text` or `analysis_yaml`; enqueues the session |
| POST | `/sessions/{id}/messages` | follow-up turn of a finished agent session: `{"task_text": "..."}` |
| PATCH | `/sessions/{id}/hitl` | HITL toggle mid-session: `{"profile": "smart"\|"manual"}`; `400` for an Explore session (its profile is `free`) |
| GET | `/sessions` | session browser: `status`, `q`, `limit`, `offset` → `items` + `total` |
| GET | `/sessions/{id}` | session header in one call: pending, verdict, cost, artifacts, `last_seq` |
| GET | `/sessions/{id}/state` | cheap status + `last_seq` poll (reconnect cursor) |
| GET | `/sessions/{id}/journal` | bounded event replay (`after`, `limit`) — the SPA's replay path |
| GET | `/sessions/{id}/events` | SSE stream: live events, replay, keep-alive |
| GET | `/sessions/{id}/pending` | current HITL point, or `null` |
| POST | `/sessions/{id}/approve` | approve the pending gate: `{"type": "...", "content": null}` |
| POST | `/sessions/{id}/reject` | reject with a comment: `{"type": "...", "comment": "..."}` |
| POST | `/sessions/{id}/cancel` | cancel a pending/waiting/running session; terminal sessions are returned unchanged |
| POST | `/sessions/{id}/runs/{run_id}/cancel` | stop one open run of this session (SIGTERM → SIGKILL, launch lock cleared only after a confirmed death); audited, `409` when refused |
| POST | `/sessions/{id}/runs/{run_id}/accept` | accept a `verified_without_exit_code` run: terminal, exit code stays `null`, a `warning` (`exit_code_unknown`) event is published; audited, `409` when refused |

## Skills

| Method | Path | Description |
|---|---|---|
| GET | `/skills` | catalog: source, enabled, pipelines, path |
| POST | `/skills` | create a user skill (writes `~/.loom/skills`) |
| GET | `/skills/{name}` | one skill with its body |
| PUT | `/skills/{name}` | update a user skill |
| PATCH | `/skills/{name}` | `{"enabled": false}` — hide from the agent without deleting |
| DELETE | `/skills/{name}` | move a user skill to `.trash` |

`POST /sessions/{id}/approve` carries the gate-specific body: a pipeline choice needs
`{"pipeline": "<name>"}`, and accepting a run whose exit code was lost needs
`{"accept_unverified_exit": true}` (the API refuses a bare approve). Approving an `interrupted_run`
pause is refused while its launch record says the process is live or unattributable.

`POST /sessions` accepts an optional body; `{}` is enough for an agent session. `POST /task` accepts
exactly one of:

```json
{"task_text": "Differential expression for rice stress RNA-seq"}
```

```json
{"analysis_yaml": "schema_version: 1\npipeline: qc-fastq\n..."}
```

The agent path is driven by `pipeline: null` in the manifest **plus** `task_text`; the task is not a
YAML field. Invalid manifests are rejected synchronously with `422`.

### Agent run mode and the HITL preset

`agent_mode` is the run mode: `auto` (the agent works on its own) or `explore` (the research path).
The deprecated `agent_mode: "manual"` input is removed: the manual preset is a `hitl_profile` of Auto,
switched with `PATCH /sessions/{id}/hitl`.

`PATCH /sessions/{id}/hitl` switches the preset of an Auto session while it runs: the fact is written
immediately and a drive reads it at every step boundary, so the change applies from the next step.
`smart` (the default) asks only when the agent is genuinely blocked; `manual` stops after every step.
Explore sessions run the `free` preset (no forced questions inside the workspace) and the route
answers `400` for them.

Session statuses: `pending`, `running`, `waiting_hitl`, `done`, `failed`, `cancelled`.

### Run mode and the HITL toggle

`POST /sessions` and `POST /sessions/{id}/task` take `agent_mode`:

| Value | Meaning |
|---|---|
| `auto` | the agent works on its own; the HITL toggle says how much it asks |
| `explore` | a Loom Explore research session (autonomy profile `free`) |

`manual` is a preset of Auto, not a mode: send `agent_mode: "auto"` and toggle the profile instead.
Session payloads expose the current preset as `hitl_profile` (`smart` by default, `manual` after the
operator turns the toggle on); `PATCH /sessions/{id}/hitl` writes the new preset as a session fact,
effective from the next step. An Explore session runs the `free` profile and refuses the toggle with
`400`.

---

## Research corpus and topics

The research corpus is the durable knowledge layer of Loom Explore: typed entities (papers, claims,
datasets, methods, algorithms, hypotheses, experiment notes) with the provenance each kind requires. A
claim names the paper it came from and the locator it was read at; an algorithm names the artifact and
its `sha256`. A topic is the stable thread over a series of sessions; its corpus is the union of its
sessions' corpora plus the entities attached to the topic directly.

| Method | Path | Description |
|---|---|---|
| POST | `/corpus/topics` | create a topic: `{"title": "...", "question": "..."}` (`201`) |
| GET | `/corpus/topics` | topics with counters `counts.{papers,claims,algorithms,hypotheses}` |
| GET | `/corpus/topics/{id}/entities` | the topic corpus, optionally filtered by `kind` |
| POST | `/sessions/{id}/topic` | link a session to a topic: `{"topic_id": "..."}` |
| GET | `/sessions/{id}/report/research` | the research report (Markdown; `404` without corpus entities) |
| GET | `/corpus/promotions` | the approval queue: proposals of one session (`session_id`, `status=pending` by default) |
| POST | `/corpus/promote/{proposal_id}/approve` | approve a `promote` proposal: the algorithm becomes a skill, pipeline or chain step; a pipeline promotion also copies the script next to the manifest after verifying its `sha256` |

The research report is a projection of the corpus and the ledger, never of the model's text: sections
are Вопрос → Что прочитано → Синтез → Гипотезы → Эксперименты → Алгоритмы → Источники, synthesis
statements carry `[C12]` markers and the Источники section maps each marker to its paper, locator and
quote. Promotion is the one mandatory human decision of the loop: an unapproved proposal changes
nothing and the algorithm stays in the corpus. A `pipeline` promotion refuses before a human is asked
when the recorded artifact is unreadable or its `sha256` no longer matches, and on approval writes the
manifest plus the script itself beside it in the registry.

---

## Session evidence

| Method | Path | Description |
|---|---|---|
| GET | `/sessions/{id}/report` | Markdown provenance report (`404` until generated) |
| GET | `/sessions/{id}/verdict` | structured verdict (`404` until computed) |
| GET | `/sessions/{id}/cost` | token counts per provider + `compute_seconds` |
| GET | `/sessions/{id}/artifacts` | artifact references with size and on-disk presence: the registered artifacts (`kind` = `report`, `ro_crate`, …) plus the run workspace files (`kind` = `workspace`, keys relative to the workspace, at most 500 items in total) |
| GET | `/sessions/{id}/artifacts/{key}` | download one registered artifact; keys are restricted to `runs/{id}/…`. A `workspace` key is served by `/sessions/{id}/workspace/{key}` and answers `404` here |
| GET | `/sessions/{id}/export` | portable zip: report, verdict, session, analysis, audit, RO-Crate, trace, workspace (plots/logs/outputs), journal, README, SHA-256 manifest; streamed from a temp file |

Artifacts are written under `LOOM_ARTIFACT_ROOT` with keys `runs/<session_id>/<name>`:
`report.md`, `ro-crate-metadata.json`, `verdict.jsonld`, `interventions.jsonld`, Nextflow trace and
declared outputs. `report.md` is plain Markdown; the export zip is the portable copy of it.

---

## Uploads

Browser uploads belong to one session and live under `<upload_root>/<session>/`. A file is sent in
resumable chunks: the server keeps the acknowledged bytes in a hidden partial file, and the client
asks for the offset before continuing, so a dropped connection never restarts a multi-gigabyte file
from zero.

| Method | Path | Purpose |
|---|---|---|
| POST | `/uploads?session_id&name` | single-stream upload (raw body); `replace` or `X-Loom-Replace: 1` overwrites |
| GET | `/uploads/status?session_id&name` | `{received, complete, size, sha256}` — the offset to resume from |
| POST | `/uploads/chunk?session_id&name&offset&total` | append one chunk (raw body); a wrong offset answers `409` naming the real one |
| POST | `/uploads/complete?session_id&name&sha256&total` | verify the assembled digest and rename the file into place; idempotent |
| POST | `/uploads/promote?session_id` | move the uploads into `<upload_root>/<session>/data` and set it as `data_dir` |
| GET | `/uploads?session_id` | the session's files with size, mtime and detected kind |
| GET | `/uploads/{session_id}/{name}` | download one file |
| GET | `/uploads/{session_id}/{name}/preview?limit` | JSON preview (table, VCF, FASTA, text, structure) |
| DELETE | `/uploads?session_id&name` | move one file into the session trash |

Promotion is refused (`409`) once the session started: point a new session at the data instead. The
data directory needs no `LOOM_DATA_ROOTS` entry — it is an app-owned path and goes through the same
containment check as every upload.

## Batches

| Method | Path | Description |
|---|---|---|
| POST | `/batch` | create a batch from a list of `analysis.yaml` payloads (`201`) |
| GET | `/batch/{id}` | batch status counts |
| GET | `/batch/{id}/items` | batch elements (`session_id` + status) |
| POST | `/batch/{id}/cancel` | cancel unfinished batch elements |
| GET | `/batches` | recent batches with per-status counts (`limit`) |

Batch items run at lower priority than interactive sessions in the queue worker.

---

## Pilot operations

| Method | Path | Description |
|---|---|---|
| GET | `/pilot` | pilot contract: actor, mode, data roots, sandbox and preflight-QC settings |
| GET | `/inbox` | runs waiting for a human (oldest first, with age) plus finished-job notices; `waiting` counts decisions only |
| POST | `/inbox/notifications/{id}/dismiss` | dismiss one notice (job done, schedule fired); `404` when already gone |
| POST | `/inbox/clear?session_id=` | dismiss every notice, or only one session's notices |
| GET | `/export/all` | one zip with every session's package and an index; built from temp files, not RAM |
| GET | `/audit` | attributed human actions, newest first (`session_id`, `limit`) |
| GET | `/audit/verify` | verify the HMAC chain of the audit journal: `ok`, `checked`, `broken_at`, `reason`, `key_present` |
| GET | `/data/roots` | configured mounted roots and their contents |
| GET | `/data/browse?root=&path=` | directory listing inside a configured root (containment enforced) |
The audit journal is tamper-evident. Every row carries an HMAC-SHA256 over its own fields and the
previous row's hash, keyed by a 32-byte secret created on the first audit write at
`<LOOM_DB_PATH>.audit-key` (mode `0600`; the key is never stored in the database). `GET /audit/verify`
walks the chain in id order and reports the first row that no longer matches (`broken_at`); a missing
or unreadable key file is reported as `ok: false`, never as a clean journal. The same verdict is
available offline as `loom audit verify`, which exits non-zero when the chain is broken. Opening a
database never seals audit rows: a stripped journal is indistinguishable from one written before the
chain existed, so a pre-chain journal is accepted once, explicitly, with `loom audit seal`. Until
then, an endpoint that has to write an audit row answers `503` (`detail` names the fix) rather than
recording an action it cannot attest. This is tamper-evidence, not tamper-proofness: an attacker who
holds both the database and the key file (or can delete the key file) can recompute the chain, and
deleting the newest rows is invisible without an external anchor (a published head hash or a copy of
the journal).

There are no public share links: `GET /sessions/{id}/export` is the portable, account-free way to hand
a run to someone else.

Disk is reclaimed by `loom gc [--days N] [--apply] [--envs]` (a dry run by default): it deletes only
the Nextflow work directories of finished runs, or with `--envs` the environments no session
references, and never touches the session, its report, the RO-Crate, the corpus, the notebooks or the
transcript. The environment manager's own package cache (`MAMBA_ROOT_PREFIX`, `/data/mamba` in the
image) is not part of `loom gc`: it keeps every downloaded package and grows to gigabytes, so
reclaim it with `micromamba clean --all --yes` (or `--packages --tarballs`).

---

## Server-sent events

`GET /sessions/{id}/events` streams one event per message:

```
event: stage
id: 42
data: {"stage":"plan","status":"done"}
```

- `retry: 3000`, `Cache-Control: no-store`, `X-Accel-Buffering: no`;
- replay from a cursor with `?after=<seq>` or the standard `Last-Event-ID` header;
- the stream ends after the session reaches a terminal status;
- a keep-alive comment is sent while the run is idle.

Event kinds: `stage`, `agent_step`, `pipeline_progress`, `plan_compiled`, `intervention`,
`hitl_pending`, `hitl_resolved`, `profile_report`, `verdict`, `error`, `warning`, `done`,
`recovery_started`, `recovery_adopted`, `recovery_resumed`, `recovery_hitl`, `answer_delta`,
`corpus_summary`, `assistant`, `user_message`, `tool_started`. The `verdict` payload carries
`authoritative: true|false`, matching the run mode. `hitl_resolved` carries `{"decision": …}`
(`approve`, `reject`, `rewind`, `resume` or `cancel`) and only means the badge can be
refreshed; `user_message` is the operator's own turn, `assistant` the model's words before
its tools, `tool_started` the call that is about to run, `answer_delta` one streamed chunk of
the final answer.

`plan_compiled` carries `{"plan_id", "revision", "steps": [{"id", "pipeline", "kind", "needs"}]}`
and is published once per announced plan, before its first step runs (repair revisions of a
running plan are not announced; they appear as `intervention`). The step `id` is the
same identifier `pipeline_progress.step` reports, so a client can move one plan row per report.

`pipeline_progress` for a planned run carries exactly
`{"step", "status", "completed_steps", "total_steps", "percent"}`; a skipped or failed step still
counts as completed, so the bar never stalls on a branch that cannot run. A Nextflow trace row
carries `process` / `tag` / `percent_cpu` instead. `warning` carries
`{"code": "exit_code_unknown", "run_id", "actor", "message"}` when a run is accepted without an
exit code; `recovery_*` narrates what a restart found and settled.

The SPA uses `GET /journal` for the initial replay and then the SSE stream for live updates.

---

## Errors

| Code | Meaning |
|---|---|
| `400` | empty username or a password shorter than 8 characters on `/auth/setup` and `/auth/password` |
| `401` | missing or invalid credential; a credential-less network caller in setup mode; a wrong current password |
| `403` | cross-site request on the cookie auth path |
| `404` | unknown session, artifact or corpus entity |
| `409` | HITL mismatch, nothing pending, batch/pipeline state conflict, promotion state conflict; setup already configured, no password account to change |
| `422` | invalid body, unknown status filter or invalid manifest |
| `429` | too many credential attempts from one source address (`Retry-After` header) |
| `503` | registry unavailable, Nextflow/LLM/SQLite not ready, fixture missing, or an audited action that cannot be recorded (missing/corrupt audit key, unsealed journal — run `loom audit verify`) |

Every response includes `X-Request-ID`; include it when reporting a problem.
