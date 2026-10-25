"""On-demand experiment design and biological interpretation.

The assistant is deliberately a pair of bounded LLM calls with strict JSON
outputs, not a tool-using agent. The design is a draft for a human; the
interpretation separates observations from hypotheses and is stored with the
session so it can be exported and audited.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from typing import Any

from langchain_core.messages import HumanMessage

from loom.core.prompts.assistant import (
    BIOLOGICAL_INTERPRETATION_TEMPLATE,
    EXPERIMENT_DESIGN_TEMPLATE,
)

__all__ = [
    "AssistantError",
    "design_experiment",
    "interpret_biology",
]


class AssistantError(RuntimeError):
    """The LLM is unavailable or returned an unusable structured answer."""


def _json_object(text: str) -> dict[str, Any] | None:
    stripped = text.strip()
    if stripped.startswith("```"):
        stripped = re.sub(r"^```(?:json)?\s*", "", stripped)
        stripped = re.sub(r"\s*```$", "", stripped)
    try:
        payload = json.loads(stripped)
    except json.JSONDecodeError:
        match = re.search(r"\{.*\}", stripped, re.DOTALL)
        if match is None:
            return None
        try:
            payload = json.loads(match.group(0))
        except json.JSONDecodeError:
            return None
    return payload if isinstance(payload, dict) else None


def _invoke(llm: Any, prompt: str) -> dict[str, Any]:
    try:
        response = llm.invoke([HumanMessage(content=prompt)])
    except Exception as exc:
        raise AssistantError(f"LLM call failed: {exc}") from exc
    payload = _json_object(str(getattr(response, "content", response)))
    if payload is None:
        raise AssistantError("LLM did not return a JSON object")
    return payload


def _strings(value: Any, *, limit: int = 20) -> list[str]:
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, Sequence) or isinstance(value, (str, bytes)):
        return []
    out: list[str] = []
    for item in value:
        text = str(item).strip() if item is not None else ""
        if text:
            out.append(text[:2000])
        if len(out) >= limit:
            break
    return out


def _groups(value: Any) -> list[dict[str, Any]]:
    if not isinstance(value, Sequence) or isinstance(value, (str, bytes)):
        return []
    groups: list[dict[str, Any]] = []
    for raw in value[:30]:
        if isinstance(raw, str):
            groups.append({"name": raw[:200], "role": "", "n": None, "notes": ""})
            continue
        if not isinstance(raw, Mapping):
            continue
        groups.append(
            {
                "name": str(raw.get("name") or "").strip()[:200],
                "role": str(raw.get("role") or "").strip()[:200],
                "n": raw.get("n") if isinstance(raw.get("n"), int) else None,
                "notes": str(raw.get("notes") or "").strip()[:1000],
            }
        )
    return groups


def _findings(value: Any) -> list[dict[str, str]]:
    if not isinstance(value, Sequence) or isinstance(value, (str, bytes)):
        return []
    out: list[dict[str, str]] = []
    for raw in value[:30]:
        if isinstance(raw, str):
            out.append({"finding": raw[:2000], "evidence": "", "confidence": ""})
            continue
        if not isinstance(raw, Mapping):
            continue
        out.append(
            {
                "finding": str(raw.get("finding") or "").strip()[:2000],
                "evidence": str(raw.get("evidence") or "").strip()[:2000],
                "confidence": str(raw.get("confidence") or "").strip()[:20],
            }
        )
    return out


def normalize_design(payload: Mapping[str, Any]) -> dict[str, Any]:
    """Coerce an LLM payload into the stable design shape."""
    parameters = payload.get("parameters")
    return {
        "summary": str(payload.get("summary") or "").strip(),
        "hypothesis": str(payload.get("hypothesis") or "").strip(),
        "design_type": str(payload.get("design_type") or "").strip(),
        "groups": _groups(payload.get("groups")),
        "contrasts": _strings(payload.get("contrasts")),
        "controls": _strings(payload.get("controls")),
        "sample_size_rationale": str(payload.get("sample_size_rationale") or "").strip(),
        "sequencing_depth": str(payload.get("sequencing_depth") or "").strip(),
        "randomization": str(payload.get("randomization") or "").strip(),
        "confounders": _strings(payload.get("confounders")),
        "pipeline": str(payload.get("pipeline") or "").strip() or None,
        "parameters": {
            str(key)[:200]: str(value)[:2000]
            for key, value in (parameters.items() if isinstance(parameters, Mapping) else [])
        },
        "risks": _strings(payload.get("risks")),
        "caveats": _strings(payload.get("caveats")),
    }


def normalize_interpretation(payload: Mapping[str, Any]) -> dict[str, Any]:
    """Coerce an LLM payload into the stable biological-interpretation shape."""
    return {
        "summary": str(payload.get("summary") or "").strip(),
        "key_findings": _findings(payload.get("key_findings")),
        "biological_mechanisms": _strings(payload.get("biological_mechanisms")),
        "pathways": _strings(payload.get("pathways")),
        "caveats": _strings(payload.get("caveats")),
        "next_experiments": _strings(payload.get("next_experiments")),
    }


def _pipeline_context(pipeline: Any) -> str:
    if pipeline is None:
        return "none selected yet; propose a pipeline only if the registry clearly fits"
    parameters = "; ".join(
        f"{item.name} ({item.type}, default={item.default})" for item in pipeline.parameters
    )
    return (
        f"{pipeline.name} v{pipeline.version}: {pipeline.description.strip()} "
        f"analysis_type={pipeline.analysis_type.value}; parameters={parameters or 'none'}"
    )


def design_experiment(
    llm: Any,
    *,
    task: str,
    pipeline: Any = None,
    analysis: Any = None,
    data_dir: str | None = None,
    question: str | None = None,
) -> dict[str, Any]:
    """Ask the LLM for a structured experimental design."""
    parameter_context = _pipeline_context(pipeline)
    data_context = f"selected mounted directory: {data_dir}" if data_dir else "not specified"
    if analysis is not None:
        data_context += f"; inputs={list(getattr(analysis, 'inputs', {}) or {})}"
    prompt = EXPERIMENT_DESIGN_TEMPLATE.format(
        task=(question or task or "Design the experiment").strip(),
        pipeline_context=parameter_context,
        data_context=data_context,
        parameter_context=parameter_context,
    )
    return normalize_design(_invoke(llm, prompt))


def interpret_biology(
    llm: Any,
    *,
    task: str,
    pipeline_name: str | None,
    verdict: Mapping[str, Any] | None,
    results_context: str,
    question: str | None = None,
) -> dict[str, Any]:
    """Ask the LLM for a structured biological interpretation of the results."""
    verdict_context = json.dumps(verdict or {"verdict": "not computed"}, ensure_ascii=False)
    prompt = BIOLOGICAL_INTERPRETATION_TEMPLATE.format(
        task=task or "(no task text)",
        pipeline_name=pipeline_name or "unknown",
        verdict_context=verdict_context[:4000],
        results_context=results_context[:12_000],
        question=(question or "none").strip(),
    )
    return normalize_interpretation(_invoke(llm, prompt))
