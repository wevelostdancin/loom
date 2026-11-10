"""Research report sections and the bibtex_export tool (spec §10).

The report is deterministic: every statement carries the claim marker that
maps it to a paper, a locator and the quote; every number points at the
artifact that produced it and the journal step that recorded the run. The
report never claims a reproducibility verdict — hypothesis statuses describe
hypotheses only.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import loom.server.api as api_module
from loom.agent.tools.base import TOOL_ERROR, ToolDispatcher, ToolRegistry
from loom.agent.tools.cite import CiteTools
from loom.core.config import LoomConfig
from loom.corpus.models import CorpusEntity, canonical_payload
from loom.corpus.store import SqliteCorpusStore
from loom.provenance.artifacts import LocalStore
from loom.provenance.report_sections import render_research_report
from loom.server.api import create_app
from loom.server.store import SessionStore

_SESSION = "s1"
_ARTIFACT = f"runs/{_SESSION}/notebooks/experiment.ipynb"
_SHA = "a" * 64

_HEADINGS = (
    "## Вопрос",
    "## Что прочитано",
    "## Синтез",
    "## Гипотезы",
    "## Эксперименты",
    "## Алгоритмы",
    "## Источники",
)


def _entity(
    kind: str, payload: dict, *, index: int = 0, session_id: str = _SESSION
) -> CorpusEntity:
    return CorpusEntity(
        id=f"{kind}-{index}",
        kind=kind,
        topic_id=None,
        session_id=session_id,
        created_at="2026-11-09T00:00:00+00:00",
        payload=canonical_payload(kind, payload),
    )


def _paper(index: int = 0, **overrides) -> CorpusEntity:
    payload = {
        "title": "Drought response in maize roots",
        "authors": ["Li, Q.", "Doe, A."],
        "year": 2024,
        "abstract": "We profile maize roots across a drought time course.",
        "pmid": "123456",
        "pmcid": "PMC10234567",
        "doi": "10.1000/xyz",
        "source": "pubmed",
    }
    payload.update(overrides)
    return _entity("paper", payload, index=index)


def _claim(paper: CorpusEntity, index: int = 1, **overrides) -> CorpusEntity:
    payload = {
        "text": f"maize roots induce suberin biosynthesis under drought ({index})",
        "paper_id": paper.id,
        "locator": "section:Methods#p3",
        "quote": "suberin biosynthesis genes were induced 4-fold",
    }
    payload.update(overrides)
    return _entity("claim", payload, index=index)


def _report(corpus: list[CorpusEntity], **kwargs) -> str:
    return render_research_report(
        session_id=_SESSION,
        question="How do maize roots respond to drought?",
        corpus=corpus,
        **kwargs,
    )


def _section(text: str, heading: str) -> str:
    """One report section, from its heading to the next heading."""
    body = text.split(heading, 1)[1]
    return body.split("\n## ", 1)[0]


def test_report_sections_order_and_markers() -> None:
    paper = _paper()
    claims = [_claim(paper, index=index) for index in range(1, 13)]
    text = _report(
        [
            paper,
            *claims,
            _entity("hypothesis", {"text": "suberin rises under drought", "status": "open"}),
            _entity(
                "experiment_note",
                {"text": "mean root length 12.5 cm", "run_id": "nb-1", "artifact_path": _ARTIFACT},
            ),
            _entity(
                "algorithm",
                {
                    "name": "experiment",
                    "description": "notebook experiment.ipynb",
                    "session_id": _SESSION,
                    "artifact_path": _ARTIFACT,
                    "sha256": _SHA,
                },
            ),
        ]
    )

    positions = [text.index(heading) for heading in _HEADINGS]
    assert positions == sorted(positions)
    assert "[C1]" in _section(text, "## Синтез")
    assert "[C12]" in _section(text, "## Синтез")


def test_sources_section_maps_marker_to_paper_locator_quote() -> None:
    paper = _paper(pmcid=None, doi=None)
    text = _report([paper, _claim(paper)])

    sources = _section(text, "## Источники")
    assert 'C1 → Paper "Drought response in maize roots" (PMID 123456)' in sources
    assert 'locator "section:Methods#p3"' in sources
    assert 'quote "suberin biosynthesis genes were induced 4-fold"' in sources


def test_numbers_reference_artifact_and_journal_step() -> None:
    paper = _paper()
    note = _entity(
        "experiment_note",
        {
            "text": "mean root length 12.5 cm across 3 replicates",
            "run_id": "nb-1",
            "artifact_path": _ARTIFACT,
        },
    )
    text = _report(
        [paper, note],
        artifacts=[{"path": _ARTIFACT, "sha256": _SHA}],
        journal_steps=[{"seq": 7, "tool": "notebook_run", "artifacts": [_ARTIFACT]}],
    )

    experiments = _section(text, "## Эксперименты")
    assert "12.5" in experiments
    assert _ARTIFACT in experiments
    assert _SHA in experiments
    assert "journal step 7" in experiments


def test_numbers_reference_run_when_note_carries_only_run_id() -> None:
    """A note validated by run_id alone (corpus §7.1) still cites its run."""
    note = _entity(
        "experiment_note",
        {"text": "mean root length 12.5 cm across 3 replicates", "run_id": "nb-7"},
    )
    text = _report([note])

    experiments = _section(text, "## Эксперименты")
    assert "12.5" in experiments
    assert "run nb-7" in experiments
    assert "not recorded" not in experiments


def test_no_verdict_claimed() -> None:
    paper = _paper()
    text = _report(
        [
            paper,
            _claim(paper),
            _entity("hypothesis", {"text": "suberin rises under drought", "status": "supported"}),
        ]
    )

    lower = text.lower()
    assert "not a reproducibility verdict" in lower
    assert "reproduced" not in lower
    assert lower.count("verdict") == 1
    hypotheses = _section(text, "## Гипотезы")
    assert "[supported]" in hypotheses


def test_bibtex_export_emits_valid_bib(tmp_path: Path) -> None:
    store = SessionStore(str(tmp_path / "loom.db"))
    store.create_session(_SESSION, source="interactive")
    corpus = SqliteCorpusStore(store)
    corpus.add_entity(
        "paper",
        {
            "title": "Drought response in maize roots",
            "authors": ["Li, Q.", "Doe, A."],
            "year": 2024,
            "abstract": "We profile maize roots across a drought time course.",
            "pmid": "123456",
            "doi": "10.1000/xyz",
            "source": "pubmed",
        },
        session_id=_SESSION,
    )
    artifacts = LocalStore(tmp_path / "artifacts")
    registry = ToolRegistry()
    CiteTools(corpus=corpus, artifacts=artifacts, session_id=_SESSION).register(registry)

    result = ToolDispatcher().run(registry.get("bibtex_export"), {})

    assert result.ok, result.error
    assert "@article{" in result.output
    assert "@article{pmid123456," in result.output
    assert "title = {Drought response in maize roots}" in result.output
    assert "author = {Li, Q. and Doe, A.}" in result.output
    assert "year = {2024}" in result.output
    assert "pmid = {123456}" in result.output
    assert "doi = {10.1000/xyz}" in result.output
    artifact = result.data["artifact"]
    assert artifact.endswith(".bib")
    assert artifacts.read_bytes(artifact).decode("utf-8") == result.output

    corpus.add_entity(
        "paper",
        {
            "title": "A second paper of the topic",
            "authors": ["Roe, B."],
            "year": 2025,
            "abstract": "A second paper attached directly to the topic.",
            "doi": "10.1000/abc",
        },
        topic_id="t1",
    )
    by_topic = ToolDispatcher().run(registry.get("bibtex_export"), {"topic_id": "t1"})

    assert by_topic.ok, by_topic.error
    assert by_topic.data["count"] == 1
    assert "title = {A second paper of the topic}" in by_topic.output

    empty = ToolDispatcher().run(registry.get("bibtex_export"), {"session_id": "s-empty"})
    assert not empty.ok
    assert "no papers" in (empty.error or "")


def test_bibtex_export_reports_a_broken_payload_instead_of_raising(tmp_path: Path) -> None:
    """A corrupt row is a failed result, never an exception (tool contract)."""
    store = SessionStore(str(tmp_path / "loom.db"))
    store.create_session(_SESSION, source="interactive")
    corpus = SqliteCorpusStore(store)
    corpus.add_entity(
        "paper",
        {
            "title": "Drought response in maize roots",
            # Not a list: a row written before the field was typed, or by a
            # producer that did not go through Paper.
            "authors": 7,
            "year": 2024,
            "abstract": "A row whose authors field is not iterable.",
            "pmid": "123456",
        },
        session_id=_SESSION,
    )
    registry = ToolRegistry()
    CiteTools(corpus=corpus, session_id=_SESSION).register(registry)

    result = ToolDispatcher().run(registry.get("bibtex_export"), {})

    assert result.ok is False
    assert result.error_code == TOOL_ERROR
    assert result.error and result.error.startswith("bibtex_export:")
    assert result.output == ""


@pytest.fixture()
def client(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> TestClient:
    monkeypatch.setattr(api_module, "check_nextflow", lambda config: "24.04.0")
    config = LoomConfig(db_path=str(tmp_path / "loom.db"))
    return TestClient(create_app(config))


def test_report_endpoint_returns_research_report(client: TestClient) -> None:
    store = client.app.state.store
    store.create_session(
        _SESSION, source="interactive", task_text="How do maize roots respond to drought?"
    )
    corpus = SqliteCorpusStore(store)
    paper_id = corpus.add_entity(
        "paper",
        {
            "title": "Drought response in maize roots",
            "authors": ["Li, Q."],
            "year": 2024,
            "abstract": "We profile maize roots across a drought time course.",
            "pmid": "123456",
            "doi": "10.1000/xyz",
            "source": "pubmed",
        },
        session_id=_SESSION,
    )
    corpus.add_entity(
        "claim",
        {
            "text": "maize roots induce suberin biosynthesis under drought",
            "paper_id": paper_id,
            "locator": "section:Methods#p3",
            "quote": "suberin biosynthesis genes were induced 4-fold",
        },
        session_id=_SESSION,
    )

    response = client.get(f"/sessions/{_SESSION}/report/research")

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/markdown")
    text = response.text
    for heading in _HEADINGS:
        assert heading in text
    assert "How do maize roots respond to drought?" in text
    assert "[C1]" in text
    assert "PMID 123456" in text

    store.create_session("s2", source="interactive", task_text="Nothing attached yet")
    assert client.get("/sessions/s2/report/research").status_code == 404
    assert client.get("/sessions/unknown/report/research").status_code == 404
