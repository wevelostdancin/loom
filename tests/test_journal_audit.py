"""Durable-journal audit gaps (I1/I2): what the operator must be able to audit.

The decisions table is the durable journal behind the RO-Crate: every mutating
or shell call must leave its exact command there, and a PTC sub-call must leave
its true outcome — not a guess from the observation text.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from loom.agent.budget import Budget
from loom.agent.loop import ModelDecision
from loom.agent.session import run_agent_session
from loom.agent.tools.base import ToolArgs, ToolEffect, ToolRegistry, ToolResult, ToolSpec
from loom.events import EventBus
from loom.provenance.agent_facts import AgentFacts
from loom.provenance.report import render_agent_report
from loom.store import SessionStore
from tests.test_runner_agent import make_service, seed


class BashArgs(ToolArgs):
    command: str


def scripted(decisions: list[ModelDecision]):
    pending = iter(decisions)

    def decide(observations: list[str]) -> ModelDecision:
        return next(pending, decisions[-1])

    return decide


def bash_tool() -> ToolSpec:
    return ToolSpec(
        name="bash",
        description="run a shell command",
        effect=ToolEffect.SHELL,
        args_model=BashArgs,
        run=lambda arguments: ToolResult(ok=True, output="total 0"),
    )


def test_a_shell_command_reaches_the_durable_journal_and_the_report(tmp_path: Path) -> None:
    """I1: _JOURNAL_FIELDS drops arguments — the command must survive anyway."""
    store = SessionStore(str(tmp_path / "loom.db"))
    events = EventBus(store)
    registry = ToolRegistry()
    registry.register(bash_tool())

    run_agent_session(
        store=store,
        events=events,
        session_id="s1",
        workspace=tmp_path,
        budget=Budget(max_steps=5),
        decider=scripted(
            [
                ModelDecision(
                    thought="look around", tool="bash", arguments={"command": "ls -la /data"}
                ),
                ModelDecision(thought="done", final="ok"),
            ]
        ),
        registry=registry,
    )

    rows = store.decisions("s1")
    tool_rows = [row for row in rows if row.get("tool") == "bash"]
    assert tool_rows, rows
    assert any("ls -la /data" in str(row.get("rationale") or "") for row in tool_rows), tool_rows

    text = render_agent_report(
        "s1",
        AgentFacts(session_id="s1", runtime="agent", mode="explore", analysis_performed=False),
        "done",
        mode="explore",
        steps=1,
        decisions=rows,
    )
    assert "ls -la /data" in text
    # The model's free-form thought is still not a fact of the report.
    assert "look around" not in text


@pytest.mark.slow
def test_a_ptc_deny_from_the_sandbox_is_journaled_as_an_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """I2: a denied tools.* call is an error outcome, never a guessed ok."""
    config, store, service = make_service(tmp_path)
    seed(config, store, tmp_path)
    decisions = iter(
        [
            ModelDecision(
                thought="песочница",
                tool="run_python",
                arguments={
                    "code": (
                        "try:\n"
                        "    tools.write_file(path='/etc/passwd', content='x')\n"
                        "except ToolCallError as exc:\n"
                        "    print('DENIED:', exc)"
                    )
                },
            ),
            ModelDecision(thought="готово", final="done"),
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

    ptc_rows = [row for row in store.decisions("s1") if row.get("action") == "ptc_call"]
    assert ptc_rows, store.decisions("s1")
    assert ptc_rows[0]["outcome"] == "error", ptc_rows


def test_the_bus_carries_the_commentary_the_started_call_and_its_result(
    tmp_path: Path,
) -> None:
    """Chat liveness: the turn speaks, the call starts, then its result lands."""
    store = SessionStore(str(tmp_path / "loom.db"))
    events = EventBus(store)
    registry = ToolRegistry()
    registry.register(bash_tool())

    run_agent_session(
        store=store,
        events=events,
        session_id="s1",
        workspace=tmp_path,
        budget=Budget(max_steps=5),
        decider=scripted(
            [
                ModelDecision(
                    thought="посмотрю каталог",
                    tool="bash",
                    arguments={"command": "ls"},
                    tool_call_id="call_1",
                ),
                ModelDecision(thought="done", final="ok"),
            ]
        ),
        registry=registry,
    )

    published = [(event.kind, event.payload) for event in events.replay("s1")]
    kinds = [kind for kind, _payload in published]
    # The words reach the stream before the tool starts, and the start before
    # the result: the SPA never has to blank the text it already showed.
    assert kinds.index("assistant") < kinds.index("tool_started") < kinds.index("agent_step")
    assert next(payload for kind, payload in published if kind == "assistant") == {
        "text": "посмотрю каталог"
    }
    assert next(payload for kind, payload in published if kind == "tool_started") == {
        "call_id": "call_1",
        "tool": "bash",
        "arguments": {"command": "ls"},
        "rationale": "посмотрю каталог",
        "thinking": "",
    }
    result = next(
        payload
        for kind, payload in published
        if kind == "agent_step" and payload.get("tool") == "bash"
    )
    assert result["call_id"] == "call_1"
