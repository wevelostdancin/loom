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
from typing import Any, Literal, cast

from pydantic import Field

from loom.agent.tools.base import ToolArgs, ToolEffect, ToolRegistry, ToolResult, ToolSpec
from loom.corpus.models import (
    ENTITY_MODELS,
    Algorithm,
    Claim,
    EntityKind,
    ExperimentNote,
    ValidationError,
    canonical_payload,
)
from loom.corpus.service import (
    attach_algorithm,
    attach_claim,
    attach_entity,
    attach_experiment_note,
)

__all__ = ["CorpusAddArgs", "CorpusTools"]

logger = logging.getLogger(__name__)

#: Flat argument names each kind accepted before the ``payload`` envelope.
#: They stay accepted so an older caller (and the research prompt) keeps
#: working; a value inside ``payload`` wins over its flat twin.
_FLAT_FIELDS: dict[str, tuple[str, ...]] = {
    "claim": ("text", "paper_id", "locator", "quote"),
    "algorithm": ("name", "description", "artifact_path", "sha256"),
    "experiment_note": ("text", "run_id", "artifact_path"),
}


class CorpusAddArgs(ToolArgs):
    """One corpus entity: ``kind`` selects the model its ``payload`` must fit."""

    kind: Literal[
        "paper",
        "claim",
        "dataset",
        "method",
        "algorithm",
        "hypothesis",
        "experiment_note",
    ]
    #: The entity fields, exactly those of the kind's dataclass (spec §8.1).
    payload: dict[str, Any] = Field(default_factory=dict)
    #: Flat aliases of the claim/algorithm/experiment_note payload.
    text: str = Field(default="", max_length=4000)
    paper_id: str = Field(default="", max_length=200)
    locator: str = Field(default="", max_length=500)
    quote: str = Field(default="", max_length=4000)
    name: str = Field(default="", max_length=200)
    description: str = Field(default="", max_length=4000)
    artifact_path: str = Field(default="", max_length=1000)
    sha256: str = Field(default="", max_length=64)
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
                    "corpus as {kind, payload}, where payload carries exactly the "
                    "fields of that kind (spec §8.1): paper {title, authors, year, "
                    "abstract, pmid?, pmcid?, doi?, source}; claim {text, paper_id, "
                    "locator, quote} — a claim without its paper or its locator is "
                    "refused; dataset {description, accession, source}; method "
                    "{description, paper_id?, dataset_id?, locator?}; algorithm "
                    "{name, description, artifact_path, sha256} — the digest of the "
                    "artifact is mandatory; hypothesis {text, status, links?}; "
                    "experiment_note {text, run_id?, artifact_path?} — numbers need "
                    "the run_id or artifact_path they came from. A claim, algorithm "
                    "or experiment_note may also be sent as flat arguments."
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
        payload = self._payload(kind, args)
        if kind == "claim":
            claim = Claim(**canonical_payload("claim", payload))
            return attach_claim(self._store, claim, session_id=self._session_id, topic_id=topic_id)
        if kind == "algorithm":
            # The session is the tool's, never a value the model can claim.
            payload["session_id"] = self._session_id
            algorithm = Algorithm(**canonical_payload("algorithm", payload))
            return attach_algorithm(
                self._store, algorithm, session_id=self._session_id, topic_id=topic_id
            )
        if kind == "experiment_note":
            note = ExperimentNote(**canonical_payload("experiment_note", payload))
            return attach_experiment_note(
                self._store, note, session_id=self._session_id, topic_id=topic_id
            )
        if kind not in ENTITY_MODELS:
            raise ValidationError(f"unknown corpus entity kind {kind!r}")
        return attach_entity(
            self._store,
            cast(EntityKind, kind),
            payload,
            session_id=self._session_id,
            topic_id=topic_id,
        )

    @staticmethod
    def _payload(kind: str, args: Mapping[str, Any]) -> dict[str, Any]:
        """Merge the ``payload`` envelope with the flat aliases of ``kind``."""
        merged = {name: args[name] for name in _FLAT_FIELDS.get(kind, ()) if args.get(name)}
        envelope = args.get("payload")
        if isinstance(envelope, Mapping):
            merged.update(envelope)
        return merged
