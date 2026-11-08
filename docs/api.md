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
- [Session evidence](#session-evidence)
- [Assistant](#assistant)
- [Batches](#batches)
- [Pilot operations](#pilot-operations)
- [Server-sent events](#server-sent-events)
- [Errors](#errors)

---

## Authentication

Two transports are accepted, with identical permissions:

| Transport | Header / cookie | Used by |
|---|---|---|
| Bearer token | `Authorization: Bearer <LOOM_API_TOKEN>` | CLI, scripts, API clients, curl |
| Session cookie | `loom_session=<opaque>` (HttpOnly, SameSite=Strict) | browser SPA and its SSE stream |

`GET /health` and `GET /ready` are always open. Everything else requires one of the two transports when
`LOOM_API_TOKEN` is set; a missing or wrong credential returns `401`.

Browsers cannot attach an `Authorization` header to an SSE request, so the SPA exchanges the token from
the URL fragment for a cookie:

```bash
curl -s -X POST http://localhost:8000/auth/session \
  -H 'Content-Type: application/json' \
  -d '{"token":"<LOOM_API_TOKEN>"}' -c cookies.txt

curl -s -b cookies.txt http://localhost:8000/pipelines
```

The fragment (`/#token=…`) never reaches the server or its logs. On a cookie-authenticated request, a
cross-site request (mismatched `Origin`/`Host`) is rejected with `403`.

**Open mode.** Without `LOOM_API_TOKEN`, every endpoint is open. `loom serve` only allows that on a
loopback bind; a non-loopback bind without a token fails at startup unless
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
A='Authorization: Bearer <token>'        # omit in open mode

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

`/ready` returns `{"status":"ok","nextflow":"24.10.0","llm":"ok","sqlite":"ok"}` on success. A `503`
names the failing dependency in `detail`.

`/metrics` exports:

```
loom_sessions_total{status="pending|running|waiting_hitl|done|failed|cancelled"}
loom_run_duration_seconds_sum
loom_run_duration_seconds_count
loom_session_errors_total
```

---

## Authentication endpoints

| Method | Path | Description |
|---|---|---|
| GET | `/auth/me` | `{authenticated, open_mode, cookie, mode, actor}` |
| POST | `/auth/session` | exchange the API token for the session cookie (`{"token": "..."}`) |
| POST | `/auth/logout` | drop the cookie (idempotent) |

`/auth/me` reports `mode: "pilot_single_user"` — the pilot has one trusted operator and no RBAC roles.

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

Session statuses: `pending`, `running`, `waiting_hitl`, `done`, `failed`, `cancelled`.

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
