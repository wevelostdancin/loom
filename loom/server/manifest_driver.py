"""Manifest driver: the deterministic analysis.yaml path (plan, QC, provenance).

Part of the SessionRunnerService split: this mixin owns one concern and
reaches the rest through the _RunnerBase seam.
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import threading
import time
import uuid
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

import yaml

from loom.agent.tools.base import ToolEffect, ToolRegistry
from loom.agent.tools.files import WorkspaceFiles
from loom.agent.tools.pipeline import PipelineTools
from loom.app.references import resolve_reference, resolve_reference_inputs
from loom.core.config import LoomConfig
from loom.core.sandbox import sandbox_policy_for
from loom.execution.compiler import DEFAULT_MEMORY_GB
from loom.execution.executor import CancellationToken, StepExecution
from loom.execution.ledger import RunLedger, RunNotFound, RunRecord
from loom.execution.models import (
    OPEN_RUN_STATES,
    ExecutionPlan,
    PlanLimits,
    PlanRun,
    PlanStatus,
    PlanStep,
    RunState,
)
from loom.execution.nextflow_runner import (
    NextflowStepRunner,
    clear_launch_record,
    inspect_launch,
)
from loom.execution.service import PlanService, load_reference_entries
from loom.llm.cost import (
    CostTrackingLLM,
    detect_provider,
)
from loom.provenance.agent_facts import ArtifactFacts
from loom.provenance.artifacts import LocalStore
from loom.provenance.environment import environment_facts
from loom.provenance.finalize import (
    ProvenanceResult,
    finalize_provenance,
)
from loom.provenance.outputs import extract_metric_outputs
from loom.provenance.report import render_interpretation_report
from loom.provenance.verdict import Verdict, compute_qc_verdict
from loom.registry.enums import AnalysisType
from loom.registry.index import RegistryIndex
from loom.registry.loader import SCHEMA_VERSION, AnalysisSpec, PipelineSpec
from loom.registry.references import ReferenceEntry
from loom.runner.stream import TraceEvent, summarize_progress, tail_trace
from loom.server.runner_common import (
    _MODE_REJECT,
    _MODE_RESUME,
    _UNPINNED_REFERENCE_MARKER,
    _UNPINNED_REFERENCE_MESSAGE,
    STATE_FACT,
    SessionAbort,
    _manifest_interpretation,
    _manifest_interventions,
    _manifest_params,
    _manifest_review_content,
    _manifest_run_result,
    _plan_reference,
    _resolve_manifest_inputs,
    _RunnerBase,
    _trace_payload,
    _TracedStepRunner,
    logger,
    plan_compiled_payload,
    progress_payload,
)
from loom.store import (
    COMPUTE_PROVIDER,
)


class ManifestMixin(_RunnerBase):
    """See the module docstring."""

    def _ledger(self) -> RunLedger:
        """The ledger of this process (ownership attribution of this boot)."""
        return RunLedger(
            self.store,
            owner_instance_id=self._owner_instance_id,
            boot_id=self._boot_id,
        )

    #: Artifact kinds that make a session an analysis without a compiled plan.
    #: A notebook run consumed inputs and produced outputs; a plot is its
    #: figure. Reports, crates and facts are derived from those, never evidence
    #: themselves.
    _ANALYSIS_ARTIFACT_KINDS = frozenset({"notebook", "plot"})

    def _analysis_artifacts(self, session_id: str) -> tuple[ArtifactFacts, ...]:
        """Durable artifacts of an analysis that ran without a Nextflow plan.

        The pilot only counted a compiled plan as an analysis, so a session
        that did all its science in a notebook finished without a report or a
        crate. The artifact and its digest are the evidence a plan body would
        otherwise carry; a missing file is skipped, never invented.
        """
        artifacts = LocalStore(self.config.artifact_root)
        found: list[ArtifactFacts] = []
        for row in self.store.get_artifacts(session_id):
            kind = str(row.get("kind") or "")
            if kind not in self._ANALYSIS_ARTIFACT_KINDS:
                continue
            key = str(row.get("minio_key") or "")
            try:
                payload = artifacts.read_bytes(key)
            except (FileNotFoundError, ValueError, OSError):
                continue
            found.append(
                ArtifactFacts(
                    kind=kind,
                    key=key,
                    sha256=hashlib.sha256(payload).hexdigest(),
                    size=len(payload),
                )
            )
        return tuple(found)

    def _provenance_environment(self) -> dict[str, str]:
        """Environment facts the provenance records.

        A nextflow -version probe would spawn a process during finalization, so
        the version is recorded only when a session fact already carries it
        (build_agent_facts merges that fact); the profile and the binary are
        always known here. The sandbox composition (spec §7.2) is part of the
        same builder: this is the path that runs run_python, so the loop's
        crates must name the packages they actually had.
        """
        return environment_facts(self.config)

    def _record_environment(self, session_id: str, data: Mapping[str, Any]) -> None:
        """Record a dynamic environment as a session fact for provenance.

        The report names the exact package set and lock digest a run used, so a
        reader can rebuild it. The fact is a flat str->str mapping because
        EnvironmentFact.value is a string: each environment is one JSON value
        under its own key.
        """
        raw_path = str(data.get("path") or "")
        name = str(data.get("name") or (Path(raw_path).name if raw_path else ""))
        if not name:
            return
        stored = dict(self.store.get_fact(session_id, "environment") or {})
        stored[f"env:{name}"] = json.dumps(
            {
                "manager": data.get("manager"),
                "packages": list(data.get("packages") or []),
                "path": data.get("path"),
                "lock_path": data.get("lock_path"),
                "lock_sha256": data.get("lock_sha256"),
            },
            ensure_ascii=False,
            sort_keys=True,
        )
        self.store.set_fact(session_id, "environment", stored)

    def _hitl_run_id(
        self, pending: Mapping[str, Any] | None, content: Mapping[str, Any] | None
    ) -> str:
        """The run an open-run pause is about; the operator may name it."""
        payload = content or {}
        run_id = payload.get("run_id")
        if not isinstance(run_id, str) or not run_id:
            try:
                stored = json.loads(str((pending or {}).get("content") or "{}"))
            except json.JSONDecodeError:
                stored = {}
            run_id = stored.get("run_id") if isinstance(stored, dict) else None
        if not isinstance(run_id, str) or not run_id:
            raise ValueError("the pending pause does not name a run; pass {'run_id': ...}")
        return run_id

    def _record_for_session(self, session_id: str, run_id: str) -> RunRecord:
        """One RunRecord of this session; a foreign id is refused."""
        try:
            record = self._ledger().get(run_id)
        except RunNotFound as exc:
            raise ValueError(f"unknown run {run_id!r}") from exc
        if record.session_id != session_id:
            raise ValueError(f"run {run_id!r} does not belong to session {session_id!r}")
        return record

    def _owned_open_run(self, session_id: str, run_id: str) -> RunRecord:
        """An open run this process may settle (owned, i.e. adopted at recovery)."""
        record = self._record_for_session(session_id, run_id)
        if record.state not in OPEN_RUN_STATES:
            raise ValueError(f"run {run_id} is {record.state.value}: it is not open")
        if (record.owner_instance_id, record.boot_id) != (
            self._owner_instance_id,
            self._boot_id,
        ):
            raise ValueError(
                f"run {run_id} is owned by another process; cancel it through the session"
            )
        return record

    def _approve_interrupted_run(
        self,
        session_id: str,
        pending: Mapping[str, Any] | None,
        content: Mapping[str, Any] | None,
    ) -> None:
        """Continue an interrupted run once its process is confirmed dead.

        Approve is the explicit route of the interrupted_run pause: it re-checks
        the durable launch record and refuses while the process may still be
        alive (cancel is the other route). The attempt's outcome is unknown, so
        it is recorded as failed -- never as a success -- and the drive resumes
        so the model can report it or ask for a repair.
        """
        run_id = self._hitl_run_id(pending, content)
        record = self._owned_open_run(session_id, run_id)
        payload = dict(content or {})
        # An explicit human assertion is the only way past corrupt or
        # unattributable metadata; a live process can never be approved.
        asserted = payload.get("process_dead") is True
        launch = inspect_launch(record.work_dir)
        if launch.liveness == "live" or (launch.liveness == "unknown" and not asserted):
            raise ValueError(
                f"run {run_id}: the recorded process may still be alive"
                f" ({launch.liveness}); cancel it instead of approving"
            )
        if asserted:
            self.store.add_audit(
                self.config.actor,
                "run.process_dead_asserted",
                session_id,
                f"run_id={run_id} liveness={launch.liveness}",
            )
        if not clear_launch_record(record.work_dir, force=asserted):
            raise ValueError(f"run {run_id}: the launch record cannot be cleared safely")
        self._ledger().finish(
            record.run_id,
            RunState.FAILED,
            result={
                "error_code": "interrupted",
                "error": "the operator confirmed the process is gone; the outcome is unknown",
            },
        )
        # Take the gate atomically and announce exactly it: clear_pending +
        # publish would announce a gate a concurrent path already resolved.
        self._resolve_gate(session_id, "approve")
        self.store.update_status(session_id, "running")
        self._submit(session_id, _MODE_RESUME, approve_content={"interrupted_run": run_id})

    def _accept_unverified_exit(
        self,
        session_id: str,
        pending: Mapping[str, Any] | None,
        content: Mapping[str, Any] | None,
    ) -> None:
        """Accept a verified run whose exit code was lost (terminal, with actor)."""
        payload = dict(content or {})
        if payload.get("accept_unverified_exit") is not True:
            raise ValueError(
                "accepting a verified run without an exit code requires"
                " content {'accept_unverified_exit': true}"
            )
        run_id = self._hitl_run_id(pending, payload)
        self.accept_run(session_id, run_id)

    def _cancel_hitl_run(
        self, session_id: str, pending: Mapping[str, Any] | None, comment: str
    ) -> None:
        """The cancel route of an open-run pause: stop it, then cancel the session."""
        run_id = self._hitl_run_id(pending, None)
        self.cancel_run(session_id, run_id, actor=self.config.actor, resolve_pause=False)
        # Same contract as approve: the gate is taken and announced as one row,
        # never cleared blindly and then announced.
        self._resolve_gate(session_id, "cancel")
        self.store.remove(session_id)
        self.events.publish(
            session_id,
            "done",
            {"status": "cancelled", "reason": comment or "cancelled by the operator"},
        )
        self.store.update_status(session_id, "cancelled")
        self._cleanup_session(session_id)

    def _load_context(
        self, session_id: str, analysis: AnalysisSpec | None = None
    ) -> tuple[AnalysisSpec, PipelineSpec | None, ReferenceEntry | None, RegistryIndex]:
        """Resolve (analysis, pipeline, reference, registry) for a session.

        In the WP1 selector path (``analysis.pipeline is None``) the pipeline
        is not resolved here — the select node chooses it from the registry;
        this requires a natural-language ``task_text`` on the session (§7).

        Args:
            session_id: Session identifier.
            analysis: Pre-parsed analysis; None → parsed from the stored
                ``analysis_yaml``.

        Returns:
            ``(analysis, pipeline, reference, registry)``; ``pipeline`` is
            ``None`` in the selector path.

        Raises:
            ValueError: No analysis stored, selector path without
                ``task_text``, or pipeline/reference missing from the
                registries.

        """
        session = self.store.get_session(session_id) or {}
        if analysis is None:
            stored = session.get("analysis_yaml")
            if not stored:
                if not session.get("task_text"):
                    raise ValueError(f"session {session_id} has no analysis_yaml to run")
                # T11.6: text-only session — the selector (WP1) picks the
                # pipeline from task_text; a minimal spec is enough to drive
                # the drive (same shape the queue worker relies on).
                analysis = AnalysisSpec(
                    schema_version=SCHEMA_VERSION, session=session_id, inputs={}
                )
            else:
                analysis = AnalysisSpec.model_validate(yaml.safe_load(stored))
        manifest_dir = session.get("manifest_dir")
        analysis = _resolve_manifest_inputs(analysis, manifest_dir)
        registry_path = self.config.registry_path
        if manifest_dir:
            # A self-contained bundle may carry its own registry (the test
            # fixture does); the global registry remains the fallback.
            local_registry = Path(manifest_dir) / "registry"
            if local_registry.is_dir():
                registry_path = str(local_registry)
        registry = RegistryIndex(registry_path)
        if analysis.pipeline is None:
            # A manifest without a pipeline is a conversation: the agent loop
            # answers it (there is no deterministic selector path any more).
            reference = self._resolve_reference(analysis, session.get("manifest_dir"))
            return analysis, None, reference, registry
        pipeline = self._require_pipeline(registry, analysis.pipeline)
        reference = self._resolve_reference(analysis, session.get("manifest_dir"))
        return analysis, pipeline, reference, registry

    @staticmethod
    def _require_pipeline(registry: RegistryIndex, name: str) -> PipelineSpec:
        """Resolve a runnable pipeline, or raise an actionable configuration error.

        A registry miss is a deployment error (typo'd ``--registry-path``, a
        container without ``pipelines/``), not a KeyError a caller has to
        translate: the message names the registry root to check.
        """
        try:
            return registry.require_runnable(name)
        except KeyError:
            raise ValueError(
                f"pipeline {name!r} is not in the registry at {registry.path} — "
                "check LOOM_REGISTRY_PATH"
            ) from None

    def _references_path_for(self, session: Mapping[str, Any]) -> str:
        """The reference registry this session resolves against.

        A manifest bundle that ships references.yaml next to its registry wins
        over the deployment-wide file: the synthetic fixture and a paper bundle
        carry their own identities, and a selector must not resolve to a
        different entry that happens to share organism/assembly.
        """
        manifest_dir = session.get("manifest_dir")
        if manifest_dir:
            local = Path(manifest_dir) / "references.yaml"
            if local.is_file():
                return str(local)
        return self.config.references_path

    def _resolve_reference(
        self, analysis: AnalysisSpec, manifest_dir: str | None = None
    ) -> ReferenceEntry | None:
        """Resolve the reference, preferring a references.yaml next to the manifest.

        A self-contained manifest directory (the synthetic fixture, a paper
        bundle) ships its own reference registry; the global one remains the
        fallback, so existing deployments are unchanged.
        """
        config = self.config
        if manifest_dir:
            local = Path(manifest_dir) / "references.yaml"
            if local.is_file():
                config = dataclasses.replace(config, references_path=str(local))
        return resolve_reference(config, analysis)

    def _session_reference(self, session: Mapping[str, Any]) -> ReferenceEntry | None:
        """The reference a plan step may need, from the stored manifest.

        The agent path has no analysis context of its own: a proposal may name a
        pipeline that requires a reference, so the manifest the session was
        created with supplies it. A manifest without one yields None, and the
        step runner hands the block only to a pipeline that requires it.
        """
        stored = session.get("analysis_yaml")
        if not stored:
            return None
        try:
            analysis = AnalysisSpec.model_validate(yaml.safe_load(stored))
        except (yaml.YAMLError, ValueError):
            return None
        return self._resolve_reference(analysis, session.get("manifest_dir"))

    def _run_config(self) -> LoomConfig:
        """The config a plan run sees: the wall-clock cap on the Nextflow config.

        LOOM_RUN_TIMEOUT_SECONDS bounds one launch. Unset keeps the historical
        unbounded wait, but a configured cap stops a hung Nextflow from owning
        its session slot forever. Every drive shares this one value.
        """
        return dataclasses.replace(
            self.config,
            nextflow=dataclasses.replace(
                self.config.nextflow,
                run_timeout_s=self.config.run_timeout_seconds,
                pre_command_timeout_s=self.config.pre_command_timeout_s,
            ),
        )

    def _plan_service(
        self,
        session_id: str,
        session: Mapping[str, Any],
        registry: RegistryIndex,
        reference: ReferenceEntry | None,
        run_config: LoomConfig,
    ) -> PlanService:
        """Build the session PlanService (the only compile -> save -> execute path).

        The service owns the plan revisions and the RunRecords of this session.
        Its step runner is the real ``NextflowStepRunner`` (every step
        gets a child pid plus launch.json) wrapped in the session concerns the
        drive always had: trace polling, cancel registration and snapshot
        verification. The executor keeps the scheduling, the write-ahead
        records and output verification.
        """
        data_dir = session.get("data_dir")
        # A manifest bundle may ship its own references.yaml (the synthetic
        # fixture does): the selector and the runner must resolve against the
        # same registry the session pinned from, never a global lookalike.
        references_path = self._references_path_for(session)
        references = Path(references_path)
        read_roots = tuple(
            str(root)
            for root in (
                data_dir,
                # A manifest (paper/fixture) resolves its inputs and reference
                # under its own directory; those files are legitimate plan
                # inputs even when the session has no data_dir.
                session.get("manifest_dir"),
                self.config.registry_path,
                self.config.artifact_root,
                self.config.nextflow.work_dir,
                str(references if references.is_dir() else references.parent),
                *self.config.data_roots,
            )
            if root
        )
        workspace = (
            Path(str(data_dir))
            if data_dir
            else Path(self.config.artifact_root) / session_id / "workspace"
        )
        return PlanService(
            self.store,
            registry,
            session_id=session_id,
            workspace=workspace,
            read_roots=read_roots,
            limits=self._plan_limits(registry),
            step_runner=_TracedStepRunner(
                self,
                self._injected_step_runner
                or NextflowStepRunner(
                    registry,
                    run_config.nextflow,
                    session_id=session_id,
                    reference=reference,
                    references=load_reference_entries(references_path),
                    # Re-read on every launch: a reference pinned after this
                    # runner was built must still be found by _reference_for.
                    references_path=references_path,
                    # Where ensure_environment puts its prefixes: a step that
                    # names env=<name> runs with that environment on PATH.
                    env_root=Path(self.config.artifact_root) / "envs",
                ),
                session_id,
            ),
            base_work_dir=run_config.nextflow.work_dir,
            owner_instance_id=self._owner_instance_id,
            boot_id=self._boot_id,
            # A plan pins the reference digest its steps consume (spec 4.1).
            reference=reference,
            # A step selector in an agent proposal resolves against the live
            # registry, so a reference pinned mid-session is picked up by the
            # next run_plan (no analysis.yaml required). A manifest bundle that
            # ships its own references.yaml keeps it: the selector must resolve
            # against the same registry the session pinned from.
            references_path=references_path,
        )

    def recovery_plan_service(self, session_id: str) -> PlanService:
        """A PlanService for recovery: the same store, owner and boot, no drive.

        Recovery loads a stored plan and re-drives one attempt; it must never
        compile anything, so the service is built exactly like the drive's (same
        registry, limits and work-dir root) and only its read/execute side is used.
        """
        session = self.store.get_session(session_id) or {}
        registry = RegistryIndex(self.config.registry_path)
        return self._plan_service(
            session_id,
            session,
            registry,
            self._session_reference(session),
            self._run_config(),
        )

    def recovery_effects(self, session_id: str) -> Mapping[str, ToolEffect]:
        """Tool effect by name, for reconciling an unanswered tool call.

        Recovery never runs a tool: the effect class is what decides how an
        unanswered call is answered (compute is reported from the ledger, a read
        is retry-safe, a write fails closed). The registry is therefore built
        without the drive's callbacks.
        """
        session = self.store.get_session(session_id) or {}
        workspace = Path(self.config.artifact_root) / session_id / "workspace"
        read_roots: tuple[Path, ...] = (Path(self._run_config().nextflow.work_dir),)
        data_dir = session.get("data_dir")
        if data_dir:
            read_roots = (Path(str(data_dir)), *read_roots)
        registry = ToolRegistry()
        WorkspaceFiles(workspace, read_roots=read_roots).register(registry)
        PipelineTools(plan_service=self.recovery_plan_service(session_id)).register(registry)
        return registry.effects()

    def _plan_limits(self, registry: RegistryIndex) -> PlanLimits:
        """Bounds for the graph plans: the configured parallelism and a budget
        that fits this registry.

        The legacy DAG scheduler was unbounded; the executor refuses a step that
        can never fit the plan budget, so the budget is derived from the largest
        declared manifest instead of inventing a machine limit here.
        """
        parallel = max(1, int(self.config.nextflow.max_concurrent_runs))
        try:
            memory = max(
                (
                    float(spec.resources.memory_gb)
                    for spec in registry.all_specs()
                    if spec.resources is not None
                ),
                default=DEFAULT_MEMORY_GB,
            )
        except (FileNotFoundError, ValueError):
            memory = DEFAULT_MEMORY_GB
        return PlanLimits(
            max_parallel=parallel,
            memory_budget_gb=max(DEFAULT_MEMORY_GB, memory * parallel),
        )

    def _wrap_llm_with_cost(self, session_id: str, llm: Any) -> Any:
        """WP6: wrap the session LLM so every call lands in the costs table (§11).

        The wrapper reports ``(provider, input_tokens, output_tokens)`` per
        call; only tokens and call counts are recorded — no USD is computed
        for any provider. Accounting is best-effort: a store failure is
        logged and never breaks the graph run (worker thread, same policy as
        :meth:`_finalize_provenance`).
        """
        model = self.config.llm
        provider = detect_provider(model, self.config.source)

        def on_usage(provider_name: str, input_tokens: int, output_tokens: int) -> None:
            try:
                self.store.add_cost(session_id, provider_name, input_tokens, output_tokens, 0.0)
            except Exception:
                # Worker-thread bookkeeping: log and keep the run alive.
                logger.exception("session %s: cost accounting failed", session_id)

        return CostTrackingLLM(llm, provider=provider, on_usage=on_usage)

    def _record_compute_seconds(self, session_id: str, elapsed_s: float) -> None:
        """WP6: one costs row with the session's total graph execution time (§11).

        Written once per ``_execute`` drive (start/resume/reject), including
        failed runs — compute time was spent regardless of the outcome.
        Best-effort (worker thread): logged and skipped on failure.
        """
        try:
            self.store.add_cost(session_id, COMPUTE_PROVIDER, 0, 0, elapsed_s)
        except Exception:
            # Worker-thread bookkeeping: log and keep the run alive.
            logger.exception("session %s: compute_seconds accounting failed", session_id)

    def _tail_trace(self, session_id: str, trace_path: Path, stop: threading.Event) -> None:
        """Poll the trace file and publish ``pipeline_progress`` events (§8)."""
        events: list[TraceEvent] = []
        try:
            for trace_event in tail_trace(
                trace_path, stop.is_set, interval_s=self._trace_interval_s
            ):
                events.append(trace_event)
                summary = summarize_progress(events)
                payload = _trace_payload(trace_event)
                # The live aggregate of the step: how many tasks finished, how
                # many failed, the latest process and the per-process counts.
                payload["progress"] = {
                    "completed": summary.completed,
                    "failed": summary.failed,
                    "total": summary.total,
                    "current": summary.current,
                    "by_process": summary.by_process,
                }
                self._publish_pipeline_progress(session_id, payload)
        except Exception:
            # Background poller: never break the run because tracing failed.
            logger.exception("session %s: trace polling failed", session_id)

    def _publish_pipeline_progress(
        self, session_id: str, progress: TraceEvent | Mapping[str, Any]
    ) -> None:
        """Publish one progress payload for its session (§8).

        Shared by the graph path (the session's own runner wrapper and the
        chain step callback), and the agent path (the launcher's poller): all
        funnel through the one owning session, never a neighbour's. A
        ``TraceEvent`` becomes the Nextflow process payload; a mapping (the
        chain step contract) is published as given.
        """
        if self._is_cancelled(session_id):
            return  # the session is over: no progress after done/cancelled
        payload = dict(progress) if isinstance(progress, Mapping) else _trace_payload(progress)
        self.events.publish(session_id, "pipeline_progress", payload)

    def _prompt_for(self, session_id: str, analysis: AnalysisSpec) -> str:
        session = self.store.get_session(session_id) or {}
        task_text = session.get("task_text")
        data_dir = session.get("data_dir")
        # The folder picked in the UI is validated to live under a configured
        # mounted root; the agent must know where the selected data is.
        data_context = f"Selected data directory (mounted): {data_dir}\n\n" if data_dir else ""
        if task_text:
            return f"{data_context}{task_text}"
        target = analysis.pipeline
        return (
            f"{data_context}Run the '{target}' analysis with inputs "
            f"{list(analysis.inputs)} and parameters {analysis.parameters}."
        )

    def _with_reference_inputs(
        self, analysis: AnalysisSpec, reference: ReferenceEntry | None
    ) -> AnalysisSpec:
        """Merge the resolved reference files into the run inputs.

        Reference data plane (6.5): when the registry entry declares Nextflow
        params, resolve the verified files and feed their absolute paths into
        the run inputs. Without this the pipeline receives reference metadata
        only and silently falls back to its own default reference.
        """
        reference_inputs = resolve_reference_inputs(self.config, reference)
        if not reference_inputs:
            return analysis
        conflicts = sorted(
            key
            for key, value in reference_inputs.items()
            if key in analysis.inputs and analysis.inputs[key] != value
        )
        if conflicts:
            raise ValueError(
                "analysis.inputs collides with the resolved reference data for "
                f"nextflow parameter(s): {', '.join(conflicts)}"
            )
        return analysis.model_copy(update={"inputs": {**reference_inputs, **analysis.inputs}})

    def _run_manifest(
        self,
        session_id: str,
        session: Mapping[str, Any],
        mode: str,
        reject_comment: str | None,
        approve_content: dict | None,
    ) -> None:
        """Run an explicit manifest on the one plan path (spec 4.2).

        A manifest that names a pipeline or a chain has nothing to decide: the
        plan is a function of the manifest. The drive is linear over the
        session's PlanService — the same compile -> save -> execute path the
        agent's run_plan uses:

            select -> compile -> save/publish -> (qc) -> execute -> (review) -> finalize

        The manifest carries no design gates: an explicit pipeline or chain is
        already the decision, so only recovery pauses — the QC preflight
        (config.preflight_qc) and a run that needs a human — park the session,
        and an approve/reject resumes the same revision. The durable fact keeps
        only where the drive is (phase, run id, work dir and the plan
        revisions); the run itself is read back from PlanStore and the RunLedger,
        so a restart neither recompiles a plan nor relaunches a step.
        """
        try:
            analysis, pipeline, reference, registry = self._load_context(session_id)
            analysis = self._with_reference_inputs(analysis, reference)
            run_config = self._run_config()
            service = self._plan_service(session_id, session, registry, reference, run_config)
            with self._session_lock(session_id):
                state = self._manifest_state(session_id, mode, reject_comment, approve_content)
                phase = str(state.get("phase") or "start")

                # select: the manifest already names what runs, so only render it.
                if phase == "start":
                    name = analysis.pipeline
                    if not name:
                        raise ValueError(
                            "a planned session needs an explicit pipeline in analysis.yaml"
                        )
                    state["pipeline"] = name
                    self._manifest_stage(session_id, "select_pipeline", mode)
                    self._manifest_stage(session_id, "plan", mode)
                    state["phase"] = "plan_ready"
                    self._persist_manifest(session_id, state)
                    phase = "plan_ready"

                if phase == "plan_ready":
                    state["params"] = _manifest_params(pipeline, analysis)
                    self._manifest_stage(session_id, "prepare_params", mode)
                    state["phase"] = "params_ready"
                    self._persist_manifest(session_id, state)
                    phase = "params_ready"

                if phase == "params_ready":
                    self._compile_manifest(
                        session_id, state, service, registry, analysis, pipeline, session
                    )
                    self._manifest_stage(session_id, "prepare_run", mode)
                    state["phase"] = "prepared"
                    self._persist_manifest(session_id, state)
                    phase = "prepared"

                qc_preflight: dict[str, Any] | None = None
                if phase == "prepared" and not state.get("skip_run"):
                    if self._manifest_qc_applies(pipeline, state) and not state.get("qc_approved"):
                        qc_preflight = self._manifest_qc(
                            session_id, state, service, registry, pipeline, mode, stage=True
                        )
                        if qc_preflight is not None and (
                            qc_preflight.get("verdict") != Verdict.QC_PASS.value
                        ):
                            self._manifest_pause(session_id, state, "qc_gate", qc_preflight)
                            return
                    # An unpinned reference is a policy pause, not a launch: the
                    # runner would refuse it (check_reference) and the plan would
                    # fail, so the drive pauses before the first side effect.
                    review = self._manifest_reference_pause(pipeline, reference, state)
                    if review is not None:
                        state["skip_run"] = True
                        state["phase"] = "review_gate"
                        self._persist_manifest(session_id, state)
                        self._manifest_pause(session_id, state, "manual_review", review)
                        return
                    root = _plan_reference(state["active_plan"])
                    if root is None:
                        raise ValueError("no active plan in state: compile must run first")
                    plan = service.load(*root)
                    service.execute_with_repairs(
                        plan,
                        token=CancellationToken(),
                        on_step_done=self._manifest_step_sink(session_id),
                        interventions=_manifest_interventions(self.store, session_id),
                        on_intervention=self._manifest_intervention_sink(session_id),
                    )
                    self._manifest_stage(session_id, "run_pipeline", mode)
                    state["phase"] = "executed"
                    self._persist_manifest(session_id, state)
                    phase = "executed"

                if phase == "review_gate":
                    if not state.get("review_approved"):
                        run, run_result, interventions = self._manifest_outcome(
                            session_id, state, service
                        )
                        review = _manifest_review_content(state, run_result, run, interventions)
                        if review is not None:
                            self._manifest_pause(session_id, state, "manual_review", review)
                            return
                    state["phase"] = "executed"
                    self._persist_manifest(session_id, state)
                    phase = "executed"

                if phase in {"executed", "interpreted"}:
                    run, run_result, interventions = self._manifest_outcome(
                        session_id, state, service
                    )
                    outputs = self._manifest_outputs(session_id, pipeline, run_result)
                    interpretation = _manifest_interpretation(run_result, outputs)
                    report = render_interpretation_report(
                        interpretation,
                        pipeline=state.get("pipeline"),
                        run_id=run_result.get("run_id"),
                        exit_code=run_result.get("exit_code"),
                        resumed=run_result.get("resumed"),
                        steps=run_result.get("steps") if run_result.get("chain") else None,
                    )
                    if phase == "executed":
                        review = (
                            None
                            if state.get("review_approved")
                            else _manifest_review_content(state, run_result, run, interventions)
                        )
                        if review is not None:
                            state["phase"] = "review_gate"
                            self._persist_manifest(session_id, state)
                            self._manifest_pause(session_id, state, "manual_review", review)
                            return
                        self._manifest_stage(session_id, "interpret", mode)
                        state["phase"] = "interpreted"
                        self._persist_manifest(session_id, state)
                    state["phase"] = "done"
                    self._persist_manifest(session_id, state)
                    if qc_preflight is None:
                        qc_preflight = self._manifest_qc(
                            session_id, state, service, registry, pipeline, mode, stage=False
                        )
                    values: dict[str, Any] = {
                        "pipeline": state.get("pipeline"),
                        "params": state.get("params") or {},
                        "run_id": state.get("run_id"),
                        "work_dir": state.get("work_dir"),
                        "active_plan": state.get("active_plan"),
                        "run_result": run_result,
                        "interventions": interventions,
                        "outputs": outputs,
                        "verdict_hint": interpretation["verdict_hint"],
                        "key_findings": list(interpretation["key_findings"]),
                        "report": report,
                    }
                    if qc_preflight is not None:
                        values["qc_preflight"] = qc_preflight
                    self._finish(session_id, values, (analysis, pipeline, registry))
                    return

                if phase == "done":
                    return  # a stale dispatch of a finished drive: nothing left to do
                raise ValueError(f"planned session {session_id}: unknown phase {phase!r}")
        except SessionAbort as abort:
            # A session-level abort escaped the plan executor on purpose (it
            # derives from BaseException): the drive, not the step, decides.
            self._fail_session(session_id, abort.cause)
        except Exception as exc:
            self._fail_session(session_id, exc)

    def _manifest_state(
        self,
        session_id: str,
        mode: str,
        reject_comment: str | None,
        approve_content: dict | None,
    ) -> dict[str, Any]:
        """The durable fact of this drive plus the operator's answer, if any.

        The open gate is remembered in the fact (the pending row is cleared
        before a reject reaches the drive), so a resume knows which stage to
        rewind and which pause the human just confirmed.
        """
        stored = self.store.get_fact(session_id, STATE_FACT)
        state = dict(stored) if isinstance(stored, Mapping) else {}
        gate = str(state.pop("pending_gate", "") or "")
        if mode == _MODE_REJECT and reject_comment is not None:
            if gate == "qc_gate":
                # Declining the gate is not a refusal of the session: the
                # operator acknowledged the QC result and the run proceeds.
                state["qc_approved"] = True
            elif gate == "manual_review":
                state["review_approved"] = True
        elif mode == _MODE_RESUME and approve_content:
            approved = str(approve_content.get("_approved_type") or "")
            flag = {"manual_review": "review_approved"}.get(approved)
            if flag is not None:
                state[flag] = True
            if approved == "qc_gate" or approve_content.get("qc_approved"):
                state["qc_approved"] = True
        self._persist_manifest(session_id, state)
        return state

    def _persist_manifest(self, session_id: str, state: Mapping[str, Any]) -> None:
        """Persist the compact drive fact (phase, ids, plan revisions)."""
        self.store.set_fact(session_id, STATE_FACT, dict(state))

    def _manifest_stage(self, session_id: str, node: str, mode: str) -> None:
        """One executed stage -> the existing stage event (UI contract)."""
        self._step_log.setdefault(session_id, []).append(node)
        self.events.publish(session_id, "stage", {"node": node, "mode": mode})

    def _manifest_pause(
        self,
        session_id: str,
        state: dict[str, Any],
        hitl_type: str,
        content: Mapping[str, Any],
    ) -> None:
        """Park the drive at one manifest gate (durable fact + pending row)."""
        state["pending_gate"] = hitl_type
        self._persist_manifest(session_id, state)
        self._record_pending(session_id, {"type": hitl_type, "content": dict(content)})

    def _compile_manifest(
        self,
        session_id: str,
        state: dict[str, Any],
        service: PlanService,
        registry: RegistryIndex,
        analysis: AnalysisSpec,
        pipeline: PipelineSpec | None,
        session: Mapping[str, Any],
    ) -> ExecutionPlan:
        """Compile and save the manifest revision (the QC preflight first)."""
        run_id = f"{session_id}-{time.strftime('%Y%m%dT%H%M%S')}-{uuid.uuid4().hex[:8]}"
        state["run_id"] = run_id
        state["work_dir"] = str(Path(self._run_config().nextflow.work_dir) / run_id)
        qc_plan = self._manifest_qc_plan(service, registry, analysis, pipeline)
        if qc_plan is not None:
            service.save(qc_plan)
            # Deliberately not announced: the QC plan is superseded by the main
            # one before it reports progress, and the client REPLACES its macro
            # plan on every plan_compiled — announcing both would leave a plan
            # whose steps never move.
            state["qc_plan"] = {"plan_id": qc_plan.plan_id, "revision": qc_plan.revision}
        name = pipeline.name if pipeline is not None else state.get("pipeline")
        if not name:
            raise ValueError("no pipeline to compile for this planned session")
        plan = service.compile_single(
            str(name),
            inputs=dict(analysis.inputs),
            params=dict(state.get("params") or analysis.parameters),
        )
        service.save(plan)
        self._publish_plan_compiled(session_id, plan)
        state["active_plan"] = {"plan_id": plan.plan_id, "revision": plan.revision}
        return plan

    def _publish_plan_compiled(self, session_id: str, plan: ExecutionPlan) -> None:
        """Report one saved revision; a broken sink never fails the drive."""
        try:
            self.events.publish(session_id, "plan_compiled", plan_compiled_payload(plan))
        except Exception:  # an observer must not stop the run it observes
            logger.exception("session %s: plan_compiled sink failed", session_id)

    def _manifest_qc_plan(
        self,
        service: PlanService,
        registry: RegistryIndex,
        analysis: AnalysisSpec,
        pipeline: PipelineSpec | None,
    ) -> ExecutionPlan | None:
        """The QC preflight as its own one-step plan, or None when not gated."""
        if not self.config.preflight_qc or pipeline is None:
            return None
        if pipeline.analysis_type == AnalysisType.QC_ASSESSMENT:
            return None
        try:
            qc_spec = registry.get("qc-fastq")
        except KeyError:
            # The preflight reports qc_unverifiable with the actionable reason;
            # preparing the run must not fail the session over it.
            return None
        params = {
            parameter.name: parameter.default
            for parameter in qc_spec.parameters
            if parameter.default is not None
        }
        return service.compile_preflight("qc-fastq", inputs=dict(analysis.inputs), params=params)

    def _manifest_qc_applies(self, pipeline: PipelineSpec | None, state: Mapping[str, Any]) -> bool:
        """Whether this manifest carries a compiled QC preflight to run."""
        if not self.config.preflight_qc or pipeline is None:
            return False
        if pipeline.analysis_type == AnalysisType.QC_ASSESSMENT:
            return False
        return _plan_reference(state.get("qc_plan")) is not None

    def _manifest_qc(
        self,
        session_id: str,
        state: Mapping[str, Any],
        service: PlanService,
        registry: RegistryIndex,
        pipeline: PipelineSpec | None,
        mode: str,
        *,
        stage: bool,
    ) -> dict[str, Any] | None:
        """Execute the stored preflight revision and project its verdict."""
        if not self._manifest_qc_applies(pipeline, state):
            return None
        try:
            qc_spec = registry.get("qc-fastq")
        except KeyError:
            return None
        ref = _plan_reference(state.get("qc_plan"))
        if ref is None:
            return None
        qc_plan = service.load(*ref)
        # The preflight revision is activated before the main plan, so it is
        # superseded by design: replay it explicitly instead of bypassing the
        # ledger. The main lineage keeps the active-pointer guard.
        plan_run = service.execute(qc_plan, allow_superseded=True)
        step_run = plan_run.steps[0] if plan_run.steps else None
        qc_work_dir = (
            Path(step_run.work_dir)
            if step_run is not None and step_run.work_dir
            else Path(str(state.get("work_dir"))) / "qc_preflight"
        )
        outputs: dict[str, Any] = {}
        qc_error: str | None = None
        if plan_run.status in (PlanStatus.SUCCEEDED, PlanStatus.SUCCEEDED_WITH_WARNINGS):
            outputs = extract_metric_outputs(qc_spec, qc_work_dir)
        elif step_run is not None:
            # A zero-byte summary is an empty_output failure: the step never
            # counts as a passing preflight, whatever exit code it reported.
            qc_error = step_run.error or f"QC step {step_run.status.value}"
        else:
            qc_error = "QC plan produced no step result"
        verdict = compute_qc_verdict(outputs, qc_spec.thresholds)
        content: dict[str, Any] = {
            "verdict": verdict.verdict.value,
            "category": verdict.category.value,
            "metrics": [
                {
                    "name": item.name,
                    "value": item.value,
                    "threshold": item.threshold,
                    "passed": item.passed,
                    "direction": item.direction,
                }
                for item in verdict.metrics
            ],
            "outputs": {
                key: value
                for key, value in outputs.items()
                if isinstance(value, (bool, int, float, str))
            },
            "work_dir": str(qc_work_dir),
        }
        if qc_error:
            content["error"] = qc_error
        if stage:
            self._manifest_stage(session_id, "qc_preflight", mode)
        return content

    def _manifest_reference_pause(
        self,
        pipeline: PipelineSpec | None,
        reference: ReferenceEntry | None,
        state: Mapping[str, Any],
    ) -> dict[str, Any] | None:
        """The manual-review content for an unpinned reference, or None."""
        if pipeline is None:
            return None
        from loom.runner.params import check_reference

        try:
            check_reference(pipeline, reference)
        except ValueError as exc:
            if _UNPINNED_REFERENCE_MARKER not in str(exc):
                raise
            return {
                "reason": "reference_unpinned",
                "message": _UNPINNED_REFERENCE_MESSAGE,
                "run_id": state.get("run_id"),
            }
        return None

    def _manifest_outcome(
        self,
        session_id: str,
        state: Mapping[str, Any],
        service: PlanService,
    ) -> tuple[PlanRun | None, dict[str, Any], list[dict]]:
        """The plan outcome of this lineage, read back from the ledger."""
        run = service.session_outcome(_plan_reference(state.get("active_plan")))
        interventions = _manifest_interventions(self.store, session_id)
        if run is None:
            return None, {}, interventions
        return run, _manifest_run_result(run, state), interventions

    def _manifest_outputs(
        self,
        session_id: str,
        pipeline: PipelineSpec | None,
        run_result: Mapping[str, Any],
    ) -> dict[str, Any]:
        """Extract the declared metric outputs of a successful single run."""
        if pipeline is None:
            return {}
        if run_result.get("exit_code") != 0 or not run_result.get("work_dir"):
            return {}
        try:
            return dict(extract_metric_outputs(pipeline, Path(str(run_result["work_dir"]))))
        except Exception:
            # Best-effort extraction: a malformed produced file must not fail
            # the session — the verdict then honestly reports the missing
            # metrics.
            logger.exception("session %s: metric output extraction failed", session_id)
            return {}

    def _manifest_step_sink(
        self, session_id: str
    ) -> Callable[[int, int, PlanStep, StepExecution], None]:
        """One finished plan step -> SSE event pipeline_progress."""

        def publish(completed: int, total: int, step: PlanStep, execution: StepExecution) -> None:
            self._publish_pipeline_progress(
                session_id, progress_payload(step, execution, completed, total)
            )

        return publish

    def _manifest_intervention_sink(self, session_id: str) -> Callable[[dict], None]:
        """One repair revision -> SSE event intervention (WP4)."""

        def publish(record: dict) -> None:
            self.events.publish(session_id, "intervention", record)

        return publish

    def _sandbox_policy(self, session_id: str) -> Any:
        """Filesystem and resource policy for this session's code executor.

        Read-only roots are the mounted data, registry, references, artifacts
        and Nextflow work dirs; writes go only to the session sandbox
        workspace. The repository root is deliberately NOT a read root: it
        contains .env and the SQLite database.
        """
        references = Path(self.config.references_path)
        read_roots: list[str] = [
            self.config.path,
            self.config.registry_path,
            self.config.artifact_root,
            self.config.nextflow.work_dir,
            str(references if references.is_dir() else references.parent),
            *self.config.data_roots,
        ]
        workspace = Path(self.config.artifact_root) / "sandbox" / session_id
        return sandbox_policy_for(
            read_roots=tuple(root for root in read_roots if root),
            workspace=workspace,
            allow_shell=self.config.sandbox_allow_shell,
            memory_mb=self.config.sandbox_memory_mb,
            packages=self.config.sandbox_packages,
            enabled=self.config.sandbox_enabled,
            native=self.config.sandbox_native,
        )

    def _finalize_provenance(
        self,
        session_id: str,
        values: Mapping[str, Any],
        context: tuple[AnalysisSpec, PipelineSpec | None, RegistryIndex],
    ) -> ProvenanceResult | None:
        """WP5 hook: verdict → verdicts, artifacts → LocalStore, report (§12, §14).

        Returns the written artifact keys, or None when the audit trail could
        not be written. Exceptions are logged here (a worker-thread finalizer
        must not escape), but the caller still decides the terminal status: a
        successful pipeline whose provenance failed cannot be reported as done.
        Runs without expected results get no verdict, but still get their
        facts-first report and crate.
        """
        try:
            return self._finalize_provenance_inner(session_id, values, context)
        except Exception:
            logger.exception("session %s: provenance finalization failed", session_id)
            return None

    def _finalize_provenance_inner(
        self,
        session_id: str,
        values: Mapping[str, Any],
        context: tuple[AnalysisSpec, PipelineSpec | None, RegistryIndex],
    ) -> ProvenanceResult:
        """Synchronous provenance finalization (see :meth:`_finalize_provenance`).

        ``context`` is the ``(analysis, pipeline, registry)`` tuple resolved
        by the drive (T11.5) — no second ``_load_context``.
        The implementation lives in
        [loom/provenance/finalize.py](loom/provenance/finalize.py) (T14).
        """
        session = self.store.get_session(session_id) or {}
        return finalize_provenance(
            self.store,
            self.events,
            self.config,
            session_id,
            values,
            context,
            manifest_dir=session.get("manifest_dir"),
        )
