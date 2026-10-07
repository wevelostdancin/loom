# Loom — Token Economy & Single-Path Implementation Plan

Source of truth for the Orchestrator. Grounded in the code-fact audit. All work is code-level and verifiable.

> **Status: IMPLEMENTED & VERIFIED (2026-10-07).** All 6 phases are done. Definition-of-done verification: ruff clean, 475 passed / 5 skipped, selector eval 24/24 (1.000), no `loom.notifications` references, MCP isolation guard passes. See "Implementation notes" at the end.

## Locked decisions

- **History pruning**: deterministic (no extra LLM calls). Older observations collapse to a short deterministic digest; last N turns stay verbatim.
- **MCP**: KEEP as an isolated module. Add `loom/mcp/README.md` stating it is NOT wired into the graph, planned for v2.0 lab equipment, stdio-only today. Add a CI guard forbidding imports of `loom.mcp` from `loom/core`, `loom/server`, `loom/app`. Do NOT modify MCP code or its tests; do NOT add features.
- **Notifications**: DELETE `loom/notifications/` entirely. Remove WP10 webhook references from `loom/queue/worker.py` docstrings. Record in `/plans` roadmap: implement notifications only when a real channel exists.
- **Plan/interpret**: LLM-driven but JSON-output only. Markdown is rendered outside the LLM.
- **Selector**: 1 call by default, escalate to 3 only on an ambiguous answer.
- **CLI**: single execution path through `SessionRunnerService`; remove the "selector not implemented" branch.

## Environment & tooling rules (mandatory)

- Use MCP serena for symbol-level edits: `find_symbol`, `replace_symbol_body`, `insert_before_symbol/insert_after_symbol`, `rename_symbol`, `find_referencing_symbols`. Prefer these over raw text edits.
- Use the local venv explicitly: `.venv/bin/python -m pytest tests/ -q` and `.venv/bin/ruff check loom web tests benchmarks`.
- No new runtime dependencies.
- Preserve the `<execute>`/`<solution>` channel; do not introduce function-calling.

## Non-goals / do not touch

- Healing strategies (`loom/healing/strategies.py`) — signature and behaviour unchanged.
- RO-Crate ETL (`loom/provenance/etl.py`), sqlite store/checkpointer, `LocalStore`.
- v1.0 only (document, do not implement now): Python process sandbox, MinIO, Postgres, tool-calling framework, MCP wiring.

---

## Phase 1 — Token economy core ✅ DONE

### 1.1 Bounded context / history pruning
- **Files**: new `loom/core/context.py`; edit `loom/core/graph.py` `make_generate_node`; add config fields in `loom/core/config.py` (`context_recent_turns: int = 3`, `context_max_observation_chars: int = 800`).
- **Change**: add a pure function `build_llm_messages(system_prompt, messages, recent_turns, max_observation_chars) -> list[BaseMessage]`. It keeps `SystemMessage` + the last `recent_turns` user/assistant turns verbatim + a deterministic digest of earlier turns. Older `<observation>...</observation>` blocks become a one-line digest such as `stage=execute exit=0 first_line=...`. Never calls an LLM. `generate` uses it instead of `[SystemMessage] + state["messages"]`.
- **Success criteria**: on a long conversation the messages passed to the LLM contain the newest observation verbatim and omit the full text of early large observations; total prompt size is bounded.
- **Tests**: extend `tests/test_graph.py` with a `FakeLLM` capturing `llm.calls`, asserting early 10K observation is not present verbatim on a later iteration while the latest is.

### 1.2 Structured failure observation
- **Files**: `loom/app/graph.py` (`run_pipeline_node` failure path, currently `app/graph.py:324`); helper in `loom/healing/strategies.py` or new `loom/core/observations.py`.
- **Change**: replace the raw `FailureContext.stderr_tail` message with a compact JSON observation: `{"type":"pipeline_failure","error_class":<oom|missing_index|version_mismatch|unknown>,"exit_code":<int>,"interventions":[{"strategy":...,"action":...}],"suggested_next":"manual_review","raw_log_path":"<work_dir>/runner.log"}`. Derive `error_class` from `match_strategy`/intervention log, not by parsing the log again. Raw log stays on disk.
- **Success criteria**: the failure observation is valid JSON, contains no multi-line log content, and is under ~200 tokens.
- **Tests**: `tests/test_healing.py` / `tests/test_runner_service.py` assert JSON parses and the log tail text is absent from `messages`.

### 1.3 Selector single-call default
- **Files**: `loom/selector/classifier.py`.
- **Change**: first pass draws 1 sample. A valid registry pipeline name is accepted directly. Only a null/invalid answer escalates to 2 more samples, after which the existing 2/3 agreement + top-3 fallback applies. Keep `Selection`, `NUM_SAMPLES`, `MIN_AGREEMENT` semantics for the escalation path. Add config `selector_first_pass_samples: int = 1`.
- **Success criteria**: a confident stub LLM is invoked once; an ambiguous stub three times; fallback candidates unchanged.
- **Tests**: `tests/test_selector.py` counts `llm.calls`.

---

## Phase 2 — Structured observations contract ✅ DONE

### 2.1 `StageResult` + central renderer
- **Files**: new `loom/core/observations.py`; adopt in `loom/app/graph.py` stage nodes.
- **Change**: define
  ```python
  @dataclass
  class StageResult:
      stage: str  # "plan" | "params" | "run" | "interpret"
      status: str  # "ok" | "needs_hitl" | "failed"
      summary: dict
      artifacts: dict[str, str]
      escalation_hint: str | None
  ```
  One renderer `render_stage_observation(result) -> str` produces `<observation>{json}</observation>`. All stage nodes emit `StageResult`; no node builds observation strings ad hoc.
- **Success criteria**: a single renderer is the only place formatting observations; `run_pipeline` uses the structured failure object from 1.2 inside `StageResult.summary`.
- **Tests**: unit tests for the renderer; graph tests assert observations are JSON.

---

## Phase 3 — LLM-driven plan/interpret with JSON only ✅ DONE

### 3.1 `plan` node
- **Files**: `loom/app/graph.py` `plan` (currently `app/graph.py:237`); `loom/core/prompts/templates.py` `PLAN_TEMPLATE`.
- **Change**: invoke the LLM with `PLAN_TEMPLATE`; require strict JSON `{"steps":[{"name":str,"tool":str,"params":dict}],"rationale":str}`. On parse failure fall back to the current deterministic 3-step plan. Emit as a `StageResult`.
- **Success criteria**: JSON validated; deterministic fallback covered.
- **Tests**: `tests/test_graph.py` with a JSON-emitting fake and an invalid-JSON fake.

### 3.2 `interpret` node
- **Files**: `loom/app/graph.py` `interpret` (currently `app/graph.py:378`); `loom/provenance/report.py` `generate_report`; `INTERPRET_TEMPLATE`.
- **Change**: invoke the LLM with `INTERPRET_TEMPLATE`; require strict JSON `{"verdict_hint":str,"key_findings":[str],"caveats":[str]}`. The Markdown report is rendered from this JSON by the non-LLM renderer in `report.py`. Never ask the LLM for Markdown.
- **Success criteria**: LLM output is JSON; report rendering deterministic; existing report contract (sections, verdict) preserved.
- **Tests**: `tests/test_provenance.py` asserts the renderer output from a JSON interpretation.

### 3.3 Template wiring cleanup
- Remove the unreachable placeholder interpretation/plan text once the JSON paths land; ensure `PLAN_TEMPLATE`/`PARAMS_TEMPLATE`/`INTERPRET_TEMPLATE` are actually referenced.

---

## Phase 4 — CLI / server single path ✅ DONE

### 4.1 CLI unification
- **Files**: `loom/cli/main.py` (`run`, `_execute_analysis`).
- **Change**: drive execution through `SessionRunnerService` (same as the worker): create/lookup the session in `SessionStore`, submit the analysis, run a worker dispatch, resolve HITL via the service checkpoint, then read the report from the artifact store. Delete the `selector is not implemented yet` branch (currently `loom/cli/main.py:112-117`).
- **Success criteria**: `loom run` works for both explicit-pipeline and `pipeline: null` selector analyses; no bespoke graph loop remains in `cli/main.py`.
- **Tests**: `tests/test_cli.py` extended for the selector path.

### 4.2 Parity regression test
- **Files**: new test in `tests/test_cli.py` or `tests/test_runner_service.py`.
- **Change**: assert CLI and `POST /sessions/{id}/task` produce the same ordered node sequence for the same analysis, using the existing fakes.
- **Success criteria**: divergence fails the test.

---

## Phase 5 — Reference blocker ✅ DONE

### 5.1 `loom references` command
- **Files**: `loom/cli/main.py`; reuse `loom/registry/references.py`.
- **Change**: add `loom references` printing each reference and flagging `sha256 == PLACEHOLDER` as UNPINNED. Do not weaken `check_reference`. Document that real hashes are a domain-expert data task (`references/registry.yaml`).
- **Success criteria**: command lists all entries and clearly marks unpinned ones.
- **Tests**: `tests/test_cli.py` covers the output.

---

## Phase 6 — Cleanup of dead weight (MCP / notifications) ✅ DONE

### 6.1 MCP isolate + guard
- **Files**: new `loom/mcp/README.md`; CI guard in `ci/check_forbidden_deps.py` or a new `ci/` check wired into `ci/regression.yml`.
- **Change**: README states NOT WIRED, v2.0 lab equipment, stdio only, do not use as agent tool-calling layer; document the `create_mcp_server` export use case (expose loom tools to Cursor/Claude Desktop). Guard fails if `loom/mcp` is imported from `loom/core`, `loom/server`, `loom/app`.
- **Success criteria**: guard fails on an intentional violating import; MCP tests still pass.

### 6.2 Delete notifications
- **Files**: delete `loom/notifications/`; edit `loom/queue/worker.py` docstrings to remove "webhook notification — WP10"; add roadmap note in `plans/`.
- **Success criteria**: no references to `loom.notifications` remain (`grep`); worker docstrings neutral.

---

## Verification (definition of done) ✅ ALL PASS (2026-10-07)

1. `.venv/bin/ruff check loom web tests benchmarks` — **All checks passed!**
2. `.venv/bin/python -m pytest tests/ -q` — **475 passed, 5 skipped** in 63s.
3. `.venv/bin/python benchmarks/eval_selector/run_eval.py` — **accuracy 24/24 = 1.000 (threshold 0.8), PASS**.
4. `grep -r "loom.notifications" loom tests web` — **no matches** (exit 1).
5. Bounded prompt size: `tests/test_context.py` + `tests/test_graph.py` (18 tests via `-k "bounded or prompt_size or context"`) — pass.
6. Failure observation JSON without raw log: `tests/test_healing.py` + `tests/test_observations.py` (17 tests via `-k "failure or observation or json"`) — pass.
7. Selector 1 call vs 3 calls: `tests/test_selector.py` (3 tests via `-k "call or escalation or first_pass or ambiguous"`) — pass.
8. CLI/server identical node sequence: `tests/test_cli.py` parity test (1 test via `-k "parity or sequence or node"`) — pass.
9. `python ci/check_mcp_isolation.py` — **OK: no loom.mcp imports in loom/core/, loom/server/, loom/app/**.

---

## Implementation notes / discovered constraints

Recorded for future maintainers; nothing here changes the locked decisions above.

- **Failure payload extraction**: the structured failure observation is built by two additive helpers in `loom/healing/strategies.py` — `build_failure_observation` (message text) and `build_failure_payload` (raw dict). Both are additive; strategy behaviour and signatures are unchanged, per the non-goals.
- **`stage_llm` keyword**: `make_stage_nodes` in `loom/app/graph.py` takes a `stage_llm` keyword argument; stage nodes (plan/params/run/interpret) receive the LLM through it. When adding a stage node, pass it through this keyword rather than reaching into state.
- **`--task` CLI option**: `loom run` now accepts `--task` (free-text analysis description) in addition to an explicit pipeline; the selector path (`pipeline: null`) goes through `SessionRunnerService` like the worker. The old "selector not implemented" branch is deleted.
- **`cancel_batch` docstring**: cleaned up in `loom/queue/batch.py` — the WP10 webhook wording was removed along with the `loom/notifications/` package; no behavioural change.
- **`loom references` exit contract**: the command prints every registry entry, flags `sha256 == PLACEHOLDER` as UNPINNED, and exits with code 1 when any unpinned reference exists (0 otherwise). CI/scripts can rely on the exit code. Real hashes remain a domain-expert data task (see README section and `references/registry.yaml`).
- **MCP isolation guard**: implemented as `ci/check_mcp_isolation.py` (not an extension of `check_forbidden_deps.py`) and wired as a step in `ci/regression.yml`. It fails if `loom.mcp` is imported from `loom/core`, `loom/server`, or `loom/app`.
- **Selector eval**: `benchmarks/eval_selector/run_eval.py` reports 24/24 accuracy with the single-call default + escalation path; the eval stubs the LLM, so it runs offline.
- **Known warnings (non-blocking)**: pydantic emits `UserWarning: reference sha256 is a PLACEHOLDER` from placeholder registry entries by design; starlette emits an `anyio` deprecation warning from its own test client. Neither affects the definition of done.

1. `.venv/bin/ruff check loom web tests benchmarks` clean.
2. `.venv/bin/python -m pytest tests/ -q` green (including updated tests).
3. `.venv/bin/python benchmarks/eval_selector/run_eval.py` still passes.
4. `grep -r "loom.notifications" loom tests web` returns nothing.
5. A test proves bounded prompt size in the generate loop.
6. A test proves pipeline-failure observation is JSON without raw log content.
7. A test proves selector uses 1 call for confident answers and 3 for ambiguous ones.
8. A test proves CLI and server produce identical node sequences.
