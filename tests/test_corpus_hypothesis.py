"""The research loop closes: a hypothesis moves only with its evidence.

A supported or refuted hypothesis is a claim about the world, and the corpus
rule is that every such claim names what decided it. These tests pin that rule,
the links it writes, the audit trail, and the inventory the agent reads before
proposing another experiment.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from loom.agent.tools.base import ToolDispatcher, ToolRegistry
from loom.agent.tools.corpus import CorpusTools
from loom.corpus.models import ValidationError
from loom.corpus.service import (
    REL_HYPOTHESIS_EVIDENCE,
    attach_entity,
    list_entities,
    update_hypothesis,
)
from loom.corpus.store import SqliteCorpusStore
from loom.execution.ledger import RunLedger
from loom.server.store import SessionStore


@pytest.fixture()
def store(tmp_path: Path):
    s = SessionStore(str(tmp_path / "loom.db"))
    s.create_session("s1", source="interactive", agent_mode="explore")
    yield s
    s.close()


def _hypothesis(store: SessionStore, text: str = "Drought raises ABA") -> str:
    return attach_entity(store, "hypothesis", {"text": text}, session_id="s1")


def _note(store: SessionStore) -> str:
    return attach_entity(
        store,
        "experiment_note",
        {"text": "ABA rose 3.1x (p=0.004)", "run_id": "run-1"},
        session_id="s1",
    )


def _statistics() -> dict[str, object]:
    return {
        "test": "Welch t-test",
        "n": 12,
        "effect_size": -1.8,
        "p_value": 0.004,
        "padj": 0.012,
        "confounders_checked": ["batch"],
        "negative_control": "shuffled labels gave no enrichment",
    }


def test_a_hypothesis_moves_only_with_evidence(store: SessionStore) -> None:
    hypothesis = _hypothesis(store)
    note = _note(store)

    result = update_hypothesis(
        store,
        hypothesis,
        status="supported",
        evidence_ids=[note],
        note="the drought arm showed the expected induction",
        statistics=_statistics(),
        session_id="s1",
    )

    assert result["status"] == "supported"
    assert result["evidence"] == [{"id": note, "kind": "experiment_note"}]
    stored = SqliteCorpusStore(store).get(hypothesis)
    assert stored is not None
    assert stored.payload["status"] == "supported"
    assert stored.payload["note"].startswith("the drought arm")
    assert note in stored.payload["links"]


def _notebook_note(
    store: SessionStore,
    *,
    clean: bool,
    artifact_path: str = "",
    run_id: str = "nb-1",
) -> str:
    parts = ["notebook lab.ipynb: ran 1 code cell(s)"]
    if clean:
        parts.append("clean run (restart & run all)")
    parts.append("stdout: 0.42")
    payload: dict[str, object] = {"text": "; ".join(parts), "run_id": run_id}
    if artifact_path:
        payload["artifact_path"] = artifact_path
    return attach_entity(store, "experiment_note", payload, session_id="s1")


def test_a_notebook_note_needs_a_clean_run_to_close(store: SessionStore) -> None:
    hypothesis = _hypothesis(store)
    stale = _notebook_note(store, clean=False)

    with pytest.raises(ValidationError, match="notebook_verify"):
        update_hypothesis(
            store,
            hypothesis,
            status="supported",
            evidence_ids=[stale],
            statistics=_statistics(),
            session_id="s1",
        )

    stored = SqliteCorpusStore(store).get(hypothesis)
    assert stored is not None and stored.payload["status"] == "open"

    clean = _notebook_note(store, clean=True, run_id="nb-2")
    result = update_hypothesis(
        store,
        hypothesis,
        status="supported",
        evidence_ids=[clean],
        statistics=_statistics(),
        session_id="s1",
    )

    assert result["status"] == "supported"
    # The closure invalidated the critic's verdict: a fresh review is required.
    assert store.get_fact("s1", "critic_review") == {"reviewed": False, "verdict": "stale"}


def test_a_notebook_algorithm_needs_its_clean_run_note(store: SessionStore) -> None:
    hypothesis = _hypothesis(store)
    algorithm = attach_entity(
        store,
        "algorithm",
        {
            "name": "lab",
            "description": "notebook lab.ipynb",
            "session_id": "s1",
            "artifact_path": "art-1",
            "sha256": "a" * 64,
        },
        session_id="s1",
    )

    with pytest.raises(ValidationError, match="notebook_verify"):
        update_hypothesis(
            store,
            hypothesis,
            status="refuted",
            evidence_ids=[algorithm],
            statistics=_statistics(),
            session_id="s1",
        )

    # A clean run of ANOTHER notebook is not the proof of this artifact.
    other = _notebook_note(store, clean=True, artifact_path="art-2", run_id="nb-2")
    with pytest.raises(ValidationError, match="notebook_verify"):
        update_hypothesis(
            store,
            hypothesis,
            status="refuted",
            evidence_ids=[algorithm, other],
            statistics=_statistics(),
            session_id="s1",
        )

    note = _notebook_note(store, clean=True, artifact_path="art-1", run_id="nb-3")
    result = update_hypothesis(
        store,
        hypothesis,
        status="refuted",
        evidence_ids=[algorithm, note],
        statistics=_statistics(),
        session_id="s1",
    )

    assert result["status"] == "refuted"


def test_supported_without_evidence_is_refused(store: SessionStore) -> None:
    hypothesis = _hypothesis(store)

    with pytest.raises(ValidationError, match="needs at least one evidence"):
        update_hypothesis(
            store, hypothesis, status="supported", statistics=_statistics(), session_id="s1"
        )

    stored = SqliteCorpusStore(store).get(hypothesis)
    assert stored is not None and stored.payload["status"] == "open"


def test_unknown_evidence_is_refused(store: SessionStore) -> None:
    hypothesis = _hypothesis(store)

    with pytest.raises(ValidationError, match="does not exist"):
        update_hypothesis(
            store,
            hypothesis,
            status="refuted",
            evidence_ids=["nope"],
            statistics=_statistics(),
            session_id="s1",
        )


def test_a_paper_is_not_evidence_for_a_hypothesis(store: SessionStore) -> None:
    hypothesis = _hypothesis(store)
    paper = attach_entity(
        store,
        "paper",
        {"title": "A paper", "authors": ["A"], "year": 2024, "abstract": ""},
        session_id="s1",
    )

    with pytest.raises(ValidationError, match="only"):
        update_hypothesis(
            store,
            hypothesis,
            status="supported",
            evidence_ids=[paper],
            statistics=_statistics(),
            session_id="s1",
        )


def test_a_run_of_the_session_is_evidence(
    store: SessionStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    hypothesis = _hypothesis(store)
    monkeypatch.setattr(
        RunLedger,
        "find",
        lambda self, run_id=None, **kwargs: (
            SimpleNamespace(session_id="s1") if run_id == "run-1" else None
        ),
    )

    result = update_hypothesis(
        store,
        hypothesis,
        status="supported",
        evidence_ids=["run-1"],
        statistics=_statistics(),
        session_id="s1",
    )

    assert result["evidence"] == [{"id": "run-1", "kind": "run"}]
    # A run is not a corpus entity: it is recorded as a link id, not a corpus row.
    assert "run-1" in result["links"]


def test_the_change_leaves_an_audit_trail(store: SessionStore) -> None:
    hypothesis = _hypothesis(store)
    note = _note(store)

    update_hypothesis(
        store,
        hypothesis,
        status="refuted",
        evidence_ids=[note],
        statistics=_statistics(),
        session_id="s1",
    )

    with store.locked() as conn:
        rows = conn.execute(
            "SELECT action, detail FROM audit WHERE action = 'corpus.hypothesis'"
        ).fetchall()
    assert rows and "-> refuted" in rows[-1]["detail"]
    assert store.get_fact("s1", "corpus_hypothesis")["status"] == "refuted"


def test_the_evidence_link_is_recorded(store: SessionStore) -> None:
    hypothesis = _hypothesis(store)
    note = _note(store)

    update_hypothesis(
        store,
        hypothesis,
        status="supported",
        evidence_ids=[note],
        statistics=_statistics(),
        session_id="s1",
    )

    with store.locked() as conn:
        rows = conn.execute(
            "SELECT src_id, dst_id, rel FROM corpus_links WHERE rel = ?",
            (REL_HYPOTHESIS_EVIDENCE,),
        ).fetchall()
    assert [(row["src_id"], row["dst_id"]) for row in rows] == [(hypothesis, note)]


def test_the_inventory_lists_hypotheses_with_their_status(store: SessionStore) -> None:
    hypothesis = _hypothesis(store)
    _note(store)
    update_hypothesis(
        store,
        hypothesis,
        status="supported",
        evidence_ids=[_note(store)],
        statistics=_statistics(),
        session_id="s1",
    )

    entities = list_entities(store, session_id="s1", kind="hypothesis")

    assert [entity["id"] for entity in entities] == [hypothesis]
    assert entities[0]["payload"]["status"] == "supported"


def test_the_tool_answers_a_refused_change_as_a_result(store: SessionStore) -> None:
    hypothesis = _hypothesis(store)
    tools = CorpusTools(store=store, session_id="s1")

    result = tools.update_hypothesis(
        {
            "hypothesis_id": hypothesis,
            "status": "supported",
            "evidence_ids": [],
            "statistics": _statistics(),
        }
    )

    assert result.ok is False
    assert result.error_code == "invalid_hypothesis_update"


def test_the_list_tool_returns_the_corpus(store: SessionStore) -> None:
    _hypothesis(store)
    _note(store)
    tools = CorpusTools(store=store, session_id="s1")

    result = tools.list_corpus({"kind": "hypothesis"})

    assert result.ok is True
    assert result.data["entities"][0]["kind"] == "hypothesis"


# --- blocked: the hypothesis needs a human, not a verdict --------------------


def test_a_blocked_hypothesis_needs_a_reason_not_statistics(store: SessionStore) -> None:
    """A blocker is a question for a human, not a conclusion about the world."""
    hypothesis = _hypothesis(store)

    result = update_hypothesis(
        store,
        hypothesis,
        status="blocked",
        blocked_reason="нужен доступ к закрытой базе",
        session_id="s1",
    )

    assert result["status"] == "blocked"
    stored = SqliteCorpusStore(store).get(hypothesis)
    assert stored is not None
    assert stored.payload["status"] == "blocked"
    assert stored.payload["blocked_reason"] == "нужен доступ к закрытой базе"
    assert stored.payload.get("statistics") is None  # no verdict, no numbers


def test_blocked_without_a_reason_is_refused(store: SessionStore) -> None:
    hypothesis = _hypothesis(store)

    with pytest.raises(ValidationError, match="blocked_reason"):
        update_hypothesis(store, hypothesis, status="blocked", session_id="s1")

    stored = SqliteCorpusStore(store).get(hypothesis)
    assert stored is not None and stored.payload["status"] == "open"


def test_reopening_a_blocked_hypothesis_clears_the_reason(store: SessionStore) -> None:
    hypothesis = _hypothesis(store)
    update_hypothesis(
        store, hypothesis, status="blocked", blocked_reason="нужен человек", session_id="s1"
    )

    update_hypothesis(store, hypothesis, status="open", session_id="s1")

    stored = SqliteCorpusStore(store).get(hypothesis)
    assert stored is not None
    assert stored.payload["status"] == "open"
    assert stored.payload["blocked_reason"] is None


def test_the_tool_schema_and_handler_accept_blocked(store: SessionStore) -> None:
    hypothesis = _hypothesis(store)
    registry = ToolRegistry()
    CorpusTools(store=store, session_id="s1").register(registry)

    spec = next(entry for entry in registry.specs() if entry["name"] == "corpus_update_hypothesis")
    status_enum = spec["parameters"]["properties"]["status"]["enum"]
    assert "blocked" in status_enum
    assert "blocked_reason" in spec["parameters"]["properties"]

    result = ToolDispatcher().run(
        registry.get("corpus_update_hypothesis"),
        {
            "hypothesis_id": hypothesis,
            "status": "blocked",
            "blocked_reason": "нужен доступ к базе",
        },
    )

    assert result.ok is True
    assert result.data["status"] == "blocked"
    stored = SqliteCorpusStore(store).get(hypothesis)
    assert stored is not None
    assert stored.payload["blocked_reason"] == "нужен доступ к базе"


def test_supported_still_requires_evidence_and_statistics(store: SessionStore) -> None:
    """The blocked path must not relax the closing gate."""
    hypothesis = _hypothesis(store)
    tools = CorpusTools(store=store, session_id="s1")

    without_stats = tools.update_hypothesis(
        {"hypothesis_id": hypothesis, "status": "supported", "evidence_ids": [_note(store)]}
    )
    without_evidence = tools.update_hypothesis(
        {
            "hypothesis_id": hypothesis,
            "status": "supported",
            "evidence_ids": [],
            "statistics": _statistics(),
        }
    )

    assert without_stats.ok is False and without_evidence.ok is False
    stored = SqliteCorpusStore(store).get(hypothesis)
    assert stored is not None and stored.payload["status"] == "open"
