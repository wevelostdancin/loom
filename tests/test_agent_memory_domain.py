"""Evidence-backed domain memory and skill suggestions (frontier audit A6)."""

from __future__ import annotations

from types import SimpleNamespace

from loom.agent.memory import collect_prompt_memories, extract_memories, suggest_skill
from loom.store import SessionStore


class _FakeLLM:
    def __init__(self, reply: str) -> None:
        self.reply = reply

    def invoke(self, messages):
        return SimpleNamespace(content=self.reply)


def test_extraction_keeps_domain_insights_with_evidence(tmp_path) -> None:
    store = SessionStore(str(tmp_path / "loom.db"))
    try:
        store.create_session("s1", source="interactive", task_text="annotation")
        llm = _FakeLLM(
            '{"memories": [{"kind": "domain_insight", '
            '"text": "bakta needs the light db for small genomes"}]}'
        )
        stored = extract_memories(store, llm, "conversation", session_id="s1", run_id="run-1")
        assert stored == 1
        fact = store.get_fact("s1", "domain_insight")
        assert fact is not None and "bakta" in fact["text"]
        row = store.search_memories("bakta light db")[0]
        assert row["kind"] == "domain_insight"
        assert row["session_id"] == "s1"
        assert row["run_id"] == "run-1"
        assert "domain_insight" in collect_prompt_memories(store, "bakta")
    finally:
        store.close()


def test_suggest_skill_returns_a_draft_and_stores_it(tmp_path) -> None:
    store = SessionStore(str(tmp_path / "loom.db"))
    try:
        store.create_session("s1", source="interactive", task_text="annotation")
        llm = _FakeLLM(
            '{"skill": {"name": "bakta-small-genome", "description": "use the light db", '
            '"when": "small genomes", "body": "# steps"}}'
        )
        draft = suggest_skill(store, llm, "conversation", session_id="s1", interventions=1)
        assert draft is not None
        assert draft["name"] == "bakta-small-genome"
        assert store.get_fact("s1", "skill_suggestion")["name"] == "bakta-small-genome"
    finally:
        store.close()


def test_suggest_skill_is_silent_when_there_is_nothing_to_teach(tmp_path) -> None:
    store = SessionStore(str(tmp_path / "loom.db"))
    try:
        draft = suggest_skill(store, _FakeLLM('{"skill": null}'), "conversation", session_id="s1")
        assert draft is None
    finally:
        store.close()
