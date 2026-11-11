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

import json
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
    list_entities,
)
from loom.corpus.service import update_hypothesis as update_hypothesis_status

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


class CorpusUpdateHypothesisArgs(ToolArgs):
    """Move a hypothesis to a status, naming the evidence that decided it."""

    hypothesis_id: str = Field(min_length=1, max_length=64)
    status: Literal["open", "supported", "refuted", "blocked"]
    evidence_ids: list[str] = Field(
        default_factory=list,
        max_length=50,
        description=(
            "Corpus ids (experiment_note, claim, algorithm) or run ids of this "
            "session that justify the status. Required for supported/refuted."
        ),
    )
    note: str = Field(default="", max_length=2000, description="One line: what decided the status.")
    blocked_reason: str = Field(
        default="",
        max_length=2000,
        description=(
            "Required for blocked: the decision, access or input only a human can "
            "provide. A blocked hypothesis carries no statistics."
        ),
    )
    statistics: dict[str, Any] | None = Field(
        default=None,
        description=(
            "Required for supported/refuted. Fields: test (non-empty string, e.g. "
            "'Welch t-test', 'DESeq2 Wald'); n (int > 0); effect_size (number or a "
            "non-empty string such as 'log2FC=1.4'); p_value or padj (a number in "
            "(0, 1]; padj is preferred when both are given); confounders_checked "
            "(a non-empty list of strings; ['none identified'] is allowed); "
            "negative_control (a non-empty string: the control or null model that "
            "shows the effect is not an artifact). A status change is refused while "
            "any of them is missing or invalid."
        ),
    )


class CorpusListArgs(ToolArgs):
    """Inventory of the research memory: what is already known."""

    kind: (
        Literal[
            "paper",
            "claim",
            "dataset",
            "method",
            "algorithm",
            "hypothesis",
            "experiment_note",
        ]
        | None
    ) = None
    topic_id: str | None = Field(default=None, max_length=64)
    limit: int = Field(default=50, ge=1, le=200)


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
        self._register_hypothesis_tools(registry)

    def _register_hypothesis_tools(self, registry: ToolRegistry) -> None:
        """corpus_update_hypothesis and corpus_list, next to corpus_add."""
        registry.register(
            ToolSpec(
                name="corpus_update_hypothesis",
                description=(
                    "Move a hypothesis to open/supported/refuted/blocked. A supported "
                    "or refuted status REQUIRES evidence_ids (corpus ids experiment_note/"
                    "claim/algorithm, or run ids of this session) AND statistics: "
                    "test, n > 0, effect_size, p_value or padj, confounders_checked "
                    "(non-empty; ['none identified'] allowed) and negative_control. "
                    "The change is refused while any of them is missing or invalid. An "
                    "evidence id that does not exist is refused too, and the evidence "
                    "is linked to the hypothesis, so the conclusion can always be "
                    "traced back and re-checked. A blocked status REQUIRES "
                    "blocked_reason (the decision or access only a human can provide) "
                    "and takes no statistics: the hypothesis waits for a human instead "
                    "of concluding."
                ),
                effect=ToolEffect.READ,
                args_model=CorpusUpdateHypothesisArgs,
                run=self.update_hypothesis,
                parallel_safe=False,
            )
        )
        registry.register(
            ToolSpec(
                name="corpus_list",
                description=(
                    "List the research memory of this topic/session: hypotheses "
                    "with their status, saved algorithms, claims and experiment "
                    "notes. Use it before proposing another experiment or before "
                    "promoting an algorithm."
                ),
                effect=ToolEffect.READ,
                args_model=CorpusListArgs,
                run=self.list_corpus,
                parallel_safe=False,
            )
        )

    def update_hypothesis(self, args: Mapping[str, Any]) -> ToolResult:
        """Move a hypothesis; never raises (the tool contract)."""
        hypothesis_id = str(args.get("hypothesis_id") or "").strip()
        status = str(args.get("status") or "").strip()
        raw_ids = args.get("evidence_ids")
        evidence_ids = [str(item) for item in raw_ids] if isinstance(raw_ids, list) else []
        note = str(args.get("note") or "").strip() or None
        blocked_reason = str(args.get("blocked_reason") or "").strip() or None
        raw_statistics = args.get("statistics")
        statistics = dict(raw_statistics) if isinstance(raw_statistics, Mapping) else None
        try:
            result = update_hypothesis_status(
                self._store,
                hypothesis_id,
                status=status,
                evidence_ids=evidence_ids,
                note=note,
                statistics=statistics,
                blocked_reason=blocked_reason,
                session_id=self._session_id,
            )
        except ValidationError as exc:
            return ToolResult(
                ok=False,
                error_code="invalid_hypothesis_update",
                error=f"corpus_update_hypothesis: {exc}",
            )
        except Exception:  # a handler never raises: the loop needs an observation
            logger.exception("session %s: hypothesis update failed", self._session_id)
            return ToolResult(
                ok=False,
                error_code="hypothesis_update_failed",
                error="corpus_update_hypothesis: the change could not be recorded",
            )
        recorded = ", statistics recorded" if result.get("statistics") else ""
        return ToolResult(
            ok=True,
            output=(
                f"hypothesis {hypothesis_id} -> {status}"
                f" (evidence: {len(result['evidence'])}, links: {len(result['links'])}{recorded})"
            ),
            summary=f"corpus: hypothesis {status}",
            data=result,
        )

    def list_corpus(self, args: Mapping[str, Any]) -> ToolResult:
        """The inventory of the topic/session; never raises."""
        topic_id = str(args.get("topic_id") or "").strip() or None
        if topic_id is None and self._topic_id is not None:
            topic_id = self._topic_id()
        kind = str(args.get("kind") or "").strip() or None
        try:
            limit = max(1, min(int(args.get("limit") or 50), 200))
        except (TypeError, ValueError):
            limit = 50
        try:
            entities = list_entities(
                self._store,
                session_id=self._session_id,
                topic_id=topic_id,
                kind=kind,
                limit=limit,
            )
        except Exception:
            logger.exception("session %s: corpus listing failed", self._session_id)
            return ToolResult(
                ok=False,
                error_code="corpus_list_failed",
                error="corpus_list: the corpus could not be read",
            )
        counts: dict[str, int] = {}
        for entity in entities:
            counts[entity["kind"]] = counts.get(entity["kind"], 0) + 1
        summary = ", ".join(f"{name}: {count}" for name, count in sorted(counts.items()))
        return ToolResult(
            ok=True,
            output=json.dumps(entities, ensure_ascii=False, indent=2)[:20000],
            summary=f"corpus: {len(entities)} entries" + (f" ({summary})" if summary else ""),
            data={"entities": entities, "topic_id": topic_id},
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
