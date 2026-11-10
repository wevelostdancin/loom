"""The bounded design/interpretation calls the agent tools reuse.

The HTTP surface these calls used to have was removed: the agent already
reaches them through design_experiment / interpret_results, and a second entry
point without the transcript, the corpus or the budget was a way to produce an
unattributed answer. What is tested here is the library contract the tools rely
on: strict JSON in, a stable shape out.
"""

from __future__ import annotations

import json

import pytest
from langchain_core.messages import AIMessage

from loom.assistant import AssistantError, design_experiment, normalize_design
from loom.assistant.service import interpret_biology
from tests.conftest import FakeLLM

DESIGN = {
    "summary": "Compare salt-stressed and control rice with three biological replicates.",
    "hypothesis": "Salt stress changes expression of ion transporters.",
    "design_type": "controlled comparison",
    "groups": [
        {"name": "control", "role": "control", "n": 3, "notes": "mock-treated"},
        {"name": "salt", "role": "treatment", "n": 3, "notes": "200 mM NaCl"},
    ],
    "contrasts": ["salt_vs_control"],
    "controls": ["same genotype, same harvest time"],
    "sample_size_rationale": "3 replicates is a pilot assumption, not a power calculation.",
    "sequencing_depth": "20M reads/sample (assumption for a small plant genome).",
    "randomization": "randomize tray position",
    "confounders": ["tray position"],
    "pipeline": "rnaseq-de-rice",
    "parameters": {"contrast": "salt_vs_control"},
    "risks": ["low replication"],
    "caveats": ["no power calculation"],
}

BIOLOGY = {
    "summary": "Salt treatment is associated with ion-transport changes.",
    "key_findings": [
        {
            "finding": "Ion transporters are up-regulated",
            "evidence": "overlap_de_genes=0.9",
            "confidence": "medium",
        }
    ],
    "biological_mechanisms": ["osmotic stress response (hypothesis)"],
    "pathways": [],
    "caveats": ["pathway enrichment was not measured"],
    "next_experiments": ["qPCR validation"],
}


def test_normalize_design_coerces_llm_shapes() -> None:
    result = normalize_design(DESIGN)
    assert result["groups"][0]["n"] == 3
    assert result["contrasts"] == ["salt_vs_control"]
    assert result["pipeline"] == "rnaseq-de-rice"


def test_design_and_interpretation_use_strict_json() -> None:
    llm = FakeLLM([AIMessage(content=json.dumps(DESIGN)), AIMessage(content=json.dumps(BIOLOGY))])
    design = design_experiment(llm, task="Design a salt experiment")
    assert design["hypothesis"].startswith("Salt stress")

    biology = interpret_biology(
        llm,
        task="Interpret",
        pipeline_name="rnaseq-de-rice",
        verdict={"verdict": "reproduced"},
        results_context="# report",
    )
    assert biology["key_findings"][0]["confidence"] == "medium"


def test_invalid_llm_output_raises() -> None:
    llm = FakeLLM([AIMessage(content="not json")])
    with pytest.raises(AssistantError):
        design_experiment(llm, task="Design")
