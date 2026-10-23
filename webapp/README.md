# Loom webapp (SPA)

Browser client for the Loom HTTP API. React 18 + TypeScript + Vite, no server-side rendering, no
framework beyond `react-markdown` and `@tanstack/react-virtual`.

The SPA is served by `loom serve` from the same origin as the API (`webapp/dist` → FastAPI static
fallback), so there is no CORS and no separate web server in production.

## Commands

```bash
npm ci                # lockfile-exact install
npm run dev           # Vite dev server :5173, proxies the API to :8000 (LOOM_API_URL)
npm run typecheck     # tsc --noEmit
npm test              # vitest: journal folding, SSE parsing/reconnect, store races, formatting
npm run format:check  # biome, the same formatter as the pre-commit hook
npm run build         # typecheck + vite build → dist/
npm run sync-tokens            # regenerate src/styles/tokens.css from web/design/tokens.css
npm run sync-tokens:check      # CI guard: fails on drift
```

## Layout

```text
src/
  api/          typed client + wire types (mirror of loom/server/api.py, web_ui.py)
  lib/          pure logic: journal folding (events.ts), SSE parser (sse.ts), formatting
  store/        appStore.ts — one snapshot + useSyncExternalStore, all side effects
  components/   shell chrome: rail, sidebar, header, transcript, HITL card, composer, status bar
  views/        Graph, Report, Cost, Artifacts, Batch, History, Pipelines, Login
  styles/       tokens.css (generated), app.css (shell), per-view CSS next to each view
```

## Data flow

1. `POST /auth/session` (token mode) stores the HttpOnly cookie; `GET /auth/me` decides the gate.
   The launch link is `/#token=…`: the fragment never reaches the server, the SPA clears it and posts
   the token once.
2. Opening a session loads `GET /sessions/{id}` (header, pending gate, verdict, cost, artifacts) and
   pages `GET /sessions/{id}/journal` (bounded replay).
3. The journal is folded client-side into graph statuses, the transcript and the pending HITL card
   (`src/lib/events.ts`). The same fold runs for replay and for live frames, so a reload reproduces the
   screen.
4. `GET /sessions/{id}/events?after=<seq>` is read with `fetch` + a small SSE parser so a reconnect
   resumes from the applied cursor, stops on `done`, and backs off when the server restarts.

## Design

`src/styles/tokens.css` is generated from [`web/design/tokens.css`](../web/design/tokens.css) — edit the
design file, then run `npm run sync-tokens`. Components use semantic tokens only (`--loom-label-*`,
`--loom-bg-*`, `--loom-elev-*`, …); the accent colour is reserved for focus/link/active/running.
