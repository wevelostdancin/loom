"""The ``promote`` tool: propose an algorithm promotion; a human approves it (§11).

The tool never writes the target file. It records a durable pending proposal
and answers with the algorithm, the sha256, the file that would be created and
the endpoint a human calls to approve it. The READ effect is deliberate: the
free profile asks for no approval of reads, so no autonomy preset can turn the
proposal into an automatic write — only the human approval endpoint writes.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, Literal

from pydantic import Field

from loom.agent.tools.base import (
    TOOL_ERROR,
    ToolArgs,
    ToolEffect,
    ToolRegistry,
    ToolResult,
    ToolSpec,
)
from loom.corpus.promote import PromoteError, PromoteNotFound, create_proposal
from loom.server.store import SessionStore

__all__ = ["PROMOTION_REFUSED", "UNKNOWN_ALGORITHM", "PromoteArgs", "PromoteTools"]

logger = logging.getLogger(__name__)

#: No corpus algorithm with this id (the model must search the corpus first).
UNKNOWN_ALGORITHM = "unknown_algorithm"
#: The proposal itself is refused (unknown target, bad name, target exists).
PROMOTION_REFUSED = "promotion_refused"


class PromoteArgs(ToolArgs):
    """What the model may send: which algorithm, and which form it should take."""

    algorithm_id: str = Field(
        min_length=1,
        description="Corpus algorithm id (from a corpus search or a notebook run).",
    )
    target: Literal["skill", "pipeline", "chain_step"] = Field(
        description=(
            "Form the algorithm takes: 'skill' (skills/<name>/SKILL.md), "
            "'pipeline' (pipelines/<name>/pipeline.yaml draft) or 'chain_step' "
            "(pipelines/chains/<name>.yaml)."
        )
    )
    name: str | None = Field(
        default=None,
        description="Target name (lowercase letters, digits, hyphens); the algorithm name by default.",
    )
    description: str | None = Field(
        default=None,
        description=("One-line description override; the algorithm's description by default."),
    )
    analysis_type: str | None = Field(
        default=None,
        description=(
            "Required for target 'pipeline': the loom analysis type the registry "
            "manifest declares (e.g. 'rnaseq_de', 'preprocessing')."
        ),
    )
    nextflow: str | None = Field(
        default=None,
        description=(
            "Required for target 'pipeline': the Nextflow project that implements "
            "the pipeline (e.g. 'nf-core/rnaseq') or a repo-local .nf script."
        ),
    )
    revision: str | None = Field(
        default=None,
        description=(
            "Required for target 'pipeline': the pinned upstream revision (a release "
            "tag or a commit SHA; a floating name such as 'latest' is refused)."
        ),
    )
    parameters: list[dict[str, Any]] | None = Field(
        default=None,
        description=(
            "For target 'pipeline': parameter declarations as "
            "{'name', 'type' (int/float/str/bool), 'description', 'required', "
            "'default'}. They are validated against the registry schema and written "
            "into the manifest, so the pipeline runs with a declared interface "
            "instead of passthrough defaults."
        ),
    )
    expected_outputs: list[dict[str, Any]] | None = Field(
        default=None,
        description=(
            "For target 'pipeline': artefacts the pipeline produces as "
            "{'name', 'path', 'kind' ('file'/'dir'), 'format'}. A NON-EMPTY list is "
            "what makes the promoted manifest runnable: without it the manifest is a "
            "draft and the execution compiler has nothing to verify."
        ),
    )
    thresholds: dict[str, float] | None = Field(
        default=None,
        description=(
            "For target 'pipeline': verdict thresholds (metric -> value, e.g. "
            "{'overlap_de_genes': 0.8}); keys must be metrics of the analysis type. "
            "Without them a run yields execution provenance but no verdict."
        ),
    )
    resources: dict[str, int] | None = Field(
        default=None,
        description=(
            "For target 'pipeline': {'cpus': int, 'memory_gb': int} the pipeline "
            "requests; the healing loop scales memory from this baseline."
        ),
    )
    input_types: list[str] | None = Field(
        default=None,
        description="For target 'pipeline': input kinds consumed (e.g. ['fastq']).",
    )
    organism_scope: list[str] | None = Field(
        default=None,
        description="For target 'pipeline': organisms the pipeline applies to.",
    )
    script: str | None = Field(
        default=None,
        description=(
            "For target 'pipeline': relative path of the .nf/.py file that carries "
            "the promoted code inside pipelines/<name>/ (e.g. 'main.nf'). The corpus "
            "artifact is located and its sha256 verified when the proposal is made; "
            "the approval copies those exact bytes next to the manifest."
        ),
    )


class PromoteTools:
    """The promote tool bound to one session's corpus and deployment roots."""

    def __init__(
        self,
        *,
        store: SessionStore,
        session_id: str,
        skills_root: str | Path,
        registry_root: str | Path,
        artifact_roots: Sequence[str | Path] = (),
    ) -> None:
        self._store = store
        self._session_id = session_id
        self._skills_root = skills_root
        self._registry_root = registry_root
        # Where the promoted code may be read from (the session workspace and
        # the artifact store): a pipeline proposal that names a script resolves
        # it here, so the human approves a file that actually exists.
        self._artifact_roots = tuple(artifact_roots)

    def promote(self, args: Mapping[str, object]) -> ToolResult:
        """Record a pending proposal; the target file waits for a human."""
        # The schema validated the shapes; the mapping is still ``object``, so
        # every collection is narrowed before it reaches the corpus layer.
        parameters = args.get("parameters")
        expected_outputs = args.get("expected_outputs")
        thresholds = args.get("thresholds")
        resources = args.get("resources")
        input_types = args.get("input_types")
        organism_scope = args.get("organism_scope")
        try:
            proposal = create_proposal(
                self._store,
                algorithm_id=str(args.get("algorithm_id") or ""),
                target=str(args.get("target") or ""),
                session_id=self._session_id,
                name=str(args["name"]) if args.get("name") else None,
                description=str(args["description"]) if args.get("description") else None,
                analysis_type=str(args["analysis_type"]) if args.get("analysis_type") else None,
                nextflow=str(args["nextflow"]) if args.get("nextflow") else None,
                revision=str(args["revision"]) if args.get("revision") else None,
                parameters=parameters if isinstance(parameters, list) else None,
                expected_outputs=expected_outputs if isinstance(expected_outputs, list) else None,
                thresholds=thresholds if isinstance(thresholds, dict) else None,
                resources=resources if isinstance(resources, dict) else None,
                input_types=input_types if isinstance(input_types, list) else None,
                organism_scope=organism_scope if isinstance(organism_scope, list) else None,
                script=str(args["script"]) if args.get("script") else None,
                skills_root=self._skills_root,
                registry_root=self._registry_root,
                artifact_roots=self._artifact_roots,
            )
        except PromoteNotFound as exc:
            return ToolResult(ok=False, error_code=UNKNOWN_ALGORITHM, error=str(exc))
        except PromoteError as exc:
            return ToolResult(ok=False, error_code=PROMOTION_REFUSED, error=str(exc))
        except Exception as exc:  # the handler never raises (tool contract)
            # A broken corpus payload, an unreachable root or a store failure is
            # a result the model can act on, not a crash out of the tool loop.
            logger.exception("promote: unexpected failure")
            return ToolResult(ok=False, error_code=TOOL_ERROR, error=f"promote: {exc}")
        manifest = proposal.get("manifest")
        runnable = isinstance(manifest, dict) and manifest.get("status") == "approved"
        state = "runnable" if runnable else "draft"
        summary = (
            f"promotion proposed: {proposal['name']} -> {proposal['target']}"
            f" ({state}, waiting for human approval)"
        )
        warnings = [str(item) for item in proposal.get("warnings") or []]
        output = (
            f"{summary}; approve with POST {proposal['approval_endpoint']}."
            " The algorithm stays in the corpus either way."
        )
        if warnings:
            output = f"{output} Before approving: {'; '.join(warnings)}."
        return ToolResult(
            ok=True,
            output=output,
            summary=summary,
            data={"approval_required": True, "proposal": proposal},
        )

    def register(self, registry: ToolRegistry) -> None:
        registry.register(
            ToolSpec(
                name="promote",
                description=(
                    "Propose turning a corpus algorithm into a reusable artifact: a "
                    "skill, a registry pipeline or a chain step. It only records a "
                    "proposal (approval_required) — a human approves it before any "
                    "file is written, and the algorithm stays in the corpus. A "
                    "pipeline proposal must name analysis_type, nextflow and a pinned "
                    "revision, and passing parameters, expected_outputs, thresholds "
                    "and resources makes the promoted manifest runnable: with "
                    "non-empty expected_outputs it is approved (runnable as is), "
                    "without them it stays a draft with a warning naming what is "
                    "missing."
                ),
                effect=ToolEffect.READ,
                args_model=PromoteArgs,
                run=self.promote,
            )
        )
