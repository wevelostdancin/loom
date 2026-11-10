"""The statistics gate: a hypothesis closes only with the numbers behind it.

Evidence says where a result came from; the statistics say whether the result
shows anything at all. A supported or refuted hypothesis is a claim about the
world, so the corpus refuses to record one while its test, n, effect size,
p-value/padj, checked confounders or negative control are missing or invalid.
These tests pin the refusal, the accepted payload, its audit trail and the tool
seam the model actually calls.
"""

from __future__ import annotations

from collections.abc import Generator
from pathlib import Path
from typing import Any

import pytest

from loom.agent.tools.base import ToolDispatcher, ToolRegistry
from loom.agent.tools.corpus import CorpusTools, CorpusUpdateHypothesisArgs
from loom.corpus.models import ValidationError
from loom.corpus.service import attach_entity, list_entities, update_hypothesis
from loom.corpus.store import SqliteCorpusStore
from loom.server.store import SessionStore

#: Every field a closing status must carry, in the order the refusal lists them.
REQUIRED_FIELDS = [
    "test",
    "n",
    "effect_size",
    "p_value or padj",
    "confounders_checked",
    "negative_control",
]


@pytest.fixture()
def store(tmp_path: Path) -> Generator[SessionStore, None, None]:
    s = SessionStore(str(tmp_path / "loom.db"))
    s.create_session("s1", source="interactive", agent_mode="explore")
    yield s
    s.close()


def _hypothesis(store: SessionStore, text: str = "Drought raises ABA") -> str:
    return attach_entity(store, "hypothesis", {"text": text}, session_id="s1")


def _note(store: SessionStore, text: str = "ABA rose 3.1x (p=0.004)") -> str:
    return attach_entity(
        store, "experiment_note", {"text": text, "run_id": "run-1"}, session_id="s1"
    )


def _statistics(**overrides: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "test": "Welch t-test",
        "n": 12,
        "effect_size": -1.8,
        "p_value": 0.004,
        "padj": 0.012,
        "confounders_checked": ["batch", "library depth"],
        "negative_control": "shuffled labels gave no enrichment",
    }
    payload.update(overrides)
    return payload


def _named_fields(message: str) -> list[str]:
    """The field list a refusal names, so a test can compare it exactly."""
    for marker in ("missing or invalid ", "needs statistics: missing "):
        if marker in message:
            return message.split(marker, 1)[1].split(", ")
    raise AssertionError(f"the refusal names no field list: {message!r}")


@pytest.mark.parametrize("status", ["supported", "refuted"])
def test_closing_without_statistics_is_refused(store: SessionStore, status: str) -> None:
    hypothesis = _hypothesis(store)

    with pytest.raises(ValidationError) as excinfo:
        update_hypothesis(
            store, hypothesis, status=status, evidence_ids=[_note(store)], session_id="s1"
        )

    assert _named_fields(str(excinfo.value)) == REQUIRED_FIELDS
    stored = SqliteCorpusStore(store).get(hypothesis)
    assert stored is not None and stored.payload["status"] == "open"


@pytest.mark.parametrize(
    ("overrides", "named"),
    [
        ({"test": ""}, ["test"]),
        ({"test": 5}, ["test"]),
        ({"n": 0}, ["n"]),
        ({"n": -3}, ["n"]),
        ({"n": "12"}, ["n"]),
        ({"effect_size": ""}, ["effect_size"]),
        ({"p_value": None, "padj": None}, ["p_value or padj"]),
        ({"p_value": 1.5, "padj": None}, ["p_value or padj"]),
        ({"p_value": 0, "padj": None}, ["p_value or padj"]),
        ({"confounders_checked": []}, ["confounders_checked"]),
        ({"confounders_checked": "batch"}, ["confounders_checked"]),
        ({"confounders_checked": ["  "]}, ["confounders_checked"]),
        ({"negative_control": "   "}, ["negative_control"]),
    ],
)
def test_each_missing_or_invalid_field_is_named(
    store: SessionStore, overrides: dict[str, Any], named: list[str]
) -> None:
    hypothesis = _hypothesis(store)

    with pytest.raises(ValidationError) as excinfo:
        update_hypothesis(
            store,
            hypothesis,
            status="supported",
            evidence_ids=[_note(store)],
            statistics=_statistics(**overrides),
            session_id="s1",
        )

    assert _named_fields(str(excinfo.value)) == named
    stored = SqliteCorpusStore(store).get(hypothesis)
    assert stored is not None and stored.payload["status"] == "open"


def test_a_complete_payload_is_stored_audited_and_returned(store: SessionStore) -> None:
    hypothesis = _hypothesis(store)
    note = _note(store)
    statistics = _statistics()

    result = update_hypothesis(
        store,
        hypothesis,
        status="supported",
        evidence_ids=[note],
        note="the drought arm showed the expected induction",
        statistics=statistics,
        session_id="s1",
    )

    assert result["statistics"] == statistics
    stored = SqliteCorpusStore(store).get(hypothesis)
    assert stored is not None
    assert stored.payload["statistics"] == statistics
    assert stored.payload["status"] == "supported"
    assert note in stored.payload["links"]
    with store.locked() as conn:
        row = conn.execute("SELECT detail FROM audit WHERE action = 'corpus.hypothesis'").fetchone()
    assert "stats=Welch t-test, n=12, padj=0.012" in row["detail"]
    fact = store.get_fact("s1", "corpus_hypothesis")
    assert fact["statistics"] == statistics
    assert fact["status"] == "supported"


def test_padj_is_preferred_over_p_value_in_the_audit(store: SessionStore) -> None:
    hypothesis = _hypothesis(store)
    statistics = _statistics(p_value=0.03, padj=0.01)

    update_hypothesis(
        store,
        hypothesis,
        status="supported",
        evidence_ids=[_note(store)],
        statistics=statistics,
        session_id="s1",
    )

    with store.locked() as conn:
        detail = conn.execute(
            "SELECT detail FROM audit WHERE action = 'corpus.hypothesis'"
        ).fetchone()["detail"]
    assert "padj=0.01" in detail
    assert " p=0.03" not in detail


def test_p_value_alone_is_enough(store: SessionStore) -> None:
    hypothesis = _hypothesis(store)
    statistics = _statistics(padj=None, p_value=0.02)

    result = update_hypothesis(
        store,
        hypothesis,
        status="refuted",
        evidence_ids=[_note(store)],
        statistics=statistics,
        session_id="s1",
    )

    assert result["statistics"]["padj"] is None
    assert result["statistics"]["p_value"] == 0.02
    with store.locked() as conn:
        detail = conn.execute(
            "SELECT detail FROM audit WHERE action = 'corpus.hypothesis'"
        ).fetchone()["detail"]
    assert "p=0.02" in detail


def test_an_effect_size_may_be_a_label(store: SessionStore) -> None:
    hypothesis = _hypothesis(store)

    result = update_hypothesis(
        store,
        hypothesis,
        status="supported",
        evidence_ids=[_note(store)],
        statistics=_statistics(effect_size="log2FC=1.4"),
        session_id="s1",
    )

    assert result["statistics"]["effect_size"] == "log2FC=1.4"


def test_confounders_may_be_declared_as_none_identified(store: SessionStore) -> None:
    hypothesis = _hypothesis(store)

    result = update_hypothesis(
        store,
        hypothesis,
        status="supported",
        evidence_ids=[_note(store)],
        statistics=_statistics(confounders_checked=["none identified"]),
        session_id="s1",
    )

    assert result["statistics"]["confounders_checked"] == ["none identified"]


def test_open_needs_no_statistics(store: SessionStore) -> None:
    hypothesis = _hypothesis(store)

    result = update_hypothesis(store, hypothesis, status="open", session_id="s1")

    assert result["statistics"] is None
    stored = SqliteCorpusStore(store).get(hypothesis)
    assert stored is not None and stored.payload.get("statistics") is None


def test_open_still_validates_the_statistics_it_is_given(store: SessionStore) -> None:
    hypothesis = _hypothesis(store)

    with pytest.raises(ValidationError) as excinfo:
        update_hypothesis(
            store,
            hypothesis,
            status="open",
            statistics={"test": "Welch t-test"},
            session_id="s1",
        )

    assert _named_fields(str(excinfo.value)) == REQUIRED_FIELDS[1:]


def test_the_inventory_exposes_the_statistics(store: SessionStore) -> None:
    hypothesis = _hypothesis(store)
    statistics = _statistics()
    update_hypothesis(
        store,
        hypothesis,
        status="supported",
        evidence_ids=[_note(store)],
        statistics=statistics,
        session_id="s1",
    )

    entities = list_entities(store, session_id="s1", kind="hypothesis")

    assert entities[0]["payload"]["statistics"] == statistics


def test_the_tool_passes_statistics_through(store: SessionStore) -> None:
    hypothesis = _hypothesis(store)
    note = _note(store)
    statistics = _statistics()
    registry = ToolRegistry()
    CorpusTools(store=store, session_id="s1").register(registry)

    result = ToolDispatcher().run(
        registry.get("corpus_update_hypothesis"),
        {
            "hypothesis_id": hypothesis,
            "status": "supported",
            "evidence_ids": [note],
            "statistics": statistics,
        },
    )

    assert result.ok is True
    assert "statistics recorded" in result.output
    stored = SqliteCorpusStore(store).get(hypothesis)
    assert stored is not None and stored.payload["statistics"] == statistics


def test_the_tool_refuses_a_close_without_statistics(store: SessionStore) -> None:
    hypothesis = _hypothesis(store)
    registry = ToolRegistry()
    CorpusTools(store=store, session_id="s1").register(registry)

    result = ToolDispatcher().run(
        registry.get("corpus_update_hypothesis"),
        {"hypothesis_id": hypothesis, "status": "refuted", "evidence_ids": [_note(store)]},
    )

    assert result.ok is False
    assert result.error_code == "invalid_hypothesis_update"
    assert "needs statistics" in (result.error or "")


def test_the_tool_rejects_a_malformed_statistics_argument(store: SessionStore) -> None:
    hypothesis = _hypothesis(store)
    registry = ToolRegistry()
    CorpusTools(store=store, session_id="s1").register(registry)

    result = ToolDispatcher().run(
        registry.get("corpus_update_hypothesis"),
        {"hypothesis_id": hypothesis, "status": "supported", "statistics": "not an object"},
    )

    assert result.ok is False
    assert result.error_code == "invalid_arguments"


def test_the_args_model_declares_the_required_fields() -> None:
    schema = CorpusUpdateHypothesisArgs.model_json_schema()
    statistics = schema["properties"]["statistics"]
    description = statistics.get("description", "")

    assert "statistics" in schema["properties"]
    for field in ("test", "n", "effect_size", "p_value", "padj", "confounders_checked"):
        assert field in description
    assert "negative_control" in description
