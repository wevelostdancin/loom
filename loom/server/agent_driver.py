# TODO: #plan-1 — убрать Loom Explore (corpus/литература/режим Explore) по плану
"""Agent driver: tools, prompts, the model loop, research state and delegation.

Part of the SessionRunnerService split: this mixin owns one concern and
reaches the rest through the _RunnerBase seam.
"""

from __future__ import annotations

import dataclasses
import json
import re
import time
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from langchain_core.messages import HumanMessage, SystemMessage

from loom.agent.budget import Budget
from loom.agent.loop import AgentRun, LoopState, ModelDecision
from loom.agent.memory import (
    MemoryTools,
    collect_prompt_memories,
    extract_memories,
    suggest_skill,
)
from loom.agent.output import (
    apply_output_budget,
    budget_for_context_window,
    output_reference,
    spill_dir,
)
from loom.agent.policy import (
    HITL_PROFILES,
    ApprovalRequired,
    DiskBudget,
    PolicyDecision,
    hitl_profile,
)
from loom.agent.research_state import render_research_state, research_state_fingerprint
from loom.agent.session import run_agent_session
from loom.agent.skills_service import SkillsService, make_skill_write_tool, overrides_from_store
from loom.agent.subagent import DELEGATE_HISTORY_FACT, DelegateHistoryStore, DelegateTool
from loom.agent.tools.ask import AskUserTool, QuestionRequired
from loom.agent.tools.base import ToolDispatcher, ToolEffect, ToolRegistry
from loom.agent.tools.biobases import BioBasesTools
from loom.agent.tools.cite import CiteTools
from loom.agent.tools.code import CodeTools
from loom.agent.tools.corpus import CorpusTools
from loom.agent.tools.design import DesignTools
from loom.agent.tools.environments import EnvironmentTools
from loom.agent.tools.files import WorkspaceFiles
from loom.agent.tools.goal import GoalTools
from loom.agent.tools.identity import GeneIdentityTools
from loom.agent.tools.knowledge import SkillTools
from loom.agent.tools.network import NetworkTools
from loom.agent.tools.notebook import NotebookTools
from loom.agent.tools.pipeline import PipelineTools
from loom.agent.tools.promote import PromoteTools
from loom.agent.tools.references import ReferenceTools
from loom.agent.tools.run_tool import CliTools
from loom.agent.tools.shell import ShellTools
from loom.agent.tools.tasks import TaskTools
from loom.agent.transcript import (
    ASSISTANT,
    CORPUS_SUMMARY_PREFIX,
    TOOL,
    USER,
    MessageSink,
    TranscriptEntry,
    TranscriptInvalid,
    TranscriptStore,
    pending_calls,
    reconcile,
)
from loom.core.execution import ExecutionContext
from loom.core.hitl import pending_payload
from loom.core.sandbox import sandbox_available, sandbox_policy_for
from loom.corpus.models import payload_size
from loom.corpus.store import SqliteCorpusStore
from loom.corpus.topics import set_topic_summary
from loom.execution.container_runtime import ContainerRuntime, detect, pipeline_state
from loom.execution.models import (
    ExecutionPlan,
    PlanStatus,
    RunState,
)
from loom.execution.service import PlanService, load_reference_entries
from loom.healing.patterns import recall_failures, record_failure
from loom.intake.profiling import profile_dataset
from loom.intake.report import ProfileReport
from loom.llm.cost import (
    detect_provider,
)
from loom.provenance.agent_facts import AgentFacts, build_agent_facts
from loom.provenance.artifacts import LocalStore
from loom.provenance.finalize import (
    ProvenanceResult,
    finalize_agent_run,
)
from loom.provenance.report_sections import render_research_report
from loom.registry.index import RegistryIndex
from loom.registry.loader import PipelineSpec
from loom.server.runner_common import (
    _AGENT_SYSTEM_PROMPT,
    _COMPACTION_PROMPT,
    _EXPLORE_SYSTEM_PROMPT,
    _SUBAGENT_SYSTEM_PROMPT,
    _DeltaBuffer,
    _grant_scope,
    _plan_reference,
    _RunnerBase,
    _stored_download_bytes,
    hitl_profile_name,
    logger,
    plan_compiled_payload,
    progress_payload,
)


def configured_ask_effects(config: Any, profile: str) -> frozenset[ToolEffect] | None:
    """The operator's effect gates, or None to keep the preset's own set.

    An unset LOOM_AGENT_ASK_EFFECTS means "no override": passing an empty set
    instead would silently disable the manual preset's own shell/network gates,
    which is exactly what docs/agent-auto.md promises it keeps. The free
    (Explore) preset never asks, so it always keeps its empty set.
    """
    if profile == "free":
        return None
    values = [item.strip() for item in config.agent_ask_effects.split(",") if item.strip()]
    return frozenset(ToolEffect(item) for item in values) if values else None


#: The verdict line the critic prompt demands: ``VERDICT: PASS`` or
#: ``VERDICT: FAIL``. The legacy words sound/weak/unsound are still accepted.
_VERDICT_MARKER = re.compile(r"VERDICT\s*:\s*([A-Za-z_-]+)", re.IGNORECASE)
_PASS_VERDICTS = frozenset({"pass", "sound"})


def critic_verdict(text: str) -> dict[str, Any]:
    """Parse the critic's marker into the durable review fact (spec §2.3).

    Only an explicit PASS/sound unlocks goal completion: a FAIL, a legacy
    weak/unsound and an answer with no marker at all are all recorded as not
    reviewed. The gate must never treat "the model forgot the marker" as a
    passing review, so the absence of evidence is a failure, not a pass; an
    answer that states both verdicts is a failure too, because a review that
    cannot decide did not approve anything.
    """
    words = [match.group(1).strip().lower() for match in _VERDICT_MARKER.finditer(str(text))]
    if not words:
        return {"reviewed": False, "verdict": "no-verdict"}
    if all(word in _PASS_VERDICTS for word in words):
        return {"reviewed": True, "verdict": "pass"}
    return {"reviewed": False, "verdict": "fail"}


class _SessionKernels:
    """The Python kernels a session keeps between turns.

    ``run_python`` owns one kernel and every notebook owns its own; both are
    expensive to start and, more importantly, hold the dataframes and variables
    the agent loaded. They are closed only when the session reaches a terminal
    status (``_cleanup_session``), not at the end of every drive: an ask_user
    pause, a background wait or a new goal round continues the same session and
    must see what the previous turn defined.
    """

    def __init__(self) -> None:
        self.compute: ExecutionContext | None = None
        self.notebooks: dict[Path, ExecutionContext] = {}

    def close(self) -> None:
        """Stop every kernel of the session (the terminal point)."""
        contexts = [self.compute, *self.notebooks.values()]
        self.compute = None
        self.notebooks.clear()
        for context in contexts:
            if context is None:
                continue
            try:
                context.close()
            except Exception:  # a dead worker must not block the cleanup
                logger.debug("session kernel did not close", exc_info=True)


class AgentMixin(_RunnerBase):
    """See the module docstring."""

    def _profile(self, session_id: str) -> ProfileReport | None:
        """Profile the input folder before the graph (docs/agent-auto.md §3.1).

        Idempotent: an existing ``data_profile`` fact means this session was
        already profiled (a restart or an admission approval), so the graph
        continues instead of paying for a second pass over the files.
        """
        if not self.config.agent_profiling:
            return None
        session = self.store.get_session(session_id) or {}
        data_dir = session.get("data_dir")
        if not data_dir:
            return None
        # Admission also writes a ``data_profile`` fact (without QC sampling),
        # so this pass keeps its own marker to stay idempotent without
        # stealing admission's fact.
        if self.store.get_fact(session_id, "profile_report") is not None:
            return None
        result = profile_dataset(
            data_dir,
            task_text=session.get("task_text"),
            session_id=session_id,
            artifact_store=LocalStore(self.config.artifact_root),
        )
        self.store.set_fact(session_id, "data_profile", result.profile.model_dump(mode="json"))
        self.store.set_fact(
            session_id,
            "profile_report",
            {
                "report": result.report.model_dump(mode="json"),
                "artifacts": list(result.artifacts),
            },
        )
        self.store.record_decision(
            session_id,
            kind="step",
            action="profile",
            tool="profiling",
            rationale="measure the input before any compute",
            artifacts=list(result.artifacts),
        )
        self.events.publish(
            session_id,
            "profile_report",
            {
                "report": result.report.model_dump(mode="json"),
                "artifacts": list(result.artifacts),
            },
        )
        return result.report

    def _tool_result_chars(self) -> int:
        """Per-result character budget: the configured cap, window-scaled when known.

        An unknown context window (agent_context_tokens == 0) returns the
        configured cap unchanged; a known window may only tighten it.
        """
        result_chars, _ = budget_for_context_window(
            self.config.agent_context_tokens or None,
            result_chars=self.config.agent_tool_result_chars,
        )
        return result_chars

    def _run_agent(self, session_id: str) -> None:
        """Drive the session with the tool-calling loop (docs/agent-auto.md §4).

        The loop is a runtime of the same execution core: run_plan compiles a
        PlanProposal into an immutable plan, saves it and executes it through
        this session's PlanService, so an agent run is a write-ahead RunRecord
        with verified outputs rather than a process the loop cannot see. The
        workspace is per session; the model is built lazily so a missing
        provider key fails the session instead of the process.
        """
        session = self.store.get_session(session_id) or {}
        # Data is optional (docs/agent-auto.md §4): a session may be a plain
        # conversation, a request to find the data itself, or an analysis of a
        # folder the operator picked. Only a picked folder is injected as the
        # selected dataset; otherwise the agent discovers the mounted roots and
        # its own workspace and asks the human when it still needs a path.
        data_dir: Path | None = (
            Path(str(session["data_dir"])).resolve() if session.get("data_dir") else None
        )
        workspace = Path(self.config.artifact_root) / session_id / "workspace"
        task = str(session.get("task_text") or "Поздоровайся и спроси, чем помочь.")
        if data_dir is not None:
            files = (
                sorted(item.name for item in data_dir.iterdir() if item.is_file())[:50]
                if data_dir.is_dir()
                else []
            )
            task = (
                f"{task}\n\nДанные: {data_dir} (эти пути можно читать, но не менять).\n"
                f"Файлы: {', '.join(files) if files else 'нет'}"
            )
        else:
            task = (
                f"{task}\n\nКаталог данных не выбран. Workspace сессии: {workspace}.\n"
                f"{self._data_roots_summary()}"
            )
        # The autonomy preset of this run (spec §5.4): the session fact the
        # operator's toggle writes, else the legacy run mode. The old "manual"
        # mode is the manual preset, not a separate run mode.
        hitl = hitl_profile(
            hitl_profile_name(self.store, session_id, session),
            require_plan_approval=self.config.explore_requires_pipeline_approval,
            disk_budget_mb=self.config.disk_budget_mb,
            download_limit_mb=self.config.download_limit_mb,
        )
        profile = self._profile_summary(session_id)
        if profile:
            task = f"{task}\n\nПрофиль данных (посчитан до запуска, используй в отчёте):\n{profile}"
        guide = self._pipeline_guide(session)
        if guide:
            task = f"{task}\n\nПайплайны этой сборки (run_plan):\n{guide}"
        skills = self.skills_service().registry(
            overrides=overrides_from_store(self.store, session_id)
        )
        catalog = skills.catalog()
        if catalog:
            lines = []
            for item in catalog:
                when = f" — когда: {item['when']}" if item["when"] else ""
                lines.append(f"- {item['name']}: {item['description']}{when}")
            task = f"{task}\n\nСкиллы (вызови skill(name), когда задача совпадает):\n" + "\n".join(
                lines
            )
        # What past sessions already know about the user and the topic (spec §1.3, §8.3).
        remembered = self._remembered_context(session_id, task)
        if remembered:
            task = f"{task}\n\n{remembered}"
        # The counters and the absolute deadline survive a restart; the
        # observations do not (the transcript is the provider history). An old
        # state that still carries observations loads with them ignored.
        stored = self.store.get_fact(session_id, "agent_state") or {}
        state = LoopState.from_payload(stored.get("state"))
        resume_steps = state.steps
        # The free profile's disk counter: corpus bytes are the durable total,
        # downloads are charged by the download tool as they are written. The
        # asking presets cap nothing, so they get no counter at all.
        # The download half is a session counter, not a per-drive one: a
        # resumed drive (question, approval, follow-up, restart) continues from
        # what earlier drives downloaded instead of getting a fresh
        # download_limit_mb. The corpus half is refreshed at every boundary
        # from the corpus store (see persist_state).
        disk_budget = (
            DiskBudget(
                disk_budget_mb=hitl.disk_budget_mb,
                download_limit_mb=hitl.download_limit_mb,
                download_bytes=_stored_download_bytes(stored),
            )
            if hitl.disk_budget_mb or hitl.download_limit_mb
            else None
        )
        # The ROOT revision the previous drive executed. A resumed drive has no
        # in-memory projection, and the root is not the active plan: a second
        # plan of the session sits at a later session revision (no revision-1
        # row exists for it), and a repair revision is a different plan_id.
        root = {"ref": _plan_reference(stored.get("plan"))}

        def pause_before(current: LoopState) -> bool:
            """Stop at the boundary: the operator asked to (§1.2) or manual preset.

            The preset is read from the session fact on every boundary, so the
            mid-session HITL toggle (spec §3.2) applies from the next step
            instead of waiting for the next drive.
            """
            if session_id in self._pause_requested:
                return True
            if current.steps <= resume_steps:
                return False
            preset = HITL_PROFILES[hitl_profile_name(self.store, session_id, session)]
            return preset.pause_each_step

        # The plan attempts live under the Nextflow work dir, so a chained step
        # can consume the previous run's published output (read-only: writes
        # stay in the session workspace).
        run_config = self._run_config()
        # Read roots: the picked folder (when there is one), the mounted data
        # roots the agent may discover, and the Nextflow work dir whose outputs
        # a chained step consumes. Writes stay in the session workspace.
        read_roots: tuple[Path, ...] = (Path(run_config.nextflow.work_dir),)
        if data_dir is not None:
            read_roots = (data_dir, *read_roots)
        configured_roots = tuple(
            Path(item).resolve() for item in self.config.data_roots if Path(item).is_dir()
        )
        # Environments the agent builds with ensure_environment live outside the
        # workspace: without them on the read roots the sandbox denies the very
        # binaries the environment was created to provide.
        env_root = Path(self.config.artifact_root) / "envs"
        read_roots = (*configured_roots, *read_roots, env_root)
        registry_index = RegistryIndex(self.config.registry_path)
        plan_service = self._plan_service(
            session_id,
            session,
            registry_index,
            self._session_reference(session),
            run_config,
        )

        def publish_step(completed: int, total: int, step: Any, execution: Any) -> None:
            """One finished plan step -> the existing pipeline_progress payload."""
            self._publish_pipeline_progress(
                session_id, progress_payload(step, execution, completed, total)
            )

        def publish_intervention(record: dict) -> None:
            """One repair revision -> SSE event kind intervention (WP4)."""
            self.events.publish(session_id, "intervention", record)

        def remember_failure(facts: dict[str, Any]) -> list[dict[str, Any]]:
            """Recall similar past failures, then remember this one.

            The recall runs first so the current failure cannot answer itself.
            A memory backend that is down costs the hint, never the run: both
            helpers are best-effort by construction.
            """
            similar = recall_failures(self.store, facts)
            record_failure(
                self.store,
                facts,
                session_id=session_id,
                interventions=facts.get("interventions") or (),
            )
            return similar

        def persist_plan_root(plan: ExecutionPlan) -> None:
            """Persist the lineage root BEFORE the plan executes (Task 7 carry-over).

            The root used to be persisted only at the next loop boundary, so a
            crash between PlanStore.save and the first write-ahead record (or
            between a second plan's completion and the answer) left the PREVIOUS
            root durable while the ledger already held the new plan's records: a
            resumed drive then projected the wrong lineage. The pointer is
            durable before the first side effect of the plan.
            """
            reference = (plan.plan_id, plan.revision)
            root["ref"] = reference
            self._persist_plan_root(session_id, reference)
            # The client cannot draw a plan it never received: the steps,
            # their pipelines and their dependencies are published with the
            # pointer, and every later pipeline_progress updates one of them.
            self.events.publish(session_id, "plan_compiled", plan_compiled_payload(plan))

        registry = ToolRegistry()
        WorkspaceFiles(workspace, read_roots=read_roots).register(registry)
        SkillTools(skills).register(registry)
        registry.register(make_skill_write_tool(self.skills_service()))
        # Promotion is the one mandatory human decision of the research loop
        # (spec §11): the agent writes the SKILL.md/pipeline.yaml text and the
        # tool records a pending proposal; the API endpoint writes the file
        # after a human approves it, re-verifying the content digest.
        PromoteTools(
            store=self.store,
            session_id=session_id,
            skills_root=self.config.skills_path,
            registry_root=self.config.registry_path,
        ).register(registry)
        MemoryTools(self.store).register(registry)
        # The research memory of the session (spec §8): a claim always names its
        # paper and locator, an algorithm its artifact sha256, a note its run.
        # READ effect: the corpus, not the workspace, and a delegated research
        # child inherits the tool through its read-only registry.
        CorpusTools(
            store=self.store,
            session_id=session_id,
            topic_id=lambda: (self.store.get_fact(session_id, "topic_id") or {}).get("topic_id"),
        ).register(registry)
        AskUserTool().register(registry)
        # The agent's own handle on the multi-round driver (goals.py): without
        # it a long investigation can neither declare itself done nor ask for a
        # human, and the driver burns the whole round budget blindly.
        GoalTools(
            self.store,
            session_id,
            # Explore may not close an investigation whose hypotheses never
            # faced an independent reviewer (delegate mode="critic").
            require_critic=lambda: self._critic_gate(session_id),
        ).register(registry)
        # The shell gets the same policy the Python sandbox uses, so an enabled
        # bash is wrapped by sandbox-exec/bwrap instead of running on the host
        # (LOOM_SHELL_SANDBOX=auto|require|off, see ShellTools._launch).
        agent_sandbox = sandbox_policy_for(
            workspace=workspace,
            read_roots=read_roots,
            # Under a real OS boundary the worker may load native libraries and
            # start processes: scanpy/pydeseq2/umap need ctypes and multiprocessing,
            # and the wrapper contains them. Without a wrapper "auto" keeps the
            # audit hook, so nothing widens silently.
            native=self.config.sandbox_native,
        )
        ShellTools(
            workspace=workspace,
            session_id=session_id,
            jobs=self._jobs,
            policy=agent_sandbox,
            env_root=env_root,
        ).register(registry)
        # The bioinformatics CLI (spec §7.3): an allowlisted binary with an argv,
        # cwd in the workspace and timeout/memory/disk limits, plus the measured
        # environment so a design decision rests on real versions. It runs under
        # the SAME sandbox policy as bash: the allowlist must not be a way around
        # the shell boundary.
        CliTools(
            workspace=workspace,
            packages=self.config.sandbox_packages,
            policy=agent_sandbox,
            env_root=env_root,
            # Same job registry as bash: a long alignment detaches and wakes
            # the session instead of blocking the turn.
            jobs=self._jobs,
            session_id=session_id,
        ).register(registry)
        # A tool the base environment lacks (mafft, iqtree2, spades) is not a
        # dead end: the agent raises a cached environment and records its lock
        # file, so the run stays reproducible without shipping every package.
        EnvironmentTools(
            workspace=workspace,
            env_root=env_root,
            # Provenance: the environment a run built (packages + lock digest)
            # becomes a session fact the report and the crate carry.
            on_ready=lambda data: self._record_environment(session_id, data),
        ).register(registry)
        TaskTools(store=self.store, session_id=session_id, jobs=self._jobs).register(registry)
        network = NetworkTools(
            cache_dir=(
                Path(self.config.network_cache_dir)
                if self.config.network_cache_dir
                else Path(self.config.artifact_root) / "cache" / "network"
            ),
            ncbi_api_key=self.config.ncbi_api_key,
            ncbi_email=self.config.ncbi_email,
            workspace=workspace,
            timeout_s=self.config.network_timeout_s,
            disk_budget=disk_budget,
        )
        network.register(registry)
        # Real-world data and functional biology on top of the same transport:
        # GEO/SRA/ENA accessions, bounded downloads, gene-list enrichment
        # (Enrichr) and STRING interactions. One HTTP client, one cache, one
        # politeness budget — a second client would double every rate limit.
        BioBasesTools(network=network, workspace=workspace).register(registry)
        # A symbol is not an identity: RAP-DB, UniProt, NCBI Gene and Ensembl
        # Plants disagree often enough that the answer must be one agreed locus
        # or an explicit conflict, never a silently chosen winner. It rides the
        # same NetworkTools transport and cache (no second HTTP client), and its
        # fetch seam is the private _text accessor for that reason.
        GeneIdentityTools(fetch=network._text).register(registry)
        # The reference a plan needs may still be a PLACEHOLDER; the agent can
        # pin it (from a local file or the registry locator) as one approved
        # step instead of failing at plan compilation (audit A8).
        # The session's own registry: a manifest bundle that ships its own
        # references.yaml must be pinnable, or the compiler's "pin it with
        # pin_reference" is unfulfillable for that bundle.
        session_references = Path(self._references_path_for(session))
        ReferenceTools(
            registry_path=(
                session_references / "registry.yaml"
                if session_references.is_dir()
                else session_references
            ),
            # The session workspace is the agent's own directory: a reference it
            # just wrote or downloaded lives there, so it must be readable even
            # though writes stay in the workspace.
            read_roots=(workspace, *read_roots),
            workspace=workspace,
        ).register(registry)

        # A literature review ends with a bibliography: the papers already in
        # the corpus become a .bib artifact, and nothing is invented (spec §10).
        CiteTools(
            corpus=SqliteCorpusStore(self.store),
            artifacts=LocalStore(self.config.artifact_root),
            session_id=session_id,
        ).register(registry)

        # A read-only research subagent (audit A7): raw literature/database
        # traffic stays out of the main context, only the synthesis returns.
        def research_usage(usage: Mapping[str, Any] | None) -> None:
            # Same provider label the decider uses: a cost row attributed to
            # "agent" would split one provider into two in the cost view.

            provider = detect_provider(self.config.llm, self.config.source)
            try:
                self.store.add_cost(
                    session_id,
                    provider,
                    int((usage or {}).get("input_tokens") or 0),
                    int((usage or {}).get("output_tokens") or 0),
                    0.0,
                )
            except Exception:
                logger.exception("session %s: research cost accounting failed", session_id)

        def research_model(model_name: str | None = None) -> Any:
            """The child model, or the fallback model of that name (spec §2.3)."""
            from loom.llm.factory import get_llm

            if model_name:
                return get_llm(model=model_name, config=self.config)
            return self._injected_llm or get_llm(config=self.config)

        def research_cost(usage: Mapping[str, Any] | None) -> float:
            """Price one research call so the child spends the session's dollars."""
            if not usage:
                return 0.0
            tokens = int(usage.get("input_tokens") or 0) + int(usage.get("output_tokens") or 0)
            return tokens / 1000.0 * self.config.agent_price_per_1k_tokens

        # Experiment design and data profiling on the agent's own surface: the
        # same bounded LLM calls the UI button makes, so a text-only session can
        # profile the data, draft a design and turn it into a run_plan proposal
        # without a human opening the panel.
        DesignTools(
            llm_factory=research_model,
            read_roots=read_roots,
            workspace=workspace,
            pipeline_lookup=registry_index.get,
        ).register(registry)

        # A delegated run (read-only subset, own history, own budget): dirty-data
        # reconnaissance that must not spend the main transcript.
        def subagent_decider(task: str, sub_registry: ToolRegistry) -> Any:
            history: list[TranscriptEntry] = []

            def sink(entries: Sequence[TranscriptEntry]) -> None:
                history.extend(entries)

            return self._build_decider(
                session_id,
                task,
                sub_registry,
                transcript=history,
                sink=sink,
                system=_SUBAGENT_SYSTEM_PROMPT,
                stream=False,
            )

        # The session budget is built further down (the drive needs the loop
        # state first); the tool reads it lazily so a delegated run spends what
        # is LEFT of it instead of a fresh copy of the ceiling.
        session_budget: dict[str, Budget] = {}

        # One delegation tool, two envelopes: recon reads the data, research
        # sweeps literature and databases. Both keep their raw traffic out of
        # this transcript and charge the child's usage to the session budget.
        def record_review(text: str) -> None:
            """Persist the critic's verdict: it is what unlocks goal completion.

            The verdict is parsed from the marker the critic prompt demands; a
            review that fails or never states one is stored as not reviewed, so
            the gate cannot mistake a weak answer for an approval.
            """
            try:
                raw = str(text)
                self.store.set_fact(
                    session_id, "critic_review", {"text": raw[:8_000], **critic_verdict(raw)}
                )
            except Exception:
                logger.exception("session %s: critic review was not recorded", session_id)

        def delegated_spill(tool_name: str, body: str) -> str:
            """Full output of a delegated tool, spilled into this workspace.

            The child runs with its own decider; without a spill seam its big
            results exist only in the child's history and are pruned there. The
            parent can read the artifact by its reference, exactly like its own.
            """
            directory = spill_dir(workspace)
            directory.mkdir(parents=True, exist_ok=True)
            path = directory / output_reference(tool_name, body)
            temporary = path.with_suffix(path.suffix + ".tmp")
            temporary.write_text(body, encoding="utf-8")
            temporary.replace(path)
            return path.relative_to(workspace).as_posix()

        def journal_child(row: Mapping[str, Any]) -> None:
            """One delegated step in the same decisions journal as this session.

            The child loop runs its own run_loop (audit B3): without the journal
            seam its NETWORK calls left no row in decisions and the operator
            could not audit what the delegation actually read. Events are not
            published -- the child's traffic stays out of the parent's live
            chain, only the durable journal records it.
            """
            try:
                self.store.record_decision(
                    session_id,
                    kind=str(row.get("kind") or "tool_call"),
                    tool=row.get("tool") if isinstance(row.get("tool"), str) else None,
                    action=str(row.get("action") or ""),
                    rationale=str(row.get("rationale") or ""),
                    outcome=str(row.get("outcome") or "ok"),
                )
            except Exception:
                logger.exception("session %s: a delegated step was not journaled", session_id)

        # The child's compaction summary, built on its first compaction: a
        # delegation that never compacts costs no second model client.
        summaries: dict[str, Callable[[str], str]] = {}

        def child_summarize(text: str) -> str:
            summarize = summaries.get("fn")
            if summarize is None:
                summarize = summaries["fn"] = self._summarizer(research_usage)
            return summarize(text)

        DelegateTool(
            parent=registry,
            recon_factory=subagent_decider,
            model_factory=research_model,
            cost_of=research_cost,
            on_usage=research_usage,
            on_review=record_review,
            # A delegated run's big results get the same full-output artifact
            # the parent's own tools get.
            spill=delegated_spill,
            # The child decider gets the same compaction trigger, prune budget
            # and context window as this session: a research sweep that reads
            # twenty pages must not hit the provider window mid-run.
            config=self.config,
            # Saved child transcripts ride one session fact (bounded in
            # subagent.py): a later delegate(continue_id=...) resumes from them,
            # with no second database and no file in the workspace.
            history_store=DelegateHistoryStore(
                load=lambda: self.store.get_fact(session_id, DELEGATE_HISTORY_FACT),
                save=lambda payload: self.store.set_fact(
                    session_id, DELEGATE_HISTORY_FACT, payload
                ),
            ),
            # The session budget is built further down; the tool reads it
            # lazily and charges the child's steps and dollars back into it
            # (spec §9: a delegation cannot multiply the ceiling).
            budget_source=lambda: session_budget.get("budget"),
            # Explore (the free preset) hands the research child the sandboxed
            # run_python; the asking presets keep the read-only registry.
            allow_compute=hitl.name == "free",
            # Every delegation stops with the session.
            should_stop=lambda: self._is_cancelled(session_id),
            # A delegated step is auditable and gated like the parent's own
            # (audit B3): the child writes into the same decisions journal, and
            # the session policy's deny floors apply to it too. The policy is
            # built further down, so the tool reads it lazily; an ASK inside a
            # child has no operator channel, and the loop answers the call as
            # "requires approval, no channel" instead of running it (residual
            # risk, documented in subagent.py).
            journal=journal_child,
            policy_source=lambda: policy,
            # The preset's ladder, not DEFAULT_GUARDRAILS (audit B4): an Explore
            # child was cut off at the smart thresholds long before its parent.
            guardrails=hitl.guardrails,
            # Compaction and the provider fallback chain of the parent (audit
            # B5): a long sweep must not degrade to a deterministic summary, and
            # a provider failure must not kill the child without a fallback.
            summarizer=child_summarize,
            fallback_models=tuple(
                item.strip() for item in self.config.agent_model_fallback.split(",") if item.strip()
            ),
            fallback_factory=research_model,
        ).register(registry)
        pipeline_tools = PipelineTools(
            plan_service=plan_service,
            on_step_done=publish_step,
            on_intervention=publish_intervention,
            on_plan_saved=persist_plan_root,
            on_failure=remember_failure,
            # Long compute must not hold the turn: run_plan(background=True)
            # registers here and the on_finished hook wakes the session.
            jobs=self._jobs,
            session_id=session_id,
        )
        pipeline_tools.register(registry)
        # The durable transcript is the only provider history: every tool answer
        # is written before the next model call, and an unanswered call a crash
        # left behind is reconciled from the ledger before the model is asked
        # anything.
        transcript = TranscriptStore(self.store)
        entries = transcript.load(session_id)
        # An operator decision on a paused effect is resolved before anything
        # else: it appends the one tool answer the transcript is missing.
        entries = self._resolve_effect_approval(
            session_id, entries, transcript, registry, pipeline_tools, workspace
        )
        # A question the operator answered (or declined) is the one missing tool
        # answer: append it before the provider sees the history again.
        entries = self._resolve_agent_question(session_id, entries, transcript)
        cursor = {"seq": entries[-1].seq if entries else 0}
        # A resumed drive has no in-memory plan projection: the ledger decides,
        # and an attempted analysis with no record is not an answer-only session.
        # "Attempted" means a plan was actually stored: invalid_plan and
        # plan_conflict created none (the model was told why), while a stored
        # plan with no RunRecord is an execution that never reached the
        # write-ahead record -- an unknown outcome, never "no analysis".
        attempted = plan_service.active() is not None and any(
            entry.role == ASSISTANT
            and any(str(call.get("name")) == "run_plan" for call in entry.tool_calls)
            for entry in entries
        )
        try:
            answers = reconcile(
                entries,
                effects=registry.effects(),
                records_for=lambda call_id: [
                    record for record in plan_service.records() if record.tool_call_id == call_id
                ],
            )
        except TranscriptInvalid as exc:
            self.events.publish(session_id, "error", {"code": exc.code, "error": str(exc)})
            self._stop_session(session_id, "failed")
            self._cleanup_session(session_id)
            return
        if answers:
            transcript.append_many(session_id, answers)
            entries.extend(answers)

        def persist(group: Sequence[TranscriptEntry]) -> None:
            """Persist a provider-visible group atomically (the loop's sink)."""
            batch = list(group)
            if any(entry.role == ASSISTANT for entry in batch):
                # The answer's stream is over the moment its message is written:
                # publish the coalesced tail NOW, before the loop journals the
                # settled step. A tail flushed after that step would paint text
                # over the message that already replaced it (a ghost answer).
                self._flush_deltas(session_id)
            seqs = transcript.append_many(session_id, batch)
            entries.extend(batch)
            cursor["seq"] = seqs[-1] if seqs else cursor["seq"]

        def persist_state(current: LoopState) -> None:
            """Counters, deadline, cursor and plan reference after a boundary."""
            root["ref"] = plan_service.root_reference or root["ref"]
            # The corpus half of the disk budget is durable state: refresh it at
            # every boundary so a resumed drive counts what an earlier one wrote.
            if disk_budget is not None:
                corpus_bytes = self._corpus_disk_bytes(session_id)
                if corpus_bytes is not None:
                    disk_budget.set_corpus_bytes(corpus_bytes)
            self._persist_agent_state(
                session_id,
                current,
                paused=False,
                transcript_seq=cursor["seq"],
                plan=root["ref"],
                disk=disk_budget,
            )

        if state.absolute_deadline_epoch is None and self.config.agent_max_minutes > 0:
            # Unlimited wall time (0) grants no deadline; a stored one stays
            # in force — Budget.check honors the durable clock unconditionally.
            state.absolute_deadline_epoch = time.time() + self.config.agent_max_minutes * 60
        # The deadline is durable BEFORE the first model call: a restart keeps
        # the original wall clock instead of granting a fresh budget.
        persist_state(state)

        def before_tool(decision: ModelDecision) -> None:
            """Tell run_plan which provider call asked for the plan."""
            pipeline_tools.begin_call(decision.tool_call_id)

        # The free preset's no-question shell is safe only behind the wrapper
        # the shell tools will use: probe it once and let the profile fall back
        # to asking when the host has no sandbox-exec/bwrap (spec §5). The
        # container backend is its own boundary, so it counts as sandboxed.
        shell_sandbox_available = agent_sandbox.backend == "container" or sandbox_available(
            agent_sandbox
        )
        policy = hitl.policy(
            workspace=workspace,
            # The operator's effect list still tunes the asking presets; an
            # unset list keeps the preset's own gates, and free never asks.
            ask_effects=configured_ask_effects(self.config, hitl.name),
            deny_globs=tuple(
                item.strip() for item in self.config.agent_deny_globs.split(",") if item.strip()
            ),
            allow_globs=tuple(
                item.strip() for item in self.config.agent_allow_globs.split(",") if item.strip()
            ),
            # A "session" grant skips the next call of the same SCOPE (a
            # download from the same database, any command in this workspace):
            # the operator approved a class of operations once, and the
            # hardline floor and deny-globs still run before the grant.
            grants=lambda tool, arguments: (
                _grant_scope(tool, arguments)
                in (self.store.get_fact(session_id, "approval_grants") or {})
            ),
            sandbox_available=shell_sandbox_available,
        )

        # A general-purpose Python REPL inside the existing sandbox: registered
        # pipelines cover known assays, this covers everything else (tables,
        # statistics, plots) without giving the agent the host. PTC: code inside
        # the sandbox may call other tools through the same registry, dispatcher
        # and effect policy; each call is journaled as a sub-step.
        def journal_ptc(
            tool: str, arguments: Mapping[str, Any], observation: str, ok: bool
        ) -> None:
            """One sandboxed tools.* call as a journal sub-step (spec §3.3)."""
            self.store.record_decision(
                session_id,
                kind="tool_call",
                tool=tool,
                action="ptc_call",
                rationale=f"run_python → tools.{tool}({json.dumps(dict(arguments), ensure_ascii=False)[:300]})",
                outcome="ok" if ok else "error",
            )

        # The same sandbox policy the Python REPL uses: a notebook must not
        # gain a capability a run_python cell does not have (no network, no
        # subprocesses, read-only data roots, writes inside the workspace).
        compute_policy = sandbox_policy_for(
            read_roots=read_roots,
            workspace=workspace,
            allow_shell=False,
            memory_mb=self.config.sandbox_memory_mb,
            packages=self.config.sandbox_packages,
            enabled=self.config.sandbox_enabled,
            native=self.config.sandbox_native,
        )
        # run_python keeps its own scratch kernel; every notebook gets a kernel
        # of its own (the factory builds a new context per notebook path). One
        # shared namespace made a hypothesis-2 notebook inherit whatever the
        # hypothesis-1 experiment had mutated, and made a top-to-bottom rerun
        # depend on state no cell declares. The tools.* bootstrap is installed
        # per kernel by CodeTools.prepare.
        # The kernels belong to the SESSION, not to this drive: ask_user, a
        # background wait and a new goal round continue the same conversation,
        # so the dataframes a turn loaded must still be there. They are closed
        # by _cleanup_session at the terminal status; a new drive adopts the
        # existing ones instead of starting from an empty namespace.
        kernels: Any = self._exec_contexts.get(session_id)
        if not isinstance(kernels, _SessionKernels):
            kernels = _SessionKernels()
            self._exec_contexts[session_id] = kernels
        compute_context = kernels.compute
        if compute_context is None:
            compute_context = ExecutionContext(compute_policy)
            kernels.compute = compute_context
        code_tools = CodeTools(
            policy=compute_policy,
            workspace=workspace,
            registry=registry,
            dispatcher=ToolDispatcher(),
            effect_policy=policy,
            on_tool_call=journal_ptc,
            context=compute_context,
            # Where ensure_environment puts its prefixes: without this the
            # kernel's env=<name> argument has nothing to resolve.
            env_root=env_root,
        )
        code_tools.register(registry)

        # The experiment journal (spec §7.1): a notebook is the durable record
        # of a run -- code, outputs and figures in the .ipynb a human opens in
        # JupyterLab. COMPUTE, so the effect policy never gates it; the budget
        # is read lazily because it is built after the registry.
        notebook_tools = NotebookTools(
            registry,
            workspace=workspace,
            # A fresh kernel per notebook: isolation between experiments, and
            # the only way a clean Restart & Run All proves anything.
            sandbox_factory=lambda: ExecutionContext(compute_policy),
            # The shared kernel bootstrap: a cell must be able to call
            # tools.<name>() even when run_python never ran before it.
            prepare=code_tools.prepare,
            # The same per-notebook kernels on the next drive of this session.
            contexts=kernels.notebooks,
            env_root=env_root,
            artifacts=LocalStore(self.config.artifact_root),
            corpus=self.store,
            session_id=session_id,
            budget=lambda: session_budget.get("budget"),
        )

        def request_approval(decision: ModelDecision, verdict: PolicyDecision) -> dict[str, object]:
            """Persist the pending gate; the loop then raises ApprovalRequired."""
            payload: dict[str, object] = {
                "call_id": decision.tool_call_id,
                "tool": decision.tool,
                "arguments": dict(decision.arguments),
                "risk": verdict.risk,
                "findings": list(verdict.findings),
                "provenance": verdict.provenance,
                # The contract: the client may only send a choice the server
                # offered. "session" is a grant for this exact call.
                "choices": ["once", "session", "deny"],
            }
            self.store.set_pending(
                session_id, "effect_approval", json.dumps(payload, ensure_ascii=False)
            )
            self._stop_session(session_id, "waiting_hitl")
            self.events.publish(
                session_id, "hitl_pending", pending_payload("effect_approval", payload)
            )
            logger.info("session %s: effect approval waits for the human", session_id)
            return payload

        price_per_1k = self.config.agent_price_per_1k_tokens

        def estimate_cost() -> float:
            """Reserve the next call's likely cost from the live prompt size."""
            if price_per_1k <= 0:
                return 0.0
            chars = sum(len(entry.content) for entry in entries)
            return (chars / 4 + 4096) / 1000 * price_per_1k

        self._transcripts[session_id] = (entries, persist)
        try:
            decider = self._build_decider(session_id, task, registry)
        finally:
            self._transcripts.pop(session_id, None)
        try:
            result = run_agent_session(
                store=self.store,
                events=self.events,
                session_id=session_id,
                workspace=workspace,
                budget=session_budget.setdefault(
                    "budget",
                    Budget(
                        max_usd=self.config.agent_max_usd,
                        # Explore gets the wider default step budget (spec §5.2).
                        max_steps=hitl.step_budget(self.config.agent_max_steps),
                        max_wall_minutes=self.config.agent_max_minutes,
                        absolute_deadline_epoch=state.absolute_deadline_epoch,
                    ),
                ),
                decider=decider,
                registry=registry,
                state=state,
                pause_before=pause_before,
                should_stop=lambda: self._is_cancelled(session_id),
                steer=lambda: self._drain_steer(session_id),
                on_message=persist,
                on_state=persist_state,
                before_tool=before_tool,
                tool_result_chars=self._tool_result_chars(),
                guardrails=hitl.guardrails,
                policy=policy,
                on_approval=request_approval,
                estimate_cost=estimate_cost,
            )
        except ApprovalRequired:
            # The pending gate is already durable. The resumed drive resolves
            # it and appends the one answer the transcript is missing.
            self._persist_agent_state(
                session_id,
                state,
                paused=True,
                transcript_seq=cursor["seq"],
                plan=root["ref"],
                disk=disk_budget,
            )
            return
        except QuestionRequired as question:
            payload = {"call_id": question.call_id, "questions": list(question.questions)}
            self.store.set_pending(
                session_id, "agent_question", json.dumps(payload, ensure_ascii=False)
            )
            self._stop_session(session_id, "waiting_hitl")
            self.events.publish(
                session_id, "hitl_pending", pending_payload("agent_question", payload)
            )
            self._persist_agent_state(
                session_id,
                state,
                paused=True,
                transcript_seq=cursor["seq"],
                plan=root["ref"],
                disk=disk_budget,
            )
            logger.info("session %s: the agent waits for an answer", session_id)
            return
        finally:
            # Publish the tail of the answer before cleanup can fail: a sandbox
            # shutdown must never swallow text the model already produced.
            self._flush_deltas(session_id)
            # Only the tool wrappers die with the drive (their PTC channels are
            # per drive); the kernels themselves stay with the session until
            # _cleanup_session, so the next turn still has its variables.
            code_tools.close()
            notebook_tools.close()
        if result.stop.value == "paused":
            self._persist_agent_state(
                session_id,
                result.state or state,
                paused=True,
                transcript_seq=cursor["seq"],
                plan=root["ref"],
                disk=disk_budget,
            )
            if session_id in self._pause_requested:
                # Operator pause (spec §1.2): stopped at a step boundary with
                # the LoopState kept; POST /resume continues the same drive.
                self._pause_requested.discard(session_id)
                self._stop_session(session_id, "paused")
                return
            content = {
                "steps": result.steps,
                "observations": list(result.observations[-5:]),
            }
            self.store.set_pending(
                session_id, "agent_step", json.dumps(content, ensure_ascii=False)
            )
            self._stop_session(session_id, "waiting_hitl")
            self.events.publish(session_id, "hitl_pending", pending_payload("agent_step", content))
            return
        self._persist_agent_state(
            session_id,
            result.state or state,
            paused=False,
            transcript_seq=cursor["seq"],
            plan=root["ref"],
            disk=disk_budget,
        )
        if result.stop.value == "cancelled":
            self.events.publish(
                session_id,
                "done",
                {
                    "status": "cancelled",
                    "analysis": attempted or plan_service.active() is not None,
                },
            )
            self._stop_session(session_id, "cancelled")
            self._cleanup_session(session_id)
            return
        if result.final is None:
            raise RuntimeError(f"agent stopped: {result.reason}")
        # Background compute is a WAIT, not a completion (§2.5): the run is
        # still in flight, so nothing may claim the session finished -- no
        # provenance, no done gate and no terminal cleanup that would kill the
        # kernels the wake turn needs. The job's on_finished hook continues the
        # session and that turn finalizes from the ledger.
        # Only a run that is still EXECUTING parks the turn. An open record in
        # verified_without_exit_code is waiting for a human accept, not for a
        # background thread: the done gate must judge it now, not defer it.
        executing = [
            record
            for record in plan_service.open_runs()
            if record.state in (RunState.PRELAUNCH, RunState.RUNNING)
        ]
        if self._jobs.running_for_session(session_id) or executing:
            self._record_attachment_summary(session_id)
            self.events.publish(
                session_id,
                "done",
                {
                    "status": "done",
                    "analysis": False,
                    "final": result.final,
                    "background_running": True,
                },
            )
            self._stop_session(session_id, "done")
            return
        # The author is the worst auditor of their own analysis: an Explore
        # session that closed hypotheses must have faced the cold-context critic
        # before it may call itself done (spec §2.3). This is the terminal
        # enforcement of the same gate manage_goal(complete) consults.
        critic = self._critic_gate(session_id)
        if critic is not None:
            self.events.publish(session_id, "error", {"code": "critic_required", "error": critic})
            self._stop_session(session_id, "failed")
            self._cleanup_session(session_id)
            return
        # The provenance is built from plans and runs, never from the answer:
        # the facts carry the root revision's plan body, every RunRecord, the
        # frozen hashes, the traces and the audit trail.
        root_plan = None
        if root["ref"] is not None:
            try:
                root_plan = plan_service.load(*root["ref"])
            except Exception:
                logger.warning(
                    "session %s: the stored root plan %s is unavailable for provenance",
                    session_id,
                    root["ref"],
                    exc_info=True,
                )
        facts = build_agent_facts(
            self.store,
            session_id,
            plan=root_plan,
            runs=plan_service.records(),
            environment=self._provenance_environment(),
            artifacts=self._analysis_artifacts(session_id),
        )
        # Memory (spec §1.3): best-effort distillation of durable user facts
        # at the terminal point; a missing model or a parse failure stores
        # nothing and never blocks finalization.
        try:
            from loom.llm.factory import get_llm as _get_memory_llm

            _memory_llm = _get_memory_llm(
                model=self.config.agent_compact_model or None, config=self.config
            )
            _conversation = "\n".join(
                f"{entry.role}: {entry.content}"
                for entry in TranscriptStore(self.store).load(session_id)
                if entry.content
            )
            _records = plan_service.records()
            # One run is unambiguous evidence; a multi-plan session keeps only
            # the session id rather than attributing every lesson to its last run.
            _run_id = _records[0].run_id if len(_records) == 1 else None
            extract_memories(
                self.store,
                _memory_llm,
                _conversation,
                session_id=session_id,
                run_id=_run_id,
            )
            # A session that produced an analysis over several steps likely
            # taught a reusable procedure: propose a skill draft (a durable
            # suggestion, never a file written without a decision).
            if facts.analysis_performed and result.steps >= 5:
                suggest_skill(
                    self.store,
                    _memory_llm,
                    _conversation,
                    session_id=session_id,
                )
        except Exception:
            logger.debug("memory extraction skipped for %s", session_id, exc_info=True)
        self.store.set_fact(
            session_id,
            "results_digest",
            {
                "final": result.final,
                "steps": result.steps,
                "analysis": facts.analysis_performed,
            },
        )
        # A conversation is not an analysis: no crate, no report, no
        # reproducibility verdict. The answer and the tool chain are the
        # deliverable; the report belongs to a pipeline run.
        if not facts.analysis_performed:
            # §8.4: the stop states what this session attached, so nothing it
            # found disappears without a trace -- and it must land BEFORE the
            # terminal frame: the SPA stops reading the stream on done, so a
            # summary published after it is never rendered live.
            self._record_attachment_summary(session_id)
            # An answer-only Explore session still owes the reader its research
            # report: it read papers and recorded claims, so the corpus IS the
            # report even though no pipeline ran (spec §10).
            self._store_research_report(session_id)
            self.events.publish(
                session_id,
                "done",
                {"status": "done", "analysis": False, "final": result.final},
            )
            self._stop_session(session_id, "done")
            if not self._continues_after_done(session_id):
                self._cleanup_session(session_id)
            return
        # S4: the report must exist before the terminal event — a done analysis
        # whose report 404s is not a finished session (§3.2, §14). A missing
        # piece of evidence (plan body, input manifest, trace) fails the
        # session: an un-auditable analysis is not done.
        provenance = self._finalize_agent(session_id, result, facts, registry_index)
        if not self._provenance_artifacts(provenance):
            self.events.publish(
                session_id,
                "error",
                {
                    "code": "provenance_failed",
                    "error": "provenance finalization failed; report unavailable",
                },
            )
            self._stop_session(session_id, "failed")
            self._cleanup_session(session_id)
            return
        # A failed analysis is a failed session, exactly like the graph path:
        # the graph fails a run whose exit code is not 0 before its done gate.
        plan_failure = self._agent_plan_failure(plan_service, attempted=attempted, root=root["ref"])
        if plan_failure is not None:
            self.events.publish(
                session_id,
                "error",
                {"code": "plan_failed", "error": plan_failure},
            )
            self._stop_session(session_id, "failed")
            self._cleanup_session(session_id)
            return
        # Done is a claim about the ledger, not about the answer: every analysis
        # RunRecord of the session must be terminal and verified (spec 4.6).
        unverified = self._done_gate(session_id)
        if unverified is None:
            unverified = facts.done_blocker() or self._unknown_exit_blocker(session_id)
        if unverified is not None:
            self.events.publish(
                session_id,
                "error",
                {"code": "unverified_run", "error": unverified},
            )
            self._stop_session(session_id, "failed")
            self._cleanup_session(session_id)
            return
        self._publish_accept_warnings(session_id)
        # §8.4: the stop states what this session attached to the corpus, and
        # it is published before the terminal frame -- a live SSE client stops
        # reading on done and would never render a summary sent after it.
        self._record_attachment_summary(session_id)
        self.events.publish(
            session_id, "done", {"status": "done", "analysis": True, "final": result.final}
        )
        self._stop_session(session_id, "done")
        if not self._continues_after_done(session_id):
            self._cleanup_session(session_id)

    def _persist_agent_state(
        self,
        session_id: str,
        state: LoopState,
        *,
        paused: bool,
        transcript_seq: int,
        plan: tuple[str, int] | None,
        disk: DiskBudget | None = None,
    ) -> None:
        """Record the counters a restart continues from (spec section 4).

        Only counters, the absolute deadline, the transcript cursor and the plan
        reference: observations are not durable, because the transcript is the
        provider history and replaying one would answer a turn twice. The plan
        reference is the ROOT revision of the last executed lineage, not the
        active plan: a repair revision is a different plan_id and a second plan
        sits at a later session revision, so neither identifies the root. The
        disk counter's download half is durable for the same reason as the
        other counters: a resumed drive must not get a fresh allowance.
        """
        payload: dict[str, Any] = {
            "paused": paused,
            "state": dataclasses.asdict(state),
            "transcript_seq": transcript_seq,
        }
        if plan is not None:
            payload["plan"] = {"plan_id": plan[0], "revision": plan[1]}
        if disk is not None:
            payload["disk"] = {"download_bytes": disk.download_bytes}
        self.store.set_fact(session_id, "agent_state", payload)

    @staticmethod
    def _agent_plan_failure(
        plan_service: PlanService,
        *,
        attempted: bool = False,
        root: tuple[str, int] | None = None,
    ) -> str | None:
        """Why the agent's last plan is not a success, or None when none ran.

        The model's final answer is not the session outcome. The graph fails a
        session whose run exit code is not 0 before its done gate; the agent
        path must agree, and the evidence is the merged ROOT projection of the
        plan lineage. The ACTIVE plan may be a repair revision that contains
        only the repaired steps, so it cannot answer whether the analysis
        succeeded; and a later attempt that fails before it reaches a
        write-ahead record leaves the earlier projection in place, so an
        earlier failure is never erased by a refusal. A resumed drive has no
        in-memory projection at all, so the same projection is rebuilt from the
        ledger (PlanService.session_outcome) for the ROOT revision the previous
        drive persisted -- the root is neither revision 1 of the active plan nor
        the active plan itself, and only the persisted pointer names it.
        An interrupted lineage is left to the done gate, which reports the open
        run as unverified_run; a session with no executed plan is not an
        analysis at all (the answer-only path) -- unless a plan was stored and
        the transcript shows a run_plan call, which means the analysis was
        attempted and its outcome is unknown, never "no analysis".
        """
        run = plan_service.session_outcome(root=root)
        if run is None:
            if attempted:
                # A resumed drive has no in-memory projection, and the transcript
                # shows a run_plan call: this is not an answer-only session, so an
                # empty ledger means the analysis outcome is unknown. Claiming
                # done would report an analysis that never ran.
                return (
                    "the transcript shows an analysis attempt but the ledger has no"
                    " run record for this session"
                )
            return None  # no plan ever executed: the done gate decides
        if run.status in (PlanStatus.SUCCEEDED, PlanStatus.SUCCEEDED_WITH_WARNINGS):
            return None
        if run.status is PlanStatus.INTERRUPTED:
            return None  # the done gate reports the open run (unverified_run)
        return f"the last plan {run.plan_id} rev {run.revision} is {run.status.value}"

    def _profile_summary(self, session_id: str) -> str | None:
        """Compact profile card for the agent prompt (already stored as a fact)."""
        stored = self.store.get_fact(session_id, "profile_report")
        if not stored:
            return None
        report = dict(stored.get("report") or {})
        lines = [
            f"вид: {report.get('kind')}, раскладка: {report.get('layout')}, "
            f"образцов: {report.get('n_samples')}, длина чтения: {report.get('read_length')}, "
            f"Q30: {report.get('q30_fraction')}, GC: {report.get('gc_fraction')}",
        ]
        for risk in report.get("risks") or []:
            lines.append(f"риск [{risk.get('level')}] {risk.get('code')}: {risk.get('message')}")
        for line in report.get("summary") or []:
            lines.append(str(line))
        return "\n".join(lines)

    def _corpus_disk_bytes(self, session_id: str) -> int | None:
        """Bytes the session's corpus holds, or None when the store failed.

        Best-effort accounting: a failure keeps the last known total and never
        costs the drive.
        """
        try:
            entities = SqliteCorpusStore(self.store).by_session(session_id)
        except Exception:  # the counter is accounting, not a gate
            logger.exception("session %s: corpus disk accounting failed", session_id)
            return None
        return sum(payload_size(entity.payload) for entity in entities)

    def _record_attachment_summary(self, session_id: str) -> None:
        """Close a stop with what the session attached to the corpus (spec §8.4).

        The summary is written to every home the contract names: the durable
        ``corpus_summary`` event (the session journal the UI transcript is
        folded from), an audit line, the provider transcript of the session and
        the topic it belongs to. What cannot be read becomes the explicit
        "не удалось зафиксировать" line the contract asks for, never a silent
        gap; recording never fails the stop.

        Called from :meth:`_stop_session`, so every path a drive stops on --
        done, failed, cancelled, refused or parked for a human -- records it.
        """
        transcript = TranscriptStore(self.store)
        entries = transcript.load(session_id)
        try:
            entities = SqliteCorpusStore(self.store).by_session(session_id)
        except Exception as exc:  # the summary is evidence, not a gate
            text = f"не удалось зафиксировать: сводка вложений недоступна ({exc})"
            self._write_attachment_summary(session_id, text, [], transcript, entries)
            logger.warning("session %s: %s", session_id, text, exc_info=True)
            return
        if not entities and not entries:
            # A session that never reached its loop (a refused admission, a
            # missing runtime, the deterministic driver) said nothing and
            # attached nothing: there is no summary to lose, and a "вложений
            # нет" line in a journal that has nothing else would be noise.
            return
        counts: dict[str, int] = {}
        for entity in entities:
            counts[entity.kind] = counts.get(entity.kind, 0) + 1
        if counts:
            detail = ", ".join(f"{kind}: {count}" for kind, count in sorted(counts.items()))
            text = f"Итог сессии: зафиксировано вложений — {len(entities)} ({detail})."
        else:
            text = "Итог сессии: вложений в корпус нет."
        topic_id = (self.store.get_fact(session_id, "topic_id") or {}).get("topic_id")
        self._write_attachment_summary(
            session_id,
            text,
            [{"id": entity.id, "kind": entity.kind} for entity in entities],
            transcript,
            entries,
            topic_id=str(topic_id) if topic_id else None,
        )

    def _write_attachment_summary(
        self,
        session_id: str,
        text: str,
        entities: list[dict[str, str]],
        transcript: TranscriptStore,
        entries: list[TranscriptEntry],
        *,
        topic_id: str | None = None,
    ) -> None:
        """Record one summary: journal, audit, transcript row and topic (§8.4).

        The journal, the audit line and the topic are written once per distinct
        summary: a manual session stops at every step boundary, and repeating
        the same line would fill the history with noise instead of evidence.
        The transcript row is checked against the transcript itself, so a rewind
        that cut the row away gets it back at the next stop.
        """
        try:
            stored = self.store.get_fact(session_id, "corpus_summary") or {}
            if stored.get("text") != text:
                self.events.publish(
                    session_id,
                    "corpus_summary",
                    {"text": text, "topic_id": topic_id, "entities": entities},
                )
                self.store.add_audit("agent", "corpus.summary", session_id, text)
                self.store.set_fact(session_id, "corpus_summary", {"text": text})
                if topic_id:
                    set_topic_summary(self.store, topic_id, text)
            self._append_summary_row(session_id, text, transcript, entries)
        except Exception:  # evidence of the close, never a reason to fail it
            logger.exception("session %s: the attachment summary was not recorded", session_id)

    def _append_summary_row(
        self,
        session_id: str,
        text: str,
        transcript: TranscriptStore,
        entries: list[TranscriptEntry],
    ) -> None:
        """Put the summary in the provider transcript the session already has.

        A session without a transcript (the deterministic driver) has nothing
        to append to. A transcript that still declares unanswered tool calls is
        left alone as well: a provider requires the answers right after the
        call, so a note between them would make the history invalid. The
        journal and the topic keep the summary either way, and the next stop
        appends it once the history is whole again.
        """
        if not entries or pending_calls(entries):
            return
        row = f"{CORPUS_SUMMARY_PREFIX}{text}"
        if any(entry.content == row for entry in entries):
            return
        transcript.append(session_id, TranscriptEntry(role=USER, content=row))

    def _remembered_context(self, session_id: str, task: str) -> str:
        """Memories and the topic's accumulated corpus for the prompt (spec §8.3).

        Best-effort: a store failure costs the hint, never the drive.
        """
        try:
            topic = (self.store.get_fact(session_id, "topic_id") or {}).get("topic_id")
            return collect_prompt_memories(self.store, task, topic_id=str(topic) if topic else None)
        except Exception:  # memories are best-effort: a store failure never kills the drive
            return ""

    def skills_service(self) -> SkillsService:
        """Skills of this deployment: bundled repository skills + user skills."""
        try:
            pipelines = {spec.name for spec in RegistryIndex(self.config.registry_path).all_specs()}
        except (FileNotFoundError, ValueError):
            pipelines = set()
        return SkillsService(
            bundled_root=self.config.skills_path,
            user_root=self.config.user_skills_path,
            state_path=self.config.skills_state_path,
            pipelines=pipelines,
        )

    def _data_roots_summary(self) -> str:
        """Mounted data roots and their top level, so the agent can look around.

        Names only (no file contents): the agent decides what to read with the
        file tools, and a long listing must not flood the prompt.
        """
        roots = [Path(item).resolve() for item in self.config.data_roots]
        roots = [root for root in roots if root.is_dir()]
        if not roots:
            return (
                "Настроенные корни данных не заданы (LOOM_DATA_ROOTS). "
                "Спроси пользователя путь, если он нужен для задачи."
            )
        lines = ["Доступные корни данных (read-only, можно смотреть через list_dir/read_file):"]
        for root in roots[:10]:
            try:
                entries = sorted(
                    (item.name + "/" if item.is_dir() else item.name)
                    for item in list(root.iterdir())[:25]
                )
            except OSError:
                entries = []
            listing = ", ".join(entries) if entries else "пусто"
            lines.append(f"- {root}: {listing}")
        return "\n".join(lines)

    def _pipeline_guide(self, session: Mapping[str, Any] | None = None) -> str:
        """Every registry manifest with its state, inputs and params.

        The state is this host's view: executable means a container-free
        repo-local Nextflow script exists (run_plan can launch it), draft means
        the manifest is not approved, unavailable means the pipeline needs
        containers/network or its script is missing. Every manifest is listed
        with the state spelled out: dropping the non-runnable ones silently made
        the agent guess a name it never saw.
        """
        try:
            index = RegistryIndex(self.config.registry_path)
        except (FileNotFoundError, ValueError):
            return ""
        registry_root = Path(self.config.registry_path).parent
        # The identities a reference-required step may name: without them the
        # model's first selector is a guess that costs a turn.
        try:
            reference_entries = load_reference_entries(self._references_path_for(session or {}))
            known = ", ".join(
                sorted(f"{entry.organism}/{entry.assembly}" for entry in reference_entries)
            )
        except (OSError, ValueError) as exc:
            # A malformed registry must not abort a reference-free conversation
            # at prompt-build time: the model sees the problem in the guide, and
            # only an actual reference step fails with invalid_plan.
            known = f"registry unreadable ({exc})"
        lines: list[str] = []
        for spec in sorted(index.all_specs(), key=lambda item: item.name):
            state, reason = self._pipeline_state(spec, registry_root)
            label = f"- {spec.name} [{spec.analysis_type.value}]"
            if state == "executable":
                inputs = f", inputs: {spec.input_types[0]}" if spec.input_types else ""
                params = (
                    ", ".join(f"{param.name}={param.default}" for param in spec.parameters) or "нет"
                )
                reference = (
                    f"; reference required (known: {known or 'registry is empty'})"
                    if spec.reference_required
                    else ""
                )
                lines.append(f"{label}{inputs}; params: {params}{reference}; state: executable")
            else:
                lines.append(f"{label}; state: {state} ({reason})")
        return "\n".join(lines)

    def _container_runtime(self) -> ContainerRuntime:
        """This host's pipeline capability, probed once per service.

        A prompt is built on every turn, and the probe opens a socket: caching
        it keeps a prompt build from costing a network round trip. A host that
        gains docker or a network mid-session is picked up by the next server
        start, which is the same boundary every other capability uses.
        """
        runtime = self._runtime_capability
        if runtime is None:
            runtime = detect()
            self._runtime_capability = runtime
        return runtime

    def _pipeline_state(self, spec: PipelineSpec, registry_root: Path) -> tuple[str, str]:
        """The agent-facing state of one manifest and the reason it is not runnable.

        A draft is refused at launch. Everything else is a host fact, not a
        hardcoded ban: nf-core runs when Nextflow, a container engine and a
        reachable registry are all present, a local script with a pinned image
        runs when an engine is present, and a missing script cannot start at
        all. The reason names the missing piece, so the agent can act on it
        instead of guessing.
        """
        if spec.status != "approved":
            return "draft", "not approved"
        return pipeline_state(spec, registry_root, self._container_runtime())

    def _resolve_effect_approval(
        self,
        session_id: str,
        entries: list[TranscriptEntry],
        transcript: TranscriptStore,
        registry: ToolRegistry,
        pipeline_tools: PipelineTools,
        workspace: Path,
    ) -> list[TranscriptEntry]:
        """Execute or refuse the call an operator decided on after a pause.

        The call is still unanswered in the durable transcript: the loop stopped
        before the dispatcher. The decision fact is the operator's instruction;
        resolving it appends exactly one tool answer, so a resumed drive
        continues with a provider-valid history.
        """
        payload = self.store.get_fact(session_id, "effect_approval") or {}
        if not payload or payload.get("resolved"):
            return entries
        call_id = str(payload.get("call_id") or "")
        tool = str(payload.get("tool") or "")
        arguments = payload.get("arguments")
        if not isinstance(arguments, dict):
            arguments = {}
        pending = {call.call_id: call for call in pending_calls(entries)}
        if call_id not in pending:
            # Already answered (or the transcript was reconciled): mark the
            # decision consumed and never run the tool twice.
            self.store.set_fact(session_id, "effect_approval", {**payload, "resolved": True})
            return entries
        if payload.get("decision") != "approve":
            text = f"{tool}: denied by operator: {payload.get('comment') or 'no reason given'}"
            outcome = "error"
        else:
            try:
                spec = registry.get(tool)
                pipeline_tools.begin_call(call_id)
                result = ToolDispatcher().run(spec, arguments)

                def spill(tool_name: str, body: str) -> str:
                    directory = spill_dir(workspace)
                    directory.mkdir(parents=True, exist_ok=True)
                    path = directory / output_reference(tool_name, body)
                    temporary = path.with_suffix(path.suffix + ".tmp")
                    temporary.write_text(body, encoding="utf-8")
                    temporary.replace(path)
                    return path.relative_to(workspace).as_posix()

                result = apply_output_budget(
                    result,
                    tool,
                    spill=spill,
                    default_chars=self._tool_result_chars(),
                )
                text = f"{tool}: {result.observation}"
                outcome = "ok" if result.ok else "error"
            except Exception as exc:  # an approved call that cannot run is a result
                text = f"{tool}: approved, but execution failed: {exc}"
                outcome = "error"
        entry = TranscriptEntry(role=TOOL, content=text, tool_call_id=call_id)
        transcript.append(session_id, entry)
        entries.append(entry)
        self.store.record_decision(
            session_id,
            kind="tool_call",
            tool=tool,
            action=tool,
            rationale="operator decision on the effect approval",
            outcome=outcome,
        )
        self.events.publish(
            session_id,
            "agent_step",
            {
                "node": tool,
                "tool": tool,
                "action": tool,
                "outcome": outcome,
                "rationale": "operator decision on the effect approval",
                "observation": text[:4_000],
            },
        )
        self.store.set_fact(session_id, "effect_approval", {**payload, "resolved": True})
        return entries

    def _resolve_agent_question(
        self,
        session_id: str,
        entries: list[TranscriptEntry],
        transcript: TranscriptStore,
    ) -> list[TranscriptEntry]:
        """Append the operator's answer to the open ask_user call, exactly once.

        The assistant turn that declared the call is already durable; only its
        tool answer is missing. A declined question is answered too, so the
        model continues with explicit assumptions instead of stalling.
        """
        payload = self.store.get_fact(session_id, "agent_answer") or {}
        if not payload or payload.get("resolved"):
            return entries
        call_id = str(payload.get("call_id") or "")
        pending = {call.call_id: call for call in pending_calls(entries)}
        if not call_id or call_id not in pending:
            self.store.set_fact(session_id, "agent_answer", {**payload, "resolved": True})
            return entries
        questions = payload.get("questions")
        questions = questions if isinstance(questions, list) else []
        if payload.get("declined"):
            comment = str(payload.get("comment") or "без комментария")
            text = (
                f"ask_user: оператор не ответил ({comment}). "
                "Продолжай с явно названными разумными допущениями."
            )
        else:
            answers = payload.get("answers")
            answers = answers if isinstance(answers, dict) else {}
            lines: list[str] = []
            for index, item in enumerate(questions):
                if not isinstance(item, Mapping):
                    continue
                qid = str(item.get("qid") or f"q{index}")
                value = answers.get(qid)
                if isinstance(value, list):
                    value = ", ".join(str(part) for part in value)
                answer = str(value).strip() if value is not None else ""
                lines.append(f"Q: {item.get('question')}\nA: {answer or 'не отвечено'}")
            text = "ask_user answers:\n" + ("\n".join(lines) if lines else "нет вопросов")
        entry = TranscriptEntry(role=TOOL, content=text, tool_call_id=call_id)
        transcript.append(session_id, entry)
        entries.append(entry)
        self.store.record_decision(
            session_id,
            kind="tool_call",
            tool="ask_user",
            action="ask_user",
            rationale="operator answer to the agent question",
            outcome="ok",
        )
        self.events.publish(
            session_id,
            "agent_step",
            {
                "node": "ask_user",
                "tool": "ask_user",
                "action": "ask_user",
                "outcome": "ok",
                "rationale": "operator answer to the agent question",
                "observation": text[:4_000],
            },
        )
        self.store.set_fact(session_id, "agent_answer", {**payload, "resolved": True})
        return entries

    def _summarizer(
        self, on_usage: Callable[[Any], None], *, default_model: Any | None = None
    ) -> Callable[[str], str]:
        """The compaction summary call, shared by the parent and its children.

        A delegated research child compacts its own transcript with this
        session's settings; without this seam it had no summarizer and fell back
        to the deterministic summary, which loses the facts a model-written one
        keeps (audit B5). The compact model is built on the first compaction,
        so a drive that never compacts costs no second client.
        """
        from loom.llm.factory import get_llm

        models: list[Any] = [default_model] if default_model is not None else []

        def summarize(text: str) -> str:
            """Aux summary call: accounted like every other model call."""
            if not models:
                models.append(
                    get_llm(model=self.config.agent_compact_model, config=self.config)
                    if self.config.agent_compact_model
                    else get_llm(config=self.config)
                )
            response = models[0].invoke(
                [
                    SystemMessage(content=_COMPACTION_PROMPT),
                    HumanMessage(content=text),
                ]
            )
            on_usage(getattr(response, "usage_metadata", None))
            content = getattr(response, "content", "")
            return content if isinstance(content, str) else str(content)

        return summarize

    def _build_decider(
        self,
        session_id: str,
        task: str,
        registry: ToolRegistry,
        *,
        transcript: list[TranscriptEntry] | None = None,
        sink: MessageSink | None = None,
        system: str | Callable[[], str] | None = None,
        stream: bool = True,
    ) -> Any:
        """Bind the configured chat model to the tool schemas of this session.

        transcript/sink/system/stream are the delegation seam: a subagent
        needs its own history, its own prompt and no deltas in the parent UI,
        while the parent keeps the durable transcript and the live stream. The
        decider itself is returned, not its bound decide: the loop also hands
        it the plots a tool drew, and report_images looks for remember_images
        on that object.
        """
        from loom.agent.model import ChatModelDecider
        from loom.llm.factory import get_llm

        model = get_llm(config=self.config)
        price_per_1k = self.config.agent_price_per_1k_tokens
        provider = detect_provider(self.config.llm, self.config.source)

        def cost_of(usage: Any) -> float:
            if not usage:
                return 0.0
            tokens = int(usage.get("input_tokens") or 0) + int(usage.get("output_tokens") or 0)
            return tokens / 1000.0 * price_per_1k

        def on_usage(usage: Any) -> None:
            """WP6 (§11): every agent model call lands in the costs table.

            The loop used to price its calls into a USD budget and drop the
            tokens, so an agent session reported 0 tokens while the legacy graph
            reported every call. Accounting is best-effort, like the graph's.
            """
            try:
                self.store.add_cost(
                    session_id,
                    provider,
                    int((usage or {}).get("input_tokens") or 0),
                    int((usage or {}).get("output_tokens") or 0),
                    0.0,
                )
            except Exception:
                logger.exception("session %s: agent cost accounting failed", session_id)

        # One compaction seam for the parent and the delegated children: the
        # parent reuses the model it already built, a child gets the same
        # summary call instead of the deterministic fallback (audit B5).
        summarize = self._summarizer(on_usage, default_model=model)

        # The parent drives from its durable transcript; a delegated run brings
        # its own history and never writes into the session transcript.
        history: Sequence[TranscriptEntry] = transcript if transcript is not None else ()
        message_sink = sink
        if transcript is None:
            history, message_sink = self._transcripts.get(session_id, ((), None))
        return ChatModelDecider(
            model,
            task=task,
            tools=registry.specs(),
            # A callable, not the prompt of this moment: the research state
            # moves between turns, so the adapter re-reads it before every
            # provider call and rebuilds only the derived view.
            system=system or (lambda: self._session_system_prompt(session_id)),
            cost_of=cost_of,
            on_usage=on_usage,
            transcript=history,
            on_message=message_sink,
            # Streaming answer chunks to the UI (spec §1.1); the transcript
            # settles one final message, deltas stay ephemeral in the client.
            on_delta=(lambda d: self._publish_delta(session_id, d)) if stream else None,
            compact_tokens=self.config.agent_compact_tokens,
            compact_tail_tokens=self.config.agent_compact_tail_tokens,
            prune_tool_chars=self.config.agent_prune_tool_chars,
            summarizer=summarize,
            # The fallback chain (spec §2.3) and the provider window the
            # compaction trigger is derived from are deployment settings: the
            # decider must receive them instead of keeping its own defaults.
            fallback_models=tuple(
                item.strip() for item in self.config.agent_model_fallback.split(",") if item.strip()
            ),
            model_factory=lambda name: get_llm(model=name, config=self.config),
            config=self.config,
        )

    def _session_system_prompt(self, session_id: str) -> str:
        """The protocol of this session: research (Explore) or delivery (Auto).

        The preset is read from the session fact, not from the deployment
        default, so the operator's mid-session toggle applies to the next
        drive. A subagent passes its own prompt and never reaches this.
        """
        session = self.store.get_session(session_id) or {}
        name = hitl_profile_name(self.store, session_id, session)
        base = _EXPLORE_SYSTEM_PROMPT if name == "free" else _AGENT_SYSTEM_PROMPT
        # The research memory lives outside the chat: compaction may summarise
        # the middle of a long transcript, but the hypotheses, their evidence
        # and the canonical datasets are rebuilt from durable state every turn.
        return base + self._research_state_block(session_id)

    def _critic_gate(self, session_id: str) -> str | None:
        """Refuse to close an investigation that never faced an independent critic.

        The author of an analysis is the worst person to audit it, and the
        failure mode of an LLM researcher is confirmation bias, not laziness.
        Explore therefore requires one delegate(mode="critic") pass once a
        hypothesis is closed; the verdict is a durable fact, so a restart keeps
        the review and a delivery preset (which never writes hypotheses) is not
        asked for one. A later closure invalidates that fact (update_hypothesis
        stores a stale verdict), so a review cannot vouch for a hypothesis
        closed after it.
        """
        try:
            session = self.store.get_session(session_id) or {}
            if hitl_profile_name(self.store, session_id, session) != "free":
                return None
            closed = [
                entity
                for entity in SqliteCorpusStore(self.store).by_session(session_id)
                if entity.kind == "hypothesis"
                and str((entity.payload or {}).get("status") or "") in {"supported", "refuted"}
            ]
            if not closed:
                return None
            # A closure invalidates the previous verdict (update_hypothesis
            # stores a stale one), so only a fact that still says reviewed
            # unlocks completion: a new closure needs a fresh review.
            review = self.store.get_fact(session_id, "critic_review")
            if review:
                # A rejected analysis is not a missing review: the agent must
                # fix what the critic found, not simply ask again.
                if str(review.get("verdict") or "") == "fail":
                    return (
                        "the independent review rejected this analysis (VERDICT: FAIL); "
                        "fix the statistical flaws it named, then re-run "
                        'delegate(mode="critic", task=...) over the corrected evidence'
                    )
                if review.get("reviewed") is not False:
                    return None
            return (
                "the investigation has closed hypotheses but never faced an independent "
                'review; run delegate(mode="critic", task=...) over the hypothesis, its '
                "notebook and its statistics first, then complete the goal"
            )
        except Exception:
            # A gate that cannot read the corpus must not trap the session.
            logger.debug("session %s: critic gate unavailable", session_id, exc_info=True)
            return None

    def _continues_after_done(self, session_id: str) -> bool:
        """Whether another turn of this session starts at the terminal point.

        A parked background wake or an active goal round continues the session
        right after this drive; the kernels it loaded must survive that
        boundary, so the terminal cleanup is deferred to the last turn.
        """
        stored = self.store.get_fact(session_id, "job_wake") or {}
        if [item for item in stored.get("pending") or [] if str(item).strip()]:
            return True
        goal = self.store.get_fact(session_id, "goal_state") or {}
        return goal.get("phase") == "active" and int(goal.get("rounds") or 0) < int(
            goal.get("max_rounds") or 0
        )

    def _store_research_report(self, session_id: str) -> str | None:
        """Store the Explore research report of an answer-only session (spec 10).

        A session that only read papers and recorded claims is still a research
        session: the report is rendered from the typed corpus, never from the
        answer, and stored as the session's "report" artifact so the report
        view has something to show after done. A session without corpus
        entities gets no report (an empty one would look like a finished
        literature review).
        """
        try:
            corpus = SqliteCorpusStore(self.store).by_session(session_id)
            if not corpus:
                return None
            session = self.store.get_session(session_id) or {}
            artifacts = [
                {
                    "path": entity.payload.get("artifact_path"),
                    "sha256": entity.payload.get("sha256"),
                }
                for entity in corpus
                if entity.kind == "algorithm"
            ]
            text = render_research_report(
                session_id=session_id,
                question=str(session.get("task_text") or ""),
                corpus=corpus,
                artifacts=artifacts,
                journal_steps=self.store.decisions(session_id),
            )
            key = LocalStore(self.config.artifact_root).put_bytes(
                session_id, "report.md", text.encode("utf-8")
            )
            self.store.add_artifact(session_id, "report", key)
            return key
        except Exception:
            # A report is a convenience of the stop, never its precondition: an
            # unreadable corpus must not turn a finished turn into a crash. The
            # journal already says the corpus was unreadable.
            logger.exception("session %s: the research report was not stored", session_id)
            return None

    def _research_state_block(self, session_id: str) -> str:
        """The durable research state injected into this turn's prompt.

        Rebuilt from the corpus, the goal and the workspace, never from the
        transcript. The fingerprint keeps the block byte-identical while
        nothing scientific changed, so a provider prefix cache survives the
        turn; it moves when a hypothesis changes status, a dataset appears or
        the goal advances.
        """
        try:
            workspace = Path(self.config.artifact_root) / session_id / "workspace"
            fingerprint = research_state_fingerprint(self.store, session_id, workspace=workspace)
            stored = self.store.get_fact(session_id, "research_state") or {}
            if stored.get("fingerprint") == fingerprint and stored.get("text") is not None:
                return str(stored["text"])
            block = render_research_state(self.store, session_id, workspace=workspace)
            text = f"\n\n{block}" if block else ""
            self.store.set_fact(
                session_id, "research_state", {"text": text, "fingerprint": fingerprint}
            )
            return text
        except Exception:
            # The prompt is not the place to fail a drive: a broken corpus
            # costs the block, never the turn.
            logger.debug("session %s: research state unavailable", session_id, exc_info=True)
            return ""

    def _publish_delta(self, session_id: str, text_delta: str) -> None:
        """One streaming answer chunk, coalesced into a live-only frame (spec §1.1).

        The sink returns None: the client renders the text, the buffer emits one
        ephemeral frame per window (or size), and _flush_deltas drains the tail
        when the answer is written (and once more when the drive stops). A delta
        never reaches the store: the settled assistant message is the durable
        record, so the journal and the export carry no chunk rows and a reload
        replays messages, not tokens.
        """

        def emit(text: str) -> None:
            self.events.publish_ephemeral(session_id, "answer_delta", {"text_delta": text})

        with self._delta_lock:
            buffer = self._delta_buffers.get(session_id)
            if buffer is None:
                buffer = _DeltaBuffer(emit)
                self._delta_buffers[session_id] = buffer
        # push runs on the drive thread that owns this session (one drive per
        # session is enforced by the execution lease); the lock only guards the
        # dict, so a flush never holds it during a store write.
        buffer.push(text_delta)

    def _flush_deltas(self, session_id: str) -> None:
        """Publish the tail of a coalesced answer.

        Called as the answer is persisted (so the tail precedes the settled
        step the SPA replaces the draft with) and again when the drive stops
        (pause, cancellation, error) so a stream that died loses no text.
        """
        with self._delta_lock:
            buffer = self._delta_buffers.pop(session_id, None)
        if buffer is not None:
            buffer.flush()

    def _provenance_artifacts(self, result: Any) -> bool:
        """Whether a finalizer returned both artifact keys (done needs both)."""
        return (
            isinstance(result, ProvenanceResult)
            and bool(result.crate_key)
            and bool(result.report_key)
        )

    def _finalize_agent(
        self,
        session_id: str,
        result: AgentRun,
        facts: AgentFacts,
        registry: RegistryIndex,
    ) -> ProvenanceResult | None:
        """Write the loop session's provenance: report, crate and QC verdict (§3.2, §12, §14).

        Same policy as the graph finalizer: the worker thread logs the failure
        and the caller decides the terminal status — a session without its
        audit trail is not reported as done. A QC run's metrics produce the
        same verdict row and event as the graph path.
        """
        try:
            return finalize_agent_run(
                self.store,
                self.config,
                session_id,
                facts=facts,
                interpretation=str(result.final or ""),
                steps=result.steps,
                events=self.events,
                registry=registry,
            )
        except Exception:
            logger.exception("session %s: agent provenance finalization failed", session_id)
            return None
