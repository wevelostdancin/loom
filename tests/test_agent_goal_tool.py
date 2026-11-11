"""manage_goal: the agent's handle on the goal round-driver (spec §2.4).

The driver lives in :mod:`loom.agent.goals` and the runner's
``_maybe_drive_goal``; this tool is the model-facing seam. The tests bind a
throwaway store and go through ToolRegistry + ToolDispatcher, so the strict
argument contract is exercised exactly as the loop exercises it.
"""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest

from loom.agent import goals
from loom.agent.tools.base import ToolDispatcher, ToolEffect, ToolRegistry, ToolResult
from loom.agent.tools.goal import GoalTools
from loom.server.store import SessionStore


def make_store(tmp_path: Path) -> SessionStore:
    return SessionStore(str(tmp_path / "loom.db"))


def make_registry(store: SessionStore, session_id: str = "s1") -> ToolRegistry:
    registry = ToolRegistry()
    GoalTools(store, session_id).register(registry)
    return registry


def call(registry: ToolRegistry, **arguments: Any) -> ToolResult:
    return ToolDispatcher().run(registry.get("manage_goal"), arguments)


def test_one_manage_goal_tool_is_registered(tmp_path: Path) -> None:
    registry = make_registry(make_store(tmp_path))

    specs = registry.all()
    assert list(specs) == ["manage_goal"]
    spec = specs["manage_goal"]
    assert spec.effect is ToolEffect.COMPUTE
    assert spec.parallel_safe is False
    parameters = registry.specs()[0]["parameters"]
    assert set(parameters["properties"]["action"]["enum"]) == {
        "set",
        "checkpoint",
        "complete",
        "blocked",
        "status",
    }
    assert parameters["required"] == ["action"]


def test_set_starts_a_goal_with_its_criteria(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    registry = make_registry(store)

    result = call(
        registry,
        action="set",
        objective="  найти биомаркеры  ",
        criteria=["QC пройден", "  ", "две гипотезы закрыты"],
        max_rounds=4,
    )

    assert result.ok
    goal = goals.get_goal(store, "s1")
    assert goal is not None
    assert goal["objective"] == "найти биомаркеры"
    assert goal["phase"] == "active"
    assert goal["rounds"] == 0
    assert goal["max_rounds"] == 4
    assert goal["criteria"] == ["QC пройден", "две гипотезы закрыты"]
    assert goal["checkpoints"] == []
    assert json.loads(result.output)["id"] == goal["id"]


def test_set_without_an_objective_is_an_error_not_a_goal(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    registry = make_registry(store)

    result = call(registry, action="set", objective="   ")

    assert result.ok is False
    assert "objective" in (result.error or "")
    assert goals.get_goal(store, "s1") is None


def test_rearming_the_goal_keeps_its_id_rounds_and_checkpoints(
    tmp_path: Path,
) -> None:
    """A second 'set' refines the objective; it never resets the counter."""
    store = make_store(tmp_path)
    registry = make_registry(store)
    call(registry, action="set", objective="первая", criteria=["a"], max_rounds=5)
    call(registry, action="checkpoint", checkpoint="старый шаг")
    first_id = goals.get_goal(store, "s1")["id"]
    goals.take_round(store, "s1")
    goals.take_round(store, "s1")

    result = call(registry, action="set", objective="вторая", criteria=["b"], max_rounds=99)

    assert result.ok
    goal = goals.get_goal(store, "s1")
    assert goal["id"] == first_id  # one active goal, upserted in place
    assert goal["objective"] == "вторая"
    assert goal["criteria"] == ["b"]
    assert [entry["note"] for entry in goal["checkpoints"]] == ["старый шаг"]
    assert goal["rounds"] == 2  # the spent rounds survive the re-arm
    assert goal["max_rounds"] == 5  # and so does the budget
    assert result.data["rounds"] == 2


def test_checkpoints_accumulate_and_survive_a_round_claim(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    registry = make_registry(store)
    call(registry, action="set", objective="цель", max_rounds=3)

    first = call(registry, action="checkpoint", checkpoint="гипотеза A проверена")
    claimed = goals.take_round(store, "s1")
    second = call(registry, action="checkpoint", checkpoint="гипотеза B проверена")

    assert first.ok and second.ok
    assert claimed is not None
    goal = goals.get_goal(store, "s1")
    assert goal["rounds"] == 1  # the claim and the checkpoints coexist
    entries = goal["checkpoints"]
    assert [entry["note"] for entry in entries] == [
        "гипотеза A проверена",
        "гипотеза B проверена",
    ]
    assert [entry["actor"] for entry in entries] == ["agent", "agent"]
    for entry in entries:
        datetime.fromisoformat(entry["at"])  # a real timestamp, not a counter
    assert json.loads(second.output) == entries


def test_an_empty_checkpoint_is_refused(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    registry = make_registry(store)
    call(registry, action="set", objective="цель")

    result = call(registry, action="checkpoint", checkpoint="   ")

    assert result.ok is False
    assert "checkpoint" in (result.error or "")
    assert goals.get_goal(store, "s1")["checkpoints"] == []


def test_checkpoint_without_a_goal_is_refused(tmp_path: Path) -> None:
    result = call(make_registry(make_store(tmp_path)), action="checkpoint", checkpoint="шаг")

    assert result.ok is False
    assert "no goal" in (result.error or "")


def test_status_reports_the_goal_checkpoints_and_spent_rounds(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    registry = make_registry(store)
    call(registry, action="set", objective="цель", criteria=["crit"], max_rounds=5)
    goals.take_round(store, "s1")
    goals.take_round(store, "s1")
    call(registry, action="checkpoint", checkpoint="два раунда позади")

    result = call(registry, action="status")

    assert result.ok
    assert result.data["rounds"] == 2
    assert result.data["max_rounds"] == 5
    assert result.data["goal"]["objective"] == "цель"
    assert result.data["criteria"] == ["crit"]
    assert [entry["note"] for entry in result.data["checkpoints"]] == ["два раунда позади"]
    assert json.loads(result.output)["rounds"] == 2


def test_status_without_a_goal_is_refused(tmp_path: Path) -> None:
    result = call(make_registry(make_store(tmp_path)), action="status")

    assert result.ok is False
    assert "no goal" in (result.error or "")


def test_complete_closes_the_goal_and_a_second_complete_is_a_no_op(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    registry = make_registry(store)
    call(registry, action="set", objective="цель")
    call(registry, action="checkpoint", checkpoint="последняя гипотеза закрыта")
    before = len(store.get_fact_history("s1", "goal_state"))

    first = call(registry, action="complete")
    after_first = len(store.get_fact_history("s1", "goal_state"))
    second = call(registry, action="complete")
    after_second = len(store.get_fact_history("s1", "goal_state"))

    assert first.ok and second.ok
    assert first.data["phase"] == "complete"
    assert second.data == first.data
    assert first.data["checkpoints"][0]["note"] == "последняя гипотеза закрыта"
    assert after_first == before + 1
    assert after_second == after_first  # idempotent: no new audit revision
    assert goals.take_round(store, "s1") is None


def test_complete_without_a_goal_is_refused(tmp_path: Path) -> None:
    result = call(make_registry(make_store(tmp_path)), action="complete")

    assert result.ok is False
    assert "no goal" in (result.error or "")


def test_blocked_stops_the_round_driver(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    registry = make_registry(store)
    call(registry, action="set", objective="цель", max_rounds=10)
    assert goals.take_round(store, "s1") is not None

    result = call(registry, action="blocked", blocked_reason="нужен доступ к закрытой базе")

    assert result.ok
    assert result.data["phase"] == "blocked"
    assert result.data["blocked_reason"]["reason"] == "нужен доступ к закрытой базе"
    assert result.data["blocked_reason"]["actor"] == "agent"
    assert result.data["rounds"] == 1  # the spent round survives the block
    assert goals.take_round(store, "s1") is None  # the driver stops here
    assert goals.get_goal(store, "s1")["phase"] == "blocked"


def test_blocked_is_a_goal_phase_that_claims_no_round(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    goals.set_active(store, "s1", "цель", max_rounds=5)
    goals.block(store, "s1", "нужен человек")

    assert "blocked" in goals.GOAL_PHASES
    assert goals.take_round(store, "s1") is None


def test_blocked_requires_a_reason_and_a_goal(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    registry = make_registry(store)

    no_goal = call(registry, action="blocked", blocked_reason="нужен человек")
    call(registry, action="set", objective="цель")
    empty = call(registry, action="blocked", blocked_reason="   ")

    assert no_goal.ok is False and "no goal" in (no_goal.error or "")
    assert empty.ok is False and "reason" in (empty.error or "")
    assert goals.get_goal(store, "s1")["phase"] == "active"


def test_a_blocked_goal_can_be_completed_by_a_human_decision(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    registry = make_registry(store)
    call(registry, action="set", objective="цель")
    call(registry, action="blocked", blocked_reason="нужен человек")

    result = call(registry, action="complete")

    assert result.ok
    assert goals.get_goal(store, "s1")["phase"] == "complete"
    assert goals.take_round(store, "s1") is None


def test_unknown_action_and_extra_arguments_are_refused_by_the_schema(
    tmp_path: Path,
) -> None:
    store = make_store(tmp_path)
    registry = make_registry(store)

    unknown = call(registry, action="restart")
    extra = call(registry, action="status", command="rm -rf /")

    assert unknown.ok is False and unknown.error_code == "invalid_arguments"
    assert extra.ok is False and extra.error_code == "invalid_arguments"
    assert goals.get_goal(store, "s1") is None


def test_an_unknown_action_handed_straight_to_the_handler_is_a_result(tmp_path: Path) -> None:
    tools = GoalTools(make_store(tmp_path), "s1")

    result = tools.manage_goal({"action": "restart"})

    assert result.ok is False
    assert "unknown action" in (result.error or "")


def test_the_handler_never_raises_even_when_the_store_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = make_store(tmp_path)
    registry = make_registry(store)

    def broken(*_args: Any, **_kwargs: Any) -> int:
        raise RuntimeError("the database is gone")

    monkeypatch.setattr(store, "set_fact", broken)
    result = call(registry, action="set", objective="цель")

    assert result.ok is False
    assert result.error_code == "goal_failed"
