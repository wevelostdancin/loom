"""Agent memory: durable cross-session facts (spec §1.3)."""

from __future__ import annotations

from pathlib import Path

from loom.agent.loop import ModelDecision
from loom.agent.memory import MemoryTools, collect_prompt_memories, extract_memories
from loom.agent.tools.base import ToolDispatcher, ToolRegistry
from loom.server.store import SessionStore
from tests.test_runner_agent import make_service


def make_store(tmp_path: Path) -> SessionStore:
    return SessionStore(str(tmp_path / "loom.db"))


class FakeLlm:
    """A model that always replies with the given content."""

    def __init__(self, content: str) -> None:
        self.content = content
        self.seen: list = []

    def invoke(self, messages):
        self.seen.append(messages)
        return type("Response", (), {"content": self.content})()


class BoomLlm:
    def invoke(self, messages):
        raise RuntimeError("provider down")


def test_memory_add_and_search_round_trip(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    registry = ToolRegistry()
    MemoryTools(store).register(registry)
    dispatcher = ToolDispatcher()

    added = dispatcher.run(
        registry.get("memory_add"), {"text": "prefers uv over pip", "kind": "preference"}
    )
    assert added.ok

    found = dispatcher.run(registry.get("memory_search"), {"query": "uv pip"})
    assert found.ok
    assert "prefers uv over pip" in (found.output or "")


def test_memory_search_keeps_the_memories_data_key(tmp_path: Path) -> None:
    """``data["memories"]`` is the tool's contract; ``results`` stays as an alias."""
    store = make_store(tmp_path)
    store.add_memory("prefers uv over pip", "preference")
    registry = ToolRegistry()
    MemoryTools(store).register(registry)

    found = ToolDispatcher().run(registry.get("memory_search"), {"query": "uv pip"})

    assert found.ok
    assert found.data["memories"] == found.data["results"]
    assert found.data["memories"][0]["source"] == "memory"
    assert found.data["memories"][0]["text"] == "prefers uv over pip"


def test_memory_search_is_parallel_safe_and_add_is_not(tmp_path: Path) -> None:
    registry = ToolRegistry()
    MemoryTools(make_store(tmp_path)).register(registry)
    assert registry.get("memory_search").parallel_safe is True
    assert registry.get("memory_add").parallel_safe is False


def test_memory_add_rejects_an_unknown_kind(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    registry = ToolRegistry()
    MemoryTools(store).register(registry)
    result = ToolDispatcher().run(registry.get("memory_add"), {"text": "x", "kind": "nonsense"})
    assert not result.ok
    assert "unknown memory kind" in (result.error or "")


def test_extract_memories_stores_facts_from_a_mock_model(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    llm = FakeLlm(
        '{"memories": [{"kind": "fact", "text": "works with rice genomics"},'
        ' {"kind": "bogus", "text": "skip me"}, {"kind": "preference", "text": "likes short reports"}]}'
    )
    stored = extract_memories(store, llm, "some conversation")
    assert stored == 2
    assert any("rice" in row["text"] for row in store.search_memories("rice"))
    assert any("reports" in row["text"] for row in store.search_memories("reports"))


def test_extract_memories_never_raises(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    assert extract_memories(store, BoomLlm(), "text") == 0
    assert extract_memories(store, None, "text") == 0
    assert extract_memories(store, FakeLlm("not json at all"), "text") == 0
    assert extract_memories(store, FakeLlm('{"memories": []}'), "text") == 0
    assert extract_memories(store, FakeLlm("{}"), "") == 0


def test_collect_prompt_memories_formats_a_block(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    store.add_memory("prefers concise answers", "preference")
    block = collect_prompt_memories(store, "concise answers style")
    assert "prefers concise answers" in block
    assert "Remembered" in block
    assert collect_prompt_memories(store, "") == ""
    assert collect_prompt_memories(store, "nothing matches xyzzy") == ""


def test_memories_survive_session_deletion(tmp_path: Path) -> None:
    store = make_store(tmp_path)
    store.create_session("s1", source="test", task_text="t", runtime="agent")
    store.add_memory("durable fact", "fact", session_id="s1")
    store.delete_session("s1")
    assert store.search_memories("durable") != []


def test_a_memory_store_failure_does_not_kill_the_drive(tmp_path: Path, monkeypatch) -> None:
    """Memories are best-effort: a store failure must not end the drive."""
    _config, store, service = make_service(tmp_path)
    store.create_session(
        "s1",
        source="test",
        task_text="собери отчёт",
        mode="explore",
        agent_mode="auto",
        runtime="agent",
    )

    def boom(query: str, limit: int = 3):
        raise RuntimeError("memory store down")

    monkeypatch.setattr(store, "search_memories", boom)
    monkeypatch.setattr(
        service,
        "_build_decider",
        lambda session_id, task, registry: (
            lambda observations: ModelDecision(thought="шаг", final="готово")
        ),
    )
    try:
        service._execute_inner("s1", "start")
    finally:
        service.shutdown()

    assert store.get_session("s1")["status"] == "done"


def test_json_object_ignores_prose_after_the_object() -> None:
    """A trailing explanation with braces must not corrupt the parsed object."""
    from loom.agent.memory import _json_object

    text = '{"memories": [{"kind": "fact", "text": "GRCh38"}]} and that is why {we keep it}'

    assert _json_object(text) == {"memories": [{"kind": "fact", "text": "GRCh38"}]}


def test_json_object_survives_a_fence_and_a_preamble() -> None:
    from loom.agent.memory import _json_object

    text = 'Here is the result:\n{"memories": []}\nHope it helps.'

    assert _json_object(text) == {"memories": []}


def test_json_object_skips_a_brace_that_is_not_json() -> None:
    """The retry path: the first "{" belongs to prose, the real object follows."""
    from loom.agent.memory import _json_object

    text = '{not json} then {"memories": []}'

    assert _json_object(text) == {"memories": []}
