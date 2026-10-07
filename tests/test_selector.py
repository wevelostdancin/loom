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

import pytest
import yaml
from langchain_core.messages import AIMessage

from loom.core.config import LoomConfig
from loom.registry.index import RegistryIndex
from loom.registry.loader import AnalysisSpec
from loom.selector import Selection, build_candidates, build_fallback, select_pipeline
from loom.server.runner_service import SessionRunnerService
from loom.server.store import SessionStore
from tests.conftest import FakeLLM
from tests.test_runner_service import FakeRunner, executed_nodes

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
  overlap_de_genes: 0.8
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
    config = LoomConfig(
        db_path=str(tmp_path / "loom.db"), registry_path=str(tmp_path / "pipelines")
    )
    store = SessionStore(config.db_path)
    runner = FakeRunner()
    responses = [AIMessage(content=text) for text in selector_responses]
    responses.append(AIMessage(content="<solution>done</solution>"))
    llm = FakeLLM(responses)
    service = SessionRunnerService(store, config, llm=llm, runner_fn=runner)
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
    def test_confident_choice_single_call(self, tmp_path) -> None:
        """Plan §1.3: a valid first-pass answer is accepted with ONE LLM call."""
        index = make_registry(tmp_path)
        llm = FakeLLM([AIMessage(content=JSON_RNASEQ)] * 3)

        selection = select_pipeline("differential expression of rice RNA-seq", index, llm)

        assert isinstance(selection, Selection)
        assert selection.pipeline == "rnaseq-de-rice"
        assert selection.confidence == 1.0
        assert selection.candidates == []
        assert "rna-seq" in selection.rationale
        assert len(llm.calls) == 1  # no escalation on a confident answer

    def test_ambiguous_first_pass_escalates_to_three_samples(self, tmp_path) -> None:
        """Plan §1.3: a null first pass escalates to the full 3-sample vote.

        Each null sample costs 2 LLM calls — the per-sample invalid-JSON
        retry (``MAX_PARSE_ATTEMPTS``) is kept for the escalation path.
        """
        index = make_registry(tmp_path)
        llm = FakeLLM([AIMessage(content=JSON_NULL)] * 3)

        selection = select_pipeline("write a poem about rice", index, llm)

        assert selection.pipeline is None
        assert len(llm.calls) == 6  # 3 samples × (1 call + 1 retry)

    def test_escalation_majority_2_of_3(self, tmp_path) -> None:
        """Escalation path: ambiguous first pass, then 2/3 agreement → confident."""
        index = make_registry(tmp_path)
        # Sample 1: null → retry → null (ambiguous → escalate);
        # samples 2 and 3 agree → 2/3 confident choice.
        llm = FakeLLM(
            [
                AIMessage(content=JSON_NULL),
                AIMessage(content=JSON_NULL),
                AIMessage(content=JSON_RNASEQ),
                AIMessage(content=JSON_RNASEQ),
            ]
        )

        selection = select_pipeline("some task", index, llm)

        assert selection.pipeline == "rnaseq-de-rice"
        assert selection.confidence == pytest.approx(2 / 3)
        assert selection.candidates == []
        assert len(llm.calls) == 4

    def test_no_majority_1_of_3_falls_back(self, tmp_path) -> None:
        index = make_registry(tmp_path)
        # Sample 1: null → retry → null (ambiguous → escalate);
        # samples 2 and 3 disagree → 1/3 → fallback.
        llm = FakeLLM(
            [
                AIMessage(content=JSON_NULL),
                AIMessage(content=JSON_NULL),
                AIMessage(content=JSON_RNASEQ),
                AIMessage(content=JSON_METAG),
            ]
        )

        selection = select_pipeline("ambiguous task", index, llm)

        assert selection.pipeline is None
        assert selection.confidence == pytest.approx(1 / 3)
        assert set(selection.candidates) == {"rnaseq-de-rice", "metagenomics-16s"}
        assert len(llm.calls) == 4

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
        llm = FakeLLM([AIMessage(content=JSON_NULL)] * 3)

        selection = select_pipeline("write a poem about rice", index, llm)

        assert selection.pipeline is None
        assert selection.confidence == 0.0
        assert len(selection.candidates) == 2
        assert "no pipeline fits" in selection.rationale
        assert len(llm.calls) == 6  # null first pass → 3 samples × (call + retry)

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
        assert llm.calls == []  # nothing to classify — no LLM calls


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
        assert set(pending["content"]) == {"candidates", "task"}
        assert pending["content"]["task"] == task
        assert pending["content"]["candidates"] == build_candidates(task, index)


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
        # Plan §1.3: the null first pass (with its per-sample retry) escalates;
        # the split vote falls back to HITL.
        _config, store, service, runner, _llm, analysis = make_selector_service(
            tmp_path, [JSON_NULL, JSON_NULL, JSON_RNASEQ, JSON_METAG]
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
        # Plan §1.3: first select escalates on the null first pass (with its
        # per-sample retry) and falls back; after the reject the re-select
        # sees nulls again (the scripted tail is JSON_NULL, repeated by
        # FakeLLM) and pauses once more.
        _config, store, service, _runner, llm, analysis = make_selector_service(
            tmp_path, [JSON_NULL, JSON_NULL, JSON_RNASEQ, JSON_METAG, JSON_NULL]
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

    def test_selector_requires_task_text(self, tmp_path) -> None:
        _config, store, service, _runner, _llm, analysis = make_selector_service(
            tmp_path, [JSON_RNASEQ] * 3
        )
        session_id = "sess-sel-no-task"
        store.create_session(session_id, source="interactive", analysis_yaml=ANALYSIS_SELECTOR_YAML)

        with pytest.raises(ValueError, match="task_text"):
            service.start_session(session_id, analysis)
        assert store.get_session(session_id)["status"] == "pending"
