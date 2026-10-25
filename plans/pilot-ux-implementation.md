# Pilot UX implementation (single-user)

Status: implemented, verified. Scope from the review of the first pilot scenario.

## Contract

- The deployment is **pilot single-user**, not an admin role. The audit actor comes from
  `LOOM_ACTOR`; `/auth/me` and `/pilot` report `pilot_single_user`.
- **Reproduce** requires an explicit `analysis.yaml` pipeline. Its verdict is authoritative.
- **Explore** is explicitly non-authoritative. When the selector proposes a pipeline, the graph
  pauses for a human `pipeline_choice` approval before compute regardless of confidence.
- The mode is fixed at session creation; it is shown in the header, sidebar and report banner, and
  the verdict event carries `authoritative`.

## Data policy

- The browser never accepts a free-form host path. `GET /data/roots` exposes only
  `LOOM_DATA_ROOTS`; `GET /data/browse` navigates below them; every selected path is resolved and
  checked for containment (including symlinks and parent segments).
- `analysis.yaml` submission validates absolute inputs against the same roots. Reproduce mode with
  file-backed `expected_results` uses the selected folder as the manifest anchor and validates the
  expected files immediately (422, not a late provenance failure).
- Large files stay outside the browser: rsync/scp/docker cp into the mounted volume. The browser
  input is limited to the task text and `analysis.yaml`.

## Operations

- **HITL inbox**: `GET /inbox`, a rail badge and a `Ждут меня` screen with age and escalation
  (reminder/overdue). `LOOM_HITL_AUTO_CANCEL_HOURS` optionally cancels overdue waits in the worker.
- **Share**: `POST /sessions/{id}/share` returns one expiring read-only URL; only the SHA-256 of the
  token is stored. The public page is escaped, `noindex`, and grants no API access. Share tokens are
  redacted from the access log.
- **Export**: `GET /sessions/{id}/export` returns a zip with report, verdict, session metadata,
  analysis.yaml, audit, RO-Crate, trace and a SHA-256 manifest.
- **Retention**: `GET /retention` is the dry-run manifest; `POST /retention/sweep` deletes only with
  `confirm=true, dry_run=false` and never touches runs with an active share link or `legal_hold`.
- **Audit**: every create/submit/approve/reject/cancel/share/export/hold/demo/retention action is
  attributed to `LOOM_ACTOR`. The table is RBAC-ready; there are no roles yet.
- **Estimates**: `GET /pipelines/{name}/estimate` returns a min/max/median range from completed runs,
  or an explicit "no comparable runs" answer. Memory is only shown when the manifest declares it.

## First run

- `make init` creates a gitignored `.env` with a random token and `./data`; `make up` starts api +
  worker (the legacy Gradio UI is opt-in under the `legacy` compose profile).
- The Welcome screen carries the real readiness checklist and a one-click synthetic demo
  (`POST /demo`) that resolves the fixture's own registry, references and expected results.
- Nested fixture data is used as-is; the demo does not need host bioinformatics tooling in Docker.

## Files

Backend: `loom/pilot/` (data, share, retention, export, hitl, estimates),
`loom/server/pilot.py`, store migrations and pilot fields, API mode/data validation,
graph explore approval, report mode banner, worker timeout sweep, CLI session mode.

Frontend: `webapp/src/views/InboxView.tsx`, `components/DataPicker.tsx`,
`components/ShareDialog.tsx`, composer mode/data controls, header/sidebar mode chips,
report share/export actions, retention panel, readiness checklist, mobile nav.

## Verification

- `pytest`: 826 passed, 6 skipped.
- `vitest`: 93 passed (8 files).
- `ruff check`: clean; mypy on the changed backend modules: clean.
- `npm run build`: clean; headless Chromium screenshots of Welcome, data picker, filled HITL inbox,
  HITL card, share dialog, settings retention and mobile layout.
- `docker compose config -q`: valid.

## Known limits (deliberate)

- No outbound notifications/webhooks; the in-app inbox is the contract.
- No RBAC; single trusted user. Share links/export packages are the colleague path.
- No browser upload of run data.
- Retention sweeps session artifacts and DB rows; Nextflow work dirs remain operator-managed.
- No process sandbox; the agent still executes generated code in-process.
