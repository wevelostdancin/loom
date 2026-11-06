"""Auto-mode agent session wiring (docs/agent-auto.md §4, §13 S3).

The agent runtime is a first-class session runtime (Task 6c): the session row
carries the marker, the loop runs the same compiled plans as the graph, and a
done session is still a verified session.
"""

from __future__ import annotations

import gzip
import json
from pathlib import Path

from loom.agent.loop import ModelDecision
from loom.core.config import LoomConfig
from loom.server.runner_service import SessionRunnerService, session_runtime
from loom.server.store import SessionStore


def write_pair(root: Path, sample: str = "S1", reads: int = 600) -> None:
    for mate in (1, 2):
        text = "".join(f"@r{index}/{mate}\nACGTACGTAC\n+\nIIIIIIIIII\n" for index in range(reads))
        (root / f"{sample}_R{mate}.fastq.gz").write_bytes(gzip.compress(text.encode("utf-8")))


def make_service(
    tmp_path: Path,
    *,
    agent_loop: bool = True,
    agent_mode: str = "auto",
    step_runner=None,
    agent_max_steps: int = 5,
    registry_path: str | None = None,
):
    config = LoomConfig(
        db_path=str(tmp_path / "loom.db"),
        artifact_root=str(tmp_path / "runs"),
        agent_profiling=True,
        agent_loop=agent_loop,
        agent_mode=agent_mode,
        agent_max_steps=agent_max_steps,
        **({"registry_path": registry_path} if registry_path else {}),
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
        runtime=session_runtime(config, agent_mode=agent_mode, chain=None),
    )
    return str(data)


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
    runner = FakeStepRunner()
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


def test_the_old_graph_path_stays_default(tmp_path: Path, monkeypatch) -> None:
    config, store, service = make_service(tmp_path, agent_loop=False)
    seed(config, store, tmp_path)

    def boom(*args, **kwargs):
        raise ValueError("graph path")

    monkeypatch.setattr(service, "_load_context", boom)
    try:
        service._execute_inner("s1", "start")
    finally:
        service.shutdown()

    session = store.get_session("s1")
    assert session is not None and session["status"] == "failed"
    assert store.decisions("s1")[0]["action"] == "profile"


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


def test_explore_mode_keeps_the_gated_graph(tmp_path: Path, monkeypatch) -> None:
    """Explore is the operator's choice, not the deployment default: the loop
    must not take over a session that asked for the gated path."""
    config, store, service = make_service(tmp_path)
    seed(config, store, tmp_path, agent_mode="explore")

    def boom(*args, **kwargs):
        raise ValueError("graph path")

    monkeypatch.setattr(service, "_load_context", boom)
    try:
        service._execute_inner("s1", "start")
    finally:
        service.shutdown()

    session = store.get_session("s1")
    assert session is not None and session["status"] == "failed"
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


def test_a_done_agent_session_serves_its_report(tmp_path: Path, monkeypatch) -> None:
    """The loop leaves provenance before done: /report is not a 404 (§3.2)."""
    from fastapi.testclient import TestClient

    from loom.server.api import create_app

    config, store, service = make_service(tmp_path)
    seed(config, store, tmp_path)
    decisions = iter([ModelDecision(thought="готово", final="анализ завершён")])
    monkeypatch.setattr(
        service,
        "_build_decider",
        lambda session_id, task, registry: lambda observations: next(decisions),
    )
    try:
        service._execute_inner("s1", "start")
    finally:
        service.shutdown()

    kinds = {row["kind"] for row in store.get_artifacts("s1")}
    assert {"report", "ro_crate"} <= kinds
    assert store.get_latest_verdict("s1") is None

    response = TestClient(create_app(config)).get("/sessions/s1/report")
    assert response.status_code == 200
    assert "анализ завершён" in response.text


def test_a_failed_finalization_does_not_report_done(tmp_path: Path, monkeypatch) -> None:
    """No audit trail means no done: the session fails with provenance_failed."""
    config, store, service = make_service(tmp_path)
    seed(config, store, tmp_path)
    decisions = iter([ModelDecision(thought="готово", final="ответ")])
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


def test_the_pipeline_guide_names_local_pipelines_and_their_input_keys(tmp_path: Path) -> None:
    """The loop has to know which names and input keys actually run on this host."""
    config = LoomConfig(
        db_path=str(tmp_path / "loom.db"),
        artifact_root=str(tmp_path / "runs"),
        agent_loop=True,
    )
    store = SessionStore(config.db_path)
    service = SessionRunnerService(store, config)
    try:
        guide = service._pipeline_guide()
    finally:
        service.shutdown()
        store.close()

    assert "fastq-trim-local" in guide
    assert "inputs: fastq" in guide
    assert "params: min_quality=20, min_length=50" in guide
    # A remote nf-core pipeline needs images; qc-fastq takes a samplesheet, not
    # a FASTQ folder. Neither may be advertised for the demo.
    assert "bacass" not in guide
    assert "qc-fastq" not in guide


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
