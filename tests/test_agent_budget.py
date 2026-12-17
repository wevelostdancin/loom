"""Cost guard: reservation before a model call, settlement after it."""

from __future__ import annotations

import pytest
from hypothesis import given
from hypothesis import strategies as st

from loom.agent.budget import Budget, BudgetExceeded
from loom.agent.loop import ModelDecision, run_loop
from loom.agent.tools.base import ToolRegistry

_MONEY = st.floats(min_value=0.0, max_value=1_000.0, allow_nan=False, allow_infinity=False)


def test_a_reservation_holds_money_before_the_call() -> None:
    budget = Budget(max_usd=1.0)

    reserved = budget.reserve(0.4)

    assert reserved == 0.4
    assert budget.reserved_usd == 0.4
    assert budget.spent_usd == 0.0


def test_a_second_reservation_cannot_overspend_the_cap() -> None:
    budget = Budget(max_usd=1.0, spent_usd=0.7)

    budget.reserve(0.2)

    with pytest.raises(BudgetExceeded, match="cost budget exhausted"):
        budget.reserve(0.2)


def test_settlement_releases_the_hold_and_charges_the_actual() -> None:
    budget = Budget(max_usd=1.0)

    reserved = budget.reserve(0.5)
    budget.settle(reserved, 0.2)

    assert budget.reserved_usd == 0.0
    assert budget.spent_usd == 0.2


def test_the_loop_refuses_to_call_the_model_when_the_estimate_exceeds_the_cap() -> None:
    called: list[bool] = []

    def decide(observations):
        called.append(True)
        return ModelDecision(thought="done", final="done")

    run = run_loop(
        decide=decide,
        registry=ToolRegistry(),
        budget=Budget(max_usd=1.0),
        estimate_cost=lambda: 2.0,
    )

    assert run.stop.value == "budget"
    assert called == []
    assert "cost budget exhausted" in run.reason


def test_the_loop_charges_the_actual_cost_once() -> None:
    decisions = iter(
        [
            ModelDecision(thought="one", final="done", cost_usd=0.3),
        ]
    )
    budget = Budget(max_usd=1.0)

    run = run_loop(
        decide=lambda observations: next(decisions),
        registry=ToolRegistry(),
        budget=budget,
        estimate_cost=lambda: 0.1,
    )

    assert run.stop.value == "final"
    assert budget.spent_usd == 0.3
    assert budget.reserved_usd == 0.0
    assert budget.steps == 1


def test_an_unlimited_budget_never_refuses_but_keeps_counting() -> None:
    budget = Budget(
        max_usd=0.0,
        max_steps=0,
        max_tool_calls=0,
        max_wall_minutes=0.0,
        steps=10_000,
        tool_calls=10_000,
        spent_usd=1_000.0,
    )

    budget.check()

    reserved = budget.reserve(500.0)
    budget.settle(reserved, 250.0)
    assert budget.reserved_usd == 0.0
    assert budget.spent_usd == 1_250.0


def test_the_loop_spends_past_the_old_cap_when_the_budget_is_unlimited(tmp_path) -> None:
    """0 = unlimited: cost is a report, not a gate (spec §2.2)."""
    from pathlib import Path

    from loom.agent.tools.files import WorkspaceFiles

    decisions = [
        ModelDecision(
            thought=f"шаг {step}",
            tool="write_file",
            arguments={"path": f"f{step}.txt", "content": "x"},
            cost_usd=0.6,
        )
        for step in range(5)
    ] + [ModelDecision(thought="done", final="готово", cost_usd=0.6)]
    calls = {"n": 0}

    def decide(observations):
        index = calls["n"]
        calls["n"] += 1
        return decisions[min(index, len(decisions) - 1)]

    registry = ToolRegistry()
    WorkspaceFiles(Path(tmp_path)).register(registry)
    budget = Budget(max_usd=0.0, max_steps=0, max_tool_calls=0, max_wall_minutes=0.0)

    run = run_loop(
        decide=decide,
        registry=registry,
        budget=budget,
        estimate_cost=lambda: 0.5,
    )

    # Six paid calls and five tool calls: more than the old $2 cap and past the
    # old step counts, and the session is not stopped by any budget.
    assert run.stop.value == "final"
    assert run.steps == 6
    assert budget.spent_usd == 3.6
    assert budget.reserved_usd == 0.0
    assert budget.tool_calls == 5


def test_the_anti_loop_guards_stay_on_when_the_budget_is_unlimited(tmp_path) -> None:
    from pathlib import Path

    from loom.agent.tools.files import WorkspaceFiles

    registry = ToolRegistry()
    WorkspaceFiles(Path(tmp_path)).register(registry)
    budget = Budget(max_usd=0.0, max_steps=0, max_tool_calls=0, max_wall_minutes=0.0)

    run = run_loop(
        decide=lambda observations: ModelDecision(
            thought="again", tool="list_dir", arguments={"path": "."}
        ),
        registry=registry,
        budget=budget,
        max_repeats=2,
    )

    assert run.stop.value == "loop"


@given(_MONEY, _MONEY, _MONEY)
def test_reserve_holds_or_refuses_without_overspending(
    max_usd: float, spent_usd: float, requested: float
) -> None:
    budget = Budget(max_usd=max_usd, spent_usd=spent_usd)
    try:
        budget.reserve(requested)
    except BudgetExceeded:
        assert requested > 0.0 and max_usd > 0.0
        assert budget.reserved_usd == 0.0
        assert spent_usd + requested > max_usd
    else:
        if requested > 0.0:
            assert budget.reserved_usd == requested
            if max_usd > 0.0:
                assert spent_usd + budget.reserved_usd <= max_usd + 1e-9
        else:
            assert budget.reserved_usd == 0.0


@given(_MONEY, _MONEY, _MONEY, _MONEY)
def test_settle_releases_the_hold_and_charges_only_nonnegative(
    reserved_usd: float, released_usd: float, actual_usd: float, spent_usd: float
) -> None:
    budget = Budget(reserved_usd=reserved_usd, spent_usd=spent_usd)
    budget.settle(released_usd, actual_usd)
    assert budget.reserved_usd == max(0.0, reserved_usd - max(0.0, released_usd))
    assert budget.spent_usd == spent_usd + max(0.0, actual_usd)
