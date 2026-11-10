"""corpus_add: attach a provenance-checked finding to the session's corpus.

Spec §8.1: the corpus is the research memory of a session, and nothing enters
it without the evidence it came from. This tool is the agent-facing seam of
:mod:`loom.corpus.service`: a claim names the paper and the locator of its
quote, an algorithm names the artifact and its sha256, an experiment note's
numbers point at the run or artifact that produced them.

The effect is READ on purpose (the ``memory_add`` precedent): the tool writes
the corpus, not the workspace, and a delegated research child must be able to
attach what it found before it returns its synthesis (§8.3, §9). A WRITE effect
would send every attachment through the operator's approval gate, which
contradicts the freedom the Explore preset grants inside its own budget.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Mapping
from typing import Any, Literal

from pydantic import Field

from loom.agent.tools.base import ToolArgs, ToolEffect, ToolRegistry, ToolResult, ToolSpec
from loom.corpus.models import Algorithm, Claim, ExperimentNote, ValidationError
from loom.corpus.service import attach_algorithm, attach_claim, attach_experiment_note

__all__ = ["CorpusAddArgs", "CorpusTools"]

logger = logging.getLogger(__name__)


class CorpusAddArgs(ToolArgs):
    """One corpus entity: the kind selects which fields are mandatory."""

    kind: Literal["claim", "algorithm", "experiment_note"]
    #: claim: the finding, the paper it was read from and the locator of the quote.
    text: str = Field(default="", max_length=4000)
    paper_id: str = Field(default="", max_length=200)
    locator: str = Field(default="", max_length=500)
    quote: str = Field(default="", max_length=4000)
    #: algorithm: the code artifact and the digest that identifies its bytes.
    name: str = Field(default="", max_length=200)
    description: str = Field(default="", max_length=4000)
    artifact_path: str = Field(default="", max_length=1000)
    sha256: str = Field(default="", max_length=64)
    #: experiment_note: numbers always point at the run or artifact behind them.
    run_id: str = Field(default="", max_length=200)


class CorpusTools:
    """``corpus_add`` bound to one session's store and active topic."""

    def __init__(
        self,
        *,
        store: Any,
        session_id: str,
        topic_id: Callable[[], str | None] | None = None,
    ) -> None:
        self._store = store
        self._session_id = session_id
        # Read lazily: the topic a session works in is a fact that may be set
        # after the registry was built.
        self._topic_id = topic_id

    def register(self, registry: ToolRegistry) -> None:
        registry.register(
            ToolSpec(
                name="corpus_add",
                description=(
                    "Attach one provenance-checked finding to the session's research "
                    "corpus. kind='claim' needs text, paper_id, locator and quote (a "
                    "claim without a source is refused); kind='algorithm' needs name, "
                    "description, artifact_path and the sha256 of the artifact; "
                    "kind='experiment_note' needs text and, when it carries numbers, "
                    "the run_id or artifact_path they came from."
                ),
                # The corpus, not the workspace: the write semantics live in
                # parallel_safe=False (an exclusive barrier).
                effect=ToolEffect.READ,
                args_model=CorpusAddArgs,
                run=self.add,
                parallel_safe=False,
            )
        )

    def add(self, args: Mapping[str, Any]) -> ToolResult:
        """Attach one entity and return its id; never raises."""
        kind = str(args.get("kind") or "")
        try:
            topic_id = self._topic_id() if self._topic_id is not None else None
            entity_id = self._attach(kind, args, topic_id=topic_id)
        except ValidationError as exc:
            return ToolResult(ok=False, error_code="invalid_entity", error=f"corpus_add: {exc}")
        except Exception:  # a handler never raises: the loop needs an observation
            logger.exception("session %s: corpus attachment failed", self._session_id)
            return ToolResult(
                ok=False,
                error_code="corpus_add_failed",
                error="corpus_add: the entity could not be attached",
            )
        return ToolResult(
            ok=True,
            output=f"attached {kind} {entity_id}",
            summary=f"corpus: {kind}",
            data={"entity_id": entity_id, "kind": kind},
        )

    def _attach(self, kind: str, args: Mapping[str, Any], *, topic_id: str | None) -> str:
        """Build the typed entity of ``kind`` and attach it atomically."""
        if kind == "claim":
            claim = Claim(
                text=str(args.get("text") or ""),
                paper_id=str(args.get("paper_id") or ""),
                locator=str(args.get("locator") or ""),
                quote=str(args.get("quote") or ""),
            )
            return attach_claim(self._store, claim, session_id=self._session_id, topic_id=topic_id)
        if kind == "algorithm":
            algorithm = Algorithm(
                name=str(args.get("name") or ""),
                description=str(args.get("description") or ""),
                session_id=self._session_id,
                artifact_path=str(args.get("artifact_path") or ""),
                sha256=str(args.get("sha256") or ""),
            )
            return attach_algorithm(
                self._store, algorithm, session_id=self._session_id, topic_id=topic_id
            )
        if kind == "experiment_note":
            note = ExperimentNote(
                text=str(args.get("text") or ""),
                run_id=str(args.get("run_id") or "") or None,
                artifact_path=str(args.get("artifact_path") or "") or None,
            )
            return attach_experiment_note(
                self._store, note, session_id=self._session_id, topic_id=topic_id
            )
        raise ValidationError(f"unknown corpus entity kind {kind!r}")
