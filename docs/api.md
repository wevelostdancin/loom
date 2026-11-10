# Loom HTTP API

`loom serve` exposes a JSON API used by the browser SPA, the CLI runner and any external client. The
reference below is grouped by resource. All examples assume the default local deployment
(`http://localhost:8000`).

- [Authentication](#authentication)
- [Conventions](#conventions)
- [Typical flow](#typical-flow)
- [System endpoints](#system-endpoints)
- [Authentication endpoints](#authentication-endpoints)
- [Pipeline registry](#pipeline-registry)
- [Sessions](#sessions)
- [Research corpus and topics](#research-corpus-and-topics)
- [Session evidence](#session-evidence)
- [Assistant](#assistant)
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

`GET /health` and `GET /ready` are always open, and so are the login routes (`/auth/me`,
`/auth/login`, `/auth/session`, `/auth/logout`), the read-only share pages (`/share/*`) and — in a
password-only deployment, i.e. without `LOOM_API_TOKEN` — the interactive docs (`/docs`, `/redoc`,
`/openapi.json`). Every other API route requires one of the transports when a credential is configured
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

**Password login.** Set the password once with `loom set-password` (it writes `~/.loom/auth.json`, an
scrypt hash, mode 0600). `loom serve` generates a one-time password and prints it once when that file
is absent:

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
`LOOM_ALLOW_INSECURE_BIND=1` is set (logged as a warning).

---

## Conventions

- Request and response bodies are JSON (`Content-Type: application/json`), except reports, artifacts,
  export zips and the share pages.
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

# 2. submit a selector task, or an analysis.yaml payload
curl -s -X POST $BASE/sessions/$SID/task -H "$H" -H "$A" \
  -d '{"task_text":"Differential expression for rice stress RNA-seq"}'

# 3. stream events (reconnect with Last-Event-ID or ?after=<seq>)
curl -N $BASE/sessions/$SID/events -H "$A"

# 4. inspect and resolve a human gate
curl -s $BASE/sessions/$SID/pending -H "$A"
curl -s -X POST $BASE/sessions/$SID/approve -H "$H" -H "$A" \
  -d '{"type":"approve_plan","content":null}'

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
| GET | `/system/update-check` | `{update_available, behind_count, remote_commit, local_commit, remote_date, checked_at, ui_update_supported}`: is `origin/main` ahead |
| POST | `/system/drain` | `{draining, active_sessions}`: maintenance on, wait for active runs |
| POST | `/system/update` | `{ok, steps, error}`: snapshot, fast-forward, sync, then exit for the wrapper |

`/ready` returns `{"status":"ok","nextflow":"24.10.0","llm":"ok","sqlite":"ok"}` on success. A `503`
names the failing dependency in `detail`.

`/metrics` exports:

```
loom_sessions_total{status="pending|running|waiting_hitl|done|failed|cancelled"}
loom_run_duration_seconds_sum
loom_run_duration_seconds_count
loom_session_errors_total
```

### Updates

`GET /system/version` reports the running version, the checkout's commit (`null` outside a git
checkout), the process start time and the deployment shape (`native`, or `docker` when
`LOOM_DEPLOY=docker`). No secrets are included.

`GET /system/update-check` never touches the working tree: it compares `git ls-remote origin main` with
`HEAD` and, on a hash mismatch, lazily runs `git fetch origin main` (metadata only — no merge, no
checkout) to read the commit count and date. The probe is cached for `LOOM_UPDATE_CHECK_INTERVAL_S`
(default 6 h; `0` probes on every request). `update_available` means the remote has commits this
checkout lacks; a checkout merely ahead of origin is not reported as behind. `behind_count` is `null`
when the remote commit stayed unreadable after the fetch — never `0`, which would contradict the
banner. `ui_update_supported` is `false` when the deployment reports `LOOM_DEPLOY=docker`: the shipped
image sets it, `docker-compose.yml` passes it to every service, and any other container has to set it
itself. The UI then shows the host command instead of the button.

`POST /system/drain` turns maintenance on (new sessions get `503` until the process restarts) and waits
up to `LOOM_DRAIN_TIMEOUT_S` (default 300 s) for active runs; runs still going at the deadline are
stopped through the normal cancel path and `active_sessions` reports how many. Durable recovery
re-drives them after the restart.

`POST /system/update` drains in-process, then runs `scripts/update.sh --skip-drain`: preflight →
SQLite snapshot (rotation keeps five) → `git pull --ff-only` → `uv sync --frozen`. Each step is
reported as `{name, ok, log}`. On success the response is sent and the process exits so
`scripts/loom-serve.sh` or systemd starts the new code — poll `GET /health` until it answers. A refusal
(dirty tree, diverged branch, missing `origin`, no database) or a failing step returns `ok: false` with
the failing step's last log line in `error`, lifts maintenance and keeps the server running. The
endpoint answers `409` in a `docker` deployment (rebuild on the host) and while an update is already
running.

---

## Authentication endpoints

| Method | Path | Description |
|---|---|---|
| GET | `/auth/me` | `{ok, authenticated, open_mode, auth_required, username, cookie, mode, actor}` |
| POST | `/auth/login` | password login: `{"username","password","remember"}` → `200` + HttpOnly cookie |
| POST | `/auth/session` | exchange the launch token for the session cookie (`{"token": "..."}`) |
| POST | `/auth/logout` | drop both cookies (idempotent) |

`/auth/me` reports `open_mode: true` when the request comes from loopback (or no credential is
configured at all) — then `authenticated` is `true` and no login is needed. `auth_required` is `true`
for a network client without a valid session. `username` is filled only for a valid password cookie.
`mode: "pilot_single_user"` states the pilot has one trusted operator and no RBAC roles.

`/auth/login` answers `401 {"detail":"invalid credentials"}` for both an unknown user and a wrong
password (identical status, body and headers), and `429 {"detail":"too many attempts"}` with a
`Retry-After` header once the per-source limit is exceeded. The password and its hash never appear in
any response. `/auth/session` remains the launch-link path for token-only deployments and is
unnecessary for password logins.

---

## Pipeline registry

| Method | Path | Description |
|---|---|---|
| GET | `/pipelines` | full registry listing, including optional and draft entries, plus loader errors |
| GET | `/pipelines/catalog?q=` | curated nf-core discovery: known release, analysis type, installed flag; never selects |
| POST | `/pipelines/requests` | request an nf-core pipeline → draft with `tier: optional`, `status: draft` (`201`) |
| POST | `/pipelines/{name}/approve` | approve a reviewed draft; it stays optional |
| POST | `/pipelines/{name}/promote` | add an approved optional pipeline to the selector core |
| GET | `/pipelines/{name}/estimate` | historical runtime estimate for an installed pipeline |

A pipeline is selector-visible only when `tier: core` **and** `status: approved`. Requesting a pipeline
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

`POST /sessions/{id}/approve` carries the gate-specific body: a selector fallback needs
`{"pipeline": "<name>"}`, and accepting a run whose exit code was lost needs
`{"accept_unverified_exit": true}` (the API refuses a bare approve). Approving an `interrupted_run`
pause is refused while its launch record says the process is live or unattributable.

`POST /sessions` accepts an optional body; `{}` is enough for the selector flow. `POST /task` accepts
exactly one of:

```json
{"task_text": "Differential expression for rice stress RNA-seq"}
```

```json
{"analysis_yaml": "schema_version: 1\npipeline: qc-fastq\n..."}
```

The selector path is driven by `pipeline: null` in the manifest **plus** `task_text`; the task is not a
YAML field. Invalid manifests are rejected synchronously with `422`.

### Agent run mode and the HITL preset

`agent_mode` is the run mode: `auto` (the agent works on its own) or `explore` (the research path).
The old `manual` mode is no longer a mode — it is Auto plus the `manual` HITL preset, so an
`agent_mode: "manual"` input is stored as Auto with the preset in the `hitl_profile` session fact.
Session responses carry both values (`{"agent_mode": "auto", "hitl_profile": "manual"}`), and a legacy
row whose `agent_mode` column still says `manual` reads the same way without a migration.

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
| `manual` | **deprecated alias**: stored and answered as `auto` plus `hitl_profile: "manual"` |

`manual` used to be a separate mode ("По шагам"). It is now a preset of Auto, so no client needs a
third mode: send `agent_mode: "auto"` and toggle the profile instead. Session payloads expose the
current preset as `hitl_profile` (`smart` by default, `manual` after the operator turns the toggle on);
`PATCH /sessions/{id}/hitl` writes the new preset as a session fact, effective from the next step.
An Explore session runs the `free` profile and refuses the toggle with `400`. Sessions stored before
this change still carry `agent_mode: "manual"` and read back unchanged — no data migration.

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
| POST | `/corpus/promote/{proposal_id}/approve` | approve a `promote` proposal: the algorithm becomes a skill, pipeline or chain step |

The research report is a projection of the corpus and the ledger, never of the model's text: sections
are Вопрос → Что прочитано → Синтез → Гипотезы → Эксперименты → Алгоритмы → Источники, synthesis
statements carry `[C12]` markers and the Источники section maps each marker to its paper, locator and
quote. Promotion is the one mandatory human decision of the loop: an unapproved proposal changes
nothing and the algorithm stays in the corpus.

---

## Session evidence

| Method | Path | Description |
|---|---|---|
| GET | `/sessions/{id}/report` | Markdown provenance report (`404` until generated) |
| GET | `/sessions/{id}/verdict` | structured verdict (`404` until computed) |
| GET | `/sessions/{id}/cost` | token counts per provider + `compute_seconds` |
| GET | `/sessions/{id}/artifacts` | artifact references with size and on-disk presence |
| GET | `/sessions/{id}/artifacts/{key}` | download one artifact; keys are restricted to `runs/{id}/…` |
| GET | `/sessions/{id}/export` | portable zip: report, verdict, session, analysis, audit, RO-Crate, trace, README, SHA-256 manifest |
| POST | `/sessions/{id}/hold` | pin/unpin against retention: `{"held": true}` |

Artifacts are written under `LOOM_ARTIFACT_ROOT` with keys `runs/<session_id>/<name>`:
`report.md`, `ro-crate-metadata.json`, `verdict.jsonld`, `interventions.jsonld`, Nextflow trace and
declared outputs. `report.md` is plain Markdown and is also what the share page renders.

---

## Assistant

| Method | Path | Description |
|---|---|---|
| POST | `/assistant/design` | design an experiment without a session (Welcome button) (`201`) |
| POST | `/sessions/{id}/assistant/design` | design or refine the experiment of a session (`201`) |
| POST | `/sessions/{id}/assistant/biology` | interpret completed results; `409` without a report (`201` otherwise) |
| GET | `/sessions/{id}/assistant` | assistant outputs of a session, newest first |
| GET | `/sessions/{id}/assistant/{kind}` | latest output of one kind (`design`, `biology`) |
| GET | `/assistant/{output_id}` | retrieve any saved output by id |

Both actions are LLM calls, never compute: **design** returns a structured draft (hypothesis, groups,
contrasts, controls, sample size, confounders, risks) and **biology** separates observations from
hypotheses, citing metric evidence. Outputs are stored, attributed in the audit trail, exported with the
package and labelled as drafts in the UI.

---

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
| GET | `/pilot` | pilot contract: actor, mode, data roots, retention/share/HITL/sandbox settings |
| GET | `/inbox` | runs waiting for a human, oldest first, with age and escalation state |
| GET | `/audit` | attributed human actions, newest first (`session_id`, `limit`) |
| GET | `/data/roots` | configured mounted roots and their contents |
| GET | `/data/browse?root=&path=` | directory listing inside a configured root (containment enforced) |
| POST | `/demo` | create the bundled synthetic reproduce run (`201`) |
| POST | `/sessions/{id}/share` | create an expiring read-only link (`201`); the raw token is returned once |
| GET | `/sessions/{id}/shares` | active links (never the raw tokens) |
| DELETE | `/sessions/{id}/shares` | revoke every link of a run |
| GET | `/retention?older_than_days=` | dry-run manifest: candidates, sizes, protected reasons |
| POST | `/retention/sweep` | apply retention; requires `confirm=true` and `dry_run=false` |
| GET | `/share/{token}` | read-only HTML report (open, no API access, `noindex`) |
| GET | `/share/{token}/report.md` | the same report as Markdown |

`POST /demo` reads `LOOM_DEMO_PATH` (default `examples/synthetic-rnaseq`) and enqueues one authoritative
reproduce run. It returns `503` if the fixture is missing or invalid.

Share links live 1–30 days (`ttl_days`, default `LOOM_SHARE_TTL_DAYS=7`). Only a hash of the token is
stored; the page sets `Cache-Control: no-store`, `X-Robots-Tag: noindex` and `Referrer-Policy:
no-referrer`, and grants no API access.

`POST /hold` sets a legal hold that exempts a run from retention. `POST /retention/sweep` refuses to
delete a run with an active share link or a legal hold.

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
`hitl_pending`, `profile_report`, `verdict`, `error`, `warning`, `done`, `recovery_started`,
`recovery_adopted`, `recovery_resumed`, `recovery_hitl`. The `verdict` payload carries
`authoritative: true|false`, matching the run mode.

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
| `401` | missing or invalid credential |
| `403` | cross-site request on the cookie auth path |
| `404` | unknown session, artifact, share token or assistant output |
| `409` | HITL mismatch, nothing pending, batch/pipeline state conflict, assistant biology without results |
| `422` | invalid body, unknown status filter, invalid manifest or retention parameters |
| `503` | registry unavailable, Nextflow/LLM/SQLite not ready, fixture missing |

Every response includes `X-Request-ID`; include it when reporting a problem.
