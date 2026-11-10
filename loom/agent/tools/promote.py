"""The ``promote`` tool: propose an algorithm promotion; a human approves it (§11).

The tool never writes the target file. It records a durable pending proposal
and answers with the algorithm, the sha256, the file that would be created and
the endpoint a human calls to approve it. The READ effect is deliberate: the
free profile asks for no approval of reads, so no autonomy preset can turn the
proposal into an automatic write — only the human approval endpoint writes.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from pathlib import Path
from typing import Literal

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


class PromoteTools:
    """The promote tool bound to one session's corpus and deployment roots."""

    def __init__(
        self,
        *,
        store: SessionStore,
        session_id: str,
        skills_root: str | Path,
        registry_root: str | Path,
    ) -> None:
        self._store = store
        self._session_id = session_id
        self._skills_root = skills_root
        self._registry_root = registry_root

    def promote(self, args: Mapping[str, object]) -> ToolResult:
        """Record a pending proposal; the target file waits for a human."""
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
                skills_root=self._skills_root,
                registry_root=self._registry_root,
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
        summary = (
            f"promotion proposed: {proposal['name']} -> {proposal['target']}"
            " (waiting for human approval)"
        )
        return ToolResult(
            ok=True,
            output=(
                f"{summary}; approve with POST {proposal['approval_endpoint']}."
                " The algorithm stays in the corpus either way."
            ),
            summary=summary,
            data={"approval_required": True, "proposal": proposal},
        )

    def register(self, registry: ToolRegistry) -> None:
        registry.register(
            ToolSpec(
                name="promote",
                description=(
                    "Propose turning a corpus algorithm into a reusable artifact: a "
                    "skill, a registry pipeline draft or a chain step. It only records "
                    "a proposal (approval_required) — a human approves it before any "
                    "file is written, and the algorithm stays in the corpus. A "
                    "pipeline proposal must also name analysis_type, nextflow and a "
                    "pinned revision, because a registry manifest without them cannot "
                    "be used."
                ),
                effect=ToolEffect.READ,
                args_model=PromoteArgs,
                run=self.promote,
            )
        )
