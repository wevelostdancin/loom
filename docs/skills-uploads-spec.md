# Spec: skills catalog + uploads/viewers (competitive gap, Nov 2026)

Two features, disjoint file scopes. Read this before writing code. Contracts below are normative:
the webapp and the backend must match exactly.

## A. Skills: catalog, per-session toggles, pinned/required

Model mapping (Loom has no "workspace"/"project"):
- **workspace policy** = deployment-level, file `~/.loom/skills.json`:
  `{"disabled": [...], "pinned": [...], "required": [...]}` (backward compatible: missing keys = empty).
- **per-project toggles** = per-session overrides, stored as session fact `skills_policy`:
  `{"on": [names], "off": [names]}`.

Semantics (must hold in code AND UI copy):
- `enabled` (global) = not in `disabled`; the agent sees enabled skills.
- `pinned` = team default: implies enabled (pinning a disabled skill enables it); a session may turn it
  off; "reset" returns the session to pinned+required defaults. Pinned is a UX/policy flag.
- `required` = enforced: always enabled, cannot be disabled globally or per session; `required=true`
  implies `pinned=true`, `enabled=true`; clearing required leaves pinned as-is.
- effective(session) = required ∪ ((global_enabled ∪ on) − off). `off` on a required skill → 409.

### API

`GET /skills` → `SkillListResponse`
```
SkillView: {name, description, when, category, pipelines: string[], version, source: "bundled"|"user",
            path, enabled: bool, pinned: bool, required: bool, unknown_pipelines: string[]}
SkillListResponse: {skills: SkillView[], roots: {bundled: string, user: string}}
```
`PATCH /skills/{name}` body `{enabled?: bool, pinned?: bool, required?: bool}` (≥1 field) → `SkillDetail`
(= SkillView + `body`). 409: disabling a required skill, unpinning a required skill. 404 unknown.
`GET /skills/{name}` → SkillDetail (unchanged).

`GET /sessions/{session_id}/skills` → `{session_id, skills: SessionSkillView[]}` where
`SessionSkillView = SkillView + {effective_enabled: bool, session_override: "on"|"off"|null}`.
`PATCH /sessions/{session_id}/skills/{name}` body `{enabled: bool}` → `SessionSkillView`.
Writes fact `skills_policy`; audit action `session.skills`. 404 unknown session/skill; 409 required+off.

Frontmatter gains `category: <slug>` (default `general`); the catalog groups by it.

### Agent behavior
`SessionRunnerService` builds the registry with the session overrides (fact `skills_policy`), so the
prompt catalog and the `skill` tool see the effective set. Required skills are always present.

## B. Browser upload + viewers

### Upload (no new dependencies, streaming)
`POST /uploads?session_id=<id>&name=<filename>` body = raw bytes (`application/octet-stream`),
streamed by the server; `X-Loom-Replace: 1` allows overwrite.
- target: `<upload_root>/<session_id>/<sanitized-name>`, atomic (`.part` → rename), fsync.
- `upload_root` = `LoomConfig.upload_root` (env `LOOM_UPLOAD_ROOT`); default = first data root +
  `/uploads` when `data_roots` is set, else `~/.loom/uploads`.
- `LOOM_UPLOAD_MAX_MB` (default 2048) → 413 when exceeded; name traversal/chars → 422; unknown
  session → 404; unwritable root → 503.
- response: `{name, path, size, sha256, kind}`; audit `upload.write` with size+sha256.

`GET /uploads?session_id=` → `{session_id, root, files: [{name, size, mtime, kind}]}`
`GET /uploads/{session_id}/{name}` → raw file (containment enforced)
`DELETE /uploads?session_id=&name=` → `{deleted: string}` (audit `upload.delete`)
`GET /uploads/{session_id}/{name}/preview?limit=200` → `PreviewResponse`
```
PreviewResponse: {kind: "table"|"vcf"|"structure"|"fasta"|"text"|"binary",
  name, size, truncated: bool, note?: string,
  table?: {columns: string[], rows: string[][]},
  vcf?: {meta: string[], columns: string[], rows: string[][]},
  structure?: {format: "pdb"|"mmcif", atoms: number, residues: number, chains: string[],
               points: number[][],  // [x,y,z] projected, max 20000, for the SVG viewer
               sequence?: string},
  fasta?: {records: [{id, description, length, sequence_head}]},
  text?: {content: string}}
```
Caps: table 200 rows × 50 cols, cells ≤ 200 chars; vcf 200 rows; structure 20000 points; fasta 20
records; text 16 KB. Detection by extension + magic bytes; gzip/zip → kind "binary" with note.

### Webapp
- `SkillsView`: search box, category chips, cards (name, description, when, source, version, pipelines),
  global switch, pin star, "required" lock, preview modal, editor (existing) — all in Russian.
- `InspectorPanel` new tab "Скиллы" (per-session switches, reset to defaults) shown when a session is open.
- `Composer`: paperclip + drag-and-drop overlay → upload with XHR progress bar, cancel, error toast.
- `InspectorPanel` "Файлы" tab lists uploads; click → `FileViewer` modal: table, VCF table, structure
  (SVG projection of `points`), FASTA, text; loading/empty/error states.
- `api/types.ts` + `api/client.ts` get the new methods. Vitest for: catalog filtering, per-session
  toggle call, upload progress/error, viewer rendering per kind.

## Verification
- Backend: `uv run --frozen ruff check`, `ruff format --check`, `uv run --frozen mypy loom`,
  `uv run --frozen pytest tests/ -q --cov=loom --cov-fail-under=82`.
- Webapp: `npm run typecheck && npm test && npm run format:check && npm run check:contrast && npm run build`.
