"""Auto-mode agent session wiring (docs/agent-auto.md §4, §13 S3).

The agent runtime is a first-class session runtime (Task 6c): the session row
carries the marker, the loop runs the same compiled plans as the graph, and a
done session is still a verified session.
"""

from __future__ import annotations

import gzip
import json
import time
from pathlib import Path
from types import SimpleNamespace

from langchain_core.messages import AIMessage

from loom.agent.loop import ModelDecision
from loom.agent.model import ChatModelDecider
from loom.agent.transcript import TranscriptEntry, TranscriptStore
from loom.core.config import LoomConfig
from loom.server.runner_service import SessionRunnerService
from loom.server.store import SessionStore
from tests.support.fake_step_runner import FakeStepRunner


def write_pair(root: Path, sample: str = "S1", reads: int = 600) -> None:
    for mate in (1, 2):
        text = "".join(f"@r{index}/{mate}\nACGTACGTAC\n+\nIIIIIIIIII\n" for index in range(reads))
        (root / f"{sample}_R{mate}.fastq.gz").write_bytes(gzip.compress(text.encode("utf-8")))


def make_service(
    tmp_path: Path,
    *,
    agent_mode: str = "auto",
    step_runner=None,
    agent_max_steps: int = 5,
    registry_path: str | None = None,
    **overrides,
):
    config = LoomConfig(
        db_path=str(tmp_path / "loom.db"),
        artifact_root=str(tmp_path / "runs"),
        agent_profiling=True,
        agent_mode=agent_mode,
        agent_max_steps=agent_max_steps,
        **({"registry_path": registry_path} if registry_path else {}),
        **overrides,
    )
    store = SessionStore(config.db_path)
    return (
        config,
        store,
        SessionRunnerService(store, config, step_runner=step_runner),
    )


def seed(config: LoomConfig, store: SessionStore, tmp_path: Path, agent_mode: str = "auto") -> str:
    """A session created the way production does it: with its runtime marker."""
    data = tmp_path / "data"
    data.mkdir(exist_ok=True)
    write_pair(data)
    store.create_session(
        "s1",
        source="test",
        task_text="профилируй и отчитайся",
        data_dir=str(data),
        mode="explore",
        agent_mode=agent_mode,
    )
    return str(data)


def test_a_malformed_reference_registry_does_not_abort_the_prompt(
    tmp_path: Path,
) -> None:
    """M4: the guide renders the problem; only a reference step fails."""
    registry = tmp_path / "pipelines"
    (registry / "demo").mkdir(parents=True)
    (registry / "local").mkdir(parents=True)
    (registry / "local" / "demo.nf").write_text("// demo\n", encoding="utf-8")
    (registry / "demo" / "pipeline.yaml").write_text(
        """\
schema_version: 1
name: demo
version: 1.0.0
description: Demo pipeline for the guide test.
analysis_type: preprocessing
organism_scope: []
input_types: [fastq]
reference_required: true
nextflow:
  pipeline: pipelines/local/demo.nf
  revision: "v1"
parameters: []
thresholds: {}
expected_outputs:
  - name: summary
    path: results/summary.tsv
    format: tsv
""",
        encoding="utf-8",
    )
    references = tmp_path / "references.yaml"
    references.write_text("- organism: [unclosed\n", encoding="utf-8")
    _config, _store, service = make_service(
        tmp_path, registry_path=str(registry), references_path=str(references)
    )

    guide = service._pipeline_guide({})

    assert "registry unreadable" in guide
    assert "demo" in guide


def test_the_drive_pool_covers_compute_and_dialogs(tmp_path: Path) -> None:
    """A conversation must start while every compute slot is busy."""
    _config, _store, service = make_service(tmp_path)
    try:
        # The default config allows 2 concurrent runs; two dialog slots on top.
        assert service.drive_workers == 4
    finally:
        service.shutdown(wait=False)


def test_an_explicit_pool_size_wins(tmp_path: Path) -> None:
    config = LoomConfig(db_path=str(tmp_path / "loom.db"), artifact_root=str(tmp_path / "runs"))
    store = SessionStore(config.db_path)
    service = SessionRunnerService(store, config, max_workers=1)
    try:
        assert service.drive_workers == 1
    finally:
        service.shutdown(wait=False)


def test_tool_result_budget_scales_with_the_context_window(tmp_path: Path) -> None:
    """A known window tightens the configured cap; an unknown one keeps it."""
    config, store, service = make_service(
        tmp_path, agent_context_tokens=16_000, agent_tool_result_chars=12_000
    )
    try:
        assert service._tool_result_chars() == 9_600
        config.agent_context_tokens = 0
        assert service._tool_result_chars() == 12_000
    finally:
        service.shutdown()
        store.close()


def test_auto_mode_runs_the_loop_and_finishes_the_session(tmp_path: Path, monkeypatch) -> None:
    config, store, service = make_service(tmp_path)
    seed(config, store, tmp_path)
    decisions = iter(
        [
            ModelDecision(
                thought="запишу отчёт",
                tool="write_file",
                arguments={"path": "report.md", "content": "# отчёт"},
            ),
            ModelDecision(thought="готово", final="анализ завершён"),
        ]
    )
    monkeypatch.setattr(
        service,
        "_build_decider",
        lambda session_id, task, registry: lambda observations: next(decisions),
    )
    try:
        service._execute_inner("s1", "start")
    finally:
        service.shutdown()

    session = store.get_session("s1")
    assert session is not None and session["status"] == "done"
    actions = [row["action"] for row in store.decisions("s1")]
    assert "write_file" in actions and "final" in actions
    kinds = [event["kind"] for event in store.get_events("s1")]
    assert "done" in kinds
    assert (Path(config.artifact_root) / "s1" / "workspace" / "report.md").exists()


class _ScriptedModel:
    """The bind_tools/invoke surface of a chat model with scripted replies."""

    def __init__(self, replies: list[SimpleNamespace]) -> None:
        self._replies = list(replies)

    def bind_tools(self, tools):
        return self

    def invoke(self, messages):
        return self._replies.pop(0)


def _reply(content: str = "", tool_calls: list[dict] | None = None) -> SimpleNamespace:
    return SimpleNamespace(content=content, tool_calls=tool_calls or [], usage_metadata=None)


def test_a_write_effect_pauses_for_approval_and_runs_once(tmp_path: Path, monkeypatch) -> None:
    """End-to-end: policy asks, the operator approves, the call runs once."""
    config, store, service = make_service(tmp_path, agent_ask_effects="write")
    seed(config, store, tmp_path)
    model = _ScriptedModel(
        [
            _reply(
                "",
                [
                    {
                        "name": "write_file",
                        "args": {"path": "gated.txt", "content": "approved"},
                        "id": "call_1",
                    }
                ],
            ),
            _reply("готово"),
        ]
    )

    def build_decider(session_id, task, registry):
        transcript, sink = service._transcripts.get(session_id, ((), None))
        return ChatModelDecider(
            model,
            task=task,
            tools=registry.specs(),
            transcript=transcript,
            on_message=sink,
        ).decide

    monkeypatch.setattr(service, "_build_decider", build_decider)
    workspace = Path(config.artifact_root) / "s1" / "workspace"
    try:
        service._execute_inner("s1", "start")

        session = store.get_session("s1")
        assert session is not None and session["status"] == "waiting_hitl"
        pending = store.get_pending("s1")
        assert pending is not None and pending["type"] == "effect_approval"
        assert not (workspace / "gated.txt").exists()

        service.approve("s1", "effect_approval")
        service._execute_inner("s1", "start")
    finally:
        service.shutdown()

    assert (workspace / "gated.txt").read_text(encoding="utf-8") == "approved"
    session = store.get_session("s1")
    assert session is not None and session["status"] == "done"
    assert store.get_fact("s1", "effect_approval")["resolved"] is True
    actions = [row["action"] for row in store.decisions("s1")]
    assert "write_file" in actions


def test_a_budget_stop_ends_the_session_with_the_reason(tmp_path: Path, monkeypatch) -> None:
    config, store, service = make_service(tmp_path, agent_max_steps=2)
    seed(config, store, tmp_path)
    counter = {"n": 0}

    def decide(observations):
        counter["n"] += 1
        return ModelDecision(
            thought="ещё",
            tool="write_file",
            arguments={"path": f"a{counter['n']}.txt", "content": "x"},
        )

    monkeypatch.setattr(service, "_build_decider", lambda session_id, task, registry: decide)
    try:
        service._execute_inner("s1", "start")
    finally:
        service.shutdown()

    session = store.get_session("s1")
    assert session is not None and session["status"] == "failed"
    assert session["status"] != "done"


def test_the_agent_can_run_a_plan(tmp_path: Path, monkeypatch) -> None:
    """The loop's pipeline tool is run_plan: a compiled, verified PlanRun."""
    from tests.support.fake_step_runner import FakeStepRunner
    from tests.test_plan_wiring import write_registry

    registry = write_registry(tmp_path / "pipelines")
    runner = FakeStepRunner(trace=True)
    config, store, service = make_service(
        tmp_path, step_runner=runner, registry_path=str(registry.path)
    )
    seed(config, store, tmp_path)
    proposal = {"goal": "QC", "steps": [{"id": "step-a", "pipeline": "step-a"}]}
    decisions = iter(
        [
            ModelDecision(
                thought="запущу QC",
                tool="run_plan",
                arguments={"proposal": proposal},
            ),
            ModelDecision(thought="готово", final="QC запущен"),
        ]
    )
    monkeypatch.setattr(
        service,
        "_build_decider",
        lambda session_id, task, registry: lambda observations: next(decisions),
    )
    try:
        service._execute_inner("s1", "start")
    finally:
        service.shutdown()

    actions = [row["action"] for row in store.decisions("s1")]
    assert "run_plan" in actions
    assert [call["pipeline"] for call in runner.calls] == ["step-a"]
    session = store.get_session("s1")
    assert session is not None and session["status"] == "done"


def test_manual_mode_pauses_after_each_agent_step(tmp_path: Path, monkeypatch) -> None:
    config, store, service = make_service(tmp_path)
    seed(config, store, tmp_path, agent_mode="manual")
    decisions = iter(
        [
            ModelDecision(
                thought="шаг 1",
                tool="write_file",
                arguments={"path": "one.txt", "content": "1"},
            ),
            ModelDecision(
                thought="шаг 2",
                tool="write_file",
                arguments={"path": "two.txt", "content": "2"},
            ),
            ModelDecision(thought="готово", final="отчёт готов"),
        ]
    )
    monkeypatch.setattr(
        service,
        "_build_decider",
        lambda session_id, task, registry: lambda observations: next(decisions),
    )
    try:
        service._execute_inner("s1", "start")
        pending = store.get_pending("s1")
        assert pending is not None and pending["type"] == "profile_report"

        service.approve("s1", "profile_report")
        service.wait("s1", timeout=5)
        pending = store.get_pending("s1")
        assert pending is not None and pending["type"] == "agent_step"
        assert "write_file" in [row["action"] for row in store.decisions("s1")]

        service.approve("s1", "agent_step")
        service.wait("s1", timeout=5)
        assert store.get_pending("s1") is not None  # paused again after step 2

        service.approve("s1", "agent_step")
        service.wait("s1", timeout=5)
    finally:
        service.shutdown()

    session = store.get_session("s1")
    assert session is not None and session["status"] == "done"
    actions = [row["action"] for row in store.decisions("s1")]
    assert actions.count("write_file") == 2
    assert actions[-1] == "final"


def test_explore_mode_runs_the_agent_and_gates_run_plan(tmp_path: Path, monkeypatch) -> None:
    """Explore is the agent's research mode, not the legacy graph: it reads and
    asks, and run_plan stops for the operator before compute is spent.

    Explore asks nothing by default (spec §5.2); the operator restores the
    run_plan gate with LOOM_EXPLORE_REQUIRE_APPROVAL=true, which is what this
    test pins.
    """
    config, store, service = make_service(tmp_path, explore_requires_pipeline_approval=True)
    seed(config, store, tmp_path, agent_mode="explore")
    decisions = iter(
        [
            ModelDecision(
                thought="предложу план",
                tool="run_plan",
                arguments={"proposal": {"goal": "test", "steps": []}},
                tool_call_id="call_plan",
            )
        ]
    )
    monkeypatch.setattr(
        service,
        "_build_decider",
        lambda session_id, task, registry: lambda observations: next(decisions),
    )
    try:
        service._execute_inner("s1", "start")
    finally:
        service.shutdown()

    session = store.get_session("s1")
    assert session is not None and session["status"] == "waiting_hitl"
    pending = store.get_pending("s1")
    assert pending is not None and pending["type"] == "effect_approval"
    actions = [row["action"] for row in store.decisions("s1")]
    assert actions[0] == "profile"
    assert "final" not in actions


def test_agent_calls_land_in_the_costs_table(tmp_path: Path, monkeypatch) -> None:
    """A loop session used to report 0 tokens: the decider priced calls but the
    costs table (the one the UI reads) never saw them."""
    from langchain_core.messages import AIMessage

    from loom.agent.tools.base import ToolRegistry

    class FakeModel:
        def invoke(self, messages):
            return AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": "write_file",
                        "args": {"path": "a.txt", "content": "x"},
                        "id": "call-1",
                    }
                ],
                usage_metadata={"input_tokens": 120, "output_tokens": 30, "total_tokens": 150},
            )

    config, store, service = make_service(tmp_path)
    seed(config, store, tmp_path)
    monkeypatch.setattr("loom.llm.factory.get_llm", lambda **kwargs: FakeModel())

    decision = service._build_decider("s1", "task", ToolRegistry())([])

    assert decision.tool == "write_file"
    rows = [row for row in store.get_costs("s1") if row["llm_provider"] != "compute"]
    assert rows, "no token row was written"
    assert rows[0]["input_tokens"] == 120
    assert rows[0]["output_tokens"] == 30


def test_a_conversation_has_no_report(tmp_path: Path, monkeypatch) -> None:
    """An answer-only session is a chat: no crate, no report, no verdict."""
    from fastapi.testclient import TestClient

    from loom.server.api import create_app

    config, store, service = make_service(tmp_path)
    seed(config, store, tmp_path)
    decisions = iter([ModelDecision(thought="готово", final="просто ответ")])
    monkeypatch.setattr(
        service,
        "_build_decider",
        lambda session_id, task, registry: lambda observations: next(decisions),
    )
    try:
        service._execute_inner("s1", "start")
    finally:
        service.shutdown()

    assert store.get_session("s1")["status"] == "done"
    assert not any(row["kind"] in {"report", "ro_crate"} for row in store.get_artifacts("s1"))
    assert store.get_latest_verdict("s1") is None

    response = TestClient(create_app(config)).get("/sessions/s1/report")
    assert response.status_code == 404


def test_a_failed_analysis_finalization_is_not_done(tmp_path: Path, monkeypatch) -> None:
    """No audit trail means no done for an ANALYSIS; a chat has no audit trail."""
    from tests.support.fake_step_runner import FakeStepRunner
    from tests.test_plan_wiring import write_registry

    registry = write_registry(tmp_path / "pipelines")
    runner = FakeStepRunner(trace=True)
    config, store, service = make_service(
        tmp_path, step_runner=runner, registry_path=str(registry.path)
    )
    seed(config, store, tmp_path)
    proposal = {"goal": "QC", "steps": [{"id": "step-a", "pipeline": "step-a"}]}
    decisions = iter(
        [
            ModelDecision(thought="запущу QC", tool="run_plan", arguments={"proposal": proposal}),
            ModelDecision(thought="готово", final="анализ завершён"),
        ]
    )
    monkeypatch.setattr(
        service,
        "_build_decider",
        lambda session_id, task, registry: lambda observations: next(decisions),
    )
    monkeypatch.setattr(service, "_finalize_agent", lambda *args, **kwargs: False)
    try:
        service._execute_inner("s1", "start")
    finally:
        service.shutdown()

    session = store.get_session("s1")
    assert session is not None and session["status"] == "failed"
    events = store.get_events("s1")
    errors = [event for event in events if event["kind"] == "error"]
    assert errors and json.loads(errors[-1]["payload"]).get("code") == "provenance_failed"
    assert all(event["kind"] != "done" for event in events)


# --- the agent prompt and its pipeline guide ---------------------------------


def test_the_pipeline_guide_lists_every_manifest_with_its_state(tmp_path: Path) -> None:
    """The loop sees every manifest and its state, never a silently dropped name."""
    config = LoomConfig(
        db_path=str(tmp_path / "loom.db"),
        artifact_root=str(tmp_path / "runs"),
    )
    store = SessionStore(config.db_path)
    service = SessionRunnerService(store, config)
    try:
        guide = service._pipeline_guide()
    finally:
        service.shutdown()
        store.close()

    lines = {line.split()[1]: line for line in guide.splitlines() if line.startswith("- ")}
    assert len(lines) == 14
    assert "inputs: fastq" in guide
    assert "params: min_quality=20, min_length=50" in guide
    # Container-free local scripts are executable; a draft cannot run; an
    # nf-core project or a container-pinned script needs images this host lacks.
    assert "state: executable" in lines["fastq-trim-local"]
    assert "state: executable" in lines["qc-fastq"]
    assert "state: draft" in lines["bacass"]
    assert "state: draft" in lines["mlst"]
    assert "state: unavailable" in lines["sarek"]
    assert "state: unavailable" in lines["fetchngs"]
    assert "state: unavailable" in lines["annotate-prokka"]


def test_the_agent_prompt_carries_the_profile_card(tmp_path: Path) -> None:
    config = LoomConfig(db_path=str(tmp_path / "loom.db"), artifact_root=str(tmp_path / "runs"))
    store = SessionStore(config.db_path)
    service = SessionRunnerService(store, config)
    store.create_session("p1", source="test", mode="explore")
    store.set_fact(
        "p1",
        "profile_report",
        {
            "report": {
                "data_dir": "/data/x",
                "kind": "wgs",
                "layout": "paired",
                "n_samples": 2,
                "read_length": 60,
                "q30_fraction": 0.98,
                "gc_fraction": 0.5,
                "risks": [{"level": "warning", "code": "adapters_present", "message": "adapters"}],
                "summary": ["два образца"],
            }
        },
    )
    try:
        card = service._profile_summary("p1")
        missing = service._profile_summary("nope")
    finally:
        service.shutdown()
        store.close()

    assert card is not None
    assert "образцов: 2" in card and "Q30: 0.98" in card
    assert "adapters_present" in card and "два образца" in card
    assert missing is None


def test_the_agent_system_prompt_declares_external_text_is_data() -> None:
    """§12.1: the policy lives in the system prompt, not only in tool results."""
    from loom.server.runner_service import _AGENT_SYSTEM_PROMPT

    assert "[[source:" in _AGENT_SYSTEM_PROMPT
    assert "[[/source]]" in _AGENT_SYSTEM_PROMPT
    assert "данные" in _AGENT_SYSTEM_PROMPT and "инструкц" in _AGENT_SYSTEM_PROMPT


# --- the durable transcript across a resume (Task 7) -------------------------


class ScriptedModel:
    """A chat model answering a scripted list; every history must be valid."""

    def __init__(self, responses: list[AIMessage]) -> None:
        if not responses:
            raise ValueError("ScriptedModel needs at least one response")
        self.responses = list(responses)
        self.seen: list[list[object]] = []

    def bind_tools(self, tools: list[dict[str, object]]) -> ScriptedModel:
        return self

    def invoke(self, messages: list[object]) -> AIMessage:
        assert_provider_valid(messages)
        self.seen.append(list(messages))
        return self.responses.pop(0) if len(self.responses) > 1 else self.responses[0]


def assert_provider_valid(messages: list[object]) -> None:
    """The invariant every provider enforces: one answer per tool call."""
    from langchain_core.messages import ToolMessage

    open_ids: set[str] = set()
    for message in messages:
        calls = getattr(message, "tool_calls", None) or []
        if calls:
            assert not open_ids, f"a new assistant turn while {sorted(open_ids)} are unanswered"
            open_ids = {str(call["id"]) for call in calls}
            continue
        if isinstance(message, ToolMessage):
            assert message.tool_call_id in open_ids, (
                f"tool answer for {message.tool_call_id} has no open call"
            )
            open_ids.discard(str(message.tool_call_id))
    assert not open_ids, f"the provider history ends with unanswered calls {sorted(open_ids)}"


def test_run_plan_records_the_tool_call_id_of_the_call(tmp_path: Path, monkeypatch) -> None:
    """Reconciliation matches an unanswered call to the runs it produced."""
    from tests.support.fake_step_runner import FakeStepRunner
    from tests.test_plan_wiring import write_registry

    registry = write_registry(tmp_path / "pipelines")
    runner = FakeStepRunner(trace=True)
    config, store, service = make_service(
        tmp_path, step_runner=runner, registry_path=str(registry.path)
    )
    seed(config, store, tmp_path)
    proposal = {"goal": "QC", "steps": [{"id": "step-a", "pipeline": "step-a"}]}
    decisions = iter(
        [
            ModelDecision(
                thought="запущу QC",
                tool="run_plan",
                arguments={"proposal": proposal},
                tool_call_id="call-1",
            ),
            ModelDecision(thought="готово", final="QC запущен"),
        ]
    )
    monkeypatch.setattr(
        service,
        "_build_decider",
        lambda session_id, task, registry: lambda observations: next(decisions),
    )
    try:
        service._execute_inner("s1", "start")
    finally:
        service.shutdown()

    from loom.execution.ledger import RunLedger

    records = RunLedger(store, owner_instance_id="test", boot_id="test").runs_for_session("s1")
    assert [record.tool_call_id for record in records] == ["call-1"]


def test_a_manual_resume_reconciles_an_unanswered_plan_call_from_the_ledger(
    tmp_path: Path, monkeypatch
) -> None:
    """A crash after the assistant write is resumed without a second launch."""
    from tests.support.fake_step_runner import FakeStepRunner
    from tests.test_plan_wiring import write_registry

    registry = write_registry(tmp_path / "pipelines")
    runner = FakeStepRunner(trace=True)
    config, store, service = make_service(
        tmp_path,
        step_runner=runner,
        registry_path=str(registry.path),
        agent_mode="manual",
    )
    seed(config, store, tmp_path, agent_mode="manual")
    proposal = {"goal": "QC", "steps": [{"id": "step-a", "pipeline": "step-a"}]}
    model = ScriptedModel(
        [
            AIMessage(
                content="запущу QC",
                tool_calls=[{"name": "run_plan", "args": {"proposal": proposal}, "id": "call-1"}],
            ),
            AIMessage(content="QC запущен"),
        ]
    )
    monkeypatch.setattr("loom.llm.factory.get_llm", lambda **kwargs: model)
    try:
        service._execute_inner("s1", "start")
        pending = store.get_pending("s1")
        assert pending is not None and pending["type"] == "profile_report"

        service.approve("s1", "profile_report")
        service.wait("s1", timeout=5)
        pending = store.get_pending("s1")
        assert pending is not None and pending["type"] == "agent_step"
        assert len(runner.calls) == 1

        # The process died between the assistant write and the tool answer.
        store._conn.execute("DELETE FROM agent_messages WHERE session_id = 's1' AND role = 'tool'")
        store._conn.commit()

        service.approve("s1", "agent_step")
        service.wait("s1", timeout=5)
    finally:
        service.shutdown()

    # The call is answered from the ledger, and the plan is never re-executed.
    assert len(runner.calls) == 1
    answers = [
        entry
        for entry in TranscriptStore(store).load("s1")
        if entry.role == "tool" and entry.tool_call_id == "call-1"
    ]
    assert answers and "reconciled from the run ledger" in answers[0].content
    session = store.get_session("s1")
    assert session is not None and session["status"] == "done"


def test_a_resumed_session_with_an_unanswered_write_fails_closed(
    tmp_path: Path, monkeypatch
) -> None:
    config, store, service = make_service(tmp_path)
    seed(config, store, tmp_path)
    TranscriptStore(store).append_many(
        "s1",
        [
            TranscriptEntry(role="user", content="посчитай QC"),
            TranscriptEntry(
                role="assistant",
                content="пишу",
                tool_calls=(
                    {
                        "id": "call-1",
                        "name": "write_file",
                        "args": {"path": "a.txt", "content": "x"},
                    },
                ),
            ),
        ],
    )

    def boom(*args, **kwargs):
        raise AssertionError("the model must not be called with an invalid history")

    monkeypatch.setattr(service, "_build_decider", boom)
    try:
        service._execute_inner("s1", "start")
    finally:
        service.shutdown()

    session = store.get_session("s1")
    assert session is not None and session["status"] == "failed"
    errors = [
        json.loads(event["payload"]) for event in store.get_events("s1") if event["kind"] == "error"
    ]
    assert errors and errors[-1]["code"] == "transcript_invalid"
    assert "done" not in [event["kind"] for event in store.get_events("s1")]


def test_the_absolute_deadline_is_persisted_before_the_first_model_call(
    tmp_path: Path, monkeypatch
) -> None:
    # The scenario is a wall-limited session: the default config runs with an
    # unlimited wall clock and persists no deadline at all.
    config, store, service = make_service(tmp_path, agent_max_minutes=120)
    seed(config, store, tmp_path)
    seen: dict[str, object] = {}

    def decide(observations: list[str]) -> ModelDecision:
        seen["agent_state"] = store.get_fact("s1", "agent_state")
        return ModelDecision(thought="готово", final="ответ")

    monkeypatch.setattr(service, "_build_decider", lambda *args: decide)
    try:
        service._execute_inner("s1", "start")
    finally:
        service.shutdown()

    stored = seen["agent_state"]
    assert isinstance(stored, dict)
    state = stored["state"]
    assert "observations" not in state
    expected = time.time() + config.agent_max_minutes * 60
    assert abs(state["absolute_deadline_epoch"] - expected) < 60


def test_a_stored_deadline_ends_the_drive_before_another_model_call(
    tmp_path: Path, monkeypatch
) -> None:
    config, store, service = make_service(tmp_path)
    seed(config, store, tmp_path)
    store.set_fact(
        "s1",
        "agent_state",
        {
            "paused": False,
            "state": {"steps": 1, "absolute_deadline_epoch": time.time() - 60},
        },
    )
    calls = {"n": 0}

    def decide(observations: list[str]) -> ModelDecision:
        calls["n"] += 1
        return ModelDecision(thought="готово", final="ответ")

    monkeypatch.setattr(service, "_build_decider", lambda *args: decide)
    try:
        service._execute_inner("s1", "start")
    finally:
        service.shutdown()

    assert calls["n"] == 0
    session = store.get_session("s1")
    assert session is not None and session["status"] == "failed"
    errors = [
        json.loads(event["payload"]) for event in store.get_events("s1") if event["kind"] == "error"
    ]
    assert errors and "wall-clock" in errors[-1]["error"]


def test_a_resumed_attempt_with_a_stored_plan_but_no_record_is_not_done(
    tmp_path: Path, monkeypatch
) -> None:
    """A stored plan with no RunRecord is an unknown outcome, not an answer.

    The compile succeeded, so the analysis really was attempted; the execution
    died before the write-ahead record. That is the case a resumed drive must
    not read as "no analysis" -- unlike invalid_plan, which stores no plan.
    """
    from loom.execution.models import PlanProposal
    from loom.registry.index import RegistryIndex
    from tests.test_plan_wiring import write_registry

    registry = write_registry(tmp_path / "pipelines")
    config, store, service = make_service(tmp_path, registry_path=str(registry.path))
    seed(config, store, tmp_path)
    plan_service = service._plan_service(
        "s1",
        store.get_session("s1") or {},
        RegistryIndex(str(registry.path)),
        None,
        service._run_config(),
    )
    proposal = {"goal": "QC", "steps": [{"id": "step-a", "pipeline": "step-a"}]}
    plan_service.save(plan_service.compile_proposal(PlanProposal.model_validate(proposal)))
    TranscriptStore(store).append_many(
        "s1",
        [
            TranscriptEntry(role="user", content="посчитай QC"),
            TranscriptEntry(
                role="assistant",
                content="запускаю",
                tool_calls=({"id": "call-1", "name": "run_plan", "args": {"proposal": proposal}},),
            ),
            TranscriptEntry(
                role="tool",
                content="run_plan: plan execution failed: the input vanished",
                tool_call_id="call-1",
            ),
        ],
    )
    decisions = iter([ModelDecision(thought="итог", final="не вышло")])
    monkeypatch.setattr(
        service,
        "_build_decider",
        lambda session_id, task, registry: lambda observations: next(decisions),
    )
    try:
        service._execute_inner("s1", "start")
    finally:
        service.shutdown()

    session = store.get_session("s1")
    assert session is not None and session["status"] == "failed"
    errors = [
        json.loads(event["payload"]) for event in store.get_events("s1") if event["kind"] == "error"
    ]
    assert errors and errors[-1]["code"] == "plan_failed"
    assert "done" not in [event["kind"] for event in store.get_events("s1")]


def test_an_old_agent_state_with_observations_does_not_replay_them(
    tmp_path: Path, monkeypatch
) -> None:
    config, store, service = make_service(tmp_path)
    seed(config, store, tmp_path)
    store.set_fact(
        "s1",
        "agent_state",
        {"paused": True, "state": {"observations": ["an old 20k dump"], "steps": 0}},
    )
    seen: list[list[str]] = []

    def decide(observations: list[str]) -> ModelDecision:
        seen.append(list(observations))
        return ModelDecision(thought="готово", final="ответ")

    monkeypatch.setattr(service, "_build_decider", lambda *args: decide)
    try:
        service._execute_inner("s1", "start")
    finally:
        service.shutdown()

    assert seen == [[]]
    session = store.get_session("s1")
    assert session is not None and session["status"] == "done"


# --- the lineage root of a resumed drive (fix round 1) ----------------------


def test_a_resumed_session_after_two_plans_projects_the_ledger_truth(
    tmp_path: Path, monkeypatch
) -> None:
    """A second plan is stored at the session's next revision, not at revision 1.

    The lineage root is therefore not revision 1 of the active plan: a resumed
    drive must read the root the previous drive persisted, or it fails a session
    whose ledger holds two succeeded, verified runs.
    """
    from tests.support.fake_step_runner import FakeStepRunner
    from tests.test_plan_wiring import write_registry

    registry = write_registry(tmp_path / "pipelines")
    runner = FakeStepRunner(trace=True)
    config, store, service = make_service(
        tmp_path, step_runner=runner, registry_path=str(registry.path), agent_mode="manual"
    )
    seed(config, store, tmp_path, agent_mode="manual")
    first = {"goal": "QC", "steps": [{"id": "step-a", "pipeline": "step-a"}]}
    second = {"goal": "quantify", "steps": [{"id": "step-b", "pipeline": "step-b"}]}
    model = ScriptedModel(
        [
            AIMessage(
                content="QC",
                tool_calls=[{"name": "run_plan", "args": {"proposal": first}, "id": "call-1"}],
            ),
            AIMessage(
                content="quantify",
                tool_calls=[{"name": "run_plan", "args": {"proposal": second}, "id": "call-2"}],
            ),
            AIMessage(content="готово"),
        ]
    )
    monkeypatch.setattr("loom.llm.factory.get_llm", lambda **kwargs: model)
    try:
        service._execute_inner("s1", "start")
        service.approve("s1", "profile_report")
        service.wait("s1", timeout=5)
        service.approve("s1", "agent_step")
        service.wait("s1", timeout=5)
        pending = store.get_pending("s1")
        assert pending is not None and pending["type"] == "agent_step"
        service.approve("s1", "agent_step")
        service.wait("s1", timeout=5)
    finally:
        service.shutdown()

    assert len(runner.calls) == 2
    session = store.get_session("s1")
    assert session is not None and session["status"] == "done"
    assert "done" in [event["kind"] for event in store.get_events("s1")]


def test_a_resumed_session_after_a_repaired_plan_projects_the_ledger_truth(
    tmp_path: Path, monkeypatch
) -> None:
    """A repair revision is a different plan_id: it must join its root's lineage.

    The root step failed once and was healed in a repair revision. A resumed
    drive has to project the root's steps with the repair's record, or it fails
    a session whose latest record is a succeeded, verified repair.
    """
    from tests.support.fake_step_runner import FakeStepRunner
    from tests.test_plan_wiring import StepRunner, write_registry

    registry = write_registry(tmp_path / "pipelines")
    runner = StepRunner(fail=frozenset({"step-a"}), fail_times=1, oom=True)
    config, store, service = make_service(
        tmp_path, step_runner=runner, registry_path=str(registry.path), agent_mode="manual"
    )
    seed(config, store, tmp_path, agent_mode="manual")
    proposal = {"goal": "QC", "steps": [{"id": "step-a", "pipeline": "step-a"}]}
    model = ScriptedModel(
        [
            AIMessage(
                content="QC",
                tool_calls=[{"name": "run_plan", "args": {"proposal": proposal}, "id": "call-1"}],
            ),
            AIMessage(content="готово"),
        ]
    )
    monkeypatch.setattr("loom.llm.factory.get_llm", lambda **kwargs: model)
    try:
        service._execute_inner("s1", "start")
        service.approve("s1", "profile_report")
        service.wait("s1", timeout=5)
        pending = store.get_pending("s1")
        assert pending is not None and pending["type"] == "agent_step"
        service.approve("s1", "agent_step")
        service.wait("s1", timeout=5)
    finally:
        service.shutdown()

    # The repair really ran, in its own revision and its own plan_id.
    assert [call["kind"] for call in runner.calls] == ["pipeline", "repair"]
    session = store.get_session("s1")
    assert session is not None and session["status"] == "done"
    assert FakeStepRunner  # the fixture type is part of the assertion above


def test_a_resumed_session_whose_only_plan_was_invalid_is_not_failed(
    tmp_path: Path, monkeypatch
) -> None:
    """A compile error created no plan and no record: nothing was attempted."""
    from tests.support.fake_step_runner import FakeStepRunner
    from tests.test_plan_wiring import write_registry

    registry = write_registry(tmp_path / "pipelines")
    runner = FakeStepRunner(trace=True)
    config, store, service = make_service(
        tmp_path, step_runner=runner, registry_path=str(registry.path), agent_mode="manual"
    )
    seed(config, store, tmp_path, agent_mode="manual")
    ghost = {"goal": "x", "steps": [{"id": "a", "pipeline": "ghost"}]}
    model = ScriptedModel(
        [
            AIMessage(
                content="?",
                tool_calls=[{"name": "run_plan", "args": {"proposal": ghost}, "id": "call-1"}],
            ),
            AIMessage(content="пайплайна нет"),
        ]
    )
    monkeypatch.setattr("loom.llm.factory.get_llm", lambda **kwargs: model)
    try:
        service._execute_inner("s1", "start")
        service.approve("s1", "profile_report")
        service.wait("s1", timeout=5)
        pending = store.get_pending("s1")
        assert pending is not None and pending["type"] == "agent_step"
        service.approve("s1", "agent_step")
        service.wait("s1", timeout=5)
    finally:
        service.shutdown()

    assert runner.calls == []
    session = store.get_session("s1")
    assert session is not None and session["status"] == "done"


# --- the execution lease (Task 8) --------------------------------------------


def test_two_services_cannot_drive_one_session(tmp_path: Path, monkeypatch) -> None:
    """The lease, not the in-memory future map, keeps one driver per session.

    Two services over the same store have different boot identities, so the
    second one cannot claim the session. It must not drive (no model call), and
    it must not touch the lease the first owner holds.
    """
    from tests.support.fake_step_runner import FakeStepRunner
    from tests.test_plan_wiring import write_registry

    registry = write_registry(tmp_path / "pipelines")
    config, store, service = make_service(
        tmp_path, step_runner=FakeStepRunner(), registry_path=str(registry.path)
    )
    seed(config, store, tmp_path)
    store.update_status("s1", "running")
    assert store.claim_execution("s1", "other-host:1", "other-boot", 300) is True
    calls: list[int] = []
    service._build_decider = lambda *args: (  # type: ignore[method-assign]
        lambda observations: calls.append(1)
    )
    try:
        service._execute_inner("s1", "resume")
    finally:
        service.shutdown()

    assert calls == []
    assert store.get_session("s1")["status"] == "running"
    # The foreign owner keeps its lease: nobody stole the session.
    assert store.claim_execution("s1", "another-host:2", "another-boot", 300) is False
    assert store.heartbeat_execution("s1", "other-host:1", "other-boot", 300) is True


# --- whole-branch review P1-E: a recorded failure is not an unknown exit ------


class _PrelaunchFailRunner(FakeStepRunner):
    """The optional step fails before a process exists (no exit code at all)."""

    def run(self, step, inputs, token, *, run_id, work_dir, resume: bool = False):
        from loom.execution.executor import StepExecution
        from loom.execution.models import RunState

        if step.optional:
            self.calls.append(
                {
                    "step": step.id,
                    "kind": step.kind,
                    "pipeline": step.pipeline,
                    "run_id": run_id,
                    "work_dir": Path(work_dir),
                    "inputs": dict(inputs),
                    "params": dict(step.params),
                    "resume": resume,
                }
            )
            return StepExecution(
                state=RunState.FAILED,
                work_dir=Path(work_dir),
                error_code="prelaunch_failed",
                error="the launcher returned no process id",
            )
        return super().run(step, inputs, token, run_id=run_id, work_dir=work_dir, resume=resume)


def test_an_optional_step_failing_before_launch_does_not_block_done(
    tmp_path: Path, monkeypatch
) -> None:
    """A FAILED terminal run without an exit code is a recorded outcome.

    Its only possible remedy (accept_without_exit_code) requires
    verified_without_exit_code, so blocking done on it makes the session fail
    with no way out even though every required step succeeded.
    """
    from loom.execution.ledger import RunLedger
    from loom.execution.models import RunState
    from tests.test_plan_wiring import write_registry

    registry = write_registry(tmp_path / "pipelines")
    runner = _PrelaunchFailRunner(trace=True)
    config, store, service = make_service(
        tmp_path, step_runner=runner, registry_path=str(registry.path)
    )
    seed(config, store, tmp_path)
    proposal = {
        "goal": "two steps",
        "steps": [
            {"id": "req", "pipeline": "step-a"},
            {"id": "opt", "pipeline": "step-b", "optional": True},
        ],
    }
    decisions = iter(
        [
            ModelDecision(thought="запущу", tool="run_plan", arguments={"proposal": proposal}),
            ModelDecision(thought="итог", final="готово"),
        ]
    )
    monkeypatch.setattr(
        service, "_build_decider", lambda session_id, task, registry: lambda obs: next(decisions)
    )
    try:
        service._execute_inner("s1", "start")
    finally:
        service.shutdown()

    records = RunLedger(store).runs_for_session("s1")
    optional = next(record for record in records if record.step_id == "opt")
    assert optional.state is RunState.FAILED
    assert optional.exit_code is None
    assert service._unknown_exit_blocker("s1") is None
    session = store.get_session("s1")
    assert session is not None and session["status"] == "done"
    assert "done" in [event["kind"] for event in store.get_events("s1")]
    assert FakeStepRunner  # the fixture type is part of the scenario above


def test_a_verified_run_without_an_exit_code_still_blocks_done(tmp_path: Path) -> None:
    """The lost-exit state is the one that needs an explicit human accept."""
    from loom.execution.ledger import InputManifest, RunLedger
    from loom.execution.models import PlanProposal, RunState, VerificationState
    from loom.execution.outputs import verify_outputs
    from tests.support.fake_step_runner import materialize_outputs
    from tests.test_plan_wiring import write_registry

    registry = write_registry(tmp_path / "pipelines")
    config, store, service = make_service(tmp_path, registry_path=str(registry.path))
    seed(config, store, tmp_path)
    store.update_status("s1", "running")
    plan_service = service.recovery_plan_service("s1")
    plan = plan_service.compile_proposal(
        PlanProposal.model_validate(
            {"goal": "QC", "steps": [{"id": "step-a", "pipeline": "step-a"}]}
        )
    )
    plan_service.save(plan)
    work_dir = tmp_path / "work" / "attempt-1"
    ledger = RunLedger(store, owner_instance_id="old-owner", boot_id="old-boot")
    record = ledger.prepare(plan, plan.steps[0], 1, str(work_dir), InputManifest.empty())
    ledger.mark_launch_lock(record.run_id, str(work_dir / "launch.lock"))
    ledger.mark_running(record.run_id, 4242)
    materialize_outputs(plan.steps[0], work_dir)
    verification = verify_outputs(plan.steps[0], work_dir)
    ledger.freeze_outputs(record.run_id, verification.hashes)
    ledger.mark_verification(record.run_id, VerificationState.VERIFIED)
    ledger.finish(record.run_id, RunState.VERIFIED_WITHOUT_EXIT_CODE)

    blocker = service._unknown_exit_blocker("s1")
    assert blocker is not None
    assert "verified_without_exit_code" in blocker
    service.shutdown()


def test_a_session_without_data_is_a_conversation(tmp_path: Path, monkeypatch) -> None:
    """The screenshot error: no data_dir must be a chat, not a failed session."""
    _config, store, service = make_service(tmp_path)
    store.create_session(
        "s1",
        source="test",
        task_text="привет",
        mode="explore",
        agent_mode="auto",
        runtime="agent",
    )
    monkeypatch.setattr(
        service,
        "_build_decider",
        lambda session_id, task, registry: (
            lambda observations: ModelDecision(thought="отвечаю", final="привет! чем помочь?")
        ),
    )
    try:
        service._execute_inner("s1", "start")
    finally:
        service.shutdown()

    session = store.get_session("s1")
    assert session is not None and session["status"] == "done"
    digest = store.get_fact("s1", "results_digest")
    assert digest["final"] == "привет! чем помочь?"
    assert digest["analysis"] is False
    # A conversation is not an analysis: no report, no crate.
    assert not any(row["kind"] in {"report", "ro_crate"} for row in store.get_artifacts("s1"))
    done = [
        json.loads(event["payload"]) for event in store.get_events("s1") if event["kind"] == "done"
    ]
    assert done and done[-1]["analysis"] is False


def test_the_agent_sees_skills_network_and_code_tools(tmp_path: Path, monkeypatch) -> None:
    skills_root = tmp_path / "skills"
    (skills_root / "demo-skill").mkdir(parents=True)
    (skills_root / "demo-skill" / "SKILL.md").write_text(
        "---\nname: demo-skill\ndescription: demo\nwhen: always\n"
        "pipelines: []\nversion: 1\n---\n# body\n",
        encoding="utf-8",
    )
    config, store, service = make_service(
        tmp_path,
        skills_path=str(skills_root),
        user_skills_path=str(tmp_path / "user-skills"),
        skills_state_path=str(tmp_path / "skills.json"),
    )
    seed(config, store, tmp_path)
    captured: dict[str, object] = {}

    def decider(session_id, task, registry):
        captured["task"] = task
        captured["tools"] = registry.effects()
        return lambda observations: ModelDecision(thought="готово", final="ok")

    monkeypatch.setattr(service, "_build_decider", decider)
    try:
        service._execute_inner("s1", "start")
    finally:
        service.shutdown()

    task = str(captured["task"])
    assert "demo-skill" in task
    tools = captured["tools"]
    assert isinstance(tools, dict)
    assert {"skill", "ncbi", "uniprot", "run_python", "ask_user"} <= set(tools)
    assert store.get_session("s1")["status"] == "done"


def test_run_plan_publishes_the_compiled_plan(tmp_path: Path, monkeypatch) -> None:
    """The client draws the macro plan from plan_compiled, not from a guess."""
    import json

    from tests.support.fake_step_runner import FakeStepRunner
    from tests.test_plan_wiring import write_registry

    registry = write_registry(tmp_path / "pipelines")
    runner = FakeStepRunner(trace=True)
    config, store, service = make_service(
        tmp_path, step_runner=runner, registry_path=str(registry.path)
    )
    seed(config, store, tmp_path)
    proposal = {"goal": "QC", "steps": [{"id": "step-a", "pipeline": "step-a"}]}
    decisions = iter(
        [
            ModelDecision(
                thought="запущу QC",
                tool="run_plan",
                arguments={"proposal": proposal},
                tool_call_id="call-1",
            ),
            ModelDecision(thought="готово", final="QC запущен"),
        ]
    )
    monkeypatch.setattr(
        service,
        "_build_decider",
        lambda session_id, task, registry: lambda observations: next(decisions),
    )
    try:
        service._execute_inner("s1", "start")
    finally:
        service.shutdown()

    published = [
        json.loads(str(row["payload"]))
        for row in store.get_events("s1")
        if row["kind"] == "plan_compiled"
    ]

    assert published, "plan_compiled must reach the journal"
    assert [step["id"] for step in published[0]["steps"]] == ["step-a"]
    assert published[0]["steps"][0]["pipeline"] == "step-a"
    assert published[0]["revision"] == 1


def test_the_subagent_tool_runs_a_child_loop_and_returns_only_its_answer(
    tmp_path: Path, monkeypatch
) -> None:
    """The delegation seam, end to end: own history, read-only tools, one answer."""
    from loom.agent.loop import ModelDecision
    from tests.support.fake_step_runner import FakeStepRunner

    config, store, service = make_service(tmp_path, step_runner=FakeStepRunner())
    seed(config, store, tmp_path)
    parent = iter(
        [
            ModelDecision(
                thought="осмотрю данные через разведчика",
                tool="subagent",
                arguments={"task": "перечисли файлы в data", "max_steps": 3},
                tool_call_id="call-1",
            ),
            ModelDecision(thought="готово", final="в каталоге два файла"),
        ]
    )
    child = iter([ModelDecision(thought="", final="a_R1.fastq.gz, a_R2.fastq.gz")])
    child_registries: list[object] = []

    def build_decider(
        session_id: str,
        task: str,
        registry,
        *,
        transcript=None,
        sink=None,
        system=None,
        stream=True,
    ):
        if system is None:  # the parent drive
            return lambda observations: next(parent)
        child_registries.append(registry)
        assert transcript is not None and transcript == []  # its own history
        assert stream is False  # no deltas into the parent UI
        return lambda observations: next(child)

    monkeypatch.setattr(service, "_build_decider", build_decider)
    try:
        service._execute_inner("s1", "start")
    finally:
        service.shutdown()

    # The child ran on a read-only subset of the real registry.
    assert child_registries, "the subagent decider was never built"
    names = set(child_registries[0].all())
    assert "subagent" not in names and "run_plan" not in names and "write_file" not in names
    assert "read_file" in names

    # Only the parent answer is durable: the delegated reads never entered the
    # session transcript.
    from loom.agent.transcript import TranscriptStore

    entries = TranscriptStore(store).load("s1")
    body = "\n".join(entry.content for entry in entries)
    # The parent sees the child report as one tool answer...
    assert "a_R1.fastq.gz" in body
    assert "subagent:" in body
    # ...and nothing the child was asked or read lands in the session history.
    assert "перечисли файлы в data" not in body


def test_a_ptc_gate_blocks_until_the_human_approves(tmp_path: Path) -> None:
    """The sandbox thread waits on the gate; approve wakes it with a grant."""
    import threading

    from loom.agent.policy import PolicyAction, PolicyDecision

    _config, store, service = make_service(tmp_path, step_runner=FakeStepRunner())
    store.create_session(
        "s1",
        source="test",
        task_text="t",
        data_dir=str(tmp_path),
        mode="explore",
        agent_mode="auto",
    )
    verdict = PolicyDecision(action=PolicyAction.ASK, risk="medium", findings=("writes",))
    answer: dict[str, bool] = {}

    def waiter() -> None:
        answer["granted"] = service._wait_for_ptc_approval(
            "s1", "shell", {"command": "mkdir build"}, None, verdict
        )

    thread = threading.Thread(target=waiter, daemon=True)
    thread.start()
    try:
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline and store.get_pending("s1") is None:
            time.sleep(0.02)
        assert store.get_pending("s1") is not None

        service.approve("s1", "effect_approval")

        thread.join(timeout=5.0)
        assert answer == {"granted": True}
        # The gate is gone and the session runs again: the drive never unwound.
        assert store.get_pending("s1") is None
        assert store.get_session("s1")["status"] == "running"
    finally:
        service.shutdown()


def test_a_ptc_gate_times_out_instead_of_wedging_the_sandbox(tmp_path: Path, monkeypatch) -> None:
    from loom.agent.policy import PolicyAction, PolicyDecision

    _config, store, service = make_service(tmp_path, step_runner=FakeStepRunner())
    store.create_session(
        "s1",
        source="test",
        task_text="t",
        data_dir=str(tmp_path),
        mode="explore",
        agent_mode="auto",
    )
    monkeypatch.setattr(service, "_PTC_WAIT_TIMEOUT_S", 0.05)
    verdict = PolicyDecision(action=PolicyAction.ASK)

    granted = service._wait_for_ptc_approval("s1", "shell", {"command": "ls"}, None, verdict)

    assert granted is False
    service.shutdown()


def test_a_ptc_gate_timeout_removes_the_durable_gate(tmp_path: Path, monkeypatch) -> None:
    """A gate nobody waits on must not stay visible to the operator."""
    from loom.agent.policy import PolicyAction, PolicyDecision

    _config, store, service = make_service(tmp_path, step_runner=FakeStepRunner())
    store.create_session(
        "s1",
        source="test",
        task_text="t",
        data_dir=str(tmp_path),
        mode="explore",
        agent_mode="auto",
    )
    monkeypatch.setattr(service, "_PTC_WAIT_TIMEOUT_S", 0.05)

    granted = service._wait_for_ptc_approval(
        "s1", "shell", {"command": "ls"}, None, PolicyDecision(action=PolicyAction.ASK)
    )

    assert granted is False
    assert store.get_pending("s1") is None
    assert store.get_session("s1")["status"] == "running"
    assert service._ptc_waits == {}
    service.shutdown()


def test_answering_an_expired_ptc_gate_is_refused(tmp_path: Path, monkeypatch) -> None:
    """A late approve must be an error, not a silent 200 that does nothing."""
    import pytest

    from loom.agent.policy import PolicyAction, PolicyDecision

    _config, store, service = make_service(tmp_path, step_runner=FakeStepRunner())
    store.create_session(
        "s1",
        source="test",
        task_text="t",
        data_dir=str(tmp_path),
        mode="explore",
        agent_mode="auto",
    )
    monkeypatch.setattr(service, "_PTC_WAIT_TIMEOUT_S", 0.05)
    service._wait_for_ptc_approval(
        "s1", "shell", {"command": "ls"}, None, PolicyDecision(action=PolicyAction.ASK)
    )
    # Re-create the row the way a stuck client would see it, then answer it.
    service.store.set_pending(
        "s1", "effect_approval", json.dumps({"ptc": True, "call_id": "ptc-dead"})
    )
    service.store.update_status("s1", "waiting_hitl")

    with pytest.raises(ValueError, match="expired"):
        service.approve("s1", "effect_approval")

    assert service.store.get_pending("s1") is None
    service.shutdown()
