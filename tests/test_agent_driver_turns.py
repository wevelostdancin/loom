"""The agent driver's turn boundaries: settings, kernels, report and wiring.

A drive is one turn of a long conversation. These probes pin what must survive
a boundary (the Python kernels), what the decider must receive from the
deployment (the fallback chain and the context window), what an answer-only
Explore session still owes the reader (its research report) and how the tool
wiring reaches the session (workspace and environment roots).
"""

from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from loom.agent.loop import ModelDecision
from loom.agent.tools.base import ToolRegistry
from loom.corpus.models import Claim
from loom.corpus.service import attach_claim, attach_entity, update_hypothesis
from loom.server.api import create_app
from tests.test_runner_agent import make_service, seed

#: Every field a closing status must carry (loom.corpus.service).
STATISTICS = {
    "test": "Welch t-test",
    "n": 12,
    "effect_size": -1.8,
    "p_value": 0.004,
    "padj": 0.012,
    "confounders_checked": ["batch", "library depth"],
    "negative_control": "shuffled labels gave no enrichment",
}


def _explore_session(store, task: str = "обзор литературы") -> None:
    store.create_session("s1", source="test", task_text=task, mode="explore", agent_mode="explore")


def _closed_hypothesis(store, text: str = "H1: суберин растёт при засухе") -> str:
    note = attach_entity(
        store,
        "experiment_note",
        {"text": "suberin rose 3.1x (p=0.004)", "run_id": "run-1"},
        session_id="s1",
    )
    hypothesis = attach_entity(store, "hypothesis", {"text": text}, session_id="s1")
    update_hypothesis(
        store,
        hypothesis,
        status="supported",
        evidence_ids=[note],
        statistics=STATISTICS,
        session_id="s1",
    )
    return hypothesis


def test_the_decider_receives_the_fallback_chain_and_the_context_window(
    tmp_path: Path, monkeypatch
) -> None:
    """The deployment settings must reach ChatModelDecider, not its defaults."""
    _config, store, service = make_service(
        tmp_path,
        agent_model_fallback="backup-one, backup-two",
        agent_context_tokens=64_000,
    )
    store.create_session("s1", source="test", task_text="x", mode="explore", agent_mode="auto")
    built: list[str | None] = []

    class _Model:
        def bind_tools(self, tools):
            return self

    def fake_get_llm(**kwargs):
        built.append(kwargs.get("model"))
        return _Model()

    monkeypatch.setattr("loom.llm.factory.get_llm", fake_get_llm)
    try:
        decider = service._build_decider("s1", "task", ToolRegistry())

        assert decider._fallbacks == ("backup-one", "backup-two")
        assert decider._context_tokens == 64_000
        # The factory resolves a fallback name through the same get_llm the
        # primary model came from, with this session's config.
        assert decider._model_factory("backup-one") is not None
        assert built == [None, "backup-one"]
    finally:
        service.shutdown()


def test_a_variable_survives_the_ask_user_pause(tmp_path: Path, monkeypatch) -> None:
    """The session kernel is not closed at a turn boundary.

    ask_user ends the drive and the answer starts another one; the dataframe
    (here a variable) the first turn defined must still be there.
    """
    config, store, service = make_service(tmp_path)
    seed(config, store, tmp_path)
    decisions = iter(
        [
            ModelDecision(
                thought="посчитаю",
                tool="run_python",
                arguments={"code": "kept = 41 + 1"},
                tool_call_id="call_py1",
            ),
            ModelDecision(
                thought="уточню",
                tool="ask_user",
                arguments={"questions": [{"question": "Продолжать?"}]},
                tool_call_id="call_q",
            ),
            ModelDecision(
                thought="проверю",
                tool="run_python",
                arguments={"code": 'print(f"kept={kept}")'},
                tool_call_id="call_py2",
            ),
            ModelDecision(thought="готово", final="готово"),
        ]
    )

    def decide(observations):
        decision = next(decisions)
        if decision.tool and decision.tool_call_id:
            # The decider normally persists the assistant turn; this scripted
            # one must too, or the answer has no durable call to land on.
            from loom.agent.transcript import ASSISTANT, TranscriptEntry, TranscriptStore

            TranscriptStore(store).append(
                "s1",
                TranscriptEntry(
                    role=ASSISTANT,
                    content=decision.thought,
                    tool_calls=(
                        {
                            "id": decision.tool_call_id,
                            "name": decision.tool,
                            "args": dict(decision.arguments),
                        },
                    ),
                ),
            )
        return decision

    monkeypatch.setattr(service, "_build_decider", lambda *args, **kwargs: decide)
    try:
        service._execute_inner("s1", "start")
        session = store.get_session("s1")
        assert session is not None and session["status"] == "waiting_hitl"

        service.approve("s1", "agent_question", {"answers": {"q0": "да"}})
        service.wait("s1", timeout=30)
    finally:
        service.shutdown()

    from loom.agent.transcript import TOOL, TranscriptStore

    session = store.get_session("s1")
    assert session is not None and session["status"] == "done"
    answers = [entry.content for entry in TranscriptStore(store).load("s1") if entry.role == TOOL]
    assert any("kept=42" in text for text in answers), answers


def test_an_answer_only_explore_session_stores_its_research_report(
    tmp_path: Path, monkeypatch
) -> None:
    """Read papers, close a hypothesis, answer: the corpus becomes a report."""
    config, store, service = make_service(tmp_path)
    _explore_session(store, "Что известно о суберине корня?")
    paper = attach_entity(
        store,
        "paper",
        {
            "title": "Suberin and drought",
            "authors": ("Ivanova A.", "Petrov B."),
            "year": 2021,
            "abstract": "Root suberin correlates with drought tolerance.",
            "pmcid": "PMC2000001",
            "pmid": "31729706",
        },
        session_id="s1",
    )
    attach_claim(
        store,
        Claim(
            text="Suberin deposition rose under drought.",
            paper_id=paper,
            locator="section:Methods#p1",
            quote="We observed a 3.1x rise in suberin.",
        ),
        session_id="s1",
    )
    _closed_hypothesis(store)
    # The cold-context critic approved what is closed; without it the terminal
    # gate refuses the done (pinned in test_agent_critic).
    store.set_fact(
        "s1", "critic_review", {"text": "VERDICT: PASS", "reviewed": True, "verdict": "pass"}
    )
    monkeypatch.setattr(
        service,
        "_build_decider",
        lambda *args, **kwargs: (
            lambda observations: ModelDecision(
                thought="готово", final="Синтез: суберин связан с засухоустойчивостью [C1]."
            )
        ),
    )
    try:
        service._execute_inner("s1", "start")
    finally:
        service.shutdown()

    session = store.get_session("s1")
    assert session is not None and session["status"] == "done"
    client = TestClient(create_app(config))
    response = client.get("/sessions/s1/report")
    assert response.status_code == 200, response.text
    assert "[C1]" in response.text
    assert "PMC2000001" in response.text
    assert "section:Methods#p1" in response.text


def test_the_reference_tools_get_the_workspace_and_its_read_root(
    tmp_path: Path, monkeypatch
) -> None:
    """pin_reference must be able to read the file the agent just wrote."""
    from loom.server import agent_driver

    captured: dict = {}
    original = agent_driver.ReferenceTools

    class _Spy(original):
        def __init__(self, **kwargs):
            captured.update(kwargs)
            super().__init__(**kwargs)

    monkeypatch.setattr(agent_driver, "ReferenceTools", _Spy)
    config, store, service = make_service(tmp_path)
    data_dir = Path(seed(config, store, tmp_path))
    monkeypatch.setattr(
        service,
        "_build_decider",
        lambda *args, **kwargs: (
            lambda observations: ModelDecision(thought="готово", final="готово")
        ),
    )
    try:
        service._execute_inner("s1", "start")
    finally:
        service.shutdown()

    workspace = Path(config.artifact_root) / "s1" / "workspace"
    assert captured["workspace"] == workspace
    assert captured["read_roots"][0] == workspace
    assert data_dir in {Path(root) for root in captured["read_roots"]}


def test_the_agent_step_runner_gets_the_environment_root(tmp_path: Path, monkeypatch) -> None:
    """A step that names env=<name> resolves it under <artifact_root>/envs."""
    from loom.server import manifest_driver

    captured: dict = {}

    class _SpyRunner:
        def __init__(self, *args, **kwargs):
            captured.update(kwargs)

    monkeypatch.setattr(manifest_driver, "NextflowStepRunner", _SpyRunner)
    config, store, service = make_service(tmp_path)
    store.create_session("s1", source="test", task_text="x", mode="explore", agent_mode="auto")
    try:
        service.recovery_plan_service("s1")
    finally:
        service.shutdown()

    assert captured["env_root"] == Path(config.artifact_root) / "envs"


def test_a_notebook_tool_borrows_the_session_kernel_map(tmp_path: Path) -> None:
    """The wrapper must not close kernels the session owns."""
    from loom.agent.tools.notebook import NotebookTools
    from loom.core.execution import ExecutionContext
    from loom.core.sandbox import SandboxPolicy

    policy = SandboxPolicy(workspace=tmp_path)
    contexts = {tmp_path / "experiment.ipynb": ExecutionContext(policy)}
    borrowed = NotebookTools(
        workspace=tmp_path,
        sandbox_factory=lambda: ExecutionContext(policy),
        contexts=contexts,
    )
    owned = NotebookTools(
        workspace=tmp_path,
        sandbox_factory=lambda: ExecutionContext(policy),
    )
    owned._contexts[tmp_path / "own.ipynb"] = ExecutionContext(policy)

    borrowed.close()
    assert list(contexts) == [tmp_path / "experiment.ipynb"]  # the session keeps it

    owned.close()
    assert owned._contexts == {}
