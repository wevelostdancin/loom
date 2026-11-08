"""Experiment design and data profiling on the agent's own surface.

The on-demand assistant (loom/assistant) is a pair of bounded LLM calls wired
to a button in the UI. That is exactly what a model needs to answer "design the
experiment and run it" without a human opening the panel: these tools put the
profiler and the design/interpretation calls into the session registry, so a
text-only session can profile the data, draft a design and turn the draft into
a run_plan proposal in one conversation.

Everything here is read-only: the profiler writes nothing (no session, no
artifact store) and the two LLM calls return structured drafts, never a plan.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from pydantic import Field

from loom.agent.tools.base import ToolArgs, ToolEffect, ToolRegistry, ToolResult, ToolSpec
from loom.assistant.service import AssistantError, design_experiment, interpret_biology
from loom.intake.profiling import profile_dataset

__all__ = [
    "DesignExperimentArgs",
    "DesignTools",
    "InterpretResultsArgs",
    "ProfileDataArgs",
]

#: Characters of the profile JSON the model sees (the report stays on disk).
MAX_PROFILE_CHARS = 8_000
#: Characters of the results context an interpretation may read.
MAX_RESULTS_CHARS = 12_000


class ProfileDataArgs(ToolArgs):
    """One folder to measure before any compute is spent on it."""

    path: str = Field(min_length=1)
    task: str = ""


class DesignExperimentArgs(ToolArgs):
    """One design request: hypothesis, assay and the pipeline it should feed."""

    task: str = Field(min_length=1)
    question: str = ""
    pipeline: str = ""
    data_dir: str = ""


class InterpretResultsArgs(ToolArgs):
    """One interpretation request over the evidence a run already produced."""

    results: str = Field(min_length=1)
    task: str = ""
    pipeline: str = ""
    verdict: dict[str, Any] | None = None


class DesignTools:
    """profile_data, design_experiment and interpret_results for one session."""

    def __init__(
        self,
        *,
        llm_factory: Callable[[], Any],
        read_roots: Sequence[str | Path] = (),
        workspace: str | Path | None = None,
        pipeline_lookup: Callable[[str], Any] | None = None,
    ) -> None:
        self._llm_factory = llm_factory
        self._workspace = Path(workspace).resolve() if workspace is not None else None
        roots = [Path(root).resolve() for root in read_roots]
        if self._workspace is not None:
            roots.append(self._workspace)
        self._read_roots = tuple(dict.fromkeys(roots))
        self._pipeline_lookup = pipeline_lookup

    def register(self, registry: ToolRegistry) -> None:
        registry.register(
            ToolSpec(
                name="profile_data",
                description=(
                    "Measure a dataset folder before any compute: data kind, read layout, "
                    "samples, read length, Q30, GC, duplication, adapter contamination, "
                    "risks and the analysis options. Cheap (a bounded read sample)."
                ),
                effect=ToolEffect.READ,
                args_model=ProfileDataArgs,
                run=self.profile_data,
                parallel_safe=False,
            )
        )
        registry.register(
            ToolSpec(
                name="design_experiment",
                description=(
                    "Draft an experimental design (hypothesis, groups, replicates, contrasts, "
                    "controls, sequencing depth, randomization, confounders, risks) for a task, "
                    "optionally against one registry pipeline. Returns a draft, never a run."
                ),
                effect=ToolEffect.READ,
                args_model=DesignExperimentArgs,
                run=self.design,
                parallel_safe=False,
            )
        )
        registry.register(
            ToolSpec(
                name="interpret_results",
                description=(
                    "Interpret the evidence a run produced (metrics, verdict, tables): "
                    "separates observations from hypotheses and cites the evidence."
                ),
                effect=ToolEffect.READ,
                args_model=InterpretResultsArgs,
                run=self.interpret,
                parallel_safe=False,
            )
        )

    # -- profile_data --------------------------------------------------------

    def profile_data(self, args: Mapping[str, Any]) -> ToolResult:
        raw = str(args.get("path") or "").strip()
        if not raw:
            return ToolResult(ok=False, error="profile_data: path is required")
        path = Path(raw)
        # A relative path is the agent's view of its workspace, exactly like
        # WorkspaceFiles: resolving against the process cwd would reject
        # profile_data("data") as outside the read roots.
        base = self._workspace if self._workspace is not None else Path.cwd()
        resolved = path.resolve() if path.is_absolute() else (base / path).resolve()
        if not any(resolved == root or root in resolved.parents for root in self._read_roots):
            return ToolResult(
                ok=False, error=f"profile_data: path is outside the session read roots: {raw}"
            )
        if not resolved.is_dir():
            return ToolResult(ok=False, error=f"profile_data: not a directory: {raw}")
        try:
            result = profile_dataset(resolved, task_text=str(args.get("task") or "") or None)
        except (OSError, ValueError) as exc:
            return ToolResult(ok=False, error=f"profile_data: {exc}")
        report = result.report.model_dump(mode="json")
        risks = [
            {"code": item.get("code"), "level": item.get("level"), "message": item.get("message")}
            for item in report.get("risks") or []
        ]
        payload = {
            "data_dir": report.get("data_dir"),
            "kind": report.get("kind"),
            "layout": report.get("layout"),
            "n_samples": report.get("n_samples"),
            "read_length": report.get("read_length"),
            "q30_fraction": report.get("q30_fraction"),
            "gc_fraction": report.get("gc_fraction"),
            "duplication": report.get("duplication"),
            "risks": risks,
            "options": report.get("options") or [],
            "summary": report.get("summary") or [],
        }
        text = json.dumps(payload, ensure_ascii=False, indent=2)[:MAX_PROFILE_CHARS]
        return ToolResult(
            ok=True,
            output=text,
            summary=(
                f"profile_data: {payload['kind']} {payload['layout']}, "
                f"{payload['n_samples']} sample(s), {len(risks)} risk(s)"
            ),
            data=payload,
        )

    # -- design_experiment ---------------------------------------------------

    def _pipeline(self, name: str) -> Any:
        if not name or self._pipeline_lookup is None:
            return None
        try:
            return self._pipeline_lookup(name)
        except (KeyError, ValueError):
            return None

    def design(self, args: Mapping[str, Any]) -> ToolResult:
        task = str(args.get("task") or "").strip()
        if not task:
            return ToolResult(ok=False, error="design_experiment: task is required")
        pipeline_name = str(args.get("pipeline") or "").strip()
        try:
            design = design_experiment(
                self._llm_factory(),
                task=task,
                pipeline=self._pipeline(pipeline_name),
                data_dir=str(args.get("data_dir") or "") or None,
                question=str(args.get("question") or "") or None,
            )
        except AssistantError as exc:
            return ToolResult(ok=False, error=f"design_experiment: {exc}")
        return ToolResult(
            ok=True,
            output=json.dumps(design, ensure_ascii=False, indent=2)[:MAX_PROFILE_CHARS],
            summary=f"design_experiment: {design.get('design_type') or 'draft'}",
            data={"design": design, "pipeline": pipeline_name or None},
        )

    # -- interpret_results ---------------------------------------------------

    def interpret(self, args: Mapping[str, Any]) -> ToolResult:
        results = str(args.get("results") or "").strip()
        if not results:
            return ToolResult(ok=False, error="interpret_results: results is required")
        verdict = args.get("verdict")
        try:
            interpretation = interpret_biology(
                self._llm_factory(),
                task=str(args.get("task") or "") or "interpret the results",
                pipeline_name=str(args.get("pipeline") or "") or None,
                verdict=verdict if isinstance(verdict, Mapping) else None,
                results_context=results[:MAX_RESULTS_CHARS],
            )
        except AssistantError as exc:
            return ToolResult(ok=False, error=f"interpret_results: {exc}")
        findings = interpretation.get("key_findings")
        count = len(findings) if isinstance(findings, list) else 0
        return ToolResult(
            ok=True,
            output=json.dumps(interpretation, ensure_ascii=False, indent=2)[:MAX_PROFILE_CHARS],
            summary=f"interpret_results: {count} finding(s)",
            data={"interpretation": interpretation},
        )
