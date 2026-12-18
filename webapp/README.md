# Loom webapp (SPA)

Browser client for the Loom HTTP API. React 19 + TypeScript + Vite, no server-side rendering, no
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
npm run test:visual            # Playwright: 12 screenshots + axe, 7 responsive, 20 interaction, 9 light-theme axe
npm run test:visual:update     # accept new screenshots/axe baseline after an intended change
npm run check:contrast         # WCAG AA for semantic token pairs, both themes
```

## Visual and accessibility checks

`tests/visual` renders every reachable screen against fixture data
(`tests/visual/support/fixtures/`) — no Loom server, no Nextflow, no data directory. Each scene
asserts that its data actually rendered, scans the page with axe (WCAG 2.x A/AA) and compares a
full-page screenshot with the committed baseline in `tests/visual/ui.spec.ts-snapshots/`.
`responsive.spec.ts` checks geometry at 390/768/1024/1280/1440 (drawer fully offscreen and inert,
no horizontal scroll, composer clears the inspector dock when it is open, filters inside the viewport);
`interactions.spec.ts` covers the palette, `?` shortcuts, `g` sequences, the skip link, graph
selection/deep link, density persistence, the stop confirmation, the header jump to the active stage,
first-paint theme (no dark flash), placeholder contrast in both themes, one-line pipeline identifiers
and the fact that the HITL heading never renders as a text field. `responsive.spec.ts` additionally
proves the run brief is never covered by chrome and that the mobile send target is 44×44.
`light.spec.ts` repeats the axe scan for every screen in the light theme.

The axe results are stored as baselines too: known violations are visible debt, and any *new* rule,
node or target fails the run. Screenshots are compared exactly (`maxDiffPixels: 0`), so the clock is
frozen to a fixed instant and the timezone pinned — relative labels ("3 дн") would otherwise rotate
the baselines by themselves.

Baselines are platform-specific (font rasterisation): the committed set is `-darwin`. A Linux CI job
needs its own `--update-snapshots` run and a committed `-linux` set before it can gate.

Playwright's browsers are not installed by `npm ci`. Run `npx playwright install chromium` once per
machine (`--with-deps chromium` on Linux CI); the version is pinned in `package.json` because browser
revisions change between releases.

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
