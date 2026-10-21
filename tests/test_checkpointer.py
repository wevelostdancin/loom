"""Tests for the SqliteSaver factory (T0.11, tech-spec §2.2 / §11)."""

from __future__ import annotations

from langchain_core.messages import AIMessage
from langgraph.checkpoint.sqlite import SqliteSaver

from loom.core.agent_graph import build_graph, run
from loom.server.checkpointer import make_checkpointer
from tests.conftest import FakeLLM


def _execute_fn(code: str, timeout_s: int):
    raise AssertionError("execute node must not run in this test")


def _passthrough(state):
    """Stage no-op (T14: build_graph stage fns are required now)."""
    return state


def test_make_checkpointer_returns_setup_saver(tmp_path) -> None:
    saver = make_checkpointer(str(tmp_path / "cp.db"))
    assert isinstance(saver, SqliteSaver)


def test_state_survives_restart(tmp_path) -> None:
    """Run a mini cycle, then restore state from a fresh checkpointer (§2.2)."""
    db = str(tmp_path / "cp.db")
    llm = FakeLLM([AIMessage(content="<solution>done</solution>")])

    graph = build_graph(
        llm,
        system_prompt="test",
        execute_fn=_execute_fn,
        run_pipeline_fn=_passthrough,
        select_pipeline_fn=_passthrough,
        plan_fn=_passthrough,
        prepare_params_fn=_passthrough,
        interpret_fn=_passthrough,
        checkpointer=make_checkpointer(db),
    )
    session_id = "sess-restart-1"
    list(run(graph, session_id, "analyse the data"))  # drain the stream

    # "Restart": brand-new graph + checkpointer on the same sqlite file.
    graph2 = build_graph(
        FakeLLM([AIMessage(content="<solution>done</solution>")]),
        system_prompt="test",
        execute_fn=_execute_fn,
        run_pipeline_fn=_passthrough,
        select_pipeline_fn=_passthrough,
        plan_fn=_passthrough,
        prepare_params_fn=_passthrough,
        interpret_fn=_passthrough,
        checkpointer=make_checkpointer(db),
    )
    snapshot = graph2.get_state({"configurable": {"thread_id": session_id}})
    assert snapshot.values["messages"], "checkpointed state must be restored"
    contents = [str(m.content) for m in snapshot.values["messages"]]
    assert any("analyse the data" in c for c in contents)
    assert any("<solution>done</solution>" in c for c in contents)
