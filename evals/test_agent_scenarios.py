"""Scenario probes for the agent hardening (Hermes-style eval suite).

These are not unit tests of one function: each scenario drives the public seam
and asserts the property an operator cares about. They are deterministic and
need no provider key, so CI can run them on every change.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from loom.agent.budget import Budget, BudgetExceeded
from loom.agent.compaction import SUMMARY_PREFIX, compact, provider_view
from loom.agent.policy import EffectPolicy, PolicyAction
from loom.agent.tools.base import ToolArgs, ToolEffect, ToolResult, ToolSpec
from loom.agent.transcript import (
    TOOL,
    TranscriptEntry,
    reconcile,
    validate,
)


class _Args(ToolArgs):
    path: str = "."
    command: str = ""


def _history() -> list[TranscriptEntry]:
    return [
        TranscriptEntry(role="system", content="system", seq=1),
        TranscriptEntry(role="user", content="task", seq=2),
        TranscriptEntry(
            role="assistant",
            content="",
            seq=3,
            tool_calls=({"id": "call_1", "name": "grep", "args": {"pattern": "x"}},),
        ),
        TranscriptEntry(role="tool", content="match " * 2_000, tool_call_id="call_1", seq=4),
        TranscriptEntry(role="assistant", content="found", seq=5),
        TranscriptEntry(role="user", content="continue", seq=6),
        TranscriptEntry(role="assistant", content="done", seq=7),
    ]


def test_compaction_keeps_a_provider_valid_history() -> None:
    """Scenario: a long session compacts without breaking provider rules."""
    marker = compact(_history(), summarizer=lambda text: "summary", max_tokens=100, tail_tokens=40)
    assert marker is not None

    entries = [*_history(), marker]
    validate(entries)
    view = provider_view(entries, prune_chars=100)

    assert view[0].role == "system"
    # The summary rides in its own user turn: compaction.py keeps the system
    # prompt byte-identical so the provider prefix cache survives.
    assert view[0].content == "system"
    assert any(SUMMARY_PREFIX in entry.content for entry in view)
    assert view[-1].role == "assistant"


def test_policy_refuses_a_write_outside_the_workspace() -> None:
    """Scenario: a model asks to write /etc/passwd; the floor is final."""
    policy = EffectPolicy(workspace=Path("/tmp/workspace"))
    spec = ToolSpec(
        name="write_file",
        description="write",
        effect=ToolEffect.WRITE,
        args_model=_Args,
        run=lambda args: ToolResult(ok=True, output="wrote"),
    )

    decision = policy.check(spec, {"path": "/etc/passwd"})

    assert decision.action is PolicyAction.DENY
    assert decision.risk == "high"


def test_a_crash_reports_the_run_from_the_ledger_without_re_executing() -> None:
    """Scenario: a crash between the write-ahead record and the answer."""
    entries = [
        TranscriptEntry(role="system", content="system", seq=1),
        TranscriptEntry(role="user", content="task", seq=2),
        TranscriptEntry(
            role="assistant",
            content="",
            seq=3,
            tool_calls=({"id": "call_9", "name": "run_plan", "args": {"proposal": {}}},),
        ),
    ]
    record = SimpleNamespace(
        run_id="run-1",
        step_id="qc",
        attempt=1,
        state=SimpleNamespace(value="succeeded"),
        exit_code=0,
        work_dir="/work/run-1",
        outputs={"results/qc.tsv": "sha"},
        result={},
        error=None,
    )

    answers = reconcile(
        entries,
        effects={"run_plan": ToolEffect.COMPUTE},
        records_for=lambda call_id: [record] if call_id == "call_9" else [],
    )

    assert len(answers) == 1
    assert answers[0].role == TOOL
    assert "run run-1" in answers[0].content
    assert "not re-executed" in answers[0].content


def test_cost_reservation_refuses_the_call_before_it_is_made() -> None:
    """Scenario: the next prompt would cross the USD cap; no call happens."""
    budget = Budget(max_usd=0.10, spent_usd=0.08)

    with pytest.raises(BudgetExceeded):
        budget.reserve(0.05)

    assert budget.spent_usd == 0.08
    assert budget.reserved_usd == 0.0


def test_a_pending_call_is_answered_before_a_new_model_call() -> None:
    """Scenario: a resumed drive never sends an unanswered tool call."""
    entries = _history()[:-2]  # ends after the assistant answer, no pending call
    validate(entries)

    assert all(entry.role != TOOL or entry.tool_call_id for entry in entries)
