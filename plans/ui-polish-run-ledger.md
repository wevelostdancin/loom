# Loom UI polish — "run ledger" implementation plan

> **For agentic workers:** REQUIRED SUB-SKILL: superpower-executing-plans.
> Steps use checkbox syntax. Tests come before production code where behaviour is testable.
> **Spec:** this file (§Design direction) — derived from the UI/UX audit of 2026-10-25.

**Goal:** turn the SPA from a DSH-style chat console into a quieter "run ledger": remove the
content-occluding sticky chip, make the transcript read as a pipeline run (brief → stages → gate →
result), lift the 12 px/AA/target floors, and stop leaking debug chrome.

**Architecture:** no new dependencies, no new screens, no palette change. Semantic tokens only.
The transcript becomes three left-ruled block kinds (neutral brief, amber gate, green result); the
current-stage jump moves from a floating overlay into the existing header status chip; the chrome
speaks operator language.

**Tech stack:** React 18 + TypeScript, Vite, Biome, Vitest, Playwright (+axe). Tokens are authored in
`web/design/tokens.css` and generated into `webapp/src/styles/tokens.css`.

## Design direction (frontend-design pass)

Subject: a bioinformatics operator console for long Nextflow runs that must be auditable.
Primary job: see what the run is doing, approve a gate, read the verdict.

- **Colour:** keep the proven neutral ramp; accent (`#7aaaff` dark / `#4176e6` light) only for
  focus/link/running. State tones: green done, amber gate, red error. No new palette.
- **Type:** system UI for prose, mono for machine facts. Scale 24/18/15/14/13/12; reading 15/26,
  measure 68ch. Sentence case everywhere; 12 px floor for meta that carries state.
- **Layout:** unchanged shell (rail 56 · sidebar 264–420 · header 56 · status 28). Transcript column:
  brief block, stage rows, gate card, result card — one anatomy, left rule = state.
- **Principles:** (1) a run is not a conversation — no right-aligned chat bubble, no floating
  "now" pill over content; (2) the left rule encodes state, it is not decoration; (3) one accent;
  (4) chrome states live facts, not debug tokens; (5) structure carries meaning.

**Self-critique vs generated defaults:** removes the chat-bubble/middle-dot/caps-eyebrow tells and
the debug footer; keeps one bold gesture (the brief/gate/result anatomy) and spends nothing else.

## Global constraints

- Semantic tokens only; no raw hex outside `tokens.css`.
- Every visible change is covered by the visual suite; snapshots are re-baselined only after review.
- axe stays at zero WCAG A/AA violations on all 12 scenes, both themes.
- Contrast stays ≥ AA; placeholders are now part of the check.
- No horizontal scroll at 390/768/1024/1280/1440.

## File map

| File | Responsibility |
|---|---|
| `web/design/tokens.css` → `webapp/src/styles/tokens.css` | micro type floor, placeholder token |
| `webapp/index.html` | pre-paint theme/density bootstrap |
| `webapp/scripts/check-contrast.mjs` | placeholder pairs |
| `webapp/src/App.tsx` | tab wording, header jump ref, statusbar props |
| `webapp/src/components/Header.tsx` | status chip is the jump control |
| `webapp/src/components/StatusBar.tsx` | quiet run facts |
| `webapp/src/components/Transcript.tsx` | drop the overlay, expose the jump |
| `webapp/src/components/transcript/Turn.tsx` + `transcript.css` | run brief block |
| `webapp/src/components/HitlCard.tsx` + css | no input-looking autofocus ring |
| `webapp/src/views/PipelinesView.*` | one-line machine identifier |
| `webapp/src/styles/app.css`, `shell.css`, `ui/ui.css` | caps removal, targets, placeholders, status bar |
| `webapp/src/views/LoginView.tsx` | operator copy + inline validation |
| `webapp/tests/visual/*` | regression tests + re-baselined screenshots |

## Tasks

### T1 — Red: regression tests

- [x] `interactions.spec.ts`: first paint is light when stored; placeholders ≥4.5 in both themes;
      header chip jumps to the active stage and `.tx-now` is gone; "Токены" tab; statusbar has no
      debug tokens; pipeline type is one line; HITL heading has no field-like outline.
- [x] `responsive.spec.ts` 390: `.tx-brief` is not covered (elementFromPoint inside it), send
      target ≥44×44.
- [x] Run the suite: the new tests fail for the intended reasons.

### T2 — Foundation

- [x] `--loom-fs-micro: 12px` / `--loom-lh-micro: 18px`; add `--loom-placeholder`.
- [x] `npm run sync-tokens`; add placeholder pairs to `check-contrast`.
- [x] Inline theme/density bootstrap in `index.html`.
- [x] Placeholder CSS uses `--loom-placeholder`; sentence-case all five caps rules.

### T3 — Transcript

- [x] Remove `.tx-now` overlay + CSS; expose `scrollToActive` via a ref from `Transcript`.
- [x] Header status chip becomes the jump button when the session is active.
- [x] `Turn` renders `.tx-brief` (label + clock + reading text); update the virtualiser estimate.
- [x] HITL: gate the autofocus ring until first keyboard/pointer input.

### T4 — Chrome, tables, targets, copy

- [x] Tab/palette "Стоимость" → "Токены"; announcement; README screen list.
- [x] StatusBar: drop theme/seq/product name; "готов" → "готово".
- [x] Pipelines type column 220 px, nowrap + ellipsis + title.
- [x] Sort hit area ≥24, chips 28, mobile send 44×44, mobile inputs 16 px.
- [x] Login: operator copy, submit enabled with inline "Введите токен доступа".

### T5 — Visual re-baseline and verification

- [x] `npm run test:visual:update`; review all 21 PNGs for regressions.
- [x] Full `npm run test:visual`, `npm test`, `npm run typecheck`, `check:contrast`,
      `sync-tokens:check`, `format:check`, `npm run build`.
- [x] axe baselines stay empty for all 12 scenes.
## Result (2026-10-25)

- `npm run test:visual`: **48/48 pass** (12 screenshots, 9 light axe, 7 responsive, 20 interaction); all
  axe baselines empty (0 WCAG A/AA violations, both themes); Playwright proves the first paint is
  light, placeholders ≥ 4.5:1 in both themes, the brief is never covered, and the mobile send/empty
  composer clears the nav by ≥ 8 px.
- `npm test`: 91/91. `npm run typecheck`, `npm run build`, `npm run sync-tokens:check`,
  `npm run format:check`: clean. `npm run check:contrast`: all token pairs ≥ AA (now includes
  placeholders).
- Measured after the pass: 0 occurrences of text below 12 px (was 35 per transcript screen), sort
  targets 18 → 24 px, mobile send 36×24 → 44×44, pipeline identifiers no longer break mid-word.
- Noise budget: the "Сейчас" overlay (-50 lines of CSS + component path), chat bubble, debug footer
  tokens, and five ALL-CAPS rules are gone; no new dependency, no palette change.
