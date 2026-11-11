"""Effect approval resume: the operator decision executes the call once."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

from loom.agent.tools.base import ToolArgs, ToolEffect, ToolRegistry, ToolResult, ToolSpec
from loom.agent.transcript import ASSISTANT, TOOL, TranscriptEntry, TranscriptStore
from tests.test_runner_service import make_service


class _WriteArgs(ToolArgs):
    path: str


def _registry(workspace: Path, ran: list[str]) -> ToolRegistry:
    def write(args):
        target = workspace / args["path"]
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("content", encoding="utf-8")
        ran.append(args["path"])
        return ToolResult(ok=True, output=f"wrote {args['path']}")

    registry = ToolRegistry()
    registry.register(
        ToolSpec(
            name="write_file",
            description="write",
            effect=ToolEffect.WRITE,
            args_model=_WriteArgs,
            run=write,
        )
    )
    return registry


def _transcript(store, tmp_path: Path):
    transcript = TranscriptStore(store)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    transcript.append(
        "s1",
        TranscriptEntry(
            role=ASSISTANT,
            content="",
            tool_calls=({"id": "call_1", "name": "write_file", "args": {"path": "out.txt"}},),
        ),
    )
    return transcript, workspace


def _pending(call_id: str = "call_1") -> dict:
    return {
        "call_id": call_id,
        "tool": "write_file",
        "arguments": {"path": "out.txt"},
    }


def test_approve_executes_the_call_once(tmp_path: Path) -> None:
    _config, store, service, *_ = make_service(tmp_path)
    store.create_session("s1", source="test", runtime="agent")
    transcript, workspace = _transcript(store, tmp_path)
    ran: list[str] = []
    store.set_fact("s1", "effect_approval", {**_pending(), "decision": "approve"})
    entries = transcript.load("s1")
    tools = SimpleNamespace(begin_call=lambda call_id: None)

    resolved = service._resolve_effect_approval(
        "s1", entries, transcript, _registry(workspace, ran), tools, workspace
    )

    assert ran == ["out.txt"]
    assert (workspace / "out.txt").read_text(encoding="utf-8") == "content"
    assert resolved[-1].role == TOOL
    assert "wrote out.txt" in resolved[-1].content
    assert store.get_fact("s1", "effect_approval")["resolved"] is True

    # A second drive must not execute the approved call again.
    service._resolve_effect_approval(
        "s1", resolved, transcript, _registry(workspace, ran), tools, workspace
    )
    assert ran == ["out.txt"]


def test_approve_with_a_session_grant_stores_the_scope(tmp_path: Path) -> None:
    """«На сессию» is a durable grant keyed by the tool's call class."""
    _config, store, service, *_ = make_service(tmp_path)
    store.create_session("s1", source="test", runtime="agent")
    store.update_status("s1", "waiting_hitl")
    store.set_pending("s1", "effect_approval", json.dumps(_pending()))
    submitted: list[tuple] = []
    service._submit = lambda *args, **kwargs: submitted.append(args)  # type: ignore[method-assign]

    service.approve("s1", "effect_approval", {"grant": "session"})

    grants = store.get_fact("s1", "approval_grants") or {}
    assert list(grants) == ["write:workspace"]
    assert grants["write:workspace"]["tool"] == "write_file"
    # The drive was resumed, not left parked.
    assert submitted


def test_reject_appends_a_denial_and_never_runs_the_tool(tmp_path: Path) -> None:
    _config, store, service, *_ = make_service(tmp_path)
    store.create_session("s1", source="test", runtime="agent")
    transcript, workspace = _transcript(store, tmp_path)
    ran: list[str] = []
    store.set_fact(
        "s1",
        "effect_approval",
        {**_pending(), "decision": "reject", "comment": "not now"},
    )
    entries = transcript.load("s1")
    tools = SimpleNamespace(begin_call=lambda call_id: None)

    resolved = service._resolve_effect_approval(
        "s1", entries, transcript, _registry(workspace, ran), tools, workspace
    )

    assert ran == []
    assert resolved[-1].role == TOOL
    assert "denied by operator: not now" in resolved[-1].content
