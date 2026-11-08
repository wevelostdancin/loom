"""Semantic failure search: a failure is remembered and recalled.

The point of the feature is that the second dataset with the same
incompatibility does not have to rediscover it. These tests pin the
properties that make that true: a signature stable across paths and pids,
redaction before anything is stored, dedupe of a repeat, a recall that is not
evicted by ordinary memories, and the hint reaching the model through the
tool result.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager

from loom.agent.memory import collect_prompt_memories
from loom.agent.tools.pipeline import PipelineTools
from loom.execution.models import PlanRun, PlanStatus, StepRun, StepStatus
from loom.healing.patterns import (
    FAILURE_KIND,
    failure_facts,
    failure_signature,
    recall_failures,
    record_failure,
)
from loom.server.store import SessionStore


def _facts(**overrides):
    base = {
        "pipeline": "rnaseq-de-rice",
        "error_class": "runner_failed",
        "exit_code": 137,
        "error": "process killed",
        "log_tail": "step 1\nERROR: java.lang.OutOfMemoryError: Java heap space\n",
    }
    base.update(overrides)
    return failure_facts(**base)


@contextmanager
def _store(tmp_path) -> Iterator[SessionStore]:
    store = SessionStore(str(tmp_path / "loom.db"))
    try:
        yield store
    finally:
        store.close()


def test_the_signature_uses_the_line_that_names_the_cause() -> None:
    facts = _facts()

    assert "OutOfMemoryError" in facts["log_line"]
    # Same failure, different timings and work dirs: the same signature.
    assert failure_signature(facts) == failure_signature(
        _facts(log_tail="step 9\nERROR: java.lang.OutOfMemoryError: Java heap space\n")
    )
    # A different cause is a different signature.
    assert failure_signature(facts) != failure_signature(
        _facts(log_tail="ERROR: reference not found: GRCh38.fa")
    )


def test_paths_and_pids_are_redacted_before_storage() -> None:
    """One researcher's dataset path must not travel into shared memory."""
    first = failure_facts(
        pipeline="rnaseq",
        error_class="runner_failed",
        exit_code=1,
        log_tail="ERROR: NoSuchFileException: /Users/alice/data/patient42/a.bam pid 4242",
    )
    second = failure_facts(
        pipeline="rnaseq",
        error_class="runner_failed",
        exit_code=1,
        log_tail="ERROR: NoSuchFileException: /home/bob/run7/b.bam pid 999",
    )

    assert "/Users/alice" not in first["log_line"]
    assert "<path>" in first["log_line"]
    # Redaction is what makes the signature stable across datasets.
    assert failure_signature(first) == failure_signature(second)


def test_the_fallback_line_is_the_last_one_without_an_error_word() -> None:
    facts = _facts(log_tail="step 1\nstep 2\nfinal line\n")

    assert facts["log_line"] == "final line"


def test_a_failure_is_recorded_and_recalled_with_its_fix(tmp_path) -> None:
    with _store(tmp_path) as store:
        first = _facts(error_class="oom", log_tail="ERROR: Cannot allocate memory")
        memory_id = record_failure(
            store,
            first,
            session_id="s1",
            interventions=[{"strategy": "oom"}, {"strategy": "missing_index"}],
        )
        assert memory_id is not None

        recalled = recall_failures(store, _facts(pipeline="rnaseq-de-rice"))

        assert recalled, "a past failure must be recalled"
        assert recalled[0]["signature"] == failure_signature(first)
        assert recalled[0]["fix"] == ["oom", "missing_index"]


def test_a_repeat_is_not_stored_twice(tmp_path) -> None:
    """A retried lineage must not write the same lesson on every attempt."""
    with _store(tmp_path) as store:
        facts = _facts(error_class="oom", log_tail="ERROR: Cannot allocate memory")

        assert record_failure(store, facts) is not None
        assert record_failure(store, facts) is None
        with store.locked() as conn:
            count = conn.execute(
                "SELECT COUNT(*) FROM memories WHERE kind = ?", (FAILURE_KIND,)
            ).fetchone()[0]
        assert count == 1


def test_the_current_failure_is_not_recalled_back_at_the_model(tmp_path) -> None:
    with _store(tmp_path) as store:
        facts = _facts(error_class="oom", log_tail="ERROR: Cannot allocate memory")
        record_failure(store, facts)
        # A different failure of the same class is recalled.
        other = _facts(error_class="oom", log_tail="ERROR: Java heap space")
        record_failure(store, other)

        recalled = recall_failures(store, facts)

        assert [item["signature"] for item in recalled] == [failure_signature(other)]


def test_ordinary_memories_do_not_evict_a_failure_pattern(tmp_path) -> None:
    """The kind filter runs in SQL: ranking of other kinds cannot hide it."""
    with _store(tmp_path) as store:
        pattern = _facts(error_class="oom", log_tail="ERROR: Cannot allocate memory")
        record_failure(store, pattern)
        for index in range(20):
            store.add_memory(
                f"dataset_lesson runner_failed rnaseq oom {index} Cannot allocate memory",
                "dataset_lesson",
            )

        recalled = recall_failures(store, _facts(error_class="other"))

        assert [item["signature"] for item in recalled] == [failure_signature(pattern)]


def test_failure_patterns_are_not_injected_into_a_foreign_prompt(tmp_path) -> None:
    """Another session's pipeline diagnostics stay out of Remembered context."""
    with _store(tmp_path) as store:
        record_failure(store, _facts(error_class="oom"), session_id="s1")
        store.add_memory("the lab uses GRCh38 for rice", "domain_insight")

        block = collect_prompt_memories(store, "runner_failed rnaseq GRCh38")

        assert "GRCh38" in block
        assert FAILURE_KIND not in block


def test_a_malformed_pattern_row_is_skipped(tmp_path) -> None:
    with _store(tmp_path) as store:
        store.add_memory("runner_failed rnaseq oom", FAILURE_KIND)

        assert recall_failures(store, _facts()) == []


def test_a_broken_store_costs_the_hint_not_the_run() -> None:
    class BrokenStore:
        def search_memories(self, *args, **kwargs):
            raise RuntimeError("database is locked")

        def add_memory(self, *args, **kwargs):
            raise RuntimeError("database is locked")

    facts = _facts()

    assert recall_failures(BrokenStore(), facts) == []
    assert record_failure(BrokenStore(), facts) is None


def _run() -> PlanRun:
    return PlanRun(
        run_id="run-1",
        plan_id="plan-" + "a" * 64,
        revision=1,
        session_id="s1",
        status=PlanStatus.FAILED,
        steps=(
            StepRun(
                step_id="rnaseq",
                status=StepStatus.FAILED,
                run_id="run-1",
                exit_code=137,
                error_code="runner_failed",
                error="killed",
            ),
        ),
    )


def test_a_failed_plan_carries_the_hint_in_its_error_text() -> None:
    """The model reads the error sentence: the hint must be in it."""
    seen: list[dict] = []

    def on_failure(facts: dict) -> list[dict]:
        seen.append(facts)
        return [{"error_class": "oom", "fix": ["oom"]}]

    tools = PipelineTools(plan_service=None, on_failure=on_failure)  # type: ignore[arg-type]

    result = tools._plan_result(_run(), [])

    assert result.ok is False
    assert "seen before" in (result.error or "")
    assert "fix: oom" in (result.error or "")
    assert seen and seen[0]["error_class"] == "runner_failed"
    assert seen[0]["exit_code"] == 137


def test_the_strategies_of_this_attempt_are_remembered(tmp_path) -> None:
    """A recall is only useful if it says what was already tried."""
    seen: list[dict] = []

    def on_failure(facts: dict) -> list[dict]:
        seen.append(facts)
        return []

    tools = PipelineTools(plan_service=None, on_failure=on_failure)  # type: ignore[arg-type]
    interventions = [
        {"strategy": "oom", "before": {"run_id": "run-1"}},
        {"strategy": "missing_index", "before": {"run_id": "other"}},
    ]

    tools._plan_result(_run(), interventions)

    assert [item["strategy"] for item in seen[0]["interventions"]] == ["oom"]


def test_a_failure_without_a_strategy_tells_the_agent_to_diagnose_first() -> None:
    """An unmatched failure must not invite an identical retry."""
    tools = PipelineTools(plan_service=None)  # type: ignore[arg-type]

    result = tools._plan_result(_run(), [])

    assert result.ok is False
    assert "no automatic repair matched" in (result.error or "")
    assert "subagent" in (result.error or "")


def test_a_repaired_failure_does_not_ask_for_diagnostics() -> None:
    tools = PipelineTools(plan_service=None)  # type: ignore[arg-type]
    interventions = [{"strategy": "oom", "before": {"run_id": "run-1"}}]

    result = tools._plan_result(_run(), interventions)

    assert "no automatic repair matched" not in (result.error or "")
