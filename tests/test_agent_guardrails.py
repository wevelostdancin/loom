"""Failure-classifying guardrails: warn before halt (Hermes pattern)."""

from __future__ import annotations

import pytest

from loom.agent.guardrails import (
    DEFAULT_GUARDRAILS,
    GuardrailAction,
    GuardrailConfig,
    GuardrailKind,
    Guardrails,
    GuardrailThresholds,
)


def test_the_default_ladder_matches_the_documented_thresholds() -> None:
    assert DEFAULT_GUARDRAILS.repeated_action == GuardrailThresholds(2, 4)
    assert DEFAULT_GUARDRAILS.repeated_result == GuardrailThresholds(2, 3)
    assert DEFAULT_GUARDRAILS.no_progress == GuardrailThresholds(2, 3)


def test_thresholds_warn_then_halt_inclusively() -> None:
    thresholds = GuardrailThresholds(warn_at=2, halt_at=4)

    assert thresholds.action_for(1) is None
    assert thresholds.action_for(2) is GuardrailAction.WARN
    assert thresholds.action_for(3) is GuardrailAction.WARN
    assert thresholds.action_for(4) is GuardrailAction.HALT
    assert thresholds.action_for(9) is GuardrailAction.HALT


def test_thresholds_refuse_an_inverted_ladder() -> None:
    with pytest.raises(ValueError):
        GuardrailThresholds(warn_at=0, halt_at=2)
    with pytest.raises(ValueError):
        GuardrailThresholds(warn_at=3, halt_at=3)


def test_a_repeated_action_warns_once_then_halts() -> None:
    guard = Guardrails()

    assert guard.observe_action("h") is None
    warn = guard.observe_action("h")
    assert warn is not None
    assert warn.kind is GuardrailKind.REPEATED_ACTION
    assert warn.action is GuardrailAction.WARN
    assert "change the approach" in warn.reason
    # The warning is spent for the run: the same count never warns twice.
    assert guard.observe_action("h") is None
    halt = guard.observe_action("h")
    assert halt is not None
    assert halt.action is GuardrailAction.HALT
    assert halt.reason == "the same action was repeated 4 times"


def test_a_repeated_result_warns_once_then_halts() -> None:
    guard = Guardrails()

    assert guard.observe_result("same") is None
    warn = guard.observe_result("same")
    assert warn is not None
    assert warn.kind is GuardrailKind.REPEATED_RESULT
    assert warn.action is GuardrailAction.WARN
    halt = guard.observe_result("same")
    assert halt is not None
    assert halt.action is GuardrailAction.HALT
    assert halt.reason == "the same result was repeated 3 times"


def test_idle_steps_warn_at_two_and_halt_at_three() -> None:
    guard = Guardrails()

    assert guard.observe_idle(1) is None
    warn = guard.observe_idle(2)
    assert warn is not None
    assert warn.kind is GuardrailKind.NO_PROGRESS
    assert warn.action is GuardrailAction.WARN
    halt = guard.observe_idle(3)
    assert halt is not None
    assert halt.action is GuardrailAction.HALT
    assert halt.reason == "3 steps in a row produced no new artifacts"


def test_a_new_artifact_rearms_the_counters_but_not_the_warning() -> None:
    guard = Guardrails()
    assert guard.observe_result("same") is None
    assert guard.observe_result("same") is not None  # the once-per-run warning

    guard.reset()

    # The counter restarts, so the halt is not one repeat away any more.
    assert guard.observe_result("same") is None
    # ... but the warning was already spent for this class.
    assert guard.observe_result("same") is None
    halt = guard.observe_result("same")
    assert halt is not None
    assert halt.action is GuardrailAction.HALT


def test_reset_keeps_the_action_that_produced_the_artifact() -> None:
    guard = Guardrails()
    assert guard.observe_action("artifact") is None

    guard.reset(keep_action="artifact")

    # The artifact step itself is the first occurrence of the next stall.
    assert guard.observe_action("artifact") is not None


def test_a_custom_config_is_honoured() -> None:
    config = GuardrailConfig(
        repeated_action=GuardrailThresholds(1, 2),
        repeated_result=GuardrailThresholds(1, 2),
        no_progress=GuardrailThresholds(1, 2),
    )
    guard = Guardrails(config)

    assert guard.observe_action("h") is not None  # warn at 1
    halt = guard.observe_action("h")
    assert halt is not None and halt.action is GuardrailAction.HALT


def test_for_run_never_halts_before_the_legacy_thresholds() -> None:
    guard = Guardrails.for_run(max_repeats=2, no_progress_window=3)

    # The old stop fires on the third occurrence and the fourth idle step; the
    # ladder's halt stays at or after both.
    assert guard.config.repeated_action.halt_at == 4
    assert guard.config.no_progress.halt_at == 4


def test_for_run_follows_a_wider_legacy_threshold() -> None:
    guard = Guardrails.for_run(max_repeats=10, no_progress_window=12)

    assert guard.config.repeated_action.halt_at == 11
    assert guard.config.no_progress.halt_at == 13
