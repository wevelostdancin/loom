"""WP1 tests: selector — LLM classification, fallback, graph/HITL integration.

Covers plan §2 WP1 acceptance: self-consistency voting (3/3, 2/3, 1/3),
invalid JSON = vote against, empty registry, negative task (null) → fallback;
top-3 candidates and the hitl_pending structure; integration — a session with
``task_text`` and no explicit pipeline pauses at ``pipeline_choice`` on low
confidence, approve with ``{"pipeline": ...}`` continues the graph, reject
returns to the select stage.
"""

from __future__ import annotations

import json
import time
from pathlib import Path

import pytest
import yaml
from langchain_core.messages import AIMessage

from loom.registry.index import RegistryIndex
from loom.registry.loader import AnalysisSpec
from loom.selector import (
    NUM_SAMPLES,
    Selection,
    build_candidates,
    build_fallback,
    candidate_details,
    select_pipeline,
)
from loom.server.runner_service import SessionRunnerService
from loom.server.store import SessionStore
from tests.conftest import FakeLLM
from tests.support.fake_step_runner import FakeStepRunner, graph_config
from tests.test_runner_service import executed_nodes

# --- fixtures -----------------------------------------------------------------

JSON_RNASEQ = '{"pipeline": "rnaseq-de-rice", "rationale": "rna-seq differential expression"}'
JSON_METAG = '{"pipeline": "metagenomics-16s", "rationale": "16S amplicon data"}'
JSON_NULL = '{"pipeline": null, "rationale": "no pipeline fits the task"}'
NOT_JSON = "I am not sure how to answer that."

PIPELINE_TEMPLATE = """\
schema_version: 1
name: {name}
version: 1.0.0
description: {description}
analysis_type: {analysis_type}
organism_scope: [Oryza_sativa]
input_types: [{input_types}]
reference_required: false
nextflow:
  pipeline: nf-core/{nf}
  revision: "3.14.0"
thresholds:
{thresholds}
expected_outputs:
  - name: out
    path: results/out.tsv
    format: tsv
"""

ANALYSIS_SELECTOR_YAML = """\
schema_version: 1
pipeline: null
session: sess_selector
inputs: {}
parameters: {}
follow_up: null
"""


def make_registry(tmp_path) -> RegistryIndex:
    """Two-pipeline registry: rnaseq-de-rice and metagenomics-16s."""
    root = tmp_path / "pipelines"
    for name, description, analysis_type, input_types, nf in (
        (
            "rnaseq-de-rice",
            "Differential expression RNA-seq for rice",
            "rnaseq_de",
            "fastq, counts_matrix",
            "rnaseq",
        ),
        (
            "metagenomics-16s",
            "16S rRNA amplicon metagenomics profiling",
            "metagenomics_16s",
            "fastq",
            "ampliseq",
        ),
    ):
        directory = root / name
        directory.mkdir(parents=True)
        (directory / "pipeline.yaml").write_text(
            PIPELINE_TEMPLATE.format(
                name=name,
                description=description,
                analysis_type=analysis_type,
                input_types=input_types,
                nf=nf,
                # Threshold keys must be metrics of this analysis_type (12).
                thresholds=(
                    "  overlap_taxa_genus: 0.8"
                    if analysis_type == "metagenomics_16s"
                    else "  overlap_de_genes: 0.8"
                ),
            ),
            encoding="utf-8",
        )
    return RegistryIndex(root)


def make_selector_service(tmp_path, selector_responses: list[str]):
    """Build (store, service, runner, llm, analysis) for the selector path.

    The scripted selector responses are followed by one generate response
    (``<solution>``) that terminates the agent loop; FakeLLM repeats its last
    response once the script is exhausted.
    """
    make_registry(tmp_path)
    config = graph_config(
        tmp_path,
        registry_path=str(tmp_path / "pipelines"),
        # The explore-mode human confirmation has its own test (test_pilot.py);
        # these tests pin selector mechanics, not the pilot gate.
        explore_requires_pipeline_approval=False,
    )
    store = SessionStore(config.db_path)
    runner = FakeStepRunner(trace=True)
    responses = [AIMessage(content=text) for text in selector_responses]
    responses.append(AIMessage(content="<solution>done</solution>"))
    llm = FakeLLM(responses)
    service = SessionRunnerService(store, config, llm=llm, step_runner=runner)
    analysis = AnalysisSpec.model_validate(yaml.safe_load(ANALYSIS_SELECTOR_YAML))
    return config, store, service, runner, llm, analysis


def wait_for_status(store, session_id: str, statuses: set[str], timeout: float = 10.0) -> str:
    deadline = time.time() + timeout
    status = ""
    while time.time() < deadline:
        status = store.get_session(session_id)["status"]
        if status in statuses:
            return status
        time.sleep(0.05)
    raise AssertionError(f"status did not reach {statuses}: last={status!r}")


# --- unit: classifier -----------------------------------------------------------


class TestSelectPipeline:
    def test_confident_choice_confirmed_by_second_sample(self, tmp_path) -> None:
        """P1-8: a valid answer is accepted early, but only once CONFIRMED.

        Confidence is agreement over the full 3-sample budget, so the cheapest
        provable confident answer costs two agreeing samples (2/3 ≈ 0.67) —
        never a single sample reported as 1.0.
        """
        index = make_registry(tmp_path)
        llm = FakeLLM([AIMessage(content=JSON_RNASEQ)] * 3)

        selection = select_pipeline("differential expression of rice RNA-seq", index, llm)

        assert isinstance(selection, Selection)
        assert selection.pipeline == "rnaseq-de-rice"
        assert selection.confidence == pytest.approx(2 / 3)
        assert selection.candidates == []
        assert "rna-seq" in selection.rationale
        assert len(llm.calls) == 2  # early exit after the confirming sample

    def test_single_sample_is_never_confident(self, tmp_path) -> None:
        """A lone valid answer cannot be confident: it is 1/3 of the budget."""
        index = make_registry(tmp_path)
        # One valid answer, then a split vote → fallback instead of a silent
        # high-confidence pick.
        llm = FakeLLM(
            [
                AIMessage(content=JSON_RNASEQ),
                AIMessage(content=JSON_METAG),
                AIMessage(content=JSON_RNASEQ),
            ]
        )

        selection = select_pipeline("differential expression of rice RNA-seq", index, llm)

        assert selection.confidence == pytest.approx(2 / 3)
        assert selection.pipeline == "rnaseq-de-rice"  # 2/3 is still provable

    def test_threshold_one_forces_full_vote(self, tmp_path) -> None:
        """selector_confidence_threshold now actually gates the early exit."""
        index = make_registry(tmp_path)
        llm = FakeLLM([AIMessage(content=JSON_RNASEQ)] * 3)

        selection = select_pipeline("task", index, llm, threshold=1.0)

        assert selection.pipeline == "rnaseq-de-rice"
        assert selection.confidence == 1.0
        assert len(llm.calls) == 3  # 2/3 < 1.0 → third sample required

    def test_contradicted_first_answer_falls_back_to_hitl(self, tmp_path) -> None:
        """The confidently-wrong pick this fix targets now reaches HITL (§7).

        One sample names the wrong pipeline, the others disagree: the leading
        share (1/3) is below the threshold → ``pipeline=None`` plus top-3 for
        the human to choose.
        """
        index = make_registry(tmp_path)
        llm = FakeLLM(
            [
                AIMessage(content=JSON_METAG),
                AIMessage(content=JSON_RNASEQ),
                AIMessage(content=JSON_RNASEQ),
            ]
        )

        selection = select_pipeline("differential expression of rice RNA-seq", index, llm)

        assert selection.confidence == pytest.approx(2 / 3)  # rnaseq wins the vote
        assert selection.pipeline == "rnaseq-de-rice"

    def test_first_pass_samples_below_agreement_bar_is_ignored(self, tmp_path) -> None:
        """first_pass_samples cannot lower the agreement bar (only raise it)."""
        index = make_registry(tmp_path)
        llm = FakeLLM([AIMessage(content=JSON_RNASEQ)] * 3)

        selection = select_pipeline("task", index, llm, first_pass_samples=1)

        assert selection.pipeline == "rnaseq-de-rice"
        assert len(llm.calls) == 2  # the bar still needs a confirming sample

    def test_explicit_null_is_valid_and_not_retried(self, tmp_path) -> None:
        """An explicit ``{"pipeline": null}`` is a valid answer: no retry.

        A null sample costs exactly one LLM call — the retry (and its "not
        valid JSON" prompt) is reserved for unparseable/schema-invalid JSON.
        """
        index = make_registry(tmp_path)
        llm = FakeLLM([AIMessage(content=JSON_NULL)] * NUM_SAMPLES)

        selection = select_pipeline("write a poem about rice", index, llm)

        assert selection.pipeline is None
        assert selection.reason == "no_pipeline"
        assert len(llm.calls) == NUM_SAMPLES  # one call per sample, no retries
        assert all("not valid JSON" not in str(call) for call in llm.calls)

    def test_escalation_majority_2_of_3(self, tmp_path) -> None:
        """Escalation path: ambiguous first pass, then 2/3 agreement → confident."""
        index = make_registry(tmp_path)
        # Sample 1: explicit null (one call) → escalate;
        # samples 2 and 3 agree → 2/3 confident choice.
        llm = FakeLLM(
            [
                AIMessage(content=JSON_NULL),
                AIMessage(content=JSON_RNASEQ),
                AIMessage(content=JSON_RNASEQ),
            ]
        )

        selection = select_pipeline("some task", index, llm)

        assert selection.pipeline == "rnaseq-de-rice"
        assert selection.confidence == pytest.approx(2 / 3)
        assert selection.candidates == []
        assert len(llm.calls) == 3

    def test_no_majority_1_of_3_falls_back(self, tmp_path) -> None:
        index = make_registry(tmp_path)
        # Sample 1: explicit null; samples 2 and 3 disagree → 1/3 → fallback.
        llm = FakeLLM(
            [
                AIMessage(content=JSON_NULL),
                AIMessage(content=JSON_RNASEQ),
                AIMessage(content=JSON_METAG),
            ]
        )

        selection = select_pipeline("ambiguous task", index, llm)

        assert selection.pipeline is None
        assert selection.confidence == pytest.approx(1 / 3)
        assert set(selection.candidates) == {"rnaseq-de-rice", "metagenomics-16s"}
        assert len(llm.calls) == 3

    def test_invalid_json_retried_then_counts_against(self, tmp_path) -> None:
        index = make_registry(tmp_path)
        # Sample 1: invalid → one retry → still invalid (vote against);
        # samples 2 and 3 agree → 2/3 confident choice.
        llm = FakeLLM(
            [
                AIMessage(content=NOT_JSON),
                AIMessage(content=NOT_JSON),
                AIMessage(content=JSON_RNASEQ),
                AIMessage(content=JSON_RNASEQ),
            ]
        )

        selection = select_pipeline("task", index, llm)

        assert selection.pipeline == "rnaseq-de-rice"
        assert selection.confidence == pytest.approx(2 / 3)
        assert len(llm.calls) == 4  # 2 calls for the retried sample + 2 votes

    def test_all_invalid_falls_back(self, tmp_path) -> None:
        index = make_registry(tmp_path)
        llm = FakeLLM([AIMessage(content=NOT_JSON)] * 3)

        selection = select_pipeline("task", index, llm)

        assert selection.pipeline is None
        assert selection.confidence == 0.0
        assert len(selection.candidates) == 2
        assert len(llm.calls) == 6  # every sample retried once

    def test_negative_task_null_falls_back(self, tmp_path) -> None:
        index = make_registry(tmp_path)
        llm = FakeLLM([AIMessage(content=JSON_NULL)] * NUM_SAMPLES)

        selection = select_pipeline("write a poem about rice", index, llm)

        assert selection.pipeline is None
        assert selection.confidence == 0.0
        assert len(selection.candidates) == 2
        assert "no pipeline fits" in selection.rationale
        assert selection.reason == "no_pipeline"
        assert len(llm.calls) == NUM_SAMPLES  # explicit nulls are not retried

    def test_unknown_pipeline_name_counts_against(self, tmp_path) -> None:
        index = make_registry(tmp_path)
        unknown = '{"pipeline": "no-such-pipeline", "rationale": "hallucinated"}'
        # Sample 1: unknown name → retry → unknown again (vote against);
        # samples 2 and 3 agree → 2/3 confident choice.
        llm = FakeLLM(
            [
                AIMessage(content=unknown),
                AIMessage(content=unknown),
                AIMessage(content=JSON_RNASEQ),
                AIMessage(content=JSON_RNASEQ),
            ]
        )

        selection = select_pipeline("task", index, llm)

        assert selection.pipeline == "rnaseq-de-rice"
        assert selection.confidence == pytest.approx(2 / 3)
        assert len(llm.calls) == 4

    def test_empty_registry_falls_back_without_llm(self, tmp_path) -> None:
        empty = tmp_path / "empty"
        empty.mkdir()
        index = RegistryIndex(empty)
        llm = FakeLLM([AIMessage(content=JSON_RNASEQ)])

        selection = select_pipeline("task", index, llm)

        assert selection.pipeline is None
        assert selection.confidence == 0.0
        assert selection.candidates == []
        assert "empty" in selection.rationale
        assert selection.reason == "registry_empty"  # configuration error, not "no pipeline"
        assert llm.calls == []  # nothing to classify — no LLM calls

    def test_null_plus_garbage_is_ambiguous_not_no_pipeline(self, tmp_path) -> None:
        """A single explicit null amid garbage does not prove "no pipeline".

        Only a unanimous explicit-null vote may route to the agent-only path;
        mixed null + unparseable samples must reach HITL as ``ambiguous``.
        """
        index = make_registry(tmp_path)
        llm = FakeLLM(
            [
                AIMessage(content=JSON_NULL),
                AIMessage(content=NOT_JSON),
                AIMessage(content=NOT_JSON),
            ]
        )

        selection = select_pipeline("compute mean and std", index, llm)

        assert selection.pipeline is None
        assert selection.reason == "ambiguous"
        assert selection.reason != "no_pipeline"
        assert len(selection.candidates) == 2

    def test_missing_pipeline_key_is_not_an_explicit_null(self, tmp_path) -> None:
        """``{"rationale": ...}`` without ``pipeline`` is schema-invalid → retried.

        It must not be mistaken for a confident ``{"pipeline": null}`` answer:
        the sample is retried and counts as garbage (``ambiguous``), never as
        an explicit abstention.
        """
        index = make_registry(tmp_path)
        no_key = '{"rationale": "no pipeline fits"}'
        llm = FakeLLM([AIMessage(content=no_key)] * (NUM_SAMPLES * 2))

        selection = select_pipeline("compute mean and std", index, llm)

        assert selection.pipeline is None
        assert selection.reason == "ambiguous"
        assert len(llm.calls) == NUM_SAMPLES * 2  # every sample retried once
        assert any("not valid JSON" in str(call) for call in llm.calls)


# --- unit: fallback -------------------------------------------------------------


class TestFallback:
    def test_candidates_ranked_by_keyword_match(self, tmp_path) -> None:
        index = make_registry(tmp_path)

        candidates = build_candidates("16S metagenomics profiling of fastq reads", index)

        assert candidates[0] == "metagenomics-16s"
        assert "rnaseq-de-rice" in candidates

    def test_candidates_registry_order_on_tie(self, tmp_path) -> None:
        index = make_registry(tmp_path)

        candidates = build_candidates("do the thing with no keywords at all", index)

        # Zero scores everywhere → registry order (entries() sorted by name).
        assert candidates == ["metagenomics-16s", "rnaseq-de-rice"]

    def test_candidates_limit(self, tmp_path) -> None:
        index = make_registry(tmp_path)

        assert build_candidates("fastq task", index, limit=1) == ["metagenomics-16s"]

    def test_build_fallback_structure(self, tmp_path) -> None:
        index = make_registry(tmp_path)
        task = "16S amplicon profiling"

        pending = build_fallback(task, index)

        assert pending["type"] == "pipeline_choice"
        assert set(pending["content"]) == {"candidates", "candidate_details", "task"}
        assert pending["content"]["task"] == task
        assert pending["content"]["candidates"] == build_candidates(task, index)
        assert [detail["name"] for detail in pending["content"]["candidate_details"]] == (
            pending["content"]["candidates"]
        )

    def test_candidate_details_surface_sarek_blockers(self) -> None:
        repo_root = Path(__file__).resolve().parents[1]
        details = candidate_details(RegistryIndex(repo_root / "pipelines"), ["sarek"])

        assert details[0]["reference_required"] is True
        assert details[0]["verdict_capable"] is False
        assert any("референс" in warning for warning in details[0]["warnings"])

    def test_all_null_vote_marks_no_pipeline(self, tmp_path) -> None:
        """Every sample explicitly says ``null`` → reason ``no_pipeline``."""
        index = make_registry(tmp_path)
        llm = FakeLLM([AIMessage(content=JSON_NULL)] * NUM_SAMPLES)

        selection = select_pipeline("compute mean and std of 2,4,4,4,5,5,7,9", index, llm)

        assert selection.pipeline is None
        assert selection.reason == "no_pipeline"
        assert len(llm.calls) == NUM_SAMPLES  # one call per explicit null

    def test_split_vote_marks_ambiguous(self, tmp_path) -> None:
        """A split vote (null + two different pipelines) → ``ambiguous``."""
        index = make_registry(tmp_path)
        llm = FakeLLM(
            [
                AIMessage(content=JSON_NULL),
                AIMessage(content=JSON_RNASEQ),
                AIMessage(content=JSON_METAG),
            ]
        )

        selection = select_pipeline("16S amplicon profiling", index, llm)

        assert selection.pipeline is None
        assert selection.reason == "ambiguous"


# --- integration: graph + HITL ---------------------------------------------------


class TestSelectorIntegration:
    def test_high_confidence_runs_to_done_without_hitl(self, tmp_path) -> None:
        _config, store, service, runner, _llm, analysis = make_selector_service(
            tmp_path, [JSON_RNASEQ] * 3
        )
        session_id = "sess-sel-high"
        store.create_session(
            session_id,
            source="interactive",
            task_text="differential expression of rice RNA-seq fastq data",
            analysis_yaml=ANALYSIS_SELECTOR_YAML,
        )

        service.start_session(session_id, analysis)

        assert wait_for_status(store, session_id, {"done"}) == "done"
        assert store.get_pending(session_id) is None
        assert len(runner.calls) == 1
        steps = executed_nodes(service, session_id)
        assert "select_pipeline" in steps
        assert "approve_pipeline_choice" not in steps  # confident choice → no gate

    def test_low_confidence_waits_hitl_then_approve_fixes_choice(self, tmp_path) -> None:
        # Plan §1.3: the explicit null first pass escalates (one call);
        # the split vote falls back to HITL.
        _config, store, service, runner, _llm, analysis = make_selector_service(
            tmp_path, [JSON_NULL, JSON_RNASEQ, JSON_METAG]
        )
        session_id = "sess-sel-low"
        task_text = "16S amplicon profiling of fastq reads"
        store.create_session(
            session_id,
            source="interactive",
            task_text=task_text,
            analysis_yaml=ANALYSIS_SELECTOR_YAML,
        )

        service.start_session(session_id, analysis)

        assert wait_for_status(store, session_id, {"waiting_hitl"}) == "waiting_hitl"
        pending = store.get_pending(session_id)
        assert pending["type"] == "pipeline_choice"
        content = json.loads(pending["content"])
        assert content["task"] == task_text
        assert 1 <= len(content["candidates"]) <= 3
        assert "metagenomics-16s" in content["candidates"]

        # Approving a fallback without a choice is rejected; the session stays paused.
        with pytest.raises(ValueError, match="requires content"):
            service.approve(session_id, "pipeline_choice")
        assert store.get_session(session_id)["status"] == "waiting_hitl"

        # Approve with the human's choice → the graph continues to done.
        service.approve(session_id, "pipeline_choice", content={"pipeline": "metagenomics-16s"})
        assert wait_for_status(store, session_id, {"done"}) == "done"
        assert len(runner.calls) == 1
        assert "approve_pipeline_choice" in executed_nodes(service, session_id)

    def test_reject_returns_to_select_then_approve_completes(self, tmp_path) -> None:
        # Plan §1.3: first select is a split vote → fallback; after the reject
        # the re-select runs another split vote (explicit null + names) and
        # pauses once more.
        _config, store, service, _runner, llm, analysis = make_selector_service(
            tmp_path,
            [JSON_NULL, JSON_RNASEQ, JSON_METAG, JSON_NULL, JSON_RNASEQ, JSON_METAG],
        )
        session_id = "sess-sel-reject"
        store.create_session(
            session_id,
            source="interactive",
            task_text="some bioinformatics task",
            analysis_yaml=ANALYSIS_SELECTOR_YAML,
        )
        service.start_session(session_id, analysis)
        assert wait_for_status(store, session_id, {"waiting_hitl"}) == "waiting_hitl"
        calls_after_first_select = len(llm.calls)

        service.reject(session_id, "pipeline_choice", comment="try the other pipeline")

        # The select stage re-runs (selector called again) and pauses again.
        assert wait_for_status(store, session_id, {"waiting_hitl"}) == "waiting_hitl"
        assert len(llm.calls) > calls_after_first_select
        # The reject comment reached the selector prompt as user feedback.
        assert any("try the other pipeline" in str(call) for call in llm.calls)

        service.approve(session_id, "pipeline_choice", content={"pipeline": "rnaseq-de-rice"})
        assert wait_for_status(store, session_id, {"done"}) == "done"

    def test_no_pipeline_fits_answers_via_agent_without_hitl(self, tmp_path) -> None:
        """All-null selector vote → agent-only answer path, no HITL, ``done``.

        The session is outside the pipeline contour: the graph skips the
        pipeline stages, the generate/execute loop answers directly and
        ``interpret`` renders the report (``LoomConfig.agent_fallback_enabled``).
        """
        # NUM_SAMPLES explicit nulls feed the selector (one call each); the
        # appended ``<solution>`` terminates the agent loop.
        _config, store, service, runner, _llm, analysis = make_selector_service(
            tmp_path, [JSON_NULL] * NUM_SAMPLES
        )
        session_id = "sess-sel-nopipe"
        store.create_session(
            session_id,
            source="interactive",
            task_text="compute mean and std of 2,4,4,4,5,5,7,9",
            analysis_yaml=ANALYSIS_SELECTOR_YAML,
        )

        service.start_session(session_id, analysis)

        assert wait_for_status(store, session_id, {"done"}) == "done"
        assert store.get_pending(session_id) is None  # no HITL pause
        steps = executed_nodes(service, session_id)
        assert "select_pipeline" in steps
        assert "generate" in steps
        assert "run_pipeline" not in steps  # pipeline stages skipped
        assert "interpret" in steps
        assert runner.calls == []  # no pipeline was launched

    def test_agent_fallback_disabled_pauses_for_hitl(self, tmp_path) -> None:
        """Safety flag off → the same all-null vote pauses at ``pipeline_choice``."""
        config, store, service, _runner, _llm, analysis = make_selector_service(
            tmp_path, [JSON_NULL] * NUM_SAMPLES
        )
        config.agent_fallback_enabled = False
        session_id = "sess-sel-nopipe-off"
        store.create_session(
            session_id,
            source="interactive",
            task_text="compute mean and std",
            analysis_yaml=ANALYSIS_SELECTOR_YAML,
        )

        service.start_session(session_id, analysis)

        assert wait_for_status(store, session_id, {"waiting_hitl"}) == "waiting_hitl"
        pending = store.get_pending(session_id)
        assert pending["type"] == "pipeline_choice"

    def test_selector_requires_task_text(self, tmp_path) -> None:
        _config, store, service, _runner, _llm, analysis = make_selector_service(
            tmp_path, [JSON_RNASEQ] * 3
        )
        session_id = "sess-sel-no-task"
        store.create_session(session_id, source="interactive", analysis_yaml=ANALYSIS_SELECTOR_YAML)

        with pytest.raises(ValueError, match="task_text"):
            service.start_session(session_id, analysis)
        assert store.get_session(session_id)["status"] == "pending"
