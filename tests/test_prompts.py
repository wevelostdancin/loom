"""Tests for loom.core.prompts (tech-spec §2.3, step 7)."""

from loom.core.prompts import INTERPRET_TEMPLATE, PARAMS_TEMPLATE, PLAN_TEMPLATE, SYSTEM_PROMPT


def test_system_prompt_keeps_execute_tag_contract():
    """The <execute>/#!R/#!BASH/<solution> mechanics are the graph.py contract."""
    for marker in ("<execute>", "</execute>", "<solution>", "</solution>", "#!R", "#!BASH"):
        assert marker in SYSTEM_PROMPT, f"missing marker: {marker}"


def test_system_prompt_is_agro_biotech():
    lowered = SYSTEM_PROMPT.lower()
    assert "agro" in lowered
    assert "biotech" in lowered
    assert "biomedical" not in lowered


def test_system_prompt_has_no_protocol_generation_block():
    assert "PROTOCOL GENERATION" not in SYSTEM_PROMPT
    assert "protocol" not in SYSTEM_PROMPT.lower()


def test_system_prompt_mentions_pipeline_registry():
    lowered = SYSTEM_PROMPT.lower()
    assert "pipeline" in lowered
    assert "registry" in lowered
    assert "runner" in lowered


def test_stage_templates_are_non_empty_strings():
    for template in (PLAN_TEMPLATE, PARAMS_TEMPLATE, INTERPRET_TEMPLATE):
        assert isinstance(template, str)
        assert template.strip()


def test_plan_template_requests_strict_json():
    """Phase 3.1: PLAN_TEMPLATE asks the LLM for the strict-JSON plan schema."""
    prompt = PLAN_TEMPLATE.format(
        task="DE analysis of rice stress data",
        pipeline_name="rnaseq-de-rice",
        pipeline_version="1.0.0",
    )
    assert "STRICT JSON" in prompt
    assert '"steps"' in prompt
    assert '"rationale"' in prompt
    assert "DE analysis of rice stress data" in prompt
    assert "rnaseq-de-rice" in prompt


def test_interpret_template_requests_strict_json():
    """Phase 3.2: INTERPRET_TEMPLATE asks for JSON — never Markdown."""
    prompt = INTERPRET_TEMPLATE.format(
        task="DE analysis of rice stress data",
        pipeline_name="rnaseq-de-rice",
        results_summary='{"exit_code": 0}',
    )
    assert "STRICT JSON" in prompt
    assert '"verdict_hint"' in prompt
    assert '"key_findings"' in prompt
    assert '"caveats"' in prompt
    assert "no markdown" in prompt
    assert "DE analysis of rice stress data" in prompt
