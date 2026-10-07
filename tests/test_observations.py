"""Tests for the StageResult contract and the centralized renderer (plan §2.1)."""

import json

import pytest

from loom.core.observations import (
    STAGES,
    STATUSES,
    StageResult,
    render_stage_observation,
)


def make_result(**overrides):
    """A valid StageResult with overridable fields."""
    kwargs = {
        "stage": "run",
        "status": "ok",
        "summary": {"run_id": "r1", "exit_code": 0},
        "artifacts": {"work_dir": "/tmp/r1"},
        "escalation_hint": None,
    }
    kwargs.update(overrides)
    return StageResult(**kwargs)


def observation_payload(rendered: str) -> dict:
    """Unwrap ``<observation>...</observation>`` and parse the JSON body."""
    assert rendered.startswith("<observation>"), rendered
    assert rendered.endswith("</observation>"), rendered
    return json.loads(rendered.removeprefix("<observation>").removesuffix("</observation>"))


# --- StageResult contract -----------------------------------------------------


class TestStageResultContract:
    def test_rejects_unknown_stage(self) -> None:
        with pytest.raises(ValueError, match="stage"):
            StageResult(stage="select", status="ok", summary={})

    def test_rejects_unknown_status(self) -> None:
        with pytest.raises(ValueError, match="status"):
            StageResult(stage="run", status="great", summary={})

    def test_allows_all_documented_stages_and_statuses(self) -> None:
        for stage in STAGES:
            for status in STATUSES:
                result = StageResult(stage=stage, status=status, summary={})
                assert result.stage == stage
                assert result.status == status

    def test_defaults(self) -> None:
        result = StageResult(stage="plan", status="ok", summary={"a": 1})
        assert result.artifacts == {}
        assert result.escalation_hint is None


# --- centralized renderer -----------------------------------------------------


class TestRenderStageObservation:
    def test_wrapped_json_shape(self) -> None:
        rendered = render_stage_observation(make_result())

        payload = observation_payload(rendered)
        assert payload["stage"] == "run"
        assert payload["status"] == "ok"
        assert payload["summary"] == {"run_id": "r1", "exit_code": 0}
        assert payload["artifacts"] == {"work_dir": "/tmp/r1"}
        assert payload["escalation_hint"] is None

    def test_single_line_even_with_multiline_summary(self) -> None:
        rendered = render_stage_observation(make_result(summary={"report": "a\nb\nc"}))

        assert "\n" not in rendered

    def test_deterministic(self) -> None:
        first = render_stage_observation(make_result())
        second = render_stage_observation(make_result())

        assert first == second

    def test_failure_summary_is_bounded_and_json(self) -> None:
        """Plan §1.2 guarantee via the renderer: compact JSON, no log text."""
        log_tail = "Cannot allocate memory\nKilled\nat org.nextflow..."
        payload = {
            "type": "pipeline_failure",
            "error_class": "oom",
            "exit_code": 137,
            "interventions": [{"strategy": "oom", "action": {"memory_gb": 64}}],
            "suggested_next": "manual_review",
            "raw_log_path": "/tmp/r1/runner.log",
        }

        rendered = render_stage_observation(
            make_result(status="failed", summary=payload, escalation_hint="manual_review")
        )

        assert len(rendered) < 2000  # same bound as the Phase 1 observation
        body = observation_payload(rendered)
        assert body["status"] == "failed"
        assert body["summary"]["type"] == "pipeline_failure"
        assert body["summary"]["error_class"] == "oom"
        assert log_tail not in rendered
