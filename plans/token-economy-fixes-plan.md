# Loom — Token-Economy Fixes & MVP Plan

> **Status: PLANNING.** This document supersedes the "IMPLEMENTED & VERIFIED" claim in
> [`plans/token-economy-plan.md`](plans/token-economy-plan.md:5). The architect review found the
> token-economy *shape* is in place (pruning, structured observations, selector escalation, cost
> tracking) but **three ground-level bugs make the "gates passed" report misleading**: the two
> headline safety properties — selector confidence and bounded prompt size — do not actually hold.
> No code has been written by this plan yet.

---

## 1. Summary

The original token-economy plan reported green gates: a selector eval at 1.000, a "bounded prompt
size" test, and a HITL fallback path on low confidence. The review re-ran the assumptions against
the code and found the gates **measure the wrong thing or run against a stale artifact**:

- The **selector never expresses low confidence for a valid-but-wrong answer**. Any registry name
  the LLM returns is accepted with `confidence=1.0`, so a "confidently wrong" pick flows straight
  to execution and the entire low-confidence → top-3 HITL path is dead code in practice
  ([`loom/selector/classifier.py:203`](loom/selector/classifier.py:203)).
- The **selector eval scores the keyword fallback, not the LLM selector**. The accuracy gate
  protects `build_candidates`, while the LLM classifier's real accuracy is unmeasured
  ([`benchmarks/eval_selector/run_eval.py:95`](benchmarks/eval_selector/run_eval.py:95)).
- The **pruning digest was measured on a pre-Phase-2 observation format**. The digest hardcodes
  `stage=execute` and parses `[exit_code=N]`, but stage observations are now single-line JSON
  ([`loom/core/context.py:55`](loom/core/context.py:55)). Digests mislabel every early stage and
  dump raw JSON into the summary, and there is **no hard total cap** — size is
  `O(k × 800 + recent verbatim)`, not `O(1)` as claimed.

This plan fixes the three bugs first (**A-1**), ships the actual MVP on a real provider (**B**),
and — genuinely in parallel with B, not before it — installs the measurement infrastructure that
would have caught these bugs (**A-2**). Later hardening is **C**. The strict execution order is
specified in §3: **A-1 must complete before B; A-2 runs in parallel with B (not before, not
blocking it); C is later. Do NOT do full A before B.**

---

## 2. Verified findings

### 2.1 BLOCKER — Selector confidence is broken (and is the worst failure mode)

[`loom/selector/classifier.py:199`](loom/selector/classifier.py:199) draws the first pass; at
[`loom/selector/classifier.py:203`](loom/selector/classifier.py:203) it accepts the answer if
`len(first_pass_votes) == len(samples) and len(set(first_pass_votes)) == 1` — i.e. **if the one
sample returns *any* valid registry name**, it returns `Selection(pipeline=top, confidence=1.0)`.

- Escalation to 3 samples only triggers on a `null`/invalid first answer
  ([`_parse_vote`](loom/selector/classifier.py:100)); a valid-but-**wrong** name never escalates.
- `confidence` therefore measures *schema validity*, not agreement or correctness. It is
  uninformative for the HITL decision at
  [`LoomConfig.selector_confidence_threshold`](loom/core/config.py:82).
- **Consequence:** a "confidently wrong" answer never reaches HITL, and confidence does not
  correlate with correctness — the low-confidence → top-3 HITL path is fiction. A wrong pipeline is
  selected and executed silently. This is the single worst failure mode; fix before MVP.

### 2.2 BLOCKER — The selector eval measures the wrong thing

[`benchmarks/eval_selector/run_eval.py:95`](benchmarks/eval_selector/run_eval.py:95) calls
`build_candidates(case["task"], index)` — the deterministic **keyword fallback** — and gates on
`candidates[0] == expected` ([`run_eval.py:96`](benchmarks/eval_selector/run_eval.py:96)).

- `select_pipeline` (the LLM path, [`classifier.py:147`](loom/selector/classifier.py:147)) is
  **never exercised** by the eval.
- LLM-classifier accuracy is **unknown**; the CI gate at
  [`ci/regression.yml:52`](ci/regression.yml:52) protects the fallback, not the LLM.
- The docstring's stated premise — that `select_pipeline` "returns exactly this ranking" as top-3
  candidates ([`run_eval.py:3`](benchmarks/eval_selector/run_eval.py:3)) — is only true on the
  *fallback* branch, i.e. exactly when the LLM was already unconfident. So the eval says nothing
  about the confident path.
- There is **no 1-sample vs 3-sample baseline** and **no calibration**: accuracy alone cannot
  detect finding 2.1.

### 2.3 BLOCKER — The pruning digest was measured on a broken version

[`loom/core/context.py:36`](loom/core/context.py:36) `_digest_observation_body` hardcodes
`stage=execute` at [`loom/core/context.py:55`](loom/core/context.py:55) and parses a free-text
`exit(=|_code=)N` marker via [`_EXIT_RE`](loom/core/context.py:31). But since Phase 2, stage
observations are single-line JSON emitted by
[`render_stage_observation`](loom/core/observations.py:56):

```
<observation>{"stage": "plan", "status": "ok", "summary": {...},
              "artifacts": {...}, "escalation_hint": null}</observation>
```

- Every early `plan`/`params`/`run`/`interpret` observation is digested as `stage=execute exit=0`
  and its JSON is inlined into `first_line[:800]` — mislabeled **and** not actually reduced much.
- Exit codes are no longer in the `[exit_code=N]` format (structured `status`/`summary` replaced
  it), so `exit=` is always `0`.
- **No hard total limit:** [`build_llm_messages`](loom/core/context.py:84) bounds each older message
  to `max_observation_chars` but never the *sum*; total size is `O(k × 800 + recent verbatim)` for
  `k` older messages. The "bounded prompt size" test
  ([`tests/test_context.py`](tests/test_context.py:1)) ran on the old free-text observations, so it
  proved a property of a format that no longer exists.

### 2.4 Secondary confirmed issues

| # | Finding | Evidence |
|---|---------|----------|
| S1 | `loom references` exits 1 when any sha256 is `PLACEHOLDER`, but is **not wired** into CI. | [`loom/cli/main.py:380`](loom/cli/main.py:380) vs [`ci/regression.yml:36`](ci/regression.yml:36) |
| S2 | MCP isolation guard scans literal import statements only; misses dynamic imports (`importlib.import_module("loom.mcp...")`, `__import__`, `importlib.util`). | [`ci/check_mcp_isolation.py:26`](ci/check_mcp_isolation.py:26) |
| S3 | Reference registry is entirely unpinned (`PLACEHOLDER`) — SILVA `source_release` is also a placeholder. | [`references/registry.yaml:14`](references/registry.yaml:14), [`references/registry.yaml:29`](references/registry.yaml:29) |
| S4 | Docker image is `python:3.12-slim` with no JVM/Nextflow, but `/ready` calls `check_nextflow` and 503s. | [`Dockerfile:12`](Dockerfile:12), [`loom/server/api.py:395`](loom/server/api.py:395) |
| S5 | Gradio already renders HITL cards but the Session tab has **no provider/model dropdown and no API-key input**. | [`web/gradio_demo.py:417`](web/gradio_demo.py:417), layout [`web/gradio_demo.py:407`](web/gradio_demo.py:407) |
| S6 | Stale copy tells users "selector not connected"; text-only submission actually reaches the selector path. | [`web/gradio_demo.py:247`](web/gradio_demo.py:247) |
| S7 | `loom run` dispatches its own inline `run_once` ([`loom/cli/main.py:194`](loom/cli/main.py:194)) while a live `loom serve` process runs `worker_loop` ([`loom/queue/worker.py:135`](loom/queue/worker.py:135)); the single-consumer invariant with both running is **untested**. | [`worker.py:25`](loom/queue/worker.py:25) states "single thread per process", not single process |

---

## 3. Execution order

Phases are **A-1 → (B ∥ A-2) → C**, with these hard constraints:

- **A-1 MUST complete before B.** Shipping the MVP on top of a silently-wrong selector (2.1) and a
  mistakenly-bounded context (2.3) would produce real runs whose verdicts are untrustworthy.
- **A-2 runs in parallel with B — not before, not blocking it.** A-2 is instrumentation/measurement;
  it does not gate B. Do **not** wait for A-2 to finish before starting B, and do **not** block B on
  A-2.
- **C is later** (hardening; no MVP dependency either way).

> **Explicitly: do NOT do full A before B.** Only A-1 is the blocking gate. A-2 (items 8–12) is
> concurrent with B (items 4–7) and must not be treated as a second prerequisite.

```mermaid
flowchart TD
    A1[Phase A-1 correctness fixes] --> B[Phase B MVP on real provider]
    A2[Phase A-2 metrics and evals] -. runs in parallel .-> B
    B --> C[Phase C hardening]
    A2 --> C
```

---

## 4. Work items

### Phase A-1 — correctness fixes (blocking everything)

#### 1. Make selector confidence correlate with correctness

- **Goal:** `confidence` reflects genuine agreement/ambiguity, so a low-confidence answer reliably
  reaches HITL and a "confidently wrong" answer is caught.
- **Files to touch:** [`loom/selector/classifier.py`](loom/selector/classifier.py:1),
  [`loom/core/config.py`](loom/core/config.py:94),
  [`loom/core/prompts/templates.py`](loom/core/prompts/templates.py:1) (if the JSON schema changes),
  [`tests/test_selector.py`](tests/test_selector.py:1).
- **Approach:** pick **one** of the two options and implement it fully:
  1. **LLM-driven ambiguity:** extend the strict-JSON schema to
     `{"pipeline": ..., "rationale": ..., "ambiguous": bool, "alternatives": [...]}` and treat
     `ambiguous=true` (or a populated `alternatives`) as the escalation trigger — regardless of
     whether the first name is valid. Confidence is then derived from the vote agreement on the
     escalated 3-sample pass. **or**
  2. **Always-3-sample self-consistency:** remove the "one valid name ⇒ confidence 1.0" shortcut;
     always draw `NUM_SAMPLES` votes and set `confidence = votes.count(top) / NUM_SAMPLES`, so a
     1/3 or 2/3 split stays below threshold and falls back to top-3 HITL. Keep a config flag so the
     token-economy 1-sample default can be reintroduced only once it is proven calibrated (item 10).
  In both options, a valid name returned once must **not** yield `confidence=1.0`.
- **Acceptance criteria:**
  - A stub LLM that returns a valid but *wrong* registry name does **not** produce
    `confidence == 1.0` (or does not reach the confident branch) — new regression test for the
    confidently-wrong case.
  - An ambiguity/`alternatives` answer escalates to 3 samples and, when agreement < threshold,
    returns `pipeline=None` with top-3 `candidates`.
  - `confidence` is a monotonically increasing function of vote agreement in tests: `1/3 < 2/3 < 3/3`
    map to increasing confidence, and only `>= threshold` yields a confident pick.
  - `ruff` clean; existing selector tests updated, none deleted silently.
- **Dependencies:** none. **Blocks items 2, 4–7, and 10.**

#### 2. Fix the pruning digest for JSON stage observations

- **Goal:** digests preserve the real `stage`/`status`/`summary` and no longer hardcode `execute`
  or parse the retired `[exit_code=N]` marker.
- **Files to touch:** [`loom/core/context.py`](loom/core/context.py:28),
  [`tests/test_context.py`](tests/test_context.py:1).
- **Approach:** rewrite `_digest_observation_body` to `json.loads` the observation body; on success
  emit a compact line such as
  `stage=<stage> status=<status> summary=<short flattened summary>` (truncate the flattened summary
  to `max_chars`); on parse failure fall back to the current first-line truncation (preserve
  robustness for non-JSON/legacy observations). Preserve `artifacts`/`escalation_hint` only if they
  fit the budget. Never re-emit raw JSON as the `first_line`.
- **Acceptance criteria:**
  - A `plan` and an `interpret` JSON observation digest to lines containing `stage=plan` /
    `stage=interpret` respectively, **never** `stage=execute`.
  - A malformed/non-JSON observation still digests deterministically without raising.
  - The digest no longer contains the substring `"summary":{` raw JSON payload window.
  - New/updated unit tests in `tests/test_context.py` cover JSON, non-JSON, and empty bodies.
- **Dependencies:** none. **Blocks items 3, 4–7.**

#### 3. Hard total context budget in `build_llm_messages`

- **Goal:** the prompt sent to the LLM has a hard upper bound on characters, regardless of history
  length.
- **Files to touch:** [`loom/core/context.py`](loom/core/context.py:84),
  [`loom/core/config.py`](loom/core/config.py:87),
  [`tests/test_context.py`](tests/test_context.py:1).
- **Approach:** add `LoomConfig.max_total_context_chars` (default e.g. 24000) and a
  `max_total_context_chars` parameter to `build_llm_messages`. Build the system + digests + recent
  window, then enforce the cap with a **drop priority: system prompt > recent verbatim > digest >
  drop oldest**. Concretely: never drop the system message; shrink the recent window only after all
  older messages have been reduced to digests; if still over budget, drop digest lines oldest-first
  and replace with an explicit `[history truncated]` marker so the loss is visible to the agent.
- **Acceptance criteria:**
  - Property test: for `N` messages each arbitrarily large (e.g. 10 KB), the returned message list's
    total content length `<= max_total_context_chars` for a range of `N`.
  - The system prompt is never dropped; the newest message survives when at least the budget
    permits.
  - Dropping is deterministic and oldest-first; a `[history truncated]` marker appears when
    content was dropped.
  - `max_total_context_chars` is exposed via config and reported in `to_dict()`.
- **Dependencies:** soft dep on item 2 (digest quality determines how much fits). **Blocks items 4–7.**

#### A-1 exit gate

All of items 1–3 green, `ruff` clean, full test suite passes, and the A-1 regression tests encode
the three bug reproductions. **Only then** does B begin.

---

### Phase B — MVP on a real provider (the actual goal)

#### 4. Container: JVM + Nextflow in the image; `docker compose build`; verify `/ready`

- **Goal:** a built image where `/ready` returns `status=ok` (Nextflow detected) instead of 503.
- **Files to touch:** [`Dockerfile`](Dockerfile:12), [`docker-compose.yml`](docker-compose.yml:1),
  possibly a JVM install layer and a pinned Nextflow version, plus a README "Known limitations"
  update.
- **Approach:** base the image on a JRE/JDK (e.g. `eclipse-temurin` or install `default-jre-headless`
  over the slim base), install a **pinned** Nextflow release (verify a checksum), and ensure it is on
  `PATH` or set `LOOM_…`/`NextflowConfig.nextflow_path`. Keep the existing pip install from
  `pyproject.toml`. Run `docker compose build` and `docker compose up`.
- **Acceptance criteria:**
  - `docker compose build` succeeds.
  - `curl -s localhost:8000/ready` returns HTTP 200 with `{"status":"ok","nextflow":"<version>", ...}`
    — the `nextflow` field is non-null.
  - Nextflow version is pinned (not `latest`) and the pin is documented.
  - The `/ready` probe no longer depends on a mounted host binary.
- **Dependencies:** A-1 exit gate. Can run independently of items 5–7.

#### 5. Provider/model dropdown + API-key input in the Gradio Session tab

- **Goal:** a user can choose the LLM provider/model and supply an API key from the UI without
  editing env files on disk.
- **Files to touch:** [`web/gradio_demo.py`](web/gradio_demo.py:407),
  [`web/api_client.py`](web/api_client.py:1), [`web/ui_logic.py`](web/ui_logic.py:1),
  [`tests/test_ui.py`](tests/test_ui.py:1), and the session-creation API if the key/model must be
  passed per session ([`loom/server/api.py`](loom/server/api.py:1)).
- **Approach:** add a provider `Dropdown` and model `Dropdown` (populated from the price list /
  provider table) plus an API-key `Textbox(type="password")` to the Session tab. Wire the selection
  through `LoomApiClient` into session creation. Never log or echo the key; do not persist it in the
  report/artifacts. If the API does not yet accept per-session provider/model, add a minimal,
  validated field.
- **Acceptance criteria:**
  - The Session tab shows provider + model dropdowns and a masked key input; the chosen
    provider/model appears in the created session.
  - The key is never rendered back to the chat, the report, or the event log.
  - An invalid/empty key produces a clear, non-crashing error message from the API.
  - The stale "selector not connected" copy at
    [`web/gradio_demo.py:247`](web/gradio_demo.py:247) is replaced with accurate text (the
    text-only path does reach the selector).
  - `tests/test_ui.py` covers dropdown wiring, key masking, and the corrected text-only path.
- **Dependencies:** A-1 exit gate. Complements item 7.

#### 6. Real sha256 + SILVA `source_release` in `references/registry.yaml`

- **Goal:** the reference registry is pinned, so `loom references` exits 0 and reference checks are
  meaningful.
- **Files to touch:** [`references/registry.yaml`](references/registry.yaml:1),
  possibly [`loom/registry/references.py`](loom/registry/references.py:1) docs.
- **Approach:** for each of Oryza_sativa / Solanum_lycopersicum / SILVA(SSU), download the exact
  release artifact, compute the real sha256, and fill `sha256`; fill SILVA `source_release` and
  `source_date`. This is a **domain-expert data task** — values come from the authoritative source,
  not invented. Record provenance (URL + retrieval date) in comments.
- **Acceptance criteria:**
  - Every `sha256` is a real 64-hex digest (no `PLACEHOLDER`).
  - SILVA `source_release` is concrete (no `PLACEHOLDER`).
  - `loom references` exits 0 and prints all entries `pinned`.
  - Download URL + date documented per entry.
- **Dependencies:** A-1 exit gate. Independent of items 4–5.

#### 7. First real end-to-end run on a real provider; capture cost and verdict

- **Goal:** prove the MVP runs a real task end-to-end and produce the first real cost/verdict
  evidence.
- **Files to touch:** none (execution + observation); capture outputs under `runs/` and a short
  report in `plans/` or the run README.
- **Approach:** with items 4 and 6 done, run `ampliseq-16s-soil` (or the pinned rice case) against a
  real provider in the container; exercise HITL if it triggers; capture the run id, provider/model,
  token usage, total cost, and the verdict section from the report.
- **Acceptance criteria:**
  - A completed session (`status=done`) with a report and a verdict artifact is produced.
  - The cost summary shows non-zero tokens and a computed USD total (not `estimated` if the provider
    returns usage).
  - The run is reproducible from the documented command; the captured evidence path is recorded.
  - Budget check: total cost < the §6 product-plan budget per run.
- **Dependencies:** items 4, 6; needs item 5 only if driving from the UI (CLI is acceptable).

---

### Phase A-2 — measurement infrastructure (run in parallel with B, not before)

> A-2 does **not** block B. Start it alongside B once the A-1 exit gate is green.

#### 8. Pruning on/off toggle (config + `LOOM_PRUNING`) to enable A/B

- **Goal:** allow identical runs with pruning enabled vs disabled for measurement.
- **Files to touch:** [`loom/core/config.py`](loom/core/config.py:87),
  [`loom/core/context.py`](loom/core/context.py:84),
  [`loom/core/graph.py`](loom/core/graph.py:1) (the generate node caller),
  [`tests/test_context.py`](tests/test_context.py:1).
- **Approach:** add a boolean config field (e.g. `context_pruning_enabled: bool = True`) overridable
  by `LOOM_PRUNING`, and have `build_llm_messages` return the full history (still system-prefixed)
  when disabled. This is a measurement switch, not a production default.
- **Acceptance criteria:**
  - With pruning off, the full unpruned history reaches the LLM (assert via a capturing fake).
  - `LOOM_PRUNING=0` flips the behavior at runtime; `to_dict()` exposes the flag.
  - Default remains pruning-on.
- **Dependencies:** item 3 (budget interacts with the toggle). Parallel with B.

#### 9. `json_parse_success_rate` for plan/interpret surfaced in the cost summary

- **Goal:** visibility into how often the JSON-only plan/interpret contract actually parses, since a
  parse failure silently falls back to the deterministic path and can mask a broken LLM contract.
- **Files to touch:** [`loom/llm/cost.py`](loom/llm/cost.py:188),
  [`loom/server/store.py`](loom/server/store.py:1) (costs/metrics table),
  [`loom/app/graph.py`](loom/app/graph.py:1) (plan/interpret nodes),
  [`tests/test_cost.py`](tests/test_cost.py:1).
- **Approach:** record per-stage parse success/failure counts (plan, interpret) via the existing
  usage callback path, aggregate in the store, and render `json_parse_success_rate` per stage in the
  cost summary. No new runtime dependency.
- **Acceptance criteria:**
  - A stub LLM emitting invalid JSON lowers the plan parse-success rate and the deterministic
    fallback runs; a valid-JSON run reports 1.0.
  - The rate appears in `render_cost_summary` output with a denominator > 0.
  - Unit tests cover all-success, partial, and all-failure cases.
- **Dependencies:** none beyond A-1 exit gate. Parallel with B.

#### 10. Selector eval that exercises the real `select_pipeline` — accuracy AND calibration

- **Goal:** measure the LLM selector (not the fallback) and prove confidence is meaningful.
- **Files to touch:** [`benchmarks/eval_selector/run_eval.py`](benchmarks/eval_selector/run_eval.py:1)
  (new mode or new script), [`benchmarks/eval_selector/README.md`](benchmarks/eval_selector/README.md:1),
  [`tests/test_eval_selector.py`](tests/test_eval_selector.py:1), plus recorded/mock LLM fixtures.
- **Approach:** add an eval that calls
  [`select_pipeline`](loom/selector/classifier.py:147) with a **recorded or mock LLM** (deterministic,
  offline). Report:
  - **accuracy** at 1-sample and 3-sample configurations;
  - a **correct × confidence calibration matrix**: buckets of `confidence` against correctness, so
    under/over-confidence is visible;
  - the **"wrong with high confidence" rate** — the direct regression metric for finding 2.1;
  - a 1-sample vs 3-sample comparison so the token-economy trade-off is quantified.
- **Acceptance criteria:**
  - The eval calls `select_pipeline` (asserted in a test), not `build_candidates` alone.
  - Output includes the correctness × confidence matrix and a numeric "wrong with high confidence"
    rate; the rate is 0 on a fixture where the selector is calibrated.
  - The existing keyword-fallback gate is retained as a *separate* case set, clearly labeled.
  - Runs offline with no network/API key.
- **Dependencies:** item 1 (confidence semantics). Parallel with B.

#### 11. Quality-after-pruning eval — compare decisions, not tokens

- **Goal:** prove pruning does not silently change agent behavior.
- **Files to touch:** new eval under `benchmarks/` (e.g. `benchmarks/eval_pruning/`),
  using the toggle from item 8; README.
- **Approach:** run the **same task set** twice — pruning on and pruning off (item 8) — and compare
  the **agent decisions** (selected pipeline, plan steps, param choices, verdict/decision outputs),
  not token counts. Divergence is a failure, not an expected cost.
- **Acceptance criteria:**
  - The eval runs each task with pruning on and off and records a structured decision fingerprint.
  - A report shows per-task decision equality plus an aggregate divergence rate.
  - Any divergence is surfaced as a FAIL with the differing field, so it cannot be hidden by an
    average.
  - Token counts may be printed for context but are not the pass criterion.
- **Dependencies:** items 3, 8. Parallel with B.

#### 12. CLI vs serve race measurement + runtime budget

- **Goal:** (a) determine whether a CLI `loom run` racing a live `loom serve` worker can double-run
  a session, and (b) establish the real runtime budget for a batch of 10.
- **Files to touch:** measurement script/tests under `tests/` or `benchmarks/`;
  if a race is confirmed, [`loom/cli/main.py`](loom/cli/main.py:194),
  [`loom/queue/worker.py`](loom/queue/worker.py:67),
  [`loom/server/store.py`](loom/server/store.py:1) (lock/atomic dequeue).
- **Approach — measure before fixing:** launch `loom serve` (worker active) and, concurrently,
  enqueue 3 tasks via the CLI path; instrument which process executes each session. `run_once`
  calls [`store.dequeue()`](loom/queue/worker.py:87) and the docstring at
  [`worker.py:25`](loom/queue/worker.py:25) only claims single-thread-per-**process**, not single
  process — so verify whether `dequeue` is atomic across processes. **Only if the race is real**,
  fix with either an atomic claim/lock in the store **or** require `--no-worker`/a lock for CLI runs.
  Separately, run a **runtime budget** measurement: how many concurrent sessions fit with
  `nextflow.max_concurrent_runs` (default 2), container memory ceilings, and sqlite WAL lock
  contention for a **batch of 10** (time-to-complete, memory high-water mark, any `database is
  locked` retries).
- **Acceptance criteria:**
  - A documented measurement of who executed each of the 3 tasks (no double-execution on the
    measured configuration), or a confirmed reproduction if the race is real.
  - If confirmed: a fix (lock or documented `--no-worker` requirement) with a regression test, or an
    explicit written decision to defer with rationale.
  - Runtime budget report: max concurrent sessions observed, peak memory for a batch of 10, and
    whether sqlite lock contention occurred; limits documented in the README.
- **Dependencies:** item 3 (unrelated but same A-2 window); can run independently. Parallel with B.

---

### Phase C — later (hardening)

#### 13. Validate `ampliseq-16s-soil` against its pinned nf-core revision

- **Goal:** confirm the pipeline definition matches the actual nf-core revision it pins.
- **Files to touch:** [`pipelines/ampliseq-16s-soil/pipeline.yaml`](pipelines/ampliseq-16s-soil/pipeline.yaml:1),
  validation notes.
- **Approach:** resolve the pinned nf-core revision, verify parameter names/inputs against that
  revision's schema, and correct any drift.
- **Acceptance criteria:** every declared param/input is valid for the pinned revision; evidence of
  the check recorded; registry loading passes.
- **Dependencies:** item 6 (references).

#### 14. Verdict for runs without `ground_truth`

- **Goal:** produce a meaningful verdict even when `analysis.yaml` has no `ground_truth`.
- **Files to touch:** [`loom/provenance/verdict.py`](loom/provenance/verdict.py:1),
  [`loom/provenance/finalize.py`](loom/provenance/finalize.py:1),
  [`tests/test_provenance.py`](tests/test_provenance.py:1).
- **Approach:** define an explicit "no ground truth" verdict category (e.g. `unverified` /
  `inconclusive`) with the reason surfaced in the report, instead of omitting the verdict.
- **Acceptance criteria:** a run without `ground_truth` yields a report with a non-null verdict of
  the new category and an explanatory line; existing ground-truth runs are unchanged.
- **Dependencies:** none.

#### 15. Wire `loom references` into CI; extend the MCP guard to dynamic imports

- **Goal:** the two existing guards actually cover their intent.
- **Files to touch:** [`ci/regression.yml`](ci/regression.yml:36),
  [`ci/check_mcp_isolation.py`](ci/check_mcp_isolation.py:26),
  [`tests/test_ci_guards.py`](tests/test_ci_guards.py:1).
- **Approach:** add a CI step running `loom references` (expected exit 0 after item 6). Extend the
  MCP guard to detect dynamic imports (`importlib.import_module("loom.mcp…")`, `__import__("loom.mcp")`,
  `importlib.util.find_spec`/`spec_from_file_location` referencing `loom.mcp`) and to scan the
  guarded packages for string literals that name `loom.mcp` submodules.
- **Acceptance criteria:**
  - CI fails if any reference is unpinned.
  - A dynamic-import violation (`importlib.import_module("loom.mcp.client")` in a guarded package)
    is detected by the guard; a new test in `tests/test_ci_guards.py` asserts it.
  - Existing literal-import detection still passes.
- **Dependencies:** item 6 (references pinned) for the CI step to be green.

---

## 5. Required additions (cross-cutting)

- **Selector calibration eval (item 10).** Accuracy alone is insufficient: the eval must report a
  **correct × confidence matrix** and a **"wrong with high confidence" rate**, and compare 1-sample
  vs 3-sample.
- **Quality-after-pruning eval (item 11).** Compare **agent decisions** with pruning **on vs off**,
  not token counts. Pruning must not silently change behavior; divergence is a failure.
- **Runtime budget (item 12).** Report how many concurrent sessions fit, peak memory, and
  sqlite-lock behavior for a **batch of 10**, with documented limits.
- **Race CLI vs serve (item 12).** **Measure before fixing.** Only add a lock / require
  `--no-worker` if the race reproduces; otherwise record the negative result.

---

## 6. Ordering constraints (restated)

1. **A-1 before B** — items 1–3 must pass their exit gate before any B item starts.
2. **A-2 parallel with B** — items 8–12 start alongside B after the A-1 gate; they must **not** run
   before B and must **not** block B.
3. **C later** — items 13–15 after B and A-2.
4. **Do NOT do full A before B.**
