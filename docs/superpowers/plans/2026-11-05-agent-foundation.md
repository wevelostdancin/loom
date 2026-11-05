# Loom Agent Foundation Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpower-subagent-driven-development (recommended) or superpower-executing-plans to implement this plan task-by-task. Steps use checkbox (- [ ]) syntax for tracking.

**Goal:** Заменить все текущие пути запуска анализа одним durable ExecutionPlan и PlanExecutor, чтобы agent/chain/single-pipeline/preflight/healing/reproduce переживали restart без дублей, проверяли обязательные outputs и писали provenance из машинных фактов.

**Architecture:** PlanProposal или explicit chain компилируется в immutable ExecutionPlan с plan_hash, limits и output contracts. План сохраняется в PlanStore до первого RunRecord. PlanExecutor запускает DAG через единственный NextflowStepRunner; каждый attempt имеет свой work_dir, launch lock, write-ahead RunRecord и content-addressed idempotency key. Transcript модели durable; recovery загружает сохранённый план и ledger, а не планирует заново. Provenance и отчёт строятся из plans/runs/artifacts, текст LLM — только interpretation.

**Tech Stack:** Python 3.11+, Pydantic v2, SQLite, PyYAML, existing Nextflow runner, LangChain chat adapter, pytest.

**Spec:** docs/superpowers/specs/2026-11-05-agent-foundation-design.md

## Global Constraints

- Не добавлять новые пайплайны, скиллы, bio-tools, MCP-инструменты или marketplace.
- Не добавлять зависимости: Pydantic, SQLite, PyYAML и существующие библиотеки.
- Ни один аналитический side effect не запускается без сохранённого ExecutionPlan, launch intent и RunRecord.
- Все аналитические пути идут через PlanExecutor: agent loop, explicit chain, single pipeline, QC preflight, healing, reproduce.
- Work dir включает attempt; новый attempt не видит outputs предыдущего.
- Exit code 0 без обязательных outputs — failed step.
- Нет done без provenance из PlanStore/RunLedger.
- Manual-resume отправляет провайдеру только валидный transcript; transcript — единственная history.
- Один execution driver на deployment; multi-process execution/HA не входит.
- Тесты не используют реальные LLM, Docker или внешний Nextflow. Для process-group cancel допускается локальный fake process.
- Каждая задача: failing test → минимальная реализация → green test.
- Каждая задача заканчивается independent review через dsh_code_review с context spec. Незакрытые P0/P1 findings блокируют следующий task.
- Коммиты conventional commits на английском.

## Review Focus

- Crash/restart/ownership: launch lock и live pid не дают второй Nextflow; unknown exit не становится success; shutdown не убивает чужой run. Test owners: Tasks 5, 8, 9.
- Retry после неудачного attempt: старые outputs в общем work_dir не должны сделать новый attempt успешным. Test owner: Task 4.
- Manual-resume после assistant с двумя tool_calls: все provider-visible ToolMessage, включая synthetic stubs, должны восстановиться и быть приняты fake provider. Test owner: Task 7.
- Любой production path вне execution layer, вызывающий runner напрямую, либо exit 0 без OutputVerifier: guard test и single-pipeline test должны падать. Test owners: Tasks 4, 6.
- Provenance без сохранённого plan body или с answer/execute/observation как evidence: RO-Crate test должен падать. Test owner: Task 9.

## P0 Traceability

- Один execution path -> Tasks 2, 4, 5, 6.
- Durable plan и recovery -> Tasks 3, 5, 7, 8.
- Manual transcript -> Task 7, reconciliation in Task 8.
- False success и stale outputs -> Tasks 4, 6.
- Provenance -> Tasks 3, 9.
- Orphan cancellation -> Tasks 5, 8.
- Tool argument contract -> Task 1.
- Store sequence integrity -> Task 3.

---

### Task 1: Typed tool contract and structured results

**Files:**
- Modify: loom/agent/tools/base.py
- Modify: loom/agent/tools/files.py
- Modify: loom/agent/tools/pipeline.py
- Modify: loom/agent/loop.py
- Test: tests/test_agent_tool_contract.py
- Test: tests/test_agent_tools.py
- Test: tests/test_agent_loop.py

**Interfaces:**
- Consumes: existing ToolSpec/ToolResult and loop.
- Produces:
  - ToolSpec(name, description, effect, args_model: type[BaseModel], run)
  - ToolResult(ok, output="", summary="", data=field(default_factory=dict), artifacts=(), run_id=None, error_code=None, error=None, full_output=None)
  - ToolDispatcher.run(spec, arguments) -> ToolResult; validate is private to the dispatcher.
- ToolResult.output remains model-facing for compatibility; fields are additive.
- No optional schema fallback: every ToolSpec has a strict args model (strict=True, extra=forbid).
- Loop calls only ToolDispatcher.run; ToolSpec.run is not called outside the dispatcher.

- [ ] **Step 1: Write failing contract tests**

tests/test_agent_tool_contract.py:
- missing required argument is rejected without calling the handler;
- extra argument is rejected;
- a numeric field rejects a string and a string field rejects a number (strict mode);
- nested object schema is accepted for a test tool;
- registry.specs() emits object schema with required fields;
- invalid arguments become an observation and error_code=invalid_arguments without calling spec.run;
- loop has no direct spec.run call and dispatcher is the only call point.

- [ ] **Step 2: Run tests and verify they fail**

Run: UV_CACHE_DIR="$PWD/.uv-cache" uv run --frozen pytest tests/test_agent_tool_contract.py -q
Expected: FAIL because args_model and ToolDispatcher do not exist.

- [ ] **Step 3: Implement args models and dispatcher**

Add strict Pydantic args models for every tool. Build JSON Schema with model_json_schema(). ToolDispatcher validates, authorizes simple effect bounds, invokes the handler and returns ToolResult; loop never accesses spec.run. Update every ToolSpec construction in loom and tests; no fallback.

- [ ] **Step 4: Preserve structured results**

Include run_id, summary and error_code in the agent_step event payload. Provider-visible observation is summary plus full_output artifact reference, not full output. Keep decisions table unchanged; durable execution facts belong to RunLedger.

- [ ] **Step 5: Run focused tests**

Run: UV_CACHE_DIR="$PWD/.uv-cache" uv run --frozen pytest tests/test_agent_tool_contract.py tests/test_agent_tools.py tests/test_agent_loop.py tests/test_agent_model.py -q
Expected: PASS.

- [ ] **Step 6: Independent review before commit**

Run dsh_code_review with: "Review task 1 against the spec. Attack schema coercion, nested schemas, invalid-call side effects, and compatibility of existing tools. Report P0/P1 findings only."
Expected: no unresolved findings.

- [ ] **Step 7: Commit**

git add loom/agent/tools loom/agent/loop.py tests/test_agent_tool_contract.py tests/test_agent_tools.py tests/test_agent_loop.py
git commit -m "refactor(agent): validate tool arguments with typed contracts"

---

### Task 2: ExecutionPlan, PlanProposal and compilers

**Files:**
- Create: loom/execution/__init__.py
- Create: loom/execution/models.py
- Create: loom/execution/compiler.py
- Modify: loom/registry/loader.py (ExpectedOutput.kind)
- Modify: pipelines/fastq-trim-local/pipeline.yaml (trimmed kind=dir)
- Test: tests/test_execution_plan.py
- Test: tests/test_pipeline_manifests.py

**Interfaces:**
- Consumes: ChainSpec, ChainStep, PipelineSpec, RegistryIndex, workspace/read roots, PlanLimits.
- Produces:
  - ExecutionPlan, PlanProposal, PlanStep, OutputContract, ResourceRequest, PlanLimits, PlanRun, PlanStatus, StepStatus
  - PlanStep includes kind=pipeline|repair, pipeline_content_hash, reference_sha256 and parent_run_id where applicable.
  - compile_chain(chain, registry, session_id, workspace, read_roots, limits) -> ExecutionPlan
  - compile_agent_proposal(proposal, registry, session_id, workspace, read_roots, limits) -> ExecutionPlan
  - compile_single_pipeline(pipeline, registry, session_id, workspace, read_roots, limits) -> ExecutionPlan
  - compile_explicit_pipeline(pipeline: PipelineSpec, source: str, session_id, workspace, read_roots, limits) -> ExecutionPlan for reproduce manifests outside the registry
  - validate_plan(plan, registry, workspace, read_roots) -> None
  - pipeline_content_hash(pipeline: PipelineSpec) -> str
- PlanProposal cannot set session_id, plan_id, revision, limits, policy or plan_hash.
- plan_id is deterministic (plan-<sha256(body)>), never model-controlled, and existing plan_id is never overwritten.
- OutputContract.kind is file|dir; min_bytes defaults to 1 for files; dir uses a non-empty deterministic tree manifest and hash. Multiple glob matches use sorted first and record all matches.
- ExpectedOutput gains kind=file|dir (default file); fastq-trim-local results/trim is marked dir.
- Recompiling identical logic yields the same plan_id; changed logic yields a new one.
- All compilers take explicit roots and registry; local pipeline hashing resolves from the recorded registry root, not cwd.

- [ ] **Step 1: Write failing model tests**

tests/test_execution_plan.py:
- duplicate id, unknown dependency, cycle, unknown/draft pipeline are rejected;
- self-reference and empty steps rejected;
- absolute/escaping input outside workspace/read roots rejected before compilation succeeds;
- proposal with session_id/plan_id/revision rejected;
- output contracts inherit expected_outputs and min_bytes=1;
- a pipeline with no expected_outputs is rejected before execution;
- file/dir output kinds are compiled correctly; the real fastq-trim-local results/trim directory compiles and verifies;
- recompiling the same plan yields the same deterministic plan_id; changed steps yield a new plan_id; changing only limits does not change plan_id;
- explicit reproduce PipelineSpec compiles without registry membership but with manifest provenance;
- multiple output matches have deterministic first path and all matches recorded;
- changing local .nf bytes changes pipeline_content_hash;
- changing deps/inputs/params changes plan_hash;
- limits are present in every compile entry point.

- [ ] **Step 2: Run tests and verify they fail**

Run: UV_CACHE_DIR="$PWD/.uv-cache" uv run --frozen pytest tests/test_execution_plan.py -q
Expected: FAIL because loom.execution does not exist.

- [ ] **Step 3: Implement frozen models and compilers**

Use ConfigDict(extra="forbid", frozen=True), tuples for collections, canonical JSON for plan_hash. Canonical plan body includes session_id, goal, ordered steps with resolved inputs/params, pipeline content hashes, output contracts and parent_run_id; it excludes plan_id/hash/revision/limits/created_at/randomness. Resolve roots and validate params before returning a plan. Map pipeline resource hints into ResourceRequest with measured=False and conservative defaults when absent. Do not call a runner.

- [ ] **Step 4: Add adversarial tests**

Cover symlink escape, path with .., misspelled pipeline, duplicate output names, non-scalar params, and PlanProposal trying to inject policy. Assert no runner callback invoked.

- [ ] **Step 5: Run focused tests and mypy**

Run: UV_CACHE_DIR="$PWD/.uv-cache" uv run --frozen pytest tests/test_execution_plan.py tests/test_pipeline_manifests.py -q
Run: UV_CACHE_DIR="$PWD/.uv-cache" uv run --frozen mypy loom/execution
Expected: PASS.

- [ ] **Step 6: Independent review before commit**

Run dsh_code_review with: "Review task 2. Try to construct a plan that validates but escapes roots, uses a draft pipeline, aliases outputs or changes hash after validation. Check optional/limits semantics. Report P0/P1 findings only."
Expected: no unresolved findings.

- [ ] **Step 7: Commit**

git add loom/execution tests/test_execution_plan.py
git commit -m "feat(execution): add immutable plans and safe compilers"

---

### Task 3: PlanStore, RunLedger and atomic sequences

**Files:**
- Modify: loom/server/store.py
- Create: loom/execution/plan_store.py
- Create: loom/execution/ledger.py
- Test: tests/test_plan_store.py
- Test: tests/test_run_ledger.py
- Test: tests/test_store_sequences.py

**Interfaces:**
- Consumes: SessionStore connection/schema, ExecutionPlan.
- Produces:
  - plans table: plan_id, session_id, revision, plan_hash, body_json, created_at.
  - sessions.active_plan_id, sessions.active_plan_revision, updated atomically by PlanStore.save.
  - PlanStore.save(plan) -> str (atomically inserts plan and switches active pointer); load(plan_id, revision) -> ExecutionPlan; active_for_session(session_id) -> ExecutionPlan | None.
  - runs table: run_id, session_id, plan_id, revision, step_id, attempt, tool_call_id, idempotency_key UNIQUE, UNIQUE(plan_id, revision, step_id, attempt), owner_instance_id, boot_id, heartbeat_at, state, verification_state, request_json, result_json, work_dir, launch_lock, pid, exit_code, inputs_hash, input_manifest, outputs_json, output_hashes_frozen, timestamps, error.
  - RunLedger.prepare(plan, step, attempt, work_dir, input_manifest, idempotency_key, request) -> RunRecord
  - RunLedger.mark_launch_lock(run_id, lock_path), mark_running(run_id, pid), freeze_outputs(run_id, hashes), mark_verification(run_id, state), finish(run_id, state, result, exit_code), accept_without_exit_code(run_id, actor)
  - RunLedger.find, open_runs, get; claim_owner(run_id, owner, boot_id), heartbeat, release_owner, adopt_stale_runs(session_id, new_owner, new_boot_id) after lease claim.
  - delete_session removes plans, runs and existing session_facts before the session row; Task 7 extends it to agent_messages.
  - SessionStore.next_session_seq(session_id, table: SequenceTable) used by events, decisions and later agent_messages; table is an allowlisted enum, never raw SQL.
  - execution_leases(session_id PK, owner_instance_id, boot_id, heartbeat_at, expires_at); claim_execution(session_id, owner, boot, ttl) -> bool; heartbeat_execution; release_execution.
  - sessions.runtime column: "agent" | "graph"; SessionStore.create_session(..., runtime) writes it in the insert; migration defaults existing rows to "graph".
- RunState, StepStatus and VerificationState are typed enums and stored using their values.
- Terminal execution state is immutable; verification_state may be invalidated with audit event.

- [ ] **Step 1: Write failing PlanStore tests**

- save/load round-trips exact plan_hash and body;
- replan appends a new revision and leaves old body unchanged;
- duplicate plan_id/revision with a different body is rejected;
- two owners cannot claim the same execution lease;
- create_session persists runtime atomically with the session row;
- execution lease is exclusive across two SessionStore connections; expired lease can be reclaimed only after the old owner is stale;
- adoption transfers open runs from a stale boot owner to the new owner and records previous_owner;
- concurrent SessionStore initialization on an old database does not race ALTER/duplicate-column;
- no RunRecord can be created whose plan is absent;
- save writes body and active_plan_id/revision in one transaction;
- saving the identical deterministic plan is idempotent even with open runs;
- save rejects a different plan while the session has open RunRecords;
- active_for_session returns the activated revision, not merely the latest row.

- [ ] **Step 2: Write failing RunLedger tests**

- prepare is idempotent for the same key and returns existing record;
- tool_call_id is persisted when the run originated from an agent tool call;
- retry with attempt 2 creates a second row and preserves attempt 1;
- recompiling identical logic yields the same plan_id and reuses the same idempotency key;
- a foreign owner cannot transition prelaunch/running or finish the row;
- work_dir is fixed at prepare, before any launch;
- terminal row cannot be overwritten by stale prepare;
- only owner_instance_id/boot_id can transition prelaunch/running; a foreign open row is never mutated;
- verification_state can become invalid without rewriting execution history;
- accept_without_exit_code is the only terminal transition for unknown exit and records actor;
- open_runs returns prelaunch/running/interrupted/verified_without_exit_code only;
- delete_session removes plans, runs and session_facts; Task 7 covers agent_messages;
- input_manifest has deterministic path/size/sha256 entries and survives reopen;
- changing input bytes changes the manifest and idempotency key;
- symlink escaping workspace/read roots is rejected before hashing.

- [ ] **Step 3: Write failing sequence tests**

tests/test_store_sequences.py uses two SessionStore instances (separate connections) in threads:
- event seq values are unique and increasing;
- decision seq values are unique;
- replay has every row exactly once;
- a partial insert failure leaves no gap that loses replay semantics.

Do not claim multi-process execution support; this test only covers store-level concurrent writers.

- [ ] **Step 4: Run tests and verify they fail**

Run: UV_CACHE_DIR="$PWD/.uv-cache" uv run --frozen pytest tests/test_plan_store.py tests/test_run_ledger.py tests/test_store_sequences.py -q
Expected: FAIL because stores and atomic sequences are absent.

- [ ] **Step 5: Implement schema/migrations and stores**

Use one atomic SQL statement per sequence allocation; never SELECT MAX in one transaction and INSERT outside it. Keep the process lock but do not rely on it for separate connections. Serialize schema migrations with a schema_version row under BEGIN IMMEDIATE. Add delete_session cleanup for every new table. Add a migration for sessions.runtime and all new tables.

- [ ] **Step 6: Run focused tests**

Run: UV_CACHE_DIR="$PWD/.uv-cache" uv run --frozen pytest tests/test_plan_store.py tests/test_run_ledger.py tests/test_store_sequences.py tests/test_store_journal.py tests/test_events.py -q
Expected: PASS.

- [ ] **Step 7: Independent review before commit**

Run dsh_code_review with: "Review task 3. Attack idempotency, retry attempts, crash windows, plan absence, terminal immutability and concurrent sequence allocation. Report P0/P1 findings only."
Expected: no unresolved findings.

- [ ] **Step 8: Commit**

git add loom/server/store.py loom/execution tests/test_plan_store.py tests/test_run_ledger.py tests/test_store_sequences.py
git commit -m "feat(store): persist plans and write-ahead run records"

---

### Task 4: PlanExecutor and OutputVerifier

**Files:**
- Create: loom/execution/executor.py
- Create: loom/execution/outputs.py
- Test: tests/test_plan_executor.py
- Test: tests/test_output_verifier.py

**Interfaces:**
- Consumes: ExecutionPlan, RunLedger, StepRunner, CancellationToken.
- Produces:
  - CancellationToken with cancelled, cancel(), on_cancel(callback)
  - StepRunner.run(step, inputs, token: CancellationToken) -> StepExecution
  - StepExecution(state: RunState, exit_code, work_dir, outputs, error_code, error)
  - PlanExecutor(ledger, step_runner, base_work_dir, owner_instance_id, boot_id).execute(plan, token, on_step_done=None) -> PlanRun
  - on_step_done(completed: int, total: int, step: PlanStep, result: StepExecution) -> None
  - OutputVerification(ok, artifacts, hashes, matches, error_code, error)
  - verify_outputs(step, work_dir) -> OutputVerification
- Work dir: base_work_dir/agent/session_id/plan_id/step_id/attempt-N.
- New attempt never reuses previous attempt work_dir.
- Optional step failure -> dependents skipped, required plan may still succeed_with_warnings.
- Legacy run_dag remains unchanged in this task and is removed/adapted in Task 6; no new scheduler is added elsewhere.

- [ ] **Step 1: Write failing executor tests**

tests/test_plan_executor.py:
- independent steps start concurrently; dependent steps wait;
- required missing/empty/unreadable output fails step and skips dependents;
- directory output is non-empty and gets a deterministic tree manifest/hash;
- non-zero exit can never succeed even when outputs exist;
- output with multiple matches records deterministic first artifact and all matches;
- optional step failure yields step status failed_optional, plan succeeded_with_warnings and records error;
- memory/parallel bounds respected;
- cancellation prevents new steps and executor does not return until every started StepRunner is cancelled/joined;
- existing succeeded record reused only when frozen hashes match, not re-hashed from disk;
- disappeared or changed outputs set verification invalid and fail closed; session not done;
- completed outputs with a missing exit code become verified_without_exit_code, never succeeded;
- attempt 2 work dir is empty even when attempt 1 left valid outputs;
- input manifest for a directory is deterministic and changing one file changes the key;
- two sessions with identical steps/inputs get distinct keys and work dirs;
- same attempt prelaunch retry uses same key;
- outputs complete while record is running and exit code 0 is recorded: verify and finish without relaunch.

- [ ] **Step 2: Run tests and verify they fail**

Run: UV_CACHE_DIR="$PWD/.uv-cache" uv run --frozen pytest tests/test_plan_executor.py tests/test_output_verifier.py -q
Expected: FAIL because executor and verifier do not exist.

- [ ] **Step 3: Implement generic scheduler and verifier**

Use dependency-ready scheduling and bounded ThreadPoolExecutor. Prepare RunRecord before calling StepRunner. Verify outputs after exit 0. Freeze file/tree hashes once through freeze_outputs in the terminal transaction; all readers use those values. Do not copy scheduling logic elsewhere. Do not return while a started step is still live.

- [ ] **Step 4: Implement resource and cancellation behavior**

Use plan.limits for max_parallel and memory. CancellationToken callbacks are invoked on cancel. Executor stops launching new steps, marks unstarted steps cancelled, and preserves deterministic result order.

- [ ] **Step 5: Run focused tests**

Run: UV_CACHE_DIR="$PWD/.uv-cache" uv run --frozen pytest tests/test_plan_executor.py tests/test_output_verifier.py -q
Expected: PASS.

- [ ] **Step 6: Independent review before commit**

Run dsh_code_review with: "Review task 4. Attack stale attempt outputs, false success, dependency races, optional semantics, verification mutations and cancellation. Report P0/P1 findings only."
Expected: no unresolved findings.

- [ ] **Step 7: Commit**

git add loom/execution tests/test_plan_executor.py tests/test_output_verifier.py
git commit -m "feat(execution): verify outputs in the durable plan executor"

---

### Task 5: NextflowStepRunner and orphan-safe cancellation

**Files:**
- Create: loom/execution/nextflow_runner.py
- Modify: loom/runner/nextflow.py
- Test: tests/test_nextflow_step_runner.py
- Test: tests/test_nextflow_cancel.py

**Interfaces:**
- Consumes: existing run_pipeline/wait/cancel, detect_run_state, PlanStep, PlanLimits.
- Produces:
  - NextflowStepRunner.step(step, inputs, token) -> StepExecution
  - launch lock file in work_dir created with O_EXCL before Popen; lifecycle: create → launch.json durable → running → terminal → remove. Failure before Popen removes the lock and records prelaunch_failed.
  - atomic launch.json {run_id, pid, start_time}, written tmp+rename; nextflow.pid remains compatibility/diagnostic.
  - reuse the existing nextflow _ACTIVE_RUNS/get_active_run registry; no second live-handle map.
  - cancel_work_dir(work_dir: Path) -> bool verifies launch.json pid, start_time, cmdline and detect_run_state; unverifiable/truncated/foreign pid is a no-op + HITL.
- Popen → pid write window is protected by launch lock. Recovery treats lock-without-pid or unparseable launch.json as interrupted/HITL, not finished and not retry.
- New runs use launch.json + detect_run_state as the single liveness source; nextflow.pid is legacy fallback. Conflicting/unparseable metadata is HITL; pid field is diagnostic.
- Cancel after restart reads durable work_dir/launch.json and kills process group, escalating SIGTERM → SIGKILL.

- [ ] **Step 1: Write failing runner tests**

tests/test_nextflow_step_runner.py with fake runner:
- valid step launches with params-file and attempt work_dir;
- output success returns StepExecution with verified work_dir;
- launch lock exists before fake Popen and is removed only after pid/state reconciliation;
- validation failure before Popen removes the lock and records prelaunch_failed;
- lock-without-pid or unparseable launch.json returns interrupted/HITL, never a second launch;
- detect_run_state=live returns interrupted without launch;
- detect_run_state=finished validates outputs and does not launch duplicate;
- cancelled token cancels the fake process and returns cancelled.

- [ ] **Step 2: Write failing orphan-cancel tests**

tests/test_nextflow_cancel.py:
- cancel_work_dir reads atomic launch.json and terminates a real local process group started for the test;
- SIGTERM is attempted first, SIGKILL escalates after timeout;
- missing/stale/unparseable launch metadata is a safe no-op + HITL;
- recycled pid or foreign cmdline is a safe no-op, never kills an unrelated process;
- lock/launch.json cleanup is idempotent.
Mark platform-specific tests with an explicit skip only where process groups are unsupported.

- [ ] **Step 3: Run tests and verify they fail**

Run: UV_CACHE_DIR="$PWD/.uv-cache" uv run --frozen pytest tests/test_nextflow_step_runner.py tests/test_nextflow_cancel.py -q
Expected: FAIL because NextflowStepRunner and cancel_work_dir do not exist.

- [ ] **Step 4: Implement launch intent and runner**

Create launch lock before calling run_pipeline. Write launch.json atomically immediately after launch. Use the existing nextflow live-handle registry for same-process cancel. On token cancel, call cancel_work_dir. On restart, cancel_work_dir is the only primitive needed; it verifies attribution before any signal.

- [ ] **Step 5: Run focused tests**

Run: UV_CACHE_DIR="$PWD/.uv-cache" uv run --frozen pytest tests/test_nextflow_step_runner.py tests/test_nextflow_cancel.py tests/test_agent_nextflow_worker.py -q
Expected: PASS; legacy worker tests may be removed only in Task 6.

- [ ] **Step 6: Independent review before commit**

Run dsh_code_review with: "Review task 5. Attack Popen-to-pid crash, launch lock cleanup, recycled pid, live process after restart, process-group kill and zombie handling. Report P0/P1 findings only."
Expected: no unresolved findings.

- [ ] **Step 7: Commit**

git add loom/execution/nextflow_runner.py loom/runner/nextflow.py tests/test_nextflow_step_runner.py tests/test_nextflow_cancel.py
git commit -m "feat(execution): add launch-safe Nextflow step runner"

---

### Task 6: One execution path for sessions, graph and legacy callers

**Files:**
- Modify: loom/agent/tools/pipeline.py
- Modify: loom/agent/session.py
- Modify: loom/server/runner_service.py
- Modify: loom/server/api.py
- Modify: loom/server/pilot.py
- Modify: loom/cli/main.py
- Modify: loom/app/session_graph.py
- Modify: loom/chains/dag.py
- Modify or delete: loom/chains/executor.py
- Modify: loom/healing/orchestration.py
- Modify: loom/reproduce/run.py
- Delete: loom/agent/launcher.py
- Delete: loom/agent/nextflow_worker.py
- Delete or rewrite: tests/test_agent_launcher.py, tests/test_agent_nextflow_worker.py
- Test: tests/test_plan_wiring.py
- Test: tests/test_single_execution_path.py
- Test: tests/test_agent_pipeline_tool.py
- Test: tests/test_runner_agent.py
- Test: tests/test_chain_session.py
- Test: tests/test_chain_dag.py
- Test: tests/test_chains.py
- Test: tests/test_healing.py
- Test: tests/test_reproduce.py
- Test: tests/test_pilot.py
- Test: tests/test_cli.py

**Interfaces:**
- Consumes: PlanStore, PlanExecutor, NextflowStepRunner, compilers.
- Produces:
  - agent tool run_plan(proposal: PlanProposal) -> ToolResult
  - agent tool read_run(run_id) -> ToolResult
  - graph projection PlanRun -> run_result and facts chain/results_digest
  - healing intervention events projected to the session
  - all analytical paths compile a plan and call PlanExecutor
- Remove pipeline_launcher, _track_agent_run, _agent_run_ids and legacy launcher wiring.
- Old wait_run/read_logs are removed from the agent registry.
- Direct runner calls are allowed only in loom/execution/nextflow_runner.py (and low-level definitions in loom/runner/nextflow.py).

- [ ] **Step 1: Write failing single-path tests**

tests/test_plan_wiring.py:
- explicit chain, single pipeline, QC preflight, healing and reproduce all invoke the same PlanExecutor spy;
- graph resume loads active plan and does not recompile; completed plan steps are reused;
- agent_loop=False and agent_loop=True both require OutputVerifier for every analysis run before done;
- QC preflight uses a one-step plan and rejects a zero-byte qc summary;
- agent run_plan uses PlanProposal and rejects injected plan fields;
- invalid plan returns ok=False and does not create RunRecord;
- read_run returns status, exit codes, outputs and log tail;
- run_plan progress emits existing pipeline_progress fields: step, status, completed_steps, total_steps, percent; skipped/failed steps count as completed so progress reaches 100; the event source is a PlanRun step, not run_dag;
- plan result is projected into run_result with every step run_id/work_dir/exit_code;
- healing is not invoked while any step is running; after PlanRun returns, a repair revision with only repair steps/parent_run_id is activated and reaches the session as an event;
- a repair activation attempted while a sibling is running is rejected and produces no side effect;
- sessions.runtime is persisted at session creation/enqueue and survives reopen.

- [ ] **Step 2: Write failing direct-runner guard**

tests/test_single_execution_path.py uses an import-graph/AST guard:
- production modules outside loom/execution/nextflow_runner.py may not import loom.runner.nextflow or loom.app.runner, and may not call default_runner_fn/run_pipeline via aliases.
- low-level definition module loom/runner/nextflow.py is the only allowed low-level boundary.
- run_dag/run_chain/resolve_outputs are deleted or have no production callers.
- agent registry contains run_plan/read_run and no wait_run/read_logs.
- legacy-session replay for wait_run/read_logs is covered in the same task that removes them.

- [ ] **Step 3: Run tests and verify they fail**

Run: UV_CACHE_DIR="$PWD/.uv-cache" uv run --frozen pytest tests/test_plan_wiring.py tests/test_single_execution_path.py -q
Expected: FAIL because paths and guard are not implemented.

- [ ] **Step 4: Wire all paths through PlanExecutor**

Compile chain/single/preflight/healing/reproduce plans. Replace direct runner calls. A graph node stores active_plan_id/revision before launch and resumes it without recompiling. Healing runs only after the current PlanRun returns with no open runs, then creates a repair revision containing only repair steps with parent_run_id (never mutates params/work_dir). Preflight is a one-step plan. Persist sessions.runtime at session creation/enqueue. Project PlanRun into graph state/facts/interventions. Update system prompt and pipeline tools. Delete run_dag/run_chain/resolve_outputs once projection lands. Delete launcher/nextflow_worker and their wiring/tests. Done requires every analysis RunRecord terminal+verified or no analysis run. Keep UI event payloads compatible.

- [ ] **Step 5: Run focused tests**

Run: UV_CACHE_DIR="$PWD/.uv-cache" uv run --frozen pytest tests/test_plan_wiring.py tests/test_single_execution_path.py tests/test_agent_pipeline_tool.py tests/test_runner_agent.py tests/test_chain_session.py tests/test_chain_dag.py tests/test_chains.py tests/test_healing.py tests/test_reproduce.py tests/test_pilot.py tests/test_cli.py -q
Expected: PASS.

- [ ] **Step 6: Independent review before commit**

Run dsh_code_review with: "Review task 6. Find any remaining direct runner import/call, second DAG/chain executor, bypass of OutputVerifier, graph plan recompilation, healing activation during open runs, lost projection/intervention, or CLI/API import break. Check agent_loop=False and legacy replay. Report P0/P1 findings only."
Expected: no unresolved findings.

- [ ] **Step 7: Commit**

git add loom/agent loom/server loom/app loom/healing loom/reproduce tests
git rm loom/agent/launcher.py loom/agent/nextflow_worker.py tests/test_agent_launcher.py tests/test_agent_nextflow_worker.py
git commit -m "refactor(agent): route every analysis path through one executor"

---

### Task 7: Durable transcript and valid manual-resume

**Files:**
- Modify: loom/server/store.py
- Create: loom/agent/transcript.py
- Modify: loom/agent/model.py
- Modify: loom/agent/session.py
- Modify: loom/agent/loop.py
- Modify: loom/agent/budget.py
- Modify: loom/server/runner_service.py
- Test: tests/test_agent_transcript.py
- Test: tests/test_agent_model.py
- Test: tests/test_agent_loop.py

**Interfaces:**
- Consumes: SessionStore, LangChain messages, LoopState.
- Produces:
  - TranscriptEntry(role, content, tool_call_id=None, tool_calls=(), seq=0)
  - TranscriptStore.append(session_id, entry) -> int
  - TranscriptStore.append_many(session_id, entries) -> None (one SQLite transaction for assistant + all synthetic stubs)
  - TranscriptStore.load(session_id) -> list[TranscriptEntry]
  - ChatModelDecider(..., transcript: Sequence[TranscriptEntry] = (), on_message: Callable[[TranscriptEntry], None] | None = None)
  - on_message records every assistant message, synthetic tool answer and PROMPT_PREFIX nudge before the next provider call.
  - ModelDecision.tool_call_id: str | None
  - run_loop(before_tool: Callable[[ModelDecision], None] | None)
  - LoopState: counters + absolute_deadline_epoch only; observations are not persisted.
- transcript is the only provider-visible history.
- Every provider-visible synthetic ToolMessage and PROMPT_PREFIX nudge is stored.

- [ ] **Step 1: Write failing transcript tests**

- assistant tool_call and all synthetic stubs are persisted atomically through append_many before tool execution;
- tool result is persisted with the same tool_call_id before the next model call;
- assistant with two tool_calls persists one real result and the synthetic "not executed" answer for the second in one transaction;
- restart between assistant write and tool result reconstructs a provider-valid history;
- unanswered compute tool with a RunRecord synthesizes a result from ledger;
- unanswered compute tool without RunRecord becomes not_executed, because RunRecord precedes side effect;
- unanswered read-only tool is safe to retry/not_execute; unanswered write tool with unknown outcome fails closed;
- old agent_state containing observations loads with unknown keys ignored;
- provider-visible observations are summaries with artifact references, not full 20k outputs;
- LoopState observations are not persisted or replayed;
- absolute deadline is persisted before the first model call and survives restart;
- delete_session removes agent_messages.

- [ ] **Step 2: Run tests and verify they fail**

Run: UV_CACHE_DIR="$PWD/.uv-cache" uv run --frozen pytest tests/test_agent_transcript.py -q
Expected: FAIL because transcript and before_tool do not exist.

- [ ] **Step 3: Implement transcript storage and reconstruction**

Serialize provider-neutral fields. Validate every tool_call has exactly one tool answer (real or synthetic) before invoking provider. Persist assistant response and all synthetic stubs atomically through append_many before executing the real tool. Classify an unanswered call by effect: compute without RunRecord => not_executed; read-only => retry/not_executed; write with unknown outcome => fail closed. Do not reconstruct observations as ToolMessages.

- [ ] **Step 4: Make transcript the only history and persist deadline**

Remove observations from durable agent_state. Persist only counters, deadline, transcript cursor and plan reference after each boundary. Budget.check uses the stored absolute deadline. Transcript seq uses SessionStore.next_session_seq.

- [ ] **Step 5: Run focused tests**

Run: UV_CACHE_DIR="$PWD/.uv-cache" uv run --frozen pytest tests/test_agent_transcript.py tests/test_agent_model.py tests/test_agent_loop.py tests/test_runner_agent.py -q
Expected: PASS; manual tests assert the fake provider accepts history.

- [ ] **Step 6: Independent review before commit**

Run dsh_code_review with: "Review task 7. Attack parallel tool calls, synthetic stubs, crash between assistant and tool, duplicated observations, stale deadlines and invalid provider history. Report P0/P1 findings only."
Expected: no unresolved findings.

- [ ] **Step 7: Commit**

git add loom/agent loom/server tests/test_agent_transcript.py tests/test_agent_model.py tests/test_agent_loop.py tests/test_runner_agent.py
git commit -m "fix(agent): persist a provider-valid transcript across resume"

---

### Task 8: Plan and run recovery, cancellation and shutdown

**Files:**
- Create: loom/execution/recovery.py
- Modify: loom/server/runner_service.py
- Modify: loom/server/api.py
- Modify: loom/execution/nextflow_runner.py
- Test: tests/test_agent_recovery.py
- Test: tests/test_runner_agent.py
- Test: tests/test_api.py

**Interfaces:**
- Consumes: PlanStore, RunLedger, NextflowStepRunner, TranscriptStore, sessions.runtime.
- Produces:
  - recover_session(service, session_id, owner, boot_id) -> RecoveryResult
  - RecoveryResult(resumed, reason, open_runs)
  - SessionRunnerService acquires execution lease before drive; shutdown cancels only owned runs.
  - interrupted_run HITL has explicit approve/cancel routes: cancel kills+clears lock; approve only after process death.
  - verified_without_exit_code HITL supports accept_unverified_exit (terminal, actor, warning) or cancel; no silent success.
- Recovery routes on sessions.runtime, never on "has plan or transcript".
- Plan is loaded from PlanStore; no LLM/recompile before reconciliation.
- Live pid/lock -> PlanRun interrupted + session waiting_hitl with pending type interrupted_run.
- Missing exit code -> verified_without_exit_code, never succeeded/done.
- Cancel/shutdown resolve owned open runs from ledger and call cancel_work_dir; foreign live owner is left running.

- [ ] **Step 1: Write failing recovery tests**

- runtime=agent resumes agent path; runtime=graph resumes graph despite plan presence;
- missing runtime on a new session fails closed/HITL instead of guessing;
- execution lease prevents two services from driving the same session;
- after restart, adoption takes ownership of open runs from the dead boot_id; the old owner is recorded;
- the active plan body is loaded from PlanStore; its hash matches PlanStore and every RunRecord references the same plan_id/revision;
- crash before first write still routes correctly by runtime marker;
- prelaunch run retries same attempt only when no lock, no pid and no work artifacts;
- prelaunch with leftover trace/outputs yields interrupted/HITL, never stale success;
- launch lock without pid or unparseable launch.json yields interrupted/HITL and no second process;
- HITL cancel kills the process and clears a stale lock only after the process is confirmed dead; HITL approve follows an explicit interrupted_run route;
- verified_without_exit_code stays waiting until accept_unverified_exit or cancel; accept is terminal and records actor;
- live detect_run_state yields interrupted/HITL;
- finished run with a recorded exit code and valid outputs is completed without relaunch;
- finished/valid outputs with unknown exit code become verified_without_exit_code and session is not done until accept_unverified_exit;
- running record with valid outputs and recorded exit 0 is verified and completed without relaunch;
- after adoption, explicit cancel/shutdown can stop a process started by the previous boot_id;
- a foreign live owner that was not adopted is never killed by shutdown;
- shutdown uses owned/adopted ledger rows, not _agent_run_ids;
- reconcile sessions with missing transcript tool answer after a terminal run;
- after simulated restart cancel_work_dir stops owned orphan process.

- [ ] **Step 2: Run tests and verify they fail**

Run: UV_CACHE_DIR="$PWD/.uv-cache" uv run --frozen pytest tests/test_agent_recovery.py -q
Expected: FAIL because recovery and runtime routing are absent.

- [ ] **Step 3: Implement recovery state machine**

Acquire the execution lease, load plan, reconcile open runs in order, apply spec 4.6 (including verified_without_exit_code), synthesize transcript tool result from ledger, and publish recovery events. Reconcile terminal sessions with missing tool answers too. Never call the model before reconciliation.

- [ ] **Step 4: Implement cancel and shutdown**

Acquire the lease, adopt stale open runs, then track active tokens for the current process. Shutdown uses owned/adopted rows; explicit operator cancel may target any attributed run of the session. A foreign live owner not adopted is untouched. Process-group termination is idempotent and escalates. Release the execution lease on terminal/cancel.

- [ ] **Step 5: Run focused tests**

Run: UV_CACHE_DIR="$PWD/.uv-cache" uv run --frozen pytest tests/test_agent_recovery.py tests/test_runner_agent.py tests/test_api.py tests/test_nextflow_cancel.py -q
Expected: PASS.

- [ ] **Step 6: Independent review before commit**

Run dsh_code_review with: "Review task 8. Attack every crash window, runtime misrouting, plan recompilation, duplicate process, stale lock and cancel-after-restart. Report P0/P1 findings only."
Expected: no unresolved findings.

- [ ] **Step 7: Commit**

git add loom/execution loom/server tests/test_agent_recovery.py tests/test_runner_agent.py tests/test_api.py
git commit -m "feat(agent): recover saved plans without duplicate side effects"

---

### Task 9: Provenance and deterministic report

**Files:**
- Create: loom/provenance/agent_facts.py
- Modify: loom/provenance/etl.py
- Modify: loom/provenance/finalize.py
- Modify: loom/provenance/report.py
- Modify: loom/execution/plan_store.py
- Modify: loom/execution/ledger.py
- Modify: loom/server/runner_service.py
- Test: tests/test_agent_provenance.py
- Test: tests/test_provenance.py

**Interfaces:**
- Consumes: PlanStore, RunLedger, artifacts, traces, environment, approvals/interventions.
- Produces:
  - AgentFacts deterministic JSON from plans/runs/artifacts.
  - build_agent_facts(store, session_id, plan, runs) -> AgentFacts
  - finalize_agent_run(..., facts: AgentFacts) -> ProvenanceResult(crate_key, report_key)
  - render_agent_report(..., facts: AgentFacts, interpretation: str) -> str
- Remove both text provenance paths: final answer crate and graph execute/observation evidence crate.
- Exit code must be explicit; no default 0. Missing exit code => verified_without_exit_code and no done.
- Crate is built from RunRecord.outputs_json + frozen hashes; it never re-hashes disk.
- done in _finish/_run_agent requires crate_key and every analysis RunRecord terminal+verified (or no analysis run).
- Facts report is rendered without reading final LLM text; interpretation is appended separately.

- [ ] **Step 1: Write failing provenance tests**

- RO-Crate contains plan body/hash/revision, every run_id, attempts, pipeline content hash, params hash, input hashes, frozen output hashes and traces;
- a ledger run absent from old graph state still appears;
- a file mutated after completion does not change its recorded hash; mismatch is flagged;
- same-named outputs from attempt 1 and attempt 2 both appear under distinct @id paths;
- no answer/execute/observation output is evidence;
- an answer-only session has analysis_performed=false and no pipeline/runs/outputs;
- hostile final text with invented metrics only appears under Interpretation;
- for an analysis session, missing plan body, input manifest, crate key, trace/work_dir or explicit exit_code prevents done/provenance;
- an answer-only session with analysis_performed=false is allowed without a plan/run;
- _finish with exit_code=None does not publish done even if finalize logic is bypassed, unless RunRecord is accepted_without_exit_code by explicit HITL;
- accepted_without_exit_code renders done only with actor/warning and exit code unknown in provenance;
- failed optional step remains visible and plan status is succeeded_with_warnings;
- provenance failure emits provenance_failed and no done.

- [ ] **Step 2: Run tests and verify they fail**

Run: UV_CACHE_DIR="$PWD/.uv-cache" uv run --frozen pytest tests/test_agent_provenance.py -q
Expected: FAIL because provenance still uses text paths.

- [ ] **Step 3: Extend build_crate and collect facts**

Add plan/run/params/input/output/environment/approval entities. Build entity @id from plan/step/attempt/relative path to avoid basename collisions. Use frozen RunRecord hashes, not disk rehash. Store full agent facts artifact. Do not inline large logs. Map existing RO-Crate layout without losing old reproducibility path.

- [ ] **Step 4: Remove text provenance and enforce explicit exit code**

Delete final-answer crate and execute/observation evidence paths. finalize_agent_run requires AgentFacts and returns ProvenanceResult. finalize_provenance must not default missing exit_code to 0. _finish and _run_agent require crate_key and verified runs before done. Report endpoint contract stays unchanged.

- [ ] **Step 5: Run focused tests**

Run: UV_CACHE_DIR="$PWD/.uv-cache" uv run --frozen pytest tests/test_agent_provenance.py tests/test_provenance.py tests/test_runner_agent.py tests/test_api.py -q
Expected: PASS.

- [ ] **Step 6: Independent review before commit**

Run dsh_code_review with: "Review task 9. Compare every report claim to machine facts and try to hide a false success, missing plan or invented metric. Check RO-Crate compatibility and endpoint behavior. Report P0/P1 findings only."
Expected: no unresolved findings.

- [ ] **Step 7: Commit**

git add loom/provenance loom/execution loom/server tests/test_agent_provenance.py tests/test_provenance.py
git commit -m "feat(provenance): build agent audit trail from plans and runs"

---

### Task 10: UI contract, documentation and release gate

**Files:**
- Modify: webapp/src/lib/events.ts
- Modify: webapp/src/lib/transcript/group.ts
- Modify: webapp/src/components/HitlCard.tsx
- Test: webapp/src/lib/events.test.ts
- Test: webapp/src/lib/transcript/group.test.ts
- Test: webapp/src/components/HitlCard.test.ts
- Modify: docs/agent-auto.md
- Modify: docs/agent-review-backlog.md
- Modify: docs/superpowers/specs/2026-11-04-planned-execution-design.md
- Modify: README.md only where the public agent path changed
- Test: full existing suite

**Interfaces:**
- Consumes: all previous tasks and existing pipeline_progress event contract.
- Produces: UI labels for run_plan/read_run, pinned progress contract and documented single source of truth.

- [ ] **Step 1: Write failing webapp contract tests**

- group.ts labels run_plan and read_run without raw ids;
- pipeline_progress test asserts step, status, completed_steps, total_steps, percent; skipped counts as completed;
- a backend test asserts the progress event source is a PlanRun step, not run_dag;
- interrupted_run HITL renders and offers a Cancel action;
- verified_without_exit_code HITL renders Accept unverified exit and Cancel;
- old event replay with wait_run/read_logs still renders;
- no unsupported event fields are required.

- [ ] **Step 2: Update UI and documentation**

Add labels, pin progress fields, mark old planned-execution spec as superseded for executor/progress/provenance, update agent-auto status and backlog. Do not claim P1 items.

- [ ] **Step 3: Run backend quality gates**

Run exactly:
UV_CACHE_DIR="$PWD/.uv-cache" uv run --frozen ruff check loom web tests ci benchmarks examples
UV_CACHE_DIR="$PWD/.uv-cache" uv run --frozen ruff format --check loom web tests ci benchmarks examples
UV_CACHE_DIR="$PWD/.uv-cache" uv run --frozen mypy loom
UV_CACHE_DIR="$PWD/.uv-cache" uv run --frozen pytest tests/ -q --cov=loom --cov-fail-under=82
Expected: all exit 0.

- [ ] **Step 4: Run webapp quality gates**

Run:
cd webapp && npm run typecheck && npm test && npm run format:check && npm run check:contrast && npm run build
cd webapp && npx playwright test --ignore-snapshots
Expected: all exit 0.

- [ ] **Step 5: Whole-branch independent review**

Run dsh_code_review with: "Review the full agent-foundation branch against docs/superpowers/specs/2026-11-05-agent-foundation-design.md. Focus on remaining direct runner calls, duplicate side effects, false success, plan/transcript recovery, provenance truth, webapp contract and legacy compatibility. Report P0/P1 findings only."
Also request one fresh subagent review with the same checklist and no implementation rationale; compare findings.

- [ ] **Step 6: Resolve findings and rerun affected checks**

Every P0/P1 finding gets a failing regression test first, then a fix, then rerun of focused and full gates. Do not merge with unresolved findings.

- [ ] **Step 7: Final commit**

git add webapp docs README.md
git commit -m "docs(agent): publish the durable execution foundation"

---

## Done Criteria

- All tasks checked and each has review evidence.
- PlanStore contains an immutable deterministic plan before any RunRecord; recovery loads active plan without planning.
- Execution lease prevents two owners; shutdown/cancel affects only owned runs.
- Work dir includes attempt, atomic launch.json and launch lock close Popen→pid window; unparseable metadata never means success.
- Unknown exit code is verified_without_exit_code, never success or done.
- File and directory outputs are verified with frozen hashes/tree manifests.
- Agent loop, chain, single pipeline, preflight, healing and reproduce use one PlanExecutor; import-based guard proves no direct runner bypass and old DAG/chain executors have no production callers.
- Crash/restart tests cover prelaunch, lock-without-pid, live pid, finished process and post-effect windows.
- Manual-resume with parallel tool calls passes a provider-valid transcript.
- Missing required output cannot yield success or done; old attempt outputs cannot satisfy a new attempt.
- Agent RO-Crate contains plan, runs, params, input/output hashes and traces; no text-based evidence.
- Cancel/shutdown kills orphan process groups after restart.
- Full backend and webapp gates are green.

## After This Plan

P1 work starts only after the P0 gate and a separate spec/plan:

- bounded-agent: hard USD budget, context compaction, ToolDispatcher effect policy, network approvals, per-node HITL;
- profiling: coverage, Phred encoding detection, per-sample metrics, multi-sample wording;
- evaluation: task-level scientific correctness, cost, interventions and recovery metrics;
- universal capability: new skills/tools/formats only after the evaluation gate.
