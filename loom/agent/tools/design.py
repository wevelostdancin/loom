"""Data profiling on the agent's own surface.

A model answering "what is in this dataset?" needs the same measurement a human
sees in the intake panel: this tool puts the profiler into the session registry,
so a text-only session can profile the data before any compute is spent.

Everything here is read-only: the profiler writes nothing (no session, no
artifact store).
"""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from pydantic import Field

from loom.agent.tools.base import ToolArgs, ToolEffect, ToolRegistry, ToolResult, ToolSpec
from loom.intake.profiling import profile_dataset

__all__ = [
    "DesignTools",
    "ProfileDataArgs",
]


class ProfileDataArgs(ToolArgs):
    """One folder to measure before any compute is spent on it."""

    path: str = Field(min_length=1)
    task: str = ""


class DesignTools:
    """profile_data for one session."""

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
        # The whole report travels: the provider budget is the only place that
        # truncates and spills it, and a JSON cut here would not even parse.
        text = json.dumps(payload, ensure_ascii=False, indent=2)
        return ToolResult(
            ok=True,
            output=text,
            summary=(
                f"profile_data: {payload['kind']} {payload['layout']}, "
                f"{payload['n_samples']} sample(s), {len(risks)} risk(s)"
            ),
            data=payload,
        )
