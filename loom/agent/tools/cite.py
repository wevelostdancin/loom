"""``bibtex_export``: the corpus papers as a BibTeX file (spec §10, §15).

A literature review ends with a bibliography a human can drop into a paper.
The tool renders the papers already attached to a topic or a session — it
never invents a citation — and stores the ``.bib`` as an artifact so the
export keeps the provenance of the run that asked for it.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping, Sequence
from typing import Any

from loom.agent.tools.base import (
    TOOL_ERROR,
    ToolArgs,
    ToolEffect,
    ToolRegistry,
    ToolResult,
    ToolSpec,
)
from loom.corpus.store import CorpusStore
from loom.provenance.artifacts import ArtifactStore

__all__ = ["BibtexExportArgs", "CiteTools", "render_bibtex"]

logger = logging.getLogger(__name__)


class BibtexExportArgs(ToolArgs):
    """Which corpus to export; the current session when neither is given."""

    topic_id: str | None = None
    session_id: str | None = None


def _field(name: str, value: Any) -> str:
    """One BibTeX field; braces are balanced by turning them into parentheses."""
    text = str(value).replace("{", "(").replace("}", ")").replace("\n", " ").strip()
    return f"  {name} = {{{text}}}"


def _entry_key(payload: Mapping[str, Any], index: int, seen: set[str]) -> str:
    """A stable, unique citation key: the PMID, else the position."""
    pmid = str(payload.get("pmid") or "").strip()
    base = f"pmid{pmid}" if pmid else f"paper{index}"
    key = base
    suffix = 2
    while key in seen:
        key = f"{base}_{suffix}"
        suffix += 1
    seen.add(key)
    return key


def render_bibtex(papers: Sequence[Mapping[str, Any]]) -> str:
    """Render paper payloads as ``@article`` entries with their identifiers."""
    entries: list[str] = []
    seen: set[str] = set()
    for index, payload in enumerate(papers, start=1):
        fields = [
            _field("title", payload.get("title") or ""),
            _field("author", " and ".join(str(author) for author in payload.get("authors") or ())),
            _field("year", payload.get("year") or ""),
        ]
        for name in ("pmid", "doi"):
            value = payload.get(name)
            if value:
                fields.append(_field(name, value))
        body = ",\n".join(fields)
        entries.append(f"@article{{{_entry_key(payload, index, seen)},\n{body}\n}}")
    return "\n\n".join(entries) + ("\n" if entries else "")


class CiteTools:
    """The ``bibtex_export`` tool bound to one corpus and artifact store.

    Args:
        corpus: Corpus storage the papers are read from.
        artifacts: Artifact store the ``.bib`` is written into; without one the
            tool still returns the content.
        session_id: Session the tool runs for; the default export scope and the
            artifact owner.

    """

    def __init__(
        self,
        *,
        corpus: CorpusStore,
        artifacts: ArtifactStore | None = None,
        session_id: str = "",
    ) -> None:
        self._corpus = corpus
        self._artifacts = artifacts
        self._session_id = session_id

    def register(self, registry: ToolRegistry) -> None:
        registry.register(
            ToolSpec(
                name="bibtex_export",
                description=(
                    "Export the papers of a research topic (topic_id) or a session "
                    "(session_id, the current one by default) as BibTeX. Returns the "
                    ".bib content and stores it as an artifact: @article entries with "
                    "title, author, year, pmid and doi. Only papers already in the "
                    "corpus are exported."
                ),
                # Reads the corpus; the .bib lands in the artifact store, which is
                # provenance rather than a workspace write (never HITL-gated).
                effect=ToolEffect.READ,
                args_model=BibtexExportArgs,
                run=self.export,
            )
        )

    def export(self, args: Mapping[str, Any]) -> ToolResult:
        """Render the scope's papers as BibTeX and store the ``.bib`` artifact."""
        topic_id = args.get("topic_id") or None
        session_id = args.get("session_id") or self._session_id or None
        try:
            if topic_id:
                entities = self._corpus.by_topic(topic_id, kind="paper")
            elif session_id:
                entities = [
                    entity
                    for entity in self._corpus.by_session(session_id)
                    if entity.kind == "paper"
                ]
            else:
                return ToolResult(
                    ok=False,
                    error="bibtex_export needs a topic_id or a session_id to export",
                )
        except Exception as exc:  # the tool contract: a store miss is a result
            logger.exception("bibtex_export: corpus read failed")
            return ToolResult(ok=False, error_code=TOOL_ERROR, error=f"bibtex_export: {exc}")
        if not entities:
            scope = f"topic {topic_id}" if topic_id else f"session {session_id}"
            return ToolResult(ok=False, error=f"bibtex_export: no papers in {scope}")
        content = render_bibtex([entity.payload for entity in entities])
        artifact = ""
        if self._artifacts is not None and session_id:
            try:
                artifact = self._artifacts.put_bytes(
                    session_id, "citations.bib", content.encode("utf-8")
                )
            except Exception as exc:  # a store miss costs the artifact, not the export
                logger.exception("bibtex_export: artifact write failed")
                return ToolResult(ok=False, error_code=TOOL_ERROR, error=f"bibtex_export: {exc}")
        return ToolResult(
            ok=True,
            output=content,
            summary=f"bibtex_export: {len(entities)} paper(s)"
            + (f" → {artifact}" if artifact else ""),
            data={"count": len(entities), "artifact": artifact or None},
            artifacts=(artifact,) if artifact else (),
        )
