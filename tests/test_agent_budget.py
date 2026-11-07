"""Cost guard: reservation before a model call, settlement after it."""

from __future__ import annotations

import pytest

from loom.agent.budget import Budget, BudgetExceeded
from loom.agent.loop import ModelDecision, run_loop
from loom.agent.tools.base import ToolRegistry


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
